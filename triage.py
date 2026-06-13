#!/usr/bin/env python3
"""sift: read new IMAP mail from one or more accounts, classify
priority/category with a LOCAL LLM (Ollama), and label it non-destructively
via IMAP keywords/flags.

    python3 triage.py                    # one pass over all accounts
    python3 triage.py --loop             # poll forever (poll.interval_seconds)
    python3 triage.py --account schule   # restrict to one account
    python3 triage.py --live             # apply changes regardless of dry_run
    python3 triage.py --review           # accept/reject queued learn suggestions

Learning: flag a mail in your client with the learn labels (config: learn.*,
e.g. "lernenwichtig"/"lernenunwichtig") and the next pass asks the LLM WHY it
is (un)important, queues a suggestion (suggestions.yaml) and swaps the label
for the done keyword. --review turns accepted suggestions into hard rules
(rules.yaml) or per-account context sentences (learned_context.yaml).

Credentials: never stored here. Tried in order:
  1. env SIFT_PASSWORD (single-account use only)
  2. system keyring (service "sift", username = IMAP user)

Safety: mail is only ever flagged/labelled. Nothing is deleted, moved, marked
read (mark_seen=False), or replied to. Everything is reversible in the client.
"""
from __future__ import annotations

import argparse
import json
import re
import os
import ssl
import sys
import time

import requests
import yaml
from imap_tools import AND, MailBox, MailBoxStartTls

import sift_paths as paths

IMAP_TIMEOUT = 60  # seconds; without it a dead connection hangs the loop


