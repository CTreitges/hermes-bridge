"""Konfiguration der Bridge.

Alles Geheime kommt aus `.env` (chmod 600, nie im Repo): das Token, mit dem sich die App
ausweist, und optional die Telegram-Chat-ID. Fehlt die ID, holt [hermes.resolve_chat_id]
sie zur Laufzeit von Hermes — dann steht sie nirgends in einer Datei.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# Pfade des Hermes-Agenten auf diesem Rechner.
HERMES_HOME = Path("/home/chris/.hermes")
HERMES_AGENT = HERMES_HOME / "hermes-agent"
HERMES_PYTHON = HERMES_AGENT / "venv" / "bin" / "python"
HERMES_CLI = Path("/home/chris/.local/bin/hermes")

#: Wie lange eine `request_id` als "schon bearbeitet" gilt. Deckt den App-Retry bei
#: wackeligem Netz ab, ohne den Speicher unbegrenzt wachsen zu lassen.
IDEMPOTENCY_TTL_S = 3600

#: Grosszuegig, aber vorhanden — ein durchgedrehtes Widget soll Hermes nicht fluten.
RATE_LIMIT_PER_MIN = 30

#: So viele Auftraege duerfen gleichzeitig in Arbeit sein; jeder startet einen eigenen Agenten.
#: Darueber gibt es sofort 429, die App versucht es dann spaeter von selbst erneut.
MAX_PARALLEL_RUNS = 2

#: Kuerzere Tokens lehnt der Dienst ab. `secrets.token_urlsafe(32)` liefert 43 Zeichen.
MIN_TOKEN_CHARS = 32

#: Stand frueher als Vorgabe in `.env.example`, ist also oeffentlich bekannt. Gilt auch nicht in
#: Anfuehrungszeichen, mit Kommentar dahinter oder in anderer Schreibweise.
EXAMPLE_TOKEN = "hier-ein-langes-zufaelliges-token"

#: Hoechstlaenge eines Transkripts. Ein Diktat ist kein Buch; alles darueber ist ein Fehler.
MAX_TRANSCRIPT_CHARS = 20_000

#: Groesste Anfrage in Bytes. 20 000 Zeichen brauchen als JSON hoechstens 240 KB (Emoji als \\uXXXX).
MAX_BODY_BYTES = 256 * 1024

#: Zeitlimit fuer die kurzen Hermes-Aufrufe (Chat-Id ermitteln, Nachricht zustellen).
HERMES_TIMEOUT_S = 30

#: Verzeichnis, in dem der Agent arbeitet.
#:
#: NICHT das Verzeichnis des Dienstes: dort liegt der Quelltext der Bridge, und der Agent
#: hat Schreibwerkzeuge. Ein Auftrag wie "raeum das mal auf" landete sonst auf dem Dienst,
#: der ihn gerade ausfuehrt (einmal passiert: read_file + patch auf app/). Das Home ist
#: das, was ein `hermes chat` von Hand auch als Arbeitsverzeichnis haette.
#:
#: Ausdruecklich KEIN Sandkasten — der Agent soll ja etwas ausrichten koennen. Wer ihn
#: enger fuehren will, setzt AGENT_WORKDIR auf ein eigenes Verzeichnis.
AGENT_WORKDIR = Path(os.environ.get("AGENT_WORKDIR") or Path.home())

#: Zeitlimit fuer den Agentenlauf selbst. Deutlich groesser: ein Auftrag darf recherchieren,
#: rechnen und Werkzeuge benutzen. Gemessen liegt ein einfacher Auftrag bei rund 11 s.
AGENT_TIMEOUT_S = 600

#: So lange darf ein Hermes-Aufruf nach dem Zeitlimit noch aufraeumen (SIGTERM), bevor seine ganze
#: Prozessgruppe hart beendet wird. Hermes braucht rund 2 s, um eigene Befehle zu stoppen.
BEENDEN_FRIST_S = 10

#: Endet Hermes, haelt aber ein von ihm gestarteter Befehl die Ausgabe offen, wird noch so lange
#: gelesen. Was Hermes selbst geschrieben hat, liegt dann schon bereit.
REST_LESEN_S = 1.0

#: So viel Ausgabe (stdout und stderr zusammen) darf ein Hermes-Aufruf machen, darueber wird er
#: beendet. Die laengste Antwort bisher hatte rund 2 300 Zeichen, eine Telegram-Nachricht fasst 4 096.
#: Der grosse Abstand ist fuer das, was Werkzeuge dazwischenschreiben, etwa die Vorschau eines Diffs.
MAX_AUSGABE_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True)
class Settings:
    token: str
    chat_id: str

    @property
    def token_problem(self) -> str:
        """Warum das Token nicht taugt, ohne seinen Wert; leer = in Ordnung."""
        if not self.token:
            return "fehlt"
        if EXAMPLE_TOKEN in self.token.lower():
            return "ist der Beispielwert aus der Vorlage"
        if len(self.token) < MIN_TOKEN_CHARS:
            return f"ist kuerzer als {MIN_TOKEN_CHARS} Zeichen"
        return ""

    @property
    def configured(self) -> bool:
        return not self.token_problem


def load_env(path: Path | None = None) -> None:
    """Liest `.env` in die Umgebung — schlicht, ohne Fremdbibliothek.

    Bereits gesetzte Variablen gewinnen, damit ein Test oder die systemd-Unit
    ueberschreiben kann.
    """
    env = path or BASE_DIR / ".env"
    if not env.is_file():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


def settings() -> Settings:
    return Settings(
        token=os.environ.get("BRIDGE_TOKEN", "").strip(),
        chat_id=os.environ.get("HERMES_CHAT_ID", "").strip(),
    )
