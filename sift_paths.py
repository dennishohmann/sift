"""Shared XDG path resolution and first-run defaults for Sift.

Imported by both the engine (triage.py) and the GUI (gui.py) so they agree on
where config and runtime data live — no user data is stored in the repo:

    config:  $XDG_CONFIG_HOME/sift   (default ~/.config/sift)   config.yaml, rules.yaml
    state:   $XDG_STATE_HOME/sift     (default ~/.local/state/sift) state.json,
             suggestions.yaml, learned_context.yaml

On first run ensure_config() seeds config.yaml/rules.yaml from the templates
below, so a fresh checkout works without shipping any config file.
"""
from __future__ import annotations

import os
from pathlib import Path

APP = "sift"


def _xdg(env: str, default: str) -> Path:
    value = os.environ.get(env)
    return Path(value) if value else Path.home() / default


CONFIG_DIR = _xdg("XDG_CONFIG_HOME", ".config") / APP
STATE_DIR = _xdg("XDG_STATE_HOME", os.path.join(".local", "state")) / APP
CONFIG_FILE = CONFIG_DIR / "config.yaml"
RULES_FILE = CONFIG_DIR / "rules.yaml"


def state_path(name: str) -> Path:
    """Resolve a state file name against STATE_DIR (absolute names pass through)."""
    p = Path(name)
    return p if p.is_absolute() else STATE_DIR / p


def ensure_dirs() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)


def ensure_config() -> None:
    """Create the config dir and seed config.yaml/rules.yaml if missing."""
    ensure_dirs()
    if not CONFIG_FILE.exists():
        CONFIG_FILE.write_text(DEFAULT_CONFIG, encoding="utf-8")
    if not RULES_FILE.exists():
        RULES_FILE.write_text(DEFAULT_RULES, encoding="utf-8")


DEFAULT_CONFIG = """\
# Sift configuration
# ---------------------------------------------------------------------------
# Mehrere Konten: alle laufen im selben Durchlauf/Loop nacheinander.
# Passwörter werden zur Laufzeit beschafft (NICHT hier eintragen):
#   1. Umgebungsvariable SIFT_PASSWORD (nur bei einem Konto sinnvoll),
#   2. sonst Schlüsselbund (service "sift", user = IMAP-User), hinterlegen:
#      python triage.py --set-password --account <name>  (oder in der GUI)
accounts:
  - name: privat
    imap:
      host: imap.example.com
      port: 143
      security: starttls        # starttls | ssl
      user: you@example.com
      folder: INBOX
    # Unscharfe Hinweise NUR für dieses Konto (zusätzlich zum globalen
    # personal_context). Für klare absenderbasierte Wünsche: rules.yaml.
    personal_context: |
      - Einladungen und Terminanfragen von Gruppen/Vereinen, in denen ich Mitglied
        bin, sind WICHTIG: Priorität hoch, Kategorie Persoenlich, handlungsbedarf true.
      - Benachrichtigungen aus fremden Projekten, denen ich nur folge und bei denen
        ich nichts tun muss, sind niedrig (nur zur Kenntnis).

  - name: arbeit
    imap:
      host: imap.example.org
      port: 993
      security: ssl
      user: your-username        # ggf. nur der Account-Name, nicht die volle Adresse
      folder: INBOX
    personal_context: |
      - Dies ist mein dienstliches Konto; meine Adresse hier ist name@example.org.
      - Automatische Systemmails (Server, Plattformen): niedrig – AUSSER sie melden
        einen Fehler oder Ausfall, dann hoch.
      - Gruppen-/Verteilermails, die nicht an mich gerichtet sind: niedrig.
      - Direkt an mich (An: enthält meine Adresse) UND inhaltlich relevant
        (echte Anfrage, Frist, Aufgabe): hoch.

# Unscharfe persönliche Hinweise für ALLE Konten (optional).
personal_context: ""

ollama:
  host: http://localhost:11434
  model: qwen2.5:14b
  num_ctx: 8192                 # E-Mails sind kürzer als Berichte

poll:
  mode: unseen                  # unseen = nur UNGELESENE Mails | all = alle
  interval_seconds: 300         # nur relevant im --loop-Modus
  body_chars: 4000              # wie viel Mail-Text an die KI geht
  batch_limit: 50               # max. Mails pro Durchlauf (Rest beim nächsten Poll)

# Kategorien = INHALTSTYP der Mail (nicht Dringlichkeit – das ist die Priorität).
# Steuern auch das KI-Schema. Definitionen stehen im Prompt (PROMPT in triage.py);
# bei Änderung dort die Erklärungen anpassen.
categories:
  - Persoenlich      # echte persönliche/dienstliche Korrespondenz an dich
  - Rechnung         # Rechnungen, Zahlungen, Mahnungen, Verträge
  - Schule           # alles rund um Schule/Beruf/Fortbildung
  - Werbung          # Shopping, Angebote, Rabatte, Produktwerbung
  - Newsletter       # abonnierte regelmäßige Infomails
  - Benachrichtigung # automatische System-/Account-/Plattform-Mails
  - Sonstiges

labels:
  flag_high_priority: true      # zusätzlich \\Flagged bei Priorität "hoch"
  priority_keywords:
    hoch: KI_Prio_Hoch
    mittel: KI_Prio_Mittel
    niedrig: KI_Prio_Niedrig
  category_prefix: KI_Kat_      # ergibt z.B. KI_Kat_Newsletter

dry_run: false                  # false = Labels werden gesetzt (Default jetzt live).
                                # true oder --dry-run = nur loggen, nichts ändern.
state_file: state.json          # liegt unter $XDG_STATE_HOME/sift

# Lern-Mechanismus: Mails, die du im Client mit einem Lern-Label markierst,
# analysiert die KI und legt einen Vorschlag in suggestions_file ab.
# Sichten/übernehmen: triage.py --review (oder GUI-Bereich "Lernen").
learn:
  important_keyword: lernenwichtig
  unimportant_keyword: lernenunwichtig
  done_keyword: triagegelernt
  suggestions_file: suggestions.yaml
  learned_context_file: learned_context.yaml
"""

DEFAULT_RULES = """\
# Harte Regeln – werden NACH der KI angewendet und überschreiben deren Urteil.
# Deterministisch, kostenlos, verlässlich. Ideal für absenderbasierte Wünsche.
#
# match: alle angegebenen Bedingungen müssen zutreffen (UND);
#   innerhalb einer Liste reicht EIN Treffer (ODER, Teilstring, Groß/klein egal).
#   - from:        Teilstring in Absender ODER Antwort-An (From / Reply-To)
#   - subject_any: Teilstring in der Betreffzeile
#   - account:     Regel gilt nur für dieses Konto; ohne Angabe: alle Konten.
#                  account allein reicht nicht – es braucht from/subject_any.
# set: welche Felder überschrieben werden (prioritaet/kategorie/handlungsbedarf)
# Die erste passende Regel gewinnt (stop: false, um weitere zuzulassen).

rules:
  # Beispiel: bekannten Absender hart auf "wichtig" setzen
  - name: Beispiel – wichtiger Absender
    match:
      from: ["example.com"]
    set:
      prioritaet: hoch
      kategorie: Persoenlich
      handlungsbedarf: true

  # Vorlage: bekannte Systemabsender hart auf niedrig setzen
  # - name: Systemmails – nur zur Kenntnis
  #   match:
  #     account: arbeit
  #     from: ["no-reply@", "noreply@"]
  #   set:
  #     prioritaet: niedrig
  #     kategorie: Benachrichtigung
  #     handlungsbedarf: false
"""