def load_config() -> dict:
    paths.ensure_config()  # seed XDG config on first run
    with open(paths.CONFIG_FILE, encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    if not cfg.get("accounts"):
        raise SystemExit(f"{paths.CONFIG_FILE}: 'accounts' fehlt oder ist leer.")
    return cfg


# --------------------------------------------------------------- credentials
KEYRING_SERVICE = "sift"


def get_password(user: str) -> str:
    pw = os.environ.get("SIFT_PASSWORD")
    if pw:
        return pw
    try:
        import keyring
        pw = keyring.get_password(KEYRING_SERVICE, user)
        if pw:
            return pw
    except Exception as exc:  # noqa: BLE001 - no secret service / locked etc.
        raise SystemExit(f"Schlüsselbund nicht erreichbar ({exc}). "
                         "Notfalls SIFT_PASSWORD setzen.")
    raise SystemExit(
        f"Kein Passwort für {user} hinterlegt. Einmalig speichern mit:\n"
        f"  python triage.py --set-password --account <name>\n"
        "oder SIFT_PASSWORD setzen.")


def set_password(acct: dict) -> None:
    import getpass
    import keyring
    user = acct["imap"]["user"]
    if not sys.stdin.isatty():
        raise SystemExit(
            "Kein interaktives Terminal. Bitte --set-password in einem normalen "
            "Terminal-Tab ausführen (NICHT über die Claude-'!'-Eingabe).")
    pw = getpass.getpass(f"IMAP-Passwort für {user} (versteckt): ")
    if not pw:
        raise SystemExit("Leeres Passwort – abgebrochen.")
    keyring.set_password(KEYRING_SERVICE, user, pw)
    print(f"Im Schlüsselbund gespeichert (service={KEYRING_SERVICE}, user={user}).")


# --------------------------------------------------------------------- imap
def connect(acct: dict) -> MailBox:
    """Open a logged-in mailbox with certificate verification and a socket
    timeout. Use as a context manager so logout always happens."""
    i = acct["imap"]
    ctx = ssl.create_default_context()
    cls = MailBox if i.get("security") == "ssl" else MailBoxStartTls
    mb = cls(i["host"], int(i["port"]), timeout=IMAP_TIMEOUT, ssl_context=ctx)
    return mb.login(i["user"], get_password(i["user"]), initial_folder=i["folder"])


def extract_body(msg, limit: int) -> str:
    """Prefer text/plain; fall back to a crude HTML strip."""
    text = msg.text or re.sub(r"<[^>]+>", " ", msg.html or "")
    return re.sub(r"\s+", " ", text).strip()[:limit]


def message_fields(msg, acct: dict) -> dict:
    """Decoded header fields for the LLM and the rule engine. To/Cc/List-Id
    matter: they let the model tell personal mail from group/bulk mail."""
    sender = msg.from_values.full if msg.from_values else msg.from_
    return {
        "account": acct["name"],
        "from": sender,
        "reply_to": ", ".join(msg.reply_to),
        "to": ", ".join(msg.to),
        "cc": ", ".join(msg.cc),
        "list_id": msg.headers.get("list-id", ("",))[0].strip(),
        "subject": msg.subject,
    }


# ------------------------------------------------------------------ ollama
def _schema(cfg: dict) -> dict:
    return {
        "type": "object",
        "properties": {
            "prioritaet": {"type": "string", "enum": ["hoch", "mittel", "niedrig"]},
            "kategorie": {"type": "string", "enum": cfg["categories"]},
            "handlungsbedarf": {"type": "boolean"},
            "begruendung": {"type": "string"},
        },
        "required": ["prioritaet", "kategorie", "handlungsbedarf", "begruendung"],
    }


PROMPT = """Du bist ein Assistent, der eingehende E-Mails für eine vielbeschäftigte
Person vorsortiert. Bewerte unabhängig: PRIORITÄT (wie dringend) und KATEGORIE
(welcher Inhaltstyp). Beides hat NICHTS miteinander zu tun – eine Werbe-Mail ist
Kategorie "Werbung" UND Priorität "niedrig".

prioritaet (Dringlichkeit/Handlungsbedarf):
- "hoch": echter, zeitnaher Handlungsbedarf (persönliche Anfrage an dich, Frist,
  Rechnung zu zahlen, Termin, Mahnung).
- "niedrig": Werbung, Shopping, Newsletter, automatische Benachrichtigungen.
- "mittel": alles dazwischen.

Achte auf die Empfängerzeilen (An/Cc/Liste): daran erkennst du, ob eine Mail
direkt an die Person gerichtet ist oder nur an eine Gruppe/einen Verteiler geht.

kategorie (Inhaltstyp – genau eine):
- "Persoenlich": echte persönliche oder dienstliche Korrespondenz, an dich gerichtet.
- "Rechnung": Rechnungen, Zahlungen, Mahnungen, Verträge.
- "Schule": Schule, Beruf, Fortbildung, Unterricht.
- "Werbung": Shopping, Angebote, Rabatte, Produktwerbung – AUCH wenn dein Vorname
  in der Betreffzeile steht (das ist nur Marketing).
- "Newsletter": abonnierte, regelmäßige Infomails.
- "Benachrichtigung": automatische System-, Account- oder Plattform-Mails.
- "Sonstiges": passt in nichts davon.

handlungsbedarf: true, wenn du aktiv etwas tun/antworten musst.
begruendung: 1 kurzer Satz.

Antworte ausschließlich auf Deutsch und nur als JSON nach dem Schema."""


def account_context(cfg: dict, acct: dict) -> str:
    learned = load_learned_context(cfg).get(acct["name"]) or []
    parts = [(cfg.get("personal_context") or "").strip(),
             (acct.get("personal_context") or "").strip(),
             "\n".join(f"- {s}" for s in learned)]
    return "\n".join(p for p in parts if p)


def _ollama_chat(cfg: dict, system: str, user: str, schema: dict) -> dict:
    o = cfg["ollama"]
    resp = requests.post(
        f"{o['host']}/api/chat",
        json={
            "model": o["model"],
            "format": schema,
            "stream": False,
            "options": {"temperature": 0, "num_ctx": int(o.get("num_ctx", 8192))},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        },
        timeout=300,
    )
    resp.raise_for_status()
    raw = resp.json()["message"]["content"].strip()
    if raw.startswith("```"):
        raw = raw.split("```", 2)[1].lstrip("json").strip()
    return json.loads(raw)


def classify(cfg: dict, ctx: str, fields: dict, body: str) -> dict:
    system = PROMPT + (f"\n\nPERSÖNLICHE HINWEISE des Nutzers (beachten!):\n{ctx}"
                       if ctx else "")
    head = [f"Von: {fields['from']}", f"An: {fields['to']}"]
    if fields["cc"]:
        head.append(f"Cc: {fields['cc']}")
    if fields["list_id"]:
        head.append(f"Verteiler/Liste: {fields['list_id']}")
    head.append(f"Betreff: {fields['subject']}")
    user = "\n".join(head) + f"\n\n{body}"
    return _ollama_chat(cfg, system, user, _schema(cfg))


# ---------------------------------------------------------------- learning
LEARN_PROMPT = """Du hilfst, ein E-Mail-Triage-System zu verbessern. Der Nutzer hat die
folgende Mail von Hand als "{direction}" markiert. Leite daraus EIN wiederverwendbares
Kriterium ab, mit dem künftige ähnliche Mails automatisch richtig eingestuft werden.

Zwei mögliche Formen:
- "regel": wenn der Absender (bevorzugt die Domain) oder ein stabiles Betreff-Muster
  diese Mail-Sorte zuverlässig erkennt. Gib kurze Teilstrings an (Groß-/Kleinschreibung
  egal, KEINE regulären Ausdrücke): from_muster = Teilstrings der Absenderadresse,
  betreff_muster = Teilstrings der Betreffzeile (leer lassen, wenn der Betreff variiert).
- "kontext": wenn das Kriterium thematisch ist und nicht an einen Absender gebunden.
  Formuliere EINEN knappen deutschen Hinweis-Satz aus Sicht des Nutzers, z. B.
  "Mails über X von Y sind für mich {direction} (Priorität entsprechend)."

Fülle IMMER alle Felder, empfehle aber per "empfehlung", welche Form besser passt.
begruendung: 1 kurzer Satz, warum diese Mail {direction} ist.
Antworte ausschließlich auf Deutsch und nur als JSON nach dem Schema."""


def _learn_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "empfehlung": {"type": "string", "enum": ["regel", "kontext"]},
            "from_muster": {"type": "array", "items": {"type": "string"}},
            "betreff_muster": {"type": "array", "items": {"type": "string"}},
            "kontext_satz": {"type": "string"},
            "begruendung": {"type": "string"},
        },
        "required": ["empfehlung", "from_muster", "betreff_muster",
                     "kontext_satz", "begruendung"],
    }


