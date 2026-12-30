"""Nacharbeit zur Sicherheitsprüfung vom 24.12.2026: verlorene, doppelte und hängende Aufträge.

Statt `hermes` läuft hier ein eigener Ersatzprozess (ein kleines Python-Skript im Testordner).
So prüfen die Tests den echten Weg über Prozesse, Pipes und Signale, ohne dass je etwas
gesendet wird.
"""

import fcntl
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config, hermes, main

KOPF = {"Authorization": f"Bearer {os.environ['BRIDGE_TOKEN']}"}
#: Vor der Sperre aus conftest.py gemerkt: der Ersatzprozess braucht den echten Startweg.
ECHTER_START = {
    modul: (name, getattr(modul, name))
    for modul, name in ((subprocess, "run"), (hermes, "_starten"))
    if hasattr(modul, name)
}

ERSATZ = '''#!{python}
import os, signal, subprocess, sys, time
from pathlib import Path
ORDNER = Path({ordner!r})
def merken(datei, text):
    with open(ORDNER / datei, "a", encoding="utf-8") as f:
        f.write(text + "\\n")
if sys.argv[1] == "send":
    if sys.argv[-1] == "-":
        merken("nachrichten", sys.stdin.read())
    sys.exit(0)
merken("laeufe", "x")
{chat}
'''


@pytest.fixture
def client():
    main.store._seen.clear()
    main.limiter._hits.clear()
    return TestClient(main.app, raise_server_exceptions=False)


@pytest.fixture
def ersatz(monkeypatch, tmp_path):
    """Legt den Ersatz für `hermes` an; `chat` ist, was er beim Agentenlauf tut."""
    for modul, (name, original) in ECHTER_START.items():
        monkeypatch.setattr(modul, name, original)

    def anlegen(chat: str) -> Path:
        skript = tmp_path / "hermes-ersatz"
        skript.write_text(ERSATZ.format(python=sys.executable, ordner=str(tmp_path), chat=chat), encoding="utf-8")
        skript.chmod(0o700)
        monkeypatch.setattr(config, "HERMES_CLI", skript)
        monkeypatch.setattr(config, "AGENT_WORKDIR", tmp_path)
        return tmp_path

    return anlegen


def senden(client, request_id="r1", transcript="Erinnere mich an den Zahnarzt"):
    return client.post("/v1/task", json={"transcript": transcript, "request_id": request_id}, headers=KOPF)


def gelesen(datei: Path) -> str:
    return datei.read_text(encoding="utf-8") if datei.exists() else ""


def warten_bis(bedingung, sekunden=5.0) -> bool:
    ende = time.monotonic() + sekunden
    while not bedingung():
        if time.monotonic() > ende:
            return False
        time.sleep(0.02)
    return True


def lebt(pid: int) -> bool:
    try:
        # Feld nach dem Namen in Klammern; Z = beendet, nur noch nicht abgeholt.
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
    except FileNotFoundError:
        return False


# --- Wiederholung, während der erste Versuch noch angenommen wird -------------------------

@pytest.mark.parametrize("erster_scheitert", [True, False])
def test_wiederholung_waehrend_der_annahme(client, monkeypatch, erster_scheitert):
    """Die Verbindung bricht ab, die App wiederholt, der erste Versuch läuft hier noch. Eine
    Zusage wäre gelogen: Scheitert er danach, hat die App den Auftrag schon gelöscht."""
    in_uebergabe, weiter = threading.Event(), threading.Event()
    laeufe = []

    def langsam(**_):
        in_uebergabe.set()
        assert weiter.wait(10)
        if erster_scheitert:
            raise hermes.HermesError("Gateway antwortet nicht")

    monkeypatch.setattr(hermes, "beantworten", lambda transcript, chat_id: laeufe.append(transcript))
    erster = []
    with monkeypatch.context() as m:
        m.setattr(hermes, "dokument_uebergeben", langsam)
        faden = threading.Thread(target=lambda: erster.append(senden(client)))
        faden.start()
        try:
            assert in_uebergabe.wait(10)
            waehrend = senden(client)
        finally:
            weiter.set()
            faden.join(10)
    # 503 wiederholt die App von selbst; 202 hieße „fertig, kannst du vergessen“.
    assert waehrend.status_code == 503, waehrend.text
    assert waehrend.json()["detail"]
    assert erster[0].status_code == (503 if erster_scheitert else 202)

    monkeypatch.setattr(hermes, "dokument_uebergeben", lambda **_: None)
    danach = senden(client)
    assert danach.status_code == 202
    assert danach.json().get("duplicate", False) is not erster_scheitert
    assert len(laeufe) == 1, "genau ein Agentenlauf, weder keiner noch zwei"


