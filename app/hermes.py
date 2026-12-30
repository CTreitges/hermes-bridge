"""Uebergabe eines Sprachauftrags an den Hermes-Agenten.

Zwei Schritte, in dieser Reihenfolge:

1. Das Transkript als Markdown-Dokument in den Telegram-Chat legen — damit ist
   nachvollziehbar, was WhisperLoom verstanden hat, auch wenn der Auftrag daneben geht.
2. Einen Cron-Einmaljob anlegen. Der Ticker im laufenden Gateway fuehrt ihn binnen 60 s aus
   — mit vollem Werkzeugkasten inklusive MCP — und stellt die Antwort ueber Telegram zu.
   `attach_to_session` spiegelt sie in die Telegram-Sitzung, damit Hermes sich im Chat
   daran erinnert.

Verboten und hier bewusst nirgends aufgerufen: `hermes gateway run`, `cron tick`,
`systemctl restart hermes-gateway`, und jedes Schreiben an `~/.hermes/config.yaml`
(lebende Datei, nur ueber `hermes config set`).
"""

from __future__ import annotations

import logging
import os
import re
import select
import signal
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import IO

from . import config

log = logging.getLogger("hermes-bridge")


class HermesError(RuntimeError):
    """Hermes war nicht erreichbar oder hat den Auftrag abgelehnt.

    `meldung` ist fuer Menschen und darf in den Chat. `einzelheiten` (Fehlertext von Hermes, Pfade)
    stehen nur in `str(...)` und damit im Protokoll.
    """

    def __init__(self, meldung: str, einzelheiten: object = "") -> None:
        super().__init__(f"{meldung}: {einzelheiten}" if einzelheiten else meldung)
        self.meldung = meldung


class Zeitablauf(HermesError):
    """Hermes wurde nach dem Zeitlimit beendet."""


class ZuVielAusgabe(HermesError):
    """Hermes wurde beendet, weil es mehr als MAX_AUSGABE_BYTES ausgegeben hat."""


class LaufUnfertig(HermesError):
    """Der Agent war schon an der Arbeit, kam aber nicht zu einer Antwort."""


#: Rahmen um das Transkript. An EINER Stelle, nicht im Code verstreut.
#:
#: Der rohe Text geht nicht unveraendert als Prompt raus: Hermes soll wissen, woher er
#: kommt, und dass Erkennungsfehler moeglich sind — sonst raet er bei einem verhoerten
#: Wort, statt nachzufragen.
#: Marken um die eigentliche Antwort.
#:
#: `-Q` verspricht "only output the final response" — das stimmt nicht: mindestens das
#: patch-Werkzeug schreibt eine Diff-Vorschau ("  \u250a review diff", danach der Diff)
#: direkt nach stdout. Die landete ungefiltert im Chat. Die Marken machen die Antwort
#: unabhaengig davon auffindbar, egal welches Werkzeug kuenftig noch etwas ausgibt.
MARKE_START = "<<<ANTWORT>>>"
MARKE_ENDE = "<<<ENDE>>>"

PROMPT_RAHMEN = (
    "Sprachauftrag, per WhisperLoom transkribiert. "
    "Erkennungsfehler sind moeglich — im Zweifel nachfragen statt raten.\n\n"
    "Deine Antwort geht als Nachricht an den Auftraggeber, der gerade darauf wartet. "
    "Antworte deshalb IMMER mit einem Ergebnis — knapp, in ganzen Saetzen, ohne "
    "Ueberschriften. Auch wenn du nur nachfragen kannst, auch wenn etwas schiefging.\n\n"
    "Schreibe deine Antwort zwischen die Marken " + MARKE_START + " und " + MARKE_ENDE + " "
    "und sonst nichts dazwischen.\n\n"
    "Auftrag:\n{transcript}"
)

#: Was im Chat steht, wenn der Agent den Auftrag nicht bearbeiten konnte.
FEHLER_NACHRICHT = "Dein Sprachauftrag konnte nicht bearbeitet werden: {grund}"