def learn_extract(cfg: dict, fields: dict, body: str, direction: str) -> dict:
    system = LEARN_PROMPT.format(direction=direction)
    user = (f"Von: {fields['from']}\nAn: {fields['to']}\n"
            f"Betreff: {fields['subject']}\n\n{body}")
    return _ollama_chat(cfg, system, user, _learn_schema())


def load_suggestions(cfg: dict) -> list[dict]:
    p = paths.state_path(cfg["learn"]["suggestions_file"])
    if not p.exists():
        return []
    return yaml.safe_load(p.read_text(encoding="utf-8")) or []


def save_suggestions(cfg: dict, items: list[dict]) -> None:
    p = paths.state_path(cfg["learn"]["suggestions_file"])
    p.write_text(yaml.safe_dump(items, allow_unicode=True, sort_keys=False),
                 encoding="utf-8")


def load_learned_context(cfg: dict) -> dict:
    lc = cfg.get("learn") or {}
    f = lc.get("learned_context_file")
    if not f or not paths.state_path(f).exists():
        return {}
    return yaml.safe_load(paths.state_path(f).read_text(encoding="utf-8")) or {}


def learn_pass(mb: MailBox, cfg: dict, acct: dict, apply_changes: bool) -> int:
    """Pick up mails the user hand-flagged with a learn keyword, let the LLM
    derive a reusable criterion, and queue it as a suggestion for --review.
    The learn keyword is then swapped for the done keyword so nothing is
    learned twice. Only this account's configured folder is searched."""
    lc = cfg.get("learn")
    if not lc:
        return 0
    name = acct["name"]
    count = 0
    for kw, direction in ((lc["important_keyword"], "wichtig"),
                          (lc["unimportant_keyword"], "unwichtig")):
        uids = [str(u) for u in mb.uids(f"KEYWORD {kw}")]
        if not uids:
            continue
        for msg in mb.fetch(AND(uid=uids), mark_seen=False, bulk=True):
            if not msg.uid:  # unsolicited FETCH response, see run_once
                continue
            fields = message_fields(msg, acct)
            body = extract_body(msg, cfg["poll"]["body_chars"])
            try:
                res = learn_extract(cfg, fields, body, direction)
            except Exception as exc:  # noqa: BLE001 - skip a bad mail, keep going
                print(f"  ! [{name}] Lernen UID {msg.uid} fehlgeschlagen ({exc})")
                continue
            suggestion = {
                "datum": time.strftime("%Y-%m-%d"),
                "account": name,
                "richtung": direction,
                "from": fields["from"],
                "subject": fields["subject"],
                "empfehlung": res["empfehlung"],
                "regel": {"from": res["from_muster"],
                          "subject_any": res["betreff_muster"]},
                "kontext_satz": res["kontext_satz"],
                "begruendung": res["begruendung"],
            }
            print(f"  ★ [{name}] gelernt ({direction}): {fields['subject'][:50]!r}"
                  f" → Vorschlag ({res['empfehlung']}) notiert"
                  f"{'' if apply_changes else ' (DRY-RUN, nicht gespeichert)'}")
            if apply_changes:
                items = load_suggestions(cfg)
                items.append(suggestion)
                save_suggestions(cfg, items)
                mb.flag(str(msg.uid), [kw], False)
                mb.flag(str(msg.uid), [lc["done_keyword"]], True)
            count += 1
    return count