# --- Ungültige Zeichen --------------------------------------------------------------------

def test_ungueltige_zeichen_in_der_antwort_brechen_nichts_ab(client, ersatz):
    ordner = ersatz(r'sys.stdout.buffer.write(b"Der Preis f\xc3\xbcr 5 \xff Euro."); sys.stderr.buffer.write(b"\xfe")')
    assert senden(client).status_code == 202
    nachricht = gelesen(ordner / "nachrichten")
    assert "Der Preis für 5" in nachricht and "Euro." in nachricht
    assert "nicht bearbeitet" not in nachricht


# --- Ehrliche Meldung ---------------------------------------------------------------------

@pytest.mark.parametrize("chat, erwartet", [
    ("time.sleep(20)", "Minuten"),
    ("pass", "nichts geantwortet"),
    ("sys.exit(3)", "Exit 3"),
], ids=["zeitablauf", "leer", "abbruch"])
def test_unfertiger_lauf_wird_ehrlich_gemeldet(client, ersatz, monkeypatch, chat, erwartet):
    """Der Agent war schon an der Arbeit: „nicht bearbeitet“ verleitete zum Wiederholen."""
    monkeypatch.setattr(config, "AGENT_TIMEOUT_S", 1)
    ordner = ersatz(chat)
    assert senden(client).status_code == 202
    nachricht = gelesen(ordner / "nachrichten")
    assert erwartet in nachricht
    assert "nicht bearbeitet" not in nachricht
    assert "arbeitet nicht weiter" in nachricht and "schon erledigt sein" in nachricht
    # Hermes startet Befehle in eigenen Sitzungen; die erreicht das Ende der Gruppe nicht immer.
    assert "koennen aber noch laufen" in nachricht


# --- Kein Pfad vom Server im Chat ---------------------------------------------------------

def test_fehlertext_von_hermes_steht_im_protokoll_nicht_im_chat(client, ersatz, caplog):
    ordner = ersatz('print("Traceback: /srv/geheimer-pfad/config.yaml", file=sys.stderr); sys.exit(1)')
    with caplog.at_level("INFO", logger="hermes-bridge"):
        senden(client, "r-pfad")
    nachricht = gelesen(ordner / "nachrichten")
    assert nachricht and "geheimer-pfad" not in nachricht
    assert "r-pfad" in caplog.text and "geheimer-pfad" in caplog.text


@pytest.mark.parametrize("fehlt, erwartet", [("AGENT_WORKDIR", "Arbeitsverzeichnis"), ("HERMES_CLI", "Hermes nicht gefunden")])
def test_fehlende_pfade_werden_ohne_pfad_gemeldet(ersatz, monkeypatch, caplog, fehlt, erwartet):
    ordner = ersatz("pass")
    weg = ordner / "geheimer-pfad"
    monkeypatch.setattr(config, fehlt, weg)
    gesendet = []
    monkeypatch.setattr(hermes, "nachricht_zustellen", lambda text, chat_id: gesendet.append(text))
    with pytest.raises(hermes.HermesError) as fehler:
        hermes.beantworten("Mach das Licht an", "4242")
    assert "geheimer-pfad" in str(fehler.value), "fuer das Protokoll bleibt der Pfad erhalten"
    (text,) = gesendet
    assert erwartet in text and "geheimer-pfad" not in text and str(ordner) not in text
    assert "nicht bearbeitet" in text, "hier lief wirklich nichts"