#: Was im Chat steht, wenn der Agent angefangen hat, aber nicht fertig wurde. Was er bis dahin
#: getan hat, weiss die Bridge nicht; "nicht bearbeitet" waere geraten und verleitete zum Wiederholen.
UNFERTIG_NACHRICHT = (
    "Dein Sprachauftrag wurde nicht fertig: {grund}. Der Agent arbeitet nicht weiter daran, von ihm "
    "gestartete Befehle koennen aber noch laufen. "
    "Ein Teil kann schon erledigt sein, sieh bitte nach, bevor du ihn wiederholst."
)

#: Was im Chat steht, wenn der Agent fertig ist, seine Antwort aber nicht ankam. Bewusst anders:
#: der Auftrag IST ausgefuehrt, ihn zu wiederholen waere falsch.
ANTWORT_VERLOREN = "Dein Sprachauftrag wurde ausgefuehrt, aber die Antwort liess sich nicht zustellen: {grund}"

DOKUMENT_KOPF = "# Sprachauftrag {stamp}\n\nAufgenommen: {recorded_at}\nDauer: {dauer}\n\n---\n\n{transcript}\n"

_CHAT_ID_MUSTER = re.compile(r"\[(\d+)\]")


def _gruppe_beenden(proc: subprocess.Popen[bytes]) -> None:
    """Beendet genau die Gruppe, die [_starten] fuer diesen Aufruf angelegt hat.

    Erst SIGTERM: Hermes startet Befehle in eigenen Gruppen und stoppt sie dann selbst. Danach
    SIGKILL fuer alles, was in der Gruppe noch lebt. Der Prozess wird bis dahin nicht abgeholt
    (WNOWAIT): so lange kann seine Nummer an niemand anderen vergeben sein.
    Was bis dahin noch an Ausgabe kommt, wird gelesen und verworfen: an einer vollen Pipe bliebe
    Hermes beim Aufraeumen haengen.
    """
    if proc.returncode is not None:  # schon abgeholt, die Nummer gehoert uns nicht mehr
        return
    os.killpg(proc.pid, signal.SIGTERM)
    ende = time.monotonic() + config.BEENDEN_FRIST_S
    offen = [proc.stdout, proc.stderr]
    while time.monotonic() < ende:
        if os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT):
            break
        for rohr in select.select(offen, [], [], 0.05)[0]:
            if not os.read(rohr.fileno(), 65536):
                offen.remove(rohr)
    os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()


def _text(roh: bytearray) -> str:
    """Wie der Textmodus von Popen: UTF-8, kaputte Zeichen ersetzt, Zeilenenden vereinheitlicht."""
    return roh.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


#: Im Arbeitsspeicher. Fehlt er oder ist er voll, gilt der uebliche Ordner fuer temporaere Dateien.
EINGABE_ORDNER = Path("/dev/shm")


def _eingabe(text: str | None) -> IO[bytes]:
    """stdin fuer Hermes als Datei ohne Namen. Eine Pipe fasst nur 64 KB; den Rest muesste
    der Dienst nachschieben, waehrend er schon die Ausgabe liest.
    /dev/shm liegt im Arbeitsspeicher: auf einer vollen Platte kaeme sonst nicht einmal die
    Meldung in den Chat."""
    roh = (text or "").encode("utf-8", errors="replace")
    try:
        return _datei_mit(roh, EINGABE_ORDNER)
    except OSError:
        return _datei_mit(roh, None)


def _datei_mit(roh: bytes, ordner: Path | None) -> IO[bytes]:
    datei = tempfile.TemporaryFile(dir=ordner, buffering=0)
    try:
        rest = memoryview(roh)
        while rest:
            rest = rest[datei.write(rest):]
        datei.seek(0)
    except BaseException:
        datei.close()
        raise
    return datei