def _append_rule(rule: dict) -> None:
    block = yaml.safe_dump([rule], allow_unicode=True, sort_keys=False,
                           default_flow_style=False, width=78)
    indented = "".join("  " + ln + "\n" for ln in block.splitlines())
    with open(paths.RULES_FILE, "a", encoding="utf-8") as fh:
        fh.write("\n" + indented)


def accept_suggestion(cfg: dict, s: dict, choice: str) -> str:
    """Apply one queued learn suggestion. ``choice`` is "rule" or "context".
    Shared by the interactive --review and the non-interactive --accept path
    (the GUI). Returns a human-readable status line. Raises ValueError if a
    rule was requested but the suggestion carries no from/subject_any pattern."""
    lc = cfg["learn"]
    if choice == "rule":
        froms = [x for x in s["regel"]["from"] if x]
        subj = [x for x in s["regel"]["subject_any"] if x]
        if not froms and not subj:
            raise ValueError("Vorschlag ohne from/subject_any – nicht als Regel "
                             "übernehmbar (als Kontext übernehmen oder verwerfen).")
        sets = ({"prioritaet": "hoch"} if s["richtung"] == "wichtig"
                else {"prioritaet": "niedrig", "handlungsbedarf": False})
        rule = {"name": f"Gelernt {s['datum']}: {s['subject'][:40]}",
                "match": {"account": s["account"], "from": froms},
                "set": sets}
        if subj:
            rule["match"]["subject_any"] = subj
        if not froms:
            del rule["match"]["from"]
        _append_rule(rule)
        return "an rules.yaml angehängt (bei Bedarf dort nachschärfen)."
    f = paths.state_path(lc["learned_context_file"])
    data = (yaml.safe_load(f.read_text(encoding="utf-8")) or {}) if f.exists() else {}
    data.setdefault(s["account"], []).append(s["kontext_satz"])
    f.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
                 encoding="utf-8")
    return (f"in {lc['learned_context_file']} übernommen "
            f"(fließt ab jetzt in den Prompt von '{s['account']}' ein).")


