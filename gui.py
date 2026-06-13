#!/usr/bin/env python3
"""Sift GUI: a GTK4 / libadwaita front-end for triage.py.

It does NOT reimplement the engine. Long-running engine actions (a sort pass,
the poll loop, accepting a learn suggestion) are spawned as subprocesses of
``.venv/bin/python triage.py …`` and their output is streamed live into the
log view. Configuration files (config.yaml, rules.yaml) are read/written
directly with ruamel.yaml so the explanatory comments survive a round-trip.
Passwords are stored straight into the system keyring (same service/user the
engine reads from). The continuous poll can run either inside the window or as
an autostarting systemd user service.

Runs under the SYSTEM python (the apt GTK stack); the engine keeps its own
.venv. Required system packages:
    python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 python3-ruamel.yaml python3-keyring
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

try:
    from ruamel.yaml import YAML
    from ruamel.yaml.comments import CommentedMap, CommentedSeq
    from ruamel.yaml.scalarstring import LiteralScalarString
except ModuleNotFoundError:  # pragma: no cover - dependency hint
    sys.stderr.write(
        "Fehlendes Paket 'ruamel.yaml'. Installieren mit:\n"
        "  sudo apt install python3-ruamel.yaml python3-keyring\n")
    sys.exit(1)

import sift_paths as paths  # noqa: E402 - local module, after the gi setup

# --------------------------------------------------------------------- paths
APP_DIR = Path(__file__).resolve().parent
VENV_PY = APP_DIR / ".venv" / "bin" / "python"
TRIAGE = APP_DIR / "triage.py"
CONFIG = paths.CONFIG_FILE
RULES = paths.RULES_FILE
APP_ID = "de.dennishohmann.Sift"
KEYRING_SERVICE = "sift"
SERVICE_NAME = "sift.service"
SERVICE_PATH = Path(GLib.get_user_config_dir()) / "systemd" / "user" / SERVICE_NAME

SECURITY_OPTS = ["starttls", "ssl"]
PRIORITY_OPTS = ["hoch", "mittel", "niedrig"]
POLL_MODE_OPTS = ["unseen", "all"]

yaml_rt = YAML()
yaml_rt.preserve_quotes = True
yaml_rt.indent(mapping=2, sequence=4, offset=2)


# --------------------------------------------------------------- yaml helpers
def load_yaml(path: Path):
    if not path.exists():
        return None
    with open(path, encoding="utf-8") as fh:
        return yaml_rt.load(fh)


def dump_yaml(path: Path, data) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        yaml_rt.dump(data, fh)


def multiline(value: str):
    """Force YAML literal block style for readable multi-line context blocks."""
    return LiteralScalarString(value) if "\n" in value else value


# --------------------------------------------------------------- small widgets
def entry_row(title: str, text: str) -> Adw.EntryRow:
    row = Adw.EntryRow(title=title)
    row.set_text(text or "")
    return row


def spin_row(title: str, lo: int, hi: int, step: int, value) -> Adw.SpinRow:
    adj = Gtk.Adjustment(lower=lo, upper=hi, step_increment=step,
                         page_increment=step * 10, value=float(value or lo))
    row = Adw.SpinRow(title=title, adjustment=adj)
    row.set_digits(0)
    return row


def combo_row(title: str, options: list[str], selected: str | None) -> Adw.ComboRow:
    row = Adw.ComboRow(title=title, model=Gtk.StringList.new(options))
    if selected in options:
        row.set_selected(options.index(selected))
    return row


def combo_value(row: Adw.ComboRow, options: list[str]) -> str:
    return options[row.get_selected()]


def switch_row(title: str, active: bool, subtitle: str = "") -> Adw.SwitchRow:
    row = Adw.SwitchRow(title=title, active=bool(active))
    if subtitle:
        row.set_subtitle(subtitle)
    return row


def multiline_editor(text: str, min_height: int = 96) -> tuple[Gtk.Widget, Gtk.TextView]:
    """A framed, scrollable text area for multi-line fields."""
    view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=6,
                        bottom_margin=6, left_margin=6, right_margin=6)
    view.get_buffer().set_text(text or "")
    scroller = Gtk.ScrolledWindow(min_content_height=min_height, vexpand=False)
    scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    scroller.set_child(view)
    frame = Gtk.Frame(child=scroller, margin_top=4, margin_bottom=4,
                      margin_start=4, margin_end=4)
    return frame, view


def textview_text(view: Gtk.TextView) -> str:
    buf = view.get_buffer()
    return buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False).strip()


def split_list(text: str) -> list[str]:
    return [p.strip() for p in text.split(",") if p.strip()]


def esc(text) -> str:
    """Escape dynamic text for the Pango markup used in Adw row titles."""
    return GLib.markup_escape_text(str(text), -1)


# =============================================================== main window
class SiftWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application):
        super().__init__(application=app, title="Sift",
                         default_width=820, default_height=720)
        paths.ensure_config()         # seed XDG config on first run
        self._loading = True          # suppress signal handlers during build
        self.run_proc = None          # one-shot sort pass
        self.loop_proc = None         # in-window poll loop
        self.account_rows: list[dict] = []
        self.cat_rows: list[Adw.EntryRow] = []

        # config + rules loaded once, mutated in place to preserve comments
        self.cfg = load_yaml(CONFIG)
        if self.cfg is None:
            self.cfg = CommentedMap()
        rules_doc = load_yaml(RULES)
        if not isinstance(rules_doc, CommentedMap):
            rules_doc = CommentedMap()
        if not isinstance(rules_doc.get("rules"), (list, CommentedSeq)):
            rules_doc["rules"] = CommentedSeq()
        self.rules_doc = rules_doc

        self._build_ui()
        self._loading = False
        self._refresh_service_switch()

    # ------------------------------------------------------------- ui scaffold
    def _build_ui(self) -> None:
        self.toasts = Adw.ToastOverlay()
        self.set_content(self.toasts)

        toolbar = Adw.ToolbarView()
        self.toasts.set_child(toolbar)

        header = Adw.HeaderBar()
        self.stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher(stack=self.stack,
                                    policy=Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)
        header.pack_end(self._menu_button())
        toolbar.add_top_bar(header)
        toolbar.set_content(self.stack)
        toolbar.add_bottom_bar(Adw.ViewSwitcherBar(stack=self.stack, reveal=False))

        self.stack.add_titled_with_icon(
            self._page_run(), "run", "Start", "media-playback-start-symbolic")
        self.stack.add_titled_with_icon(
            self._page_accounts(), "accounts", "Konten", "mail-send-symbolic")
        self.stack.add_titled_with_icon(
            self._page_rules(), "rules", "Regeln", "view-list-bullet-symbolic")
        self.stack.add_titled_with_icon(
            self._page_learn(), "learn", "Lernen", "emblem-default-symbolic")
        self.stack.add_titled_with_icon(
            self._page_settings(), "settings", "Einstellungen",
            "emblem-system-symbolic")

    def _menu_button(self) -> Gtk.MenuButton:
        menu = Gio.Menu()
        menu.append("Über Sift", "win.about")
        menu.append("Beenden", "app.quit")
        act = Gio.SimpleAction.new("about", None)
        act.connect("activate", lambda *_: self._show_about())
        self.add_action(act)
        return Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu)

    def _show_about(self) -> None:
        about = Adw.AboutDialog(
            application_name="Sift", application_icon="mail-send-symbolic",
            developer_name="Dennis Hohmann", version="GUI 1.0",
            comments="Lokale KI-Vorsortierung eingehender Mails (Ollama, IMAP).")
        about.present(self)

    # ----------------------------------------------------------------- page: run
    def _page_run(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=12, margin_bottom=12)

        clamp = Adw.Clamp(maximum_size=760, child=Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=18,
            margin_start=12, margin_end=12))
        controls = clamp.get_child()
        box.append(clamp)

        # --- sort group
        sort_group = Adw.PreferencesGroup(title="Sortieren")
        names = ["Alle Konten"] + self._account_names()
        self.run_account = combo_row("Konto", names, "Alle Konten")
        self.run_dry = switch_row("Trockenlauf", False,
                                  "Nur anzeigen, nichts am Server ändern")
        sort_group.add(self.run_account)
        sort_group.add(self.run_dry)
        self.run_button = Gtk.Button(label="Jetzt sortieren", valign=Gtk.Align.CENTER)
        self.run_button.add_css_class("suggested-action")
        self.run_button.connect("clicked", self._on_run_clicked)
        sort_group.set_header_suffix(self.run_button)
        controls.append(sort_group)

        # --- continuous group
        loop_group = Adw.PreferencesGroup(
            title="Dauerbetrieb",
            description="Pollt im konfigurierten Intervall fortlaufend.")
        self.loop_button = Gtk.Button(label="Beobachtung starten",
                                      valign=Gtk.Align.CENTER)
        self.loop_button.connect("clicked", self._on_loop_clicked)
        loop_group.set_header_suffix(self.loop_button)
        self.service_switch = switch_row(
            "Beim Login automatisch starten", False,
            "systemd-Dienst – läuft auch nach dem Schließen "
            "(Schlüsselbund muss entsperrt sein)")
        self.service_switch.connect("notify::active", self._on_service_toggled)
        loop_group.add(self.service_switch)
        controls.append(loop_group)

        # --- log
        log_group = Adw.PreferencesGroup()
        clear = Gtk.Button(icon_name="edit-clear-all-symbolic",
                           valign=Gtk.Align.CENTER, tooltip_text="Protokoll leeren")
        clear.connect("clicked", lambda *_: self.log_view.get_buffer().set_text(""))
        log_group.set_title("Protokoll")
        log_group.set_header_suffix(clear)
        box.append(Adw.Clamp(maximum_size=760, child=log_group,
                             margin_start=12, margin_end=12))

        self.log_view = Gtk.TextView(editable=False, monospace=True,
                                     cursor_visible=False, top_margin=6,
                                     bottom_margin=6, left_margin=6, right_margin=6)
        self.log_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        scroller = Gtk.ScrolledWindow(vexpand=True)
        scroller.set_child(self.log_view)
        frame = Gtk.Frame(child=scroller, margin_start=12, margin_end=12)
        box.append(frame)
        return box

    # ------------------------------------------------------------ page: accounts
    def _page_accounts(self) -> Gtk.Widget:
        self.accounts_page = Adw.PreferencesPage()
        self._rebuild_accounts()
        return self.accounts_page

    def _rebuild_accounts(self) -> None:
        for grp in getattr(self, "_account_groups", []):
            self.accounts_page.remove(grp)
        self._account_groups = []
        self.account_rows = []

        accounts = self.cfg.setdefault("accounts", CommentedSeq())
        for idx, acct in enumerate(accounts):
            grp = self._account_group(idx, acct)
            self.accounts_page.add(grp)
            self._account_groups.append(grp)

        add_group = Adw.PreferencesGroup()
        add_btn = Gtk.Button(label="Konto hinzufügen", halign=Gtk.Align.CENTER)
        add_btn.add_css_class("pill")
        add_btn.connect("clicked", lambda *_: self._add_account())
        add_group.add(add_btn)
        self.accounts_page.add(add_group)
        self._account_groups.append(add_group)

        save_group = Adw.PreferencesGroup()
        save_btn = Gtk.Button(label="Konten speichern", halign=Gtk.Align.CENTER)
        save_btn.add_css_class("suggested-action")
        save_btn.add_css_class("pill")
        save_btn.connect("clicked", lambda *_: self._save_accounts())
        save_group.add(save_btn)
        self.accounts_page.add(save_group)
        self._account_groups.append(save_group)

    def _account_group(self, idx: int, acct) -> Adw.PreferencesGroup:
        imap = acct.get("imap", CommentedMap())
        group = Adw.PreferencesGroup(title=esc(f"Konto: {acct.get('name', '')}"))

        suffix = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        pw_btn = Gtk.Button(label="Passwort…", valign=Gtk.Align.CENTER)
        pw_btn.connect("clicked", lambda *_a, i=idx: self._set_password(i))
        suffix.append(pw_btn)
        del_btn = Gtk.Button(icon_name="user-trash-symbolic",
                             valign=Gtk.Align.CENTER, tooltip_text="Konto entfernen")
        del_btn.add_css_class("destructive-action")
        del_btn.connect("clicked", lambda *_a, i=idx: self._remove_account(i))
        suffix.append(del_btn)
        group.set_header_suffix(suffix)

        r_name = entry_row("Name", acct.get("name", ""))
        r_host = entry_row("IMAP-Host", imap.get("host", ""))
        r_port = spin_row("Port", 1, 65535, 1, imap.get("port", 993))
        r_sec = combo_row("Sicherheit", SECURITY_OPTS, imap.get("security", "ssl"))
        r_user = entry_row("Benutzer", imap.get("user", ""))
        r_folder = entry_row("Ordner", imap.get("folder", "INBOX"))
        for r in (r_name, r_host, r_port, r_sec, r_user, r_folder):
            group.add(r)

        ctx_exp = Adw.ExpanderRow(title="Persönlicher Kontext (KI-Hinweise)")
        frame, ctx_view = multiline_editor(acct.get("personal_context", "") or "")
        ctx_exp.add_row(frame)
        group.add(ctx_exp)

        self.account_rows.append({
            "name": r_name, "host": r_host, "port": r_port, "sec": r_sec,
            "user": r_user, "folder": r_folder, "ctx": ctx_view})
        return group

    def _add_account(self) -> None:
        self._sync_accounts_to_model()
        new = CommentedMap()
        new["name"] = "neu"
        imap = CommentedMap()
        imap["host"] = ""
        imap["port"] = 993
        imap["security"] = "ssl"
        imap["user"] = ""
        imap["folder"] = "INBOX"
        new["imap"] = imap
        new["personal_context"] = ""
        self.cfg.setdefault("accounts", CommentedSeq()).append(new)
        self._rebuild_accounts()

    def _remove_account(self, idx: int) -> None:
        self._sync_accounts_to_model()
        accounts = self.cfg.get("accounts")
        if accounts and 0 <= idx < len(accounts):
            del accounts[idx]
        self._rebuild_accounts()

    def _sync_accounts_to_model(self) -> None:
        accounts = self.cfg.get("accounts") or []
        for acct, w in zip(accounts, self.account_rows):
            acct["name"] = w["name"].get_text().strip()
            imap = acct.setdefault("imap", CommentedMap())
            imap["host"] = w["host"].get_text().strip()
            imap["port"] = int(w["port"].get_value())
            imap["security"] = combo_value(w["sec"], SECURITY_OPTS)
            imap["user"] = w["user"].get_text().strip()
            imap["folder"] = w["folder"].get_text().strip() or "INBOX"
            ctx = textview_text(w["ctx"])
            if ctx:
                acct["personal_context"] = multiline(ctx)
            elif "personal_context" in acct:
                acct["personal_context"] = ""

    def _save_accounts(self) -> None:
        self._sync_accounts_to_model()
        try:
            dump_yaml(CONFIG, self.cfg)
        except Exception as exc:  # noqa: BLE001
            self._toast(f"Speichern fehlgeschlagen: {exc}")
            return
        self._toast("Konten gespeichert.")
        self._refresh_account_combos()

    # --------------------------------------------------------------- page: rules
    def _page_rules(self) -> Gtk.Widget:
        self.rules_page = Adw.PreferencesPage()
        self._rebuild_rules()
        return self.rules_page

    def _rebuild_rules(self) -> None:
        if getattr(self, "_rules_group", None):
            self.rules_page.remove(self._rules_group)
        group = Adw.PreferencesGroup(
            title="Harte Regeln",
            description="Werden NACH der KI angewendet und überschreiben deren "
                        "Urteil. Erste passende Regel gewinnt.")
        add = Gtk.Button(icon_name="list-add-symbolic", valign=Gtk.Align.CENTER,
                         tooltip_text="Regel hinzufügen")
        add.connect("clicked", lambda *_: self._edit_rule(None))
        group.set_header_suffix(add)

        rules = self.rules_doc.get("rules") or []
        if not rules:
            empty = Adw.ActionRow(title="Keine Regeln",
                                  subtitle="Mit + eine erste Regel anlegen.")
            empty.set_sensitive(False)
            group.add(empty)
        for idx, rule in enumerate(rules):
            group.add(self._rule_row(idx, rule))

        self._rules_group = group
        self.rules_page.add(group)

    def _rule_row(self, idx: int, rule) -> Adw.ActionRow:
        row = Adw.ActionRow(title=esc(rule.get("name", "Regel")),
                            subtitle=esc(self._rule_summary(rule)), activatable=True)
        row.connect("activated", lambda *_a, i=idx: self._edit_rule(i))
        delete = Gtk.Button(icon_name="user-trash-symbolic",
                            valign=Gtk.Align.CENTER, tooltip_text="Löschen")
        delete.add_css_class("flat")
        delete.connect("clicked", lambda *_a, i=idx: self._delete_rule(i))
        row.add_suffix(delete)
        return row

    @staticmethod
    def _rule_summary(rule) -> str:
        m = rule.get("match", {}) or {}
        s = rule.get("set", {}) or {}
        parts = []
        if m.get("account"):
            parts.append(f"Konto={m['account']}")
        if m.get("from"):
            parts.append("von " + "/".join(map(str, m["from"])))
        if m.get("subject_any"):
            parts.append("Betreff~" + "/".join(map(str, m["subject_any"])))
        setdesc = ", ".join(f"{k}={v}" for k, v in s.items())
        return " · ".join(parts) + (f"  →  {setdesc}" if setdesc else "")

    def _delete_rule(self, idx: int) -> None:
        rules = self.rules_doc.get("rules")
        if rules and 0 <= idx < len(rules):
            del rules[idx]
            try:
                dump_yaml(RULES, self.rules_doc)
            except Exception as exc:  # noqa: BLE001
                self._toast(f"Speichern fehlgeschlagen: {exc}")
                return
            self._rebuild_rules()
            self._toast("Regel gelöscht.")

    def _edit_rule(self, idx: int | None) -> None:
        rule = (self.rules_doc["rules"][idx] if idx is not None else {}) or {}
        m = rule.get("match", {}) or {}
        s = rule.get("set", {}) or {}

        dialog = Adw.Dialog(title="Regel", content_width=520, content_height=620)
        tv = Adw.ToolbarView()
        head = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)
        cancel = Gtk.Button(label="Abbrechen")
        cancel.connect("clicked", lambda *_: dialog.close())
        save = Gtk.Button(label="Speichern")
        save.add_css_class("suggested-action")
        head.pack_start(cancel)
        head.pack_end(save)
        tv.add_top_bar(head)

        page = Adw.PreferencesPage()
        g_match = Adw.PreferencesGroup(
            title="Bedingung (match)",
            description="Teilstrings, Komma-getrennt; Groß/klein egal. "
                        "Mindestens Absender ODER Betreff angeben.")
        r_name = entry_row("Name", rule.get("name", ""))
        accounts = ["—  (alle Konten)"] + self._account_names()
        sel_acct = m.get("account")
        r_acct = combo_row("Konto", accounts,
                           sel_acct if sel_acct in accounts else accounts[0])
        r_from = entry_row("Absender enthält", ", ".join(map(str, m.get("from", []))))
        r_subj = entry_row("Betreff enthält",
                           ", ".join(map(str, m.get("subject_any", []))))
        for r in (r_name, r_acct, r_from, r_subj):
            g_match.add(r)
        page.add(g_match)

        g_set = Adw.PreferencesGroup(
            title="Setzen (set)",
            description="Bei Auswahl — bleibt das KI-Urteil unverändert.")
        r_prio = combo_row("Priorität", ["—"] + PRIORITY_OPTS,
                           s.get("prioritaet", "—"))
        cats = ["—"] + self._categories()
        r_kat = combo_row("Kategorie", cats,
                          s.get("kategorie") if s.get("kategorie") in cats else "—")
        hb_opts = ["—", "ja", "nein"]
        hb_sel = "—"
        if "handlungsbedarf" in s:
            hb_sel = "ja" if s["handlungsbedarf"] else "nein"
        r_hb = combo_row("Handlungsbedarf", hb_opts, hb_sel)
        r_cont = switch_row("Weitere Regeln zulassen", not rule.get("stop", True),
                            "Aus = erste passende Regel stoppt die Kette")
        for r in (r_prio, r_kat, r_hb, r_cont):
            g_set.add(r)
        page.add(g_set)
        tv.set_content(page)
        dialog.set_child(tv)

        def on_save(*_):
            froms = split_list(r_from.get_text())
            subj = split_list(r_subj.get_text())
            if not froms and not subj:
                self._toast("Regel braucht Absender oder Betreff.")
                return
            new = CommentedMap()
            new["name"] = r_name.get_text().strip() or "Regel"
            match = CommentedMap()
            if r_acct.get_selected() > 0:
                match["account"] = self._account_names()[r_acct.get_selected() - 1]
            if froms:
                match["from"] = froms
            if subj:
                match["subject_any"] = subj
            new["match"] = match
            sets = CommentedMap()
            if r_prio.get_selected() > 0:
                sets["prioritaet"] = PRIORITY_OPTS[r_prio.get_selected() - 1]
            if r_kat.get_selected() > 0:
                sets["kategorie"] = self._categories()[r_kat.get_selected() - 1]
            if r_hb.get_selected() > 0:
                sets["handlungsbedarf"] = (r_hb.get_selected() == 1)
            new["set"] = sets
            if r_cont.get_active():
                new["stop"] = False
            rules = self.rules_doc.setdefault("rules", CommentedSeq())
            if idx is None:
                rules.append(new)
            else:
                rules[idx] = new
            try:
                dump_yaml(RULES, self.rules_doc)
            except Exception as exc:  # noqa: BLE001
                self._toast(f"Speichern fehlgeschlagen: {exc}")
                return
            dialog.close()
            self._rebuild_rules()
            self._toast("Regel gespeichert.")

        save.connect("clicked", on_save)
        dialog.present(self)

    # --------------------------------------------------------------- page: learn
    def _page_learn(self) -> Gtk.Widget:
        self.learn_page = Adw.PreferencesPage()
        self._rebuild_learn()
        return self.learn_page

    def _rebuild_learn(self) -> None:
        if getattr(self, "_learn_group", None):
            self.learn_page.remove(self._learn_group)
        group = Adw.PreferencesGroup(
            title="Lern-Vorschläge",
            description="Entstehen automatisch beim Sortieren aus Mails, die du im "
                        "Mailclient mit dem Lern-Label markierst.")
        reload_btn = Gtk.Button(icon_name="view-refresh-symbolic",
                                valign=Gtk.Align.CENTER, tooltip_text="Neu laden")
        reload_btn.connect("clicked", lambda *_: self._rebuild_learn())
        group.set_header_suffix(reload_btn)

        items = self._suggestions()
        if not items:
            empty = Adw.ActionRow(title="Keine offenen Vorschläge")
            empty.set_sensitive(False)
            group.add(empty)
        for i, s in enumerate(items, start=1):
            group.add(self._suggestion_row(i, s))

        self._learn_group = group
        self.learn_page.add(group)

    def _suggestion_row(self, num: int, s) -> Adw.ExpanderRow:
        richtung = str(s.get("richtung", "")).upper()
        row = Adw.ExpanderRow(
            title=esc(f"[{richtung}] {s.get('subject', '')[:60]}"),
            subtitle=esc(f"{s.get('account', '')} · {s.get('from', '')[:60]}"))

        info = Adw.ActionRow(
            title="Begründung", subtitle=esc(s.get("begruendung", "")))
        info.set_subtitle_lines(0)
        row.add_row(info)
        regel = s.get("regel", {}) or {}
        detail = Adw.ActionRow(
            title=esc(f"Empfehlung: {s.get('empfehlung', '')}"),
            subtitle=esc(f"from={regel.get('from', [])} subject_any="
                         f"{regel.get('subject_any', [])}\nKontext: {s.get('kontext_satz', '')}"))
        detail.set_subtitle_lines(0)
        row.add_row(detail)

        actions = Adw.ActionRow()
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6,
                      halign=Gtk.Align.END, hexpand=True, margin_top=6,
                      margin_bottom=6)
        b_rule = Gtk.Button(label="Als Regel", valign=Gtk.Align.CENTER)
        b_rule.connect("clicked", lambda *_a, n=num: self._accept_suggestion(n, "rule"))
        b_ctx = Gtk.Button(label="Als Kontext", valign=Gtk.Align.CENTER)
        b_ctx.connect("clicked", lambda *_a, n=num: self._accept_suggestion(n, "context"))
        b_rej = Gtk.Button(label="Verwerfen", valign=Gtk.Align.CENTER)
        b_rej.add_css_class("destructive-action")
        b_rej.connect("clicked", lambda *_a, n=num: self._reject_suggestion(n))
        for b in (b_rule, b_ctx, b_rej):
            box.append(b)
        actions.set_child(box)
        row.add_row(actions)
        return row

    def _accept_suggestion(self, num: int, choice: str) -> None:
        self._run_engine_oneshot(
            ["--accept", str(num), "--accept-as", choice],
            on_done=self._rebuild_learn, ok_msg="Vorschlag übernommen.")

    def _reject_suggestion(self, num: int) -> None:
        self._run_engine_oneshot(
            ["--reject", str(num)],
            on_done=self._rebuild_learn, ok_msg="Vorschlag verworfen.")

    # ------------------------------------------------------------ page: settings
    def _page_settings(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()
        cfg = self.cfg
        oll = cfg.get("ollama", {}) or {}
        poll = cfg.get("poll", {}) or {}
        lab = cfg.get("labels", {}) or {}
        prio = lab.get("priority_keywords", {}) or {}
        learn = cfg.get("learn", {}) or {}

        g_gen = Adw.PreferencesGroup(title="Allgemein")
        self.s_dry = switch_row("Standard: Trockenlauf", cfg.get("dry_run", False),
                                "Wenn an, ändert ein normaler Lauf nichts")
        g_gen.add(self.s_dry)
        frame, self.s_ctx = multiline_editor(cfg.get("personal_context", "") or "")
        ctx_exp = Adw.ExpanderRow(title="Globaler persönlicher Kontext (alle Konten)")
        ctx_exp.add_row(frame)
        g_gen.add(ctx_exp)
        page.add(g_gen)

        g_oll = Adw.PreferencesGroup(title="Ollama (lokales LLM)")
        self.s_oll_host = entry_row("Host", oll.get("host", "http://localhost:11434"))
        self.s_oll_model = entry_row("Modell", oll.get("model", ""))
        self.s_oll_ctx = spin_row("num_ctx", 512, 131072, 512, oll.get("num_ctx", 8192))
        for r in (self.s_oll_host, self.s_oll_model, self.s_oll_ctx):
            g_oll.add(r)
        page.add(g_oll)

        g_poll = Adw.PreferencesGroup(title="Abruf (Poll)")
        self.s_mode = combo_row("Modus", POLL_MODE_OPTS, poll.get("mode", "unseen"))
        self.s_mode.set_subtitle("unseen = nur ungelesene | all = alle")
        self.s_interval = spin_row("Intervall (Sek., nur Dauerbetrieb)", 10, 86400, 10,
                                   poll.get("interval_seconds", 300))
        self.s_body = spin_row("Mailtext an KI (Zeichen)", 100, 50000, 100,
                               poll.get("body_chars", 4000))
        self.s_batch = spin_row("Max. Mails pro Durchlauf", 1, 1000, 1,
                                poll.get("batch_limit", 50))
        for r in (self.s_mode, self.s_interval, self.s_body, self.s_batch):
            g_poll.add(r)
        page.add(g_poll)

        g_lab = Adw.PreferencesGroup(title="Labels")
        self.s_flag = switch_row("Priorität hoch zusätzlich \\Flagged",
                                 lab.get("flag_high_priority", True))
        self.s_prefix = entry_row("Kategorie-Präfix", lab.get("category_prefix", "KI_Kat_"))
        self.s_prio_hoch = entry_row("Keyword Priorität hoch", prio.get("hoch", ""))
        self.s_prio_mittel = entry_row("Keyword Priorität mittel", prio.get("mittel", ""))
        self.s_prio_niedrig = entry_row("Keyword Priorität niedrig", prio.get("niedrig", ""))
        for r in (self.s_flag, self.s_prefix, self.s_prio_hoch,
                  self.s_prio_mittel, self.s_prio_niedrig):
            g_lab.add(r)
        page.add(g_lab)

        self.cat_group = Adw.PreferencesGroup(
            title="Kategorien",
            description="Steuern KI-Schema und KI_Kat_*-Keywords. Definitionen "
                        "stehen im Prompt (Code).")
        add_cat = Gtk.Button(icon_name="list-add-symbolic", valign=Gtk.Align.CENTER,
                             tooltip_text="Kategorie hinzufügen")
        add_cat.connect("clicked", lambda *_: self._add_category(""))
        self.cat_group.set_header_suffix(add_cat)
        page.add(self.cat_group)
        for c in self._categories():
            self._add_category(c)

        g_learn = Adw.PreferencesGroup(title="Lern-Keywords")
        self.s_kw_imp = entry_row("wichtig", learn.get("important_keyword", ""))
        self.s_kw_unimp = entry_row("unwichtig", learn.get("unimportant_keyword", ""))
        self.s_kw_done = entry_row("erledigt", learn.get("done_keyword", ""))
        for r in (self.s_kw_imp, self.s_kw_unimp, self.s_kw_done):
            g_learn.add(r)
        page.add(g_learn)

        g_save = Adw.PreferencesGroup()
        save = Gtk.Button(label="Einstellungen speichern", halign=Gtk.Align.CENTER)
        save.add_css_class("suggested-action")
        save.add_css_class("pill")
        save.connect("clicked", lambda *_: self._save_settings())
        g_save.add(save)
        page.add(g_save)
        return page

    def _add_category(self, value: str) -> None:
        row = Adw.EntryRow(title=f"Kategorie {len(self.cat_rows) + 1}")
        row.set_text(value or "")
        delete = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER)
        delete.add_css_class("flat")
        delete.connect("clicked", lambda *_a, r=row: self._remove_category(r))
        row.add_suffix(delete)
        self.cat_rows.append(row)
        self.cat_group.add(row)

    def _remove_category(self, row: Adw.EntryRow) -> None:
        if row in self.cat_rows:
            self.cat_rows.remove(row)
            self.cat_group.remove(row)

    def _save_settings(self) -> None:
        cfg = self.cfg
        cfg["dry_run"] = self.s_dry.get_active()
        gctx = textview_text(self.s_ctx)
        cfg["personal_context"] = multiline(gctx) if gctx else ""

        oll = cfg.setdefault("ollama", CommentedMap())
        oll["host"] = self.s_oll_host.get_text().strip()
        oll["model"] = self.s_oll_model.get_text().strip()
        oll["num_ctx"] = int(self.s_oll_ctx.get_value())

        poll = cfg.setdefault("poll", CommentedMap())
        poll["mode"] = combo_value(self.s_mode, POLL_MODE_OPTS)
        poll["interval_seconds"] = int(self.s_interval.get_value())
        poll["body_chars"] = int(self.s_body.get_value())
        poll["batch_limit"] = int(self.s_batch.get_value())

        lab = cfg.setdefault("labels", CommentedMap())
        lab["flag_high_priority"] = self.s_flag.get_active()
        lab["category_prefix"] = self.s_prefix.get_text().strip()
        prio = lab.setdefault("priority_keywords", CommentedMap())
        prio["hoch"] = self.s_prio_hoch.get_text().strip()
        prio["mittel"] = self.s_prio_mittel.get_text().strip()
        prio["niedrig"] = self.s_prio_niedrig.get_text().strip()

        learn = cfg.setdefault("learn", CommentedMap())
        learn["important_keyword"] = self.s_kw_imp.get_text().strip()
        learn["unimportant_keyword"] = self.s_kw_unimp.get_text().strip()
        learn["done_keyword"] = self.s_kw_done.get_text().strip()

        self._save_categories()

        try:
            dump_yaml(CONFIG, cfg)
        except Exception as exc:  # noqa: BLE001
            self._toast(f"Speichern fehlgeschlagen: {exc}")
            return
        self._toast("Einstellungen gespeichert.")

    def _save_categories(self) -> None:
        """Edit the category sequence in place so untouched items keep comments."""
        new = [r.get_text().strip() for r in self.cat_rows if r.get_text().strip()]
        seq = self.cfg.get("categories")
        if not isinstance(seq, (list, CommentedSeq)):
            seq = CommentedSeq()
            self.cfg["categories"] = seq
        del seq[len(new):]
        for i, val in enumerate(new):
            if i < len(seq):
                if seq[i] != val:
                    seq[i] = val
            else:
                seq.append(val)

    # ------------------------------------------------------------------ password
    def _set_password(self, idx: int) -> None:
        accounts = self.cfg.get("accounts") or []
        if not (0 <= idx < len(accounts)):
            return
        user = (accounts[idx].get("imap", {}) or {}).get("user", "").strip()
        if not user:
            self._toast("Erst Benutzer eintragen und Konten speichern.")
            return
        dialog = Adw.AlertDialog(
            heading="Passwort speichern",
            body=f"IMAP-Passwort für {user} im Schlüsselbund hinterlegen.")
        entry = Gtk.PasswordEntry(show_peek_icon=True, margin_top=6)
        dialog.set_extra_child(entry)
        dialog.add_response("cancel", "Abbrechen")
        dialog.add_response("save", "Speichern")
        dialog.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("save")

        def on_resp(_d, response):
            if response != "save":
                return
            pw = entry.get_text()
            if not pw:
                self._toast("Leeres Passwort – nichts gespeichert.")
                return
            try:
                import keyring
                keyring.set_password(KEYRING_SERVICE, user, pw)
            except Exception as exc:  # noqa: BLE001
                self._toast(f"Schlüsselbund-Fehler: {exc}")
                return
            self._toast(f"Passwort für {user} gespeichert.")

        dialog.connect("response", on_resp)
        dialog.present(self)

    # ------------------------------------------------------- continuous / systemd
    def _on_loop_clicked(self, _btn) -> None:
        if self.loop_proc is not None:
            try:
                self.loop_proc.send_signal(signal.SIGTERM)
            except Exception:  # noqa: BLE001
                pass
            return
        argv = self._engine_argv(["--loop"])
        self._append_log(f"\n$ {' '.join(argv)}\n")
        try:
            proc = self._spawn(argv)
        except GLib.Error as exc:
            self._toast(f"Start fehlgeschlagen: {exc.message}")
            return
        self.loop_proc = proc
        self.loop_button.set_label("Beobachtung stoppen")
        self.loop_button.add_css_class("destructive-action")
        self._stream(proc)
        proc.wait_async(None, self._on_loop_done)

    def _on_loop_done(self, proc, res) -> None:
        try:
            proc.wait_finish(res)
        except GLib.Error:
            pass
        self.loop_proc = None
        self.loop_button.set_label("Beobachtung starten")
        self.loop_button.remove_css_class("destructive-action")
        self._append_log("\n[Dauerbetrieb beendet]\n")

    def _on_service_toggled(self, switch, _param) -> None:
        if self._loading:
            return
        enable = switch.get_active()
        if enable:
            ok, msg = self._enable_service()
        else:
            ok, msg = self._run_systemctl(["disable", "--now", SERVICE_NAME])
        self._toast(msg if not ok else
                    ("Hintergrunddienst aktiviert." if enable
                     else "Hintergrunddienst deaktiviert."))
        if not ok:
            self._loading = True
            switch.set_active(not enable)
            self._loading = False

    def _enable_service(self) -> tuple[bool, str]:
        unit = (
            "[Unit]\n"
            "Description=Sift IMAP poller\n"
            "After=network-online.target\n\n"
            "[Service]\n"
            "Type=simple\n"
            f"WorkingDirectory={APP_DIR}\n"
            f"ExecStart={VENV_PY} {TRIAGE} --loop\n"
            "Restart=on-failure\n\n"
            "[Install]\n"
            "WantedBy=default.target\n")
        try:
            SERVICE_PATH.parent.mkdir(parents=True, exist_ok=True)
            SERVICE_PATH.write_text(unit, encoding="utf-8")
        except OSError as exc:
            return False, f"Unit schreiben fehlgeschlagen: {exc}"
        self._run_systemctl(["daemon-reload"])
        return self._run_systemctl(["enable", "--now", SERVICE_NAME])

    @staticmethod
    def _run_systemctl(args: list[str]) -> tuple[bool, str]:
        try:
            r = subprocess.run(["systemctl", "--user", *args],
                               capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"systemctl-Fehler: {exc}"
        if r.returncode != 0:
            return False, (r.stderr or r.stdout or "systemctl fehlgeschlagen").strip()
        return True, ""

    def _refresh_service_switch(self) -> None:
        r = subprocess.run(["systemctl", "--user", "is-enabled", SERVICE_NAME],
                           capture_output=True, text=True)
        self._loading = True
        self.service_switch.set_active(r.stdout.strip() == "enabled")
        self._loading = False

    # ----------------------------------------------------------- engine running
    def _engine_argv(self, extra: list[str]) -> list[str]:
        return [str(VENV_PY), str(TRIAGE), *extra]

    def _spawn(self, argv: list[str]):
        launcher = Gio.SubprocessLauncher.new(
            Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_MERGE)
        launcher.set_cwd(str(APP_DIR))
        return launcher.spawnv(argv)

    def _on_run_clicked(self, _btn) -> None:
        if self.run_proc is not None:
            return
        if not VENV_PY.exists():
            self._toast(f"{VENV_PY} fehlt – ist das .venv eingerichtet?")
            return
        extra: list[str] = []
        if self.run_account.get_selected() > 0:
            extra += ["--account", self._account_names()[
                self.run_account.get_selected() - 1]]
        extra.append("--dry-run" if self.run_dry.get_active() else "--live")
        argv = self._engine_argv(extra)
        self._append_log(f"\n$ {' '.join(argv)}\n")
        try:
            proc = self._spawn(argv)
        except GLib.Error as exc:
            self._toast(f"Start fehlgeschlagen: {exc.message}")
            return
        self.run_proc = proc
        self.run_button.set_sensitive(False)
        self.run_button.set_label("Läuft…")
        self._stream(proc)
        proc.wait_async(None, self._on_run_done)

    def _on_run_done(self, proc, res) -> None:
        try:
            proc.wait_finish(res)
            status = proc.get_exit_status()
        except GLib.Error:
            status = -1
        self.run_proc = None
        self.run_button.set_sensitive(True)
        self.run_button.set_label("Jetzt sortieren")
        self._append_log(f"\n[Lauf beendet, Status {status}]\n")
        self._rebuild_learn()  # a pass may have queued new suggestions

    def _run_engine_oneshot(self, extra: list[str], on_done=None,
                            ok_msg: str = "") -> None:
        """For quick non-streaming engine calls (accept/reject suggestion)."""
        if not VENV_PY.exists():
            self._toast(f"{VENV_PY} fehlt – ist das .venv eingerichtet?")
            return
        argv = self._engine_argv(extra)
        try:
            proc = self._spawn(argv)
        except GLib.Error as exc:
            self._toast(f"Start fehlgeschlagen: {exc.message}")
            return
        self._stream(proc)

        def done(p, res):
            try:
                p.wait_finish(res)
                status = p.get_exit_status()
            except GLib.Error:
                status = -1
            if status == 0:
                if ok_msg:
                    self._toast(ok_msg)
            else:
                self._toast("Aktion fehlgeschlagen – siehe Protokoll.")
            if on_done:
                on_done()

        proc.wait_async(None, done)

    def _stream(self, proc) -> None:
        stream = Gio.DataInputStream.new(proc.get_stdout_pipe())
        stream.set_close_base_stream(True)
        self._read_line(stream)

    def _read_line(self, stream) -> None:
        def cb(s, res):
            try:
                line, _ = s.read_line_finish_utf8(res)
            except GLib.Error as exc:
                self._append_log(f"[Lesefehler: {exc.message}]\n")
                return
            if line is None:
                return  # EOF
            self._append_log(line + "\n")
            s.read_line_async(GLib.PRIORITY_DEFAULT, None, cb)

        stream.read_line_async(GLib.PRIORITY_DEFAULT, None, cb)

    def _append_log(self, text: str) -> None:
        buf = self.log_view.get_buffer()
        buf.insert(buf.get_end_iter(), text)
        self.log_view.scroll_to_iter(buf.get_end_iter(), 0.0, False, 0.0, 0.0)

    # --------------------------------------------------------------- data access
    def _account_names(self) -> list[str]:
        return [str(a.get("name", "")) for a in (self.cfg.get("accounts") or [])]

    def _categories(self) -> list[str]:
        return [str(c) for c in (self.cfg.get("categories") or [])]

    def _suggestions(self) -> list:
        learn = self.cfg.get("learn", {}) or {}
        path = paths.state_path(learn.get("suggestions_file", "suggestions.yaml"))
        data = load_yaml(path)
        return list(data) if isinstance(data, (list, CommentedSeq)) else []

    def _refresh_account_combos(self) -> None:
        names = ["Alle Konten"] + self._account_names()
        self.run_account.set_model(Gtk.StringList.new(names))
        self.run_account.set_selected(0)

    def _toast(self, text: str) -> None:
        self.toasts.add_toast(Adw.Toast(title=esc(text), timeout=4))


# ===================================================================== app
class SiftApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID,
                         flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        quit_act = Gio.SimpleAction.new("quit", None)
        quit_act.connect("activate", lambda *_: self.quit())
        self.add_action(quit_act)
        self.set_accels_for_action("app.quit", ["<Primary>q"])

    def do_activate(self):
        win = self.props.active_window or SiftWindow(self)
        win.present()


def main() -> int:
    if not TRIAGE.exists():
        sys.stderr.write(f"triage.py nicht gefunden neben {__file__}.\n")
        return 1
    paths.ensure_config()  # seed XDG config on first run
    return SiftApp().run(sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