# --- L6: nach Zeitablauf endet die ganze Gruppe -------------------------------------------

KIND = """
kind = subprocess.Popen([sys.executable, "-c", "import signal, time\\n{trotz}time.sleep(30)"])
merken("kind", str(kind.pid))
time.sleep(30)
"""


@pytest.mark.parametrize("trotz", ["", "signal.signal(signal.SIGTERM, signal.SIG_IGN); "], ids=["folgsam", "stur"])
def test_l6_zeitablauf_beendet_auch_kinder_des_agenten(client, ersatz, monkeypatch, trotz):
    monkeypatch.setattr(config, "AGENT_TIMEOUT_S", 2)
    ordner = ersatz(KIND.format(trotz=trotz))
    # Unbeteiligter eigener Prozess: er darf das Ende der Gruppe nicht bemerken.
    fremd = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    try:
        assert senden(client).status_code == 202
        kind = int(gelesen(ordner / "kind"))
        assert warten_bis(lambda: not lebt(kind)), "der vom Agenten gestartete Befehl laeuft weiter"
        assert fremd.poll() is None
    finally:
        fremd.kill()
        fremd.wait()


def test_l6_der_agent_darf_vorher_selbst_aufraeumen(client, ersatz, monkeypatch):
    """Hermes startet Befehle in eigenen Gruppen und beendet sie, wenn es SIGTERM bekommt. Ein
    sofortiges SIGKILL liesse genau diese Befehle zurueck."""
    monkeypatch.setattr(config, "AGENT_TIMEOUT_S", 2)
    ordner = ersatz(
        'def ende(*_):\n    time.sleep(0.3)\n    merken("aufgeraeumt", "ja")\n    sys.exit(0)\n'
        "signal.signal(signal.SIGTERM, ende)\ntime.sleep(30)"
    )
    assert senden(client).status_code == 202
    assert gelesen(ordner / "aufgeraeumt") == "ja\n"
    assert "Minuten" in gelesen(ordner / "nachrichten")


def test_l6_ein_sturer_agent_haelt_den_platz_nicht_fest(client, ersatz, monkeypatch):
    monkeypatch.setattr(config, "AGENT_TIMEOUT_S", 1)
    monkeypatch.setattr(config, "BEENDEN_FRIST_S", 0.5, raising=False)
    ordner = ersatz('merken("pid", str(os.getpid()))\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(30)')
    beginn = time.monotonic()
    assert senden(client).status_code == 202
    assert time.monotonic() - beginn < 10
    assert not lebt(int(gelesen(ordner / "pid")))
    assert main.plaetze.acquire(blocking=False) and main.plaetze.acquire(blocking=False)
    main.plaetze.release()
    main.plaetze.release()


# --- Obergrenze für die Ausgabe -----------------------------------------------------------

GRENZE = 4 * 1024 * 1024

#: Schreibt 6 MB, also die Grenze und die Hälfte dazu, und bleibt dann stehen.
FLUT = """
aus = sys.{kanal}.buffer
aus.write(b"<<<ANTWORT>>> halbe Antwort")
for _ in range(96):
    aus.write(b"x" * 65536)
aus.flush()
time.sleep(30)
"""


@pytest.mark.parametrize("kanal", ["stdout", "stderr"])
def test_zu_viel_ausgabe_bricht_ab_und_wird_gemeldet(client, ersatz, monkeypatch, kanal):
    monkeypatch.setattr(config, "AGENT_TIMEOUT_S", 8)
    ordner = ersatz(FLUT.format(kanal=kanal))
    beginn = time.monotonic()
    assert senden(client).status_code == 202
    assert time.monotonic() - beginn < 6, "wartet auf das Zeitlimit statt abzubrechen"
    nachricht = gelesen(ordner / "nachrichten")
    assert "mehr als 4 MB Ausgabe" in nachricht and "wurde nicht fertig" in nachricht
    assert "halbe Antwort" not in nachricht and "xxx" not in nachricht