def handle_suggestion_cli(cfg: dict, accept: int | None, reject: int | None,
                          accept_as: str | None) -> None:
    """Non-interactive accept/reject of one queued suggestion by 1-based index
    (the same order --review and the GUI show). Used by the GUI."""
    if not cfg.get("learn"):
        raise SystemExit("config.yaml: 'learn'-Block fehlt.")
    items = load_suggestions(cfg)
    if not items:
        raise SystemExit("Keine offenen Lern-Vorschläge.")
    idx = accept if accept is not None else reject
    if idx < 1 or idx > len(items):
        raise SystemExit(f"Index {idx} außerhalb des Bereichs (1..{len(items)}).")
    s = items[idx - 1]
    if accept is not None:
        choice = accept_as or ("rule" if s["empfehlung"] == "regel" else "context")
        try:
            msg = accept_suggestion(cfg, s, choice)
        except ValueError as exc:
            raise SystemExit(str(exc))
        print(f"✓ {msg}")
    else:
        print(f"✗ verworfen: {s.get('subject', '')[:60]!r}")
    del items[idx - 1]
    save_suggestions(cfg, items)


def review_suggestions(cfg: dict) -> None:
    """Interactively accept/reject queued learn suggestions. Accepting writes
    either a hard rule (appended to rules.yaml) or a context sentence (stored
    in the learned-context file, injected into that account's prompt)."""
    lc = cfg.get("learn")
    if not lc:
        raise SystemExit("config.yaml: 'learn'-Block fehlt.")
    items = load_suggestions(cfg)
    if not items:
        print("Keine offenen Lern-Vorschläge.")
        return
    if not sys.stdin.isatty():
        raise SystemExit("--review braucht ein interaktives Terminal "
                         "(NICHT über die Claude-'!'-Eingabe).")
    keep: list[dict] = []
    done = False
    for i, s in enumerate(items, 1):
        if done:
            keep.append(s)
            continue
        print(f"\n[{i}/{len(items)}] {s['richtung'].upper()} "
              f"({s['account']}, {s['datum']})\n"
              f"  Von:     {s['from']}\n"
              f"  Betreff: {s['subject']}\n"
              f"  Grund:   {s['begruendung']}\n"
              f"  Regel:   from={s['regel']['from']} "
              f"subject_any={s['regel']['subject_any']}\n"
              f"  Kontext: {s['kontext_satz']}\n"
              f"  Empfehlung: {s['empfehlung']}")
        ans = input("  übernehmen als [r]egel / [k]ontext, Enter=Empfehlung, "
                    "[n] verwerfen, [s] später, [q] Ende: ").strip().lower()
        if ans == "q":
            keep.append(s)
            done = True
            continue
        if ans == "s":
            keep.append(s)
            continue
        if ans == "n":
            continue
        c = ans if ans in ("r", "k") else s["empfehlung"][0]
        choice = "rule" if c == "r" else "context"
        try:
            msg = accept_suggestion(cfg, s, choice)
        except ValueError as exc:
            print(f"  ! {exc} (bleibt offen).")
            keep.append(s)
            continue
        print(f"  ✓ {msg}")
    save_suggestions(cfg, keep)
    print(f"\nFertig. {len(keep)} Vorschlag/Vorschläge verbleiben offen.")


# -------------------------------------------------------------------- rules
def load_rules() -> list[dict]:
    p = paths.RULES_FILE
    if not p.exists():
        return []
    return (yaml.safe_load(p.read_text(encoding="utf-8")) or {}).get("rules", [])


def _rule_matches(rule: dict, fields: dict) -> bool:
    m = rule.get("match", {})
    account = m.get("account")
    if account and str(account) != fields["account"]:
        return False
    froms = m.get("from")
    if froms:
        hay = (fields["from"] + " " + fields["reply_to"]).lower()
        if not any(str(s).lower() in hay for s in froms):
            return False
    subj_any = m.get("subject_any")
    if subj_any:
        s = fields["subject"].lower()
        if not any(str(x).lower() in s for x in subj_any):
            return False
    return bool(froms or subj_any)  # account alone never fires a rule


def apply_rules(c: dict, fields: dict, rules: list[dict]) -> str | None:
    """Deterministic overrides applied after the LLM. Returns the name of the
    first matching rule (which may stop the chain), else None."""
    hit = None
    for rule in rules:
        if _rule_matches(rule, fields):
            c.update(rule.get("set", {}))
            hit = hit or rule.get("name", "Regel")
            if rule.get("stop", True):
                break
    return hit