def _ausgabe_lesen(proc: subprocess.Popen[bytes], timeout: float) -> tuple[str, str]:
    """Liest stdout und stderr, bis Hermes endet, bei mehr als MAX_AUSGABE_BYTES mit ZuVielAusgabe.

    `communicate` sammelt ohne Grenze. Ausserdem wartet es auf das Ende der Ausgabe statt auf das von
    Hermes: ein Befehl, den Hermes im Hintergrund gestartet hat, erbt stdout, und die fertige Antwort
    kaeme erst mit ihm zurueck oder ginge im Zeitlimit verloren.
    """
    ende = time.monotonic() + timeout
    frei = config.MAX_AUSGABE_BYTES
    gelesen = {proc.stdout: bytearray(), proc.stderr: bytearray()}
    offen = list(gelesen)
    fertig = False
    while offen:
        if not fertig and proc.poll() is not None:
            # Was Hermes geschrieben hat, liegt jetzt in der Pipe (hoechstens 1 MB). Mit neuem
            # Spielraum kommt es sicher noch mit, egal was andere Befehle dahinter schreiben.
            fertig = True
            ende = time.monotonic() + config.REST_LESEN_S
            frei = config.MAX_AUSGABE_BYTES
        rest = ende - time.monotonic()
        if fertig and (rest <= 0 or frei < 0):
            log.info("Hermes ist fertig, ein von ihm gestarteter Befehl laeuft noch")
            break
        if rest <= 0:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        if frei < 0:
            raise ZuVielAusgabe(f"mehr als {config.MAX_AUSGABE_BYTES // 1024**2} MB Ausgabe, deshalb abgebrochen")
        for rohr in select.select(offen, [], [], min(0.5, rest))[0]:
            stueck = os.read(rohr.fileno(), 65536)
            if not stueck:
                offen.remove(rohr)
            gelesen[rohr] += stueck
            frei -= len(stueck)
    proc.wait(timeout=max(0.0, ende - time.monotonic()))
    return _text(gelesen[proc.stdout]), _text(gelesen[proc.stderr])