def test_dabei_enden_kinder_und_der_agent_kann_aufraeumen(client, ersatz, monkeypatch):
    """Ein Kind liegt in der Gruppe des Agenten, eines in einer eigenen: das beendet der Agent selbst.
    Dabei schreibt er mehr, als in die Pipe passt."""
    monkeypatch.setattr(config, "AGENT_TIMEOUT_S", 8)
    ordner = ersatz(
        "schlaf = [sys.executable, '-c', 'import time; time.sleep(30)']\n"
        "kinder = [subprocess.Popen(schlaf), subprocess.Popen(schlaf, start_new_session=True)]\n"
        "for kind in kinder:\n    merken('kinder', str(kind.pid))\n"
        "def ende(*_):\n"
        "    os.write(2, b'y' * 300_000)\n"
        "    kinder[1].kill()\n"
        "    merken('aufgeraeumt', 'ja')\n"
        "    os._exit(0)\n"
        "signal.signal(signal.SIGTERM, ende)\n" + FLUT.format(kanal="stdout")
    )
    beginn = time.monotonic()
    assert senden(client).status_code == 202
    assert time.monotonic() - beginn < 6
    assert gelesen(ordner / "aufgeraeumt") == "ja\n"
    for pid in gelesen(ordner / "kinder").split():
        assert warten_bis(lambda: not lebt(int(pid))), "ein vom Agenten gestarteter Befehl laeuft weiter"
    assert "mehr als 4 MB" in gelesen(ordner / "nachrichten")


def test_knapp_unter_der_grenze_kommt_die_antwort_an(client, ersatz):
    ordner = ersatz(
        f"sys.stdout.write('v' * ({GRENZE} - 100) + '<<<ANTWORT>>>Erledigt.<<<ENDE>>>')"
    )
    assert senden(client).status_code == 202
    assert gelesen(ordner / "nachrichten") == "Erledigt.\n"


def test_fertige_antwort_uebersteht_einen_lauten_befehl_im_hintergrund(client, ersatz):
    """Hermes ist fertig; erst danach schreibt der zurückgelassene Befehl 10 MB."""
    ordner = ersatz(
        "laut = 'import os, time; time.sleep(0.6); [os.write(1, b\"z\" * 65536) for _ in range(160)]'\n"
        "subprocess.Popen([sys.executable, '-c', laut], stderr=subprocess.DEVNULL)\n"
        "print('<<<ANTWORT>>>Erledigt.<<<ENDE>>>')"
    )
    assert senden(client).status_code == 202
    assert gelesen(ordner / "nachrichten") == "Erledigt.\n"


def test_rest_in_der_pipe_kommt_mit_wenn_hermes_kurz_vor_der_grenze_endet(monkeypatch):
    """Die Grenze ist fast verbraucht, die Antwort liegt noch in der Pipe, und ein Befehl hält sie offen."""
    monkeypatch.setattr(config, "MAX_AUSGABE_BYTES", 200_000)
    monkeypatch.setattr(config, "REST_LESEN_S", 0.3)
    lesen, schreiben = os.pipe()
    lesen_err, schreiben_err = os.pipe()
    with open(lesen, "rb") as stdout, open(lesen_err, "rb") as stderr, \
            open(schreiben, "wb", buffering=0) as ein, open(schreiben_err, "wb"):
        fcntl.fcntl(schreiben, fcntl.F_SETPIPE_SZ, 1024 * 1024)
        text = "x" * 296_000 + "<<<ANTWORT>>>Erledigt.<<<ENDE>>>"
        assert ein.write(text.encode()) == len(text)

        class Proc:
            args = ["hermes"]
            stand = iter([None, None, None])

            def poll(self):
                return next(self.stand, 0)

            def wait(self, timeout=None):
                return 0

        proc = Proc()
        proc.stdout, proc.stderr = stdout, stderr
        assert hermes._ausgabe_lesen(proc, 5.0) == (text, "")