# ------------------------------------------------------------------- state
def load_state(cfg: dict) -> dict:
    p = paths.state_path(cfg["state_file"])
    if p.exists():
        return json.loads(p.read_text())
    return {}


def save_state(cfg: dict, state: dict) -> None:
    paths.state_path(cfg["state_file"]).write_text(json.dumps(state, indent=2))


# -------------------------------------------------------------------- pass
def _select_uids(mb: MailBox, cfg: dict, processed: set[int]) -> list[int]:
    """Pick which messages to classify. mode 'unseen' (default) = only unread
    mail; 'all' = everything by ascending UID. Already-processed UIDs are
    skipped (we don't mark mail read, so unseen mail would otherwise recur)."""
    mode = cfg["poll"].get("mode", "unseen")
    limit = int(cfg["poll"]["batch_limit"])
    uids = [int(u) for u in mb.uids("UNSEEN" if mode == "unseen" else "ALL")]
    fresh = [u for u in uids if u not in processed]
    # unseen: newest first (triage what just arrived); all: oldest first.
    fresh.sort(reverse=(mode == "unseen"))
    return fresh[:limit]


def run_once(cfg: dict, acct: dict, apply_changes: bool) -> int:
    name = acct["name"]
    folder = acct["imap"]["folder"]
    lab = cfg["labels"]
    ctx = account_context(cfg, acct)
    with connect(acct) as mb:
        validity = str(mb.folder.status(folder)["UIDVALIDITY"])
        key = f"{acct['imap']['user']}/{folder}"
        state = load_state(cfg)
        st = state.get(key, {})
        # processed-set is per UIDVALIDITY; reset if the server renumbered.
        processed = set(st.get("processed", [])) if st.get("uidvalidity") == validity else set()

        uids = _select_uids(mb, cfg, processed)
        learned = learn_pass(mb, cfg, acct, apply_changes)
        mode = cfg["poll"].get("mode", "unseen")
        if not uids:
            if not learned:
                print(f"[{name}:{folder}] keine neuen "
                      f"{'ungelesenen ' if mode == 'unseen' else ''}Mails.")
            return 0

        rules = load_rules()
        print(f"[{name}:{folder}] {len(uids)} Mail(s) zu bewerten"
              f"{' (DRY-RUN – nichts wird geändert)' if not apply_changes else ''}:")
        # m.uid can be None for unsolicited FETCH responses (e.g. another
        # client changing flags concurrently) — skip those.
        by_uid = {int(m.uid): m for m in mb.fetch(
            AND(uid=[str(u) for u in uids]), mark_seen=False, bulk=True)
            if m.uid}
        for uid in uids:
            msg = by_uid.get(uid)
            if msg is None:
                processed.add(uid)
                continue
            fields = message_fields(msg, acct)
            body = extract_body(msg, cfg["poll"]["body_chars"])

            try:
                c = classify(cfg, ctx, fields, body)
            except Exception as exc:  # noqa: BLE001 - skip a bad mail, keep going
                print(f"  ! UID {uid}: Klassifizierung fehlgeschlagen ({exc})")
                continue

            rule_hit = apply_rules(c, fields, rules)

            kws = [lab["category_prefix"] + c["kategorie"],
                   lab["priority_keywords"].get(c["prioritaet"], "")]
            flags = [k for k in kws if k]
            if lab.get("flag_high_priority") and c["prioritaet"] == "hoch":
                flags.append("\\Flagged")

            tag = f"  ⟵ Regel: {rule_hit}" if rule_hit else ""
            print(f"  • [{c['prioritaet']:<7}] {c['kategorie']:<13} "
                  f"{fields['subject'][:55]!r} — {c['begruendung'][:55]}{tag}")
            if apply_changes and flags:
                mb.flag(str(uid), flags, True)
            processed.add(uid)

        # Only persist in live mode: a dry-run must stay repeatable, otherwise a
        # later --live run would treat everything as already done and never label.
        if apply_changes:
            keep = sorted(processed)[-5000:]  # bound growth
            state[key] = {"uidvalidity": validity, "processed": keep}
            save_state(cfg, state)
        return len(uids)