def _starten(
    cmd: list[str], *, input: str | None, timeout: float, cwd: Path | None, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """Wie `subprocess.run`, aber in eigener Prozessgruppe, die beim Zeitlimit und bei zu viel Ausgabe ganz endet."""
    with _eingabe(input) as eingabe, subprocess.Popen(
        cmd,
        stdin=eingabe,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        env=env,
        start_new_session=True,
    ) as proc:
        try:
            stdout, stderr = _ausgabe_lesen(proc, timeout)
        except BaseException:
            _gruppe_beenden(proc)
            raise
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def _run(
    cmd: list[str], *, stdin: str | None = None, timeout: int | None = None, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    try:
        return _starten(
            cmd,
            input=stdin,
            timeout=timeout or config.HERMES_TIMEOUT_S,
            cwd=cwd,
            # Der Agent braucht das Token der Bridge nicht, also bekommt er es auch nicht vererbt.
            env={k: v for k, v in os.environ.items() if k != "BRIDGE_TOKEN"},
        )
    except FileNotFoundError as e:
        if cwd is not None and not cwd.is_dir():
            raise HermesError("Das Arbeitsverzeichnis des Agenten fehlt", e) from e
        raise HermesError("Hermes nicht gefunden", e) from e
    except subprocess.TimeoutExpired as e:
        raise Zeitablauf("Hermes hat nicht rechtzeitig geantwortet") from e


def resolve_chat_id(configured: str = "") -> str:
    """Telegram-Chat-Id — aus der Konfiguration, sonst von Hermes selbst.

    Zur Laufzeit zu fragen ist der Vorzugsweg: dann steht die Id in keiner Datei.
    """
    if configured:
        return configured
    ergebnis = _run([str(config.HERMES_CLI), "send", "--list", "telegram"])
    if ergebnis.returncode != 0:
        raise HermesError(f"Chat-Id nicht ermittelbar (Exit {ergebnis.returncode})")
    treffer = _CHAT_ID_MUSTER.search(ergebnis.stdout)
    if not treffer:
        raise HermesError("Hermes meldet kein Telegram-Ziel")
    return treffer.group(1)


def fehlertext(stderr: str, chat_id: str) -> str:
    """Fehlertext von Hermes fuers Protokoll, ohne die Chat-Id. Erst ersetzen, dann kuerzen:
    andersherum bliebe von einer zerschnittenen Id der Anfang stehen."""
    text = stderr.strip()
    return (text.replace(chat_id, "<chat>") if chat_id else text)[:200]


def dauer_text(duration_ms: int) -> str:
    sekunden = max(0, duration_ms) // 1000
    return f"{sekunden // 60}:{sekunden % 60:02d} min"


def dokument_schreiben(transcript: str, recorded_at: str, duration_ms: int, ordner: Path) -> Path:
    """Schreibt das Transkript als `.md` mit sprechendem Namen."""
    stamp = datetime.now().strftime("%Y-%m-%d-%H%M")
    ziel = ordner / f"sprachauftrag-{stamp}.md"
    ziel.write_text(
        DOKUMENT_KOPF.format(
            stamp=stamp,
            recorded_at=recorded_at,
            dauer=dauer_text(duration_ms),
            transcript=transcript,
        ),
        encoding="utf-8",
    )
    return ziel


def dokument_zustellen(pfad: Path, chat_id: str) -> None:
    """Legt die Datei als Dokument in den Chat.

    Ohne `[[as_document]]` kaeme sie als normale Nachricht an; ueber den Antwortpfad eines
    Webhooks funktioniert die Dateizustellung gar nicht — deshalb dieser Weg.
    """
    ergebnis = _run([
        str(config.HERMES_CLI), "send",
        "--to", f"telegram:{chat_id}",
        f"[[as_document]] MEDIA:{pfad}",
    ])
    if ergebnis.returncode != 0:
        raise HermesError(f"Dokument nicht zugestellt (Exit {ergebnis.returncode})", fehlertext(ergebnis.stderr, chat_id))


def agent_fragen(transcript: str, chat_id: str = "") -> str:
    """Laesst den Agenten den Auftrag SOFORT bearbeiten und liefert seine Antwort.

    Frueher lief das ueber einen Cron-Einmaljob. Der brachte `attach_to_session` mit (die
    Antwort landete auch in der Chat-Sitzung), kostete aber 60 bis 120 s: Hermes' kleinste
    Zeiteinheit ist die Minute, und der Ticker laeuft im 60-s-Takt. Der Direktaufruf
    braucht gemessen rund 11 s.

    `-Q` laesst nur die Antwort auf stdout; die Sitzungs-Id geht nach stderr.
    Das Transkript geht ueber stdin: als Argument staende es in der Prozessliste, fuer jedes
    Konto auf dem Rechner lesbar. Und es wird keine Shell dazwischengeschaltet, also kann
    daraus kein Kommando werden.
    """
    try:
        ergebnis = _run(
            [str(config.HERMES_CLI), "chat", "--query-file", "-", "-Q"],
            stdin=PROMPT_RAHMEN.format(transcript=transcript),
            timeout=config.AGENT_TIMEOUT_S,
            cwd=config.AGENT_WORKDIR,
        )
    except Zeitablauf as e:
        raise LaufUnfertig(f"nach {config.AGENT_TIMEOUT_S // 60} Minuten abgebrochen") from e
    except ZuVielAusgabe as e:
        raise LaufUnfertig(e.meldung) from e
    if ergebnis.returncode != 0:
        raise LaufUnfertig(f"Agent abgebrochen (Exit {ergebnis.returncode})", fehlertext(ergebnis.stderr, chat_id))
    antwort = nur_die_antwort(ergebnis.stdout)
    if not antwort:
        raise LaufUnfertig("Agent hat nichts geantwortet")
    return antwort


def nur_die_antwort(stdout: str) -> str:
    """Schneidet die Antwort aus der Ausgabe.

    Ohne Marken (der Agent hat sie vergessen) bleibt die ganze Ausgabe — lieber eine
    Nachricht mit etwas Beiwerk als gar keine.
    """
    start = stdout.find(MARKE_START)
    if start < 0:
        return stdout.strip()
    rest = stdout[start + len(MARKE_START):]
    ende = rest.find(MARKE_ENDE)
    return (rest if ende < 0 else rest[:ende]).strip()


def nachricht_zustellen(text: str, chat_id: str) -> None:
    """Die Antwort als normale Nachricht in den Chat (kein Dokument).

    Der Text geht ueber stdin: als Argument laese Hermes eine Antwort wie `--file=/pfad` als
    Option und schickte den Inhalt dieser Datei.
    """
    ergebnis = _run([str(config.HERMES_CLI), "send", "--to", f"telegram:{chat_id}", "--file", "-"], stdin=text)
    if ergebnis.returncode != 0:
        raise HermesError(f"Antwort nicht zugestellt (Exit {ergebnis.returncode})", fehlertext(ergebnis.stderr, chat_id))


def dokument_uebergeben(transcript: str, recorded_at: str, duration_ms: int, chat_id: str) -> None:
    """Schritt 1: das Transkript als Dokument in den Chat.

    Passiert noch waehrend der HTTP-Anfrage — scheitert es, erfaehrt die App davon (503)
    und kann es erneut versuchen. Ein Auftrag ohne sichtbares Transkript waere schlechter
    nachvollziehbar als gar keiner.
    """
    # Eigener Ordner je Auftrag, nur fuer diesen Benutzer lesbar: zwei Auftraege in derselben
    # Minute haben denselben Dateinamen. Scheitert das Aufraeumen, ist der Auftrag trotzdem zugestellt.
    with tempfile.TemporaryDirectory(prefix="hermes-bridge-", ignore_cleanup_errors=True) as ordner:
        pfad = dokument_schreiben(transcript, recorded_at, duration_ms, Path(ordner))
        dokument_zustellen(pfad, chat_id)


def grund_fuer_den_chat(fehler: Exception) -> str:
    """Eigene Meldungen sind fuer Menschen geschrieben; alles andere kann Pfade enthalten."""
    if isinstance(fehler, HermesError):
        return fehler.meldung
    return f"unerwarteter Fehler ({type(fehler).__name__}), Einzelheiten im Protokoll"


def beantworten(transcript: str, chat_id: str) -> str:
    """Schritt 2: Agent laufen lassen und die Antwort zustellen.

    Laeuft NACH der HTTP-Antwort im Hintergrund — der Agent darf Minuten brauchen, das
    Telefon soll nicht so lange auf ein 202 warten. Geht dabei etwas schief, erfaehrt es
    der Auftraggeber im Chat: er hat gesprochen und wartet, Schweigen waere die
    schlechteste Antwort. Der Fehler geht danach weiter an den Aufrufer, der ihn mit der
    Auftragsnummer protokolliert.
    """
    meldung = FEHLER_NACHRICHT
    try:
        antwort = agent_fragen(transcript, chat_id)
        meldung = ANTWORT_VERLOREN
        log.info("Agent fertig (%d Zeichen), stelle zu", len(antwort))
        nachricht_zustellen(antwort, chat_id)
    except Exception as e:
        if isinstance(e, LaufUnfertig):
            meldung = UNFERTIG_NACHRICHT
        try:
            nachricht_zustellen(meldung.format(grund=grund_fuer_den_chat(e)), chat_id)
        except Exception as zweiter:
            log.error("Auch die Fehlermeldung kam nicht durch: %s: %s", type(zweiter).__name__, zweiter)
        raise
    log.info("Antwort zugestellt")
    return antwort
