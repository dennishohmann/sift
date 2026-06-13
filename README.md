# Sift

Sift liest neue Mails per **IMAP**, klassifiziert sie mit einem **lokalen LLM**
(Ollama, qwen2.5) nach Priorität + Kategorie und **labelt sie zerstörungsfrei**
über IMAP-Keywords/Flags. Der Mailclient (z.B. Evolution, Thunderbird) zeigt die
Labels/Flags nach dem nächsten Sync automatisch an. IMAP-Zugriff über
[imap-tools](https://pypi.org/project/imap-tools/) (TLS mit Zertifikatsprüfung,
Socket-Timeout, sauberes Header-Decoding).

Voraussetzung: ein lokal laufendes [Ollama](https://ollama.com) mit einem
geladenen Modell. Es gibt eine **CLI** (`triage.py`) und eine **GNOME-GUI**
(`gui.py`).

## Sicherheit & Datenschutz
- **Lokal:** Mailinhalte gehen nur an dein Ollama, nichts verlässt den Rechner.
- **Zerstörungsfrei:** nur Flags/Keywords setzen. Kein Löschen, Verschieben,
  Als-gelesen-markieren (`mark_seen=False`) oder Antworten. Alles umkehrbar.
- **Passwort:** nie im Code/Config. Zur Laufzeit geholt in dieser Reihenfolge:
  1. `SIFT_PASSWORD` (nur sinnvoll, wenn ein einzelnes Konto läuft)
  2. Schlüsselbund-Eintrag `service=sift`, `user=<IMAP-User>` (pro Konto)

## Konfiguration & Daten (XDG)
Sift speichert nichts im Repo. Beim ersten Start werden Standarddateien angelegt:

| Ort | Dateien |
|---|---|
| `$XDG_CONFIG_HOME/sift` (i.d.R. `~/.config/sift`) | `config.yaml`, `rules.yaml` |
| `$XDG_STATE_HOME/sift` (i.d.R. `~/.local/state/sift`) | `state.json`, `suggestions.yaml`, `learned_context.yaml` |

Danach in `~/.config/sift/config.yaml` die Konten/Server eintragen (oder in der GUI
unter **Konten**).

## Setup
```bash
git clone <repo-url> sift && cd sift
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
# Ollama + Modell bereitstellen:
#   ollama pull qwen2.5:14b
.venv/bin/python triage.py --dry-run      # erster Lauf: legt ~/.config/sift an
```

### Passwort im Schlüsselbund hinterlegen (einmalig pro Konto)
```bash
.venv/bin/python triage.py --set-password --account privat
# fragt versteckt nach dem Passwort -> Mailbox-Passwort des Kontos eingeben
```
Auslesen testen: `secret-tool lookup service sift user <dein-imap-user>`

## GUI (Desktop-App, GNOME/GTK4)
`gui.py` ist eine grafische Oberfläche, damit man weder YAML-Dateien von Hand
editieren noch Konsolenbefehle tippen muss. Sie ersetzt die CLI nicht, sondern
ruft dieselbe `triage.py` im Hintergrund auf und zeigt deren Ausgabe live an.

Die GUI läuft unter dem System-Python und braucht GTK4 + libadwaita sowie
`ruamel.yaml` + `keyring` (einmalig per apt, Debian/Ubuntu):
```bash
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 python3-ruamel.yaml python3-keyring
python3 gui.py
```
Ins App-Raster eintragen (dann ohne Terminal startbar): in `sift.desktop` die
Pfade in `Exec=`/`Path=` an dein Installationsverzeichnis anpassen, dann
```bash
cp sift.desktop ~/.local/share/applications/
update-desktop-database ~/.local/share/applications 2>/dev/null || true
```

Die App hat fünf Bereiche:
- **Start** – Konto wählen, Trockenlauf an/aus, „Jetzt sortieren" mit Live-Protokoll;
  Dauerbetrieb als Knopf (läuft, solange das Fenster offen ist) oder als
  systemd-User-Dienst mit Autostart beim Login.
- **Konten** – IMAP-Felder, persönlicher Kontext und Passwort (→ Schlüsselbund)
  pro Konto; Konten hinzufügen/entfernen.
- **Regeln** – `rules.yaml` per Dialog bearbeiten (Bedingung + zu setzende Felder).
- **Lernen** – offene Lern-Vorschläge als Regel/Kontext übernehmen oder verwerfen.
- **Einstellungen** – Ollama, Poll, Kategorien, Labels, Lern-Keywords.

Konfigurationsdateien werden kommentar-erhaltend geschrieben (ruamel.yaml).

## Nutzung (CLI, Default = live, setzt Labels)
```bash
.venv/bin/python triage.py                    # alle Konten: bewerten + labeln
.venv/bin/python triage.py --dry-run          # nur anzeigen, NICHTS ändern
.venv/bin/python triage.py --account privat   # nur ein Konto
.venv/bin/python triage.py --show-flags --account privat  # Server-Diagnose
```
Passwörter kommen aus dem Schlüsselbund (oder `SIFT_PASSWORD`). Fällt ein Konto
aus (Server weg, Passwort fehlt), laufen die anderen trotzdem durch.

## Dauerbetrieb (Poll)
```bash
.venv/bin/python triage.py --loop          # pollt alle poll.interval_seconds (live)
.venv/bin/python triage.py --loop --dry-run  # Dauer-Beobachtung ohne Änderungen
```
Als systemd-User-Service (Achtung: Schlüsselbund muss in der Session entsperrt
sein, sonst SIFT_PASSWORD in der Unit setzen):

```ini
# ~/.config/systemd/user/sift.service
[Unit]
Description=Sift IMAP poller
After=network-online.target

[Service]
Type=simple
WorkingDirectory=%h/sift
ExecStart=%h/sift/.venv/bin/python %h/sift/triage.py --loop
Restart=on-failure

[Install]
WantedBy=default.target
```
Die GUI kann diesen Dienst auch per Schalter anlegen/aktivieren.

## Welche Mails werden bearbeitet?
- `poll.mode: unseen` (Default) → nur **ungelesene** Mails, neueste zuerst.
- `poll.mode: all` → alle Mails (älteste zuerst), z.B. einmalig zum Aufräumen.
- Bereits klassifizierte UIDs werden gemerkt (`state.json`, pro UIDVALIDITY) und
  nicht erneut bewertet – wichtig, weil das Tool Mails NICHT als gelesen markiert.
- **Trockenlauf speichert NICHT** → bleibt beliebig wiederholbar. Erst `--live`
  schreibt Labels und merkt sich die erledigten Mails.

## Persönliche Ausnahmen / Wünsche
Zwei Wege, ergänzend:

1. **`rules.yaml` – harte Regeln** (deterministisch, überschreiben die KI). Am
   besten für absenderbasierte Wünsche („alle Mails von X = wichtig"):
   ```yaml
   rules:
     - name: Wichtiger Absender
       match: { from: ["example.com"] }   # From ODER Reply-To
       set:  { prioritaet: hoch, kategorie: Persoenlich, handlungsbedarf: true }
   ```
   `match` kombiniert `from` (Teilstring in Absender/Antwort-An), `subject_any`
   und optional `account` (Regel gilt nur für dieses Konto). Erste passende
   Regel gewinnt; greift eine Regel, wird das als `⟵ Regel: …` angezeigt.

2. **`personal_context` – unscharfe Hinweise** (die KI beachtet sie). Global in
   `config.yaml` (alle Konten) und/oder pro Konto unter `accounts[].personal_context`.
   Die KI bekommt dafür auch die Empfängerzeilen (An/Cc/List-Id) zu sehen.

Faustregel: **kennst du den Absender → Regel** (verlässlich); **eher thematisch →
personal_context**.

## Lernen aus Beispielen (Lern-Labels)

Statt Regeln von Hand zu schreiben, kannst du dem System konkrete Mails zeigen:

1. Im Mailclient der Mail das Label **lernenWichtig** oder **lernenUnwichtig**
   geben (manche Clients syncen den Namen kleingeschrieben als IMAP-Keyword).
2. Der nächste Durchlauf (auch im `--loop`) findet die Mail per `SEARCH KEYWORD`,
   fragt die KI nach dem **wiederverwendbaren Kriterium** und legt einen Vorschlag
   in `suggestions.yaml` ab. Danach ersetzt es das Lern-Label durch
   **triagegelernt** (nichts wird doppelt gelernt).
3. Vorschläge sichten und übernehmen (braucht ein echtes Terminal):
   ```bash
   .venv/bin/python triage.py --review
   ```
   - **[r]egel** → wird an `rules.yaml` angehängt (wichtig → `prioritaet: hoch`,
     unwichtig → `prioritaet: niedrig` + `handlungsbedarf: false`).
   - **[k]ontext** → der Satz landet in `learned_context.yaml` und fließt ab
     dann automatisch in den KI-Prompt des jeweiligen Kontos ein.
   - Enter übernimmt die KI-Empfehlung, `n` verwirft, `s` verschiebt auf später.

   In der GUI geht das im Bereich **Lernen** per Knopf.

## Was die KI vergibt
- **Priorität:** hoch / mittel / niedrig → Keyword `KI_Prio_*` (+ Flag bei hoch)
- **Kategorie:** aus deiner Liste → Keyword `KI_Kat_*`
- **Handlungsbedarf:** true/false (aktuell nur in der Begründung sichtbar)

### Evolution-Suchordner auf die Keywords (Priorisierungs-Ansicht)
1. **Bearbeiten → Suchordner → Hinzufügen**, Name z.B. „⭐ Wichtig"
2. Beim Kriterium den Typ **„Ausdruck"** wählen — NICHT „freies Eingabefeld"!
3. Ausdruck eintragen:
   ```
   (match-all (user-flag "KI_Prio_Hoch"))
   ```
4. Quelle = dein Konto/INBOX → OK.

## Lizenz
[MIT](LICENSE) © Dennis Hohmann.

Die GUI nutzt GTK4, libadwaita und PyGObject (LGPL-2.1-or-later) als dynamisch
eingebundene System-Bibliotheken; sie werden nicht mitgeliefert. Weitere
Abhängigkeiten: PyYAML, keyring, ruamel.yaml (MIT), requests, imap-tools
(Apache-2.0).