def run_pass(cfg: dict, accounts: list[dict], apply_changes: bool) -> None:
    """One pass over all accounts; a failing server must not block the rest."""
    for acct in accounts:
        try:
            run_once(cfg, acct, apply_changes)
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - SystemExit:
            # get_password meldet fehlende Passwörter so; das andere Konto
            # soll trotzdem weiterlaufen.
            sys.stderr.write(f"[fehler] [{acct['name']}] {exc}\n")


def show_flags(acct: dict) -> None:
    """Diagnose: was steht wirklich am Server? Unterstützt der Server eigene
    Keywords (PERMANENTFLAGS enthält \\* )? Welche FLAGS haben die letzten Mails?"""
    with connect(acct) as mb:
        perm = mb.client.response("PERMANENTFLAGS")[1]
        print(f"[{acct['name']}] PERMANENTFLAGS: {perm}")
        print("  -> '\\\\*' bedeutet: eigene Keywords werden gespeichert.\n")
        for uid in mb.uids("ALL")[-15:]:
            t, f = mb.client.uid("fetch", uid, "(FLAGS)")
            print(f[0].decode(errors="replace") if f and f[0] else str(f))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", action="store_true", help="dauerhaft pollen")
    ap.add_argument("--account", metavar="NAME",
                    help="nur dieses Konto (Name aus config.yaml accounts)")
    ap.add_argument("--live", action="store_true",
                    help="Änderungen erzwingen (überschreibt config dry_run)")
    ap.add_argument("--dry-run", action="store_true",
                    help="nur loggen, nichts ändern (überschreibt config)")
    ap.add_argument("--set-password", action="store_true",
                    help="IMAP-Passwort im Schlüsselbund hinterlegen (--account)")
    ap.add_argument("--show-flags", action="store_true",
                    help="Diagnose: PERMANENTFLAGS + FLAGS der letzten Mails")
    ap.add_argument("--review", action="store_true",
                    help="offene Lern-Vorschläge sichten und übernehmen")
    ap.add_argument("--accept", type=int, metavar="INDEX",
                    help="Lern-Vorschlag (1-basiert) nicht-interaktiv übernehmen")
    ap.add_argument("--accept-as", choices=["rule", "context"], default=None,
                    help="Form für --accept (Default: Empfehlung des Vorschlags)")
    ap.add_argument("--reject", type=int, metavar="INDEX",
                    help="Lern-Vorschlag (1-basiert) verwerfen")
    args = ap.parse_args()

    cfg = load_config()
    accounts = cfg["accounts"]
    if args.account:
        accounts = [a for a in accounts if a["name"] == args.account]
        if not accounts:
            known = ", ".join(a["name"] for a in cfg["accounts"])
            raise SystemExit(f"Unbekanntes Konto {args.account!r} (bekannt: {known}).")

    if args.set_password:
        if len(accounts) != 1:
            raise SystemExit("--set-password braucht --account <name>.")
        set_password(accounts[0])
        return

    if args.review:
        review_suggestions(cfg)
        return

    if args.accept is not None or args.reject is not None:
        handle_suggestion_cli(cfg, args.accept, args.reject, args.accept_as)
        return

    if args.show_flags:
        for acct in accounts:
            show_flags(acct)
        return

    # Vorrang: --dry-run > --live > config.dry_run (Default jetzt live).
    if args.dry_run:
        apply_changes = False
    elif args.live:
        apply_changes = True
    else:
        apply_changes = not cfg.get("dry_run", False)

    if not args.loop:
        run_pass(cfg, accounts, apply_changes)
        return

    interval = int(cfg["poll"]["interval_seconds"])
    names = ", ".join(a["name"] for a in accounts)
    print(f"[sift] Poll alle {interval}s über: {names} (Strg-C beendet)")
    while True:
        run_pass(cfg, accounts, apply_changes)
        time.sleep(interval)


if __name__ == "__main__":
    main()
