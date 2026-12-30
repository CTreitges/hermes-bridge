"""Größengrenze im Dienst, Lock mit Prüfsummen, fertige Antworten, Chat-Id im Protokoll.

Jeder Test ist ohne die zugehörige Änderung rot. Hermes ist überall eine Attrappe.
"""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config, hermes, main

REPO = Path(__file__).resolve().parent.parent
KOPF = {"Authorization": f"Bearer {os.environ['BRIDGE_TOKEN']}", "Content-Type": "application/json"}


@pytest.fixture
def client():
    main.store._seen.clear()
    main.limiter._hits.clear()
    return TestClient(main.app, raise_server_exceptions=False)


@pytest.fixture
def aufrufe(monkeypatch):
    gemerkt = []

    def starten(cmd, **_):
        gemerkt.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "Erledigt.", "")

    monkeypatch.setattr(hermes, "_starten", starten)
    return gemerkt


# --- Größengrenze -------------------------------------------------------------------------

def koerper(groesse):
    """Gültiger Auftrag mit genau [groesse] Bytes; das Füllfeld kennt der Dienst nicht."""
    leer = json.dumps({"transcript": "Kauf Milch", "request_id": "r1", "fuellung": ""}).encode()
    return leer[:-2] + b"x" * (groesse - len(leer)) + leer[-2:]


@pytest.mark.parametrize("in_stuecken", [False, True], ids=["mit-laenge", "ohne-laenge"])
def test_zu_grosse_anfrage_413(client, aufrufe, in_stuecken):
    """In Stücken fehlt Content-Length: gezählt wird, was wirklich ankommt."""
    zu_gross = koerper(256 * 1024 + 1)
    inhalt = (zu_gross[i:i + 60_000] for i in range(0, len(zu_gross), 60_000)) if in_stuecken else zu_gross
    antwort = client.post("/v1/task", content=inhalt, headers=KOPF)
    assert antwort.status_code == 413
    assert aufrufe == []
    assert client.post("/v1/task", content=koerper(256 * 1024), headers=KOPF).status_code == 202


def test_laengstes_transkript_passt_unter_die_grenze(client, aufrufe):
    inhalt = json.dumps({"transcript": "\U0001f600" * config.MAX_TRANSCRIPT_CHARS, "request_id": "r1"})
    assert len(inhalt) < config.MAX_BODY_BYTES
    assert client.post("/v1/task", content=inhalt, headers=KOPF).status_code == 202


# --- Fertige Antwort ----------------------------------------------------------------------

@pytest.fixture
def echt_starten(monkeypatch):
    """Das echte `_starten`, aber nur für Python-Attrappen."""
    monkeypatch.undo()
    return lambda code, timeout=20.0, input=None: hermes._starten(
        [sys.executable, "-c", code], input=input, timeout=timeout, cwd=None, env=dict(os.environ)
    )


KIND = """
import subprocess, sys
kind = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(8)"])
"""


def test_antwort_kommt_an_obwohl_ein_kind_die_ausgabe_offen_haelt(echt_starten):
    beginn = time.monotonic()
    ergebnis = echt_starten(
        KIND + 'sys.stderr.write("sitzung 1\\n"); print("Preis: 5 € fuer", sys.stdin.read()); sys.exit(3)',
        timeout=4.0, input="Käse",
    )
    assert time.monotonic() - beginn < 3.5, "wartet auf das Kind statt auf Hermes"
    assert (ergebnis.returncode, ergebnis.stdout, ergebnis.stderr) == (3, "Preis: 5 € fuer Käse\n", "sitzung 1\n")


def test_grosse_antwort_bleibt_dabei_vollstaendig(echt_starten):
    ergebnis = echt_starten(KIND + 'sys.stdout.write("ä" * 300_000 + "ENDE\\r\\n")', timeout=4.0)
    assert ergebnis.stdout == "ä" * 300_000 + "ENDE\n"


@pytest.mark.parametrize("zeichen", ["\U0001f600" * config.MAX_TRANSCRIPT_CHARS, "ä" * 200_000], ids=["80-KB", "400-KB"])
def test_grosse_eingabe_kommt_an_auch_wenn_hermes_spaet_liest(echt_starten, zeichen):
    """Eine Pipe fasst 64 KB. Liest Hermes erst nach dem ersten Warteabschnitt, muss der Rest folgen."""
    ergebnis = echt_starten(
        "import sys, time; time.sleep(1.2); print(len(sys.stdin.read()))", timeout=6.0, input=zeichen
    )
    assert ergebnis.stdout == f"{len(zeichen)}\n"


@pytest.mark.parametrize("ordner_da", [True, False], ids=["shm", "ohne-shm"])
def test_eingabe_haengt_nicht_an_der_platte(echt_starten, monkeypatch, tmp_path, ordner_da):
    """Mit /dev/shm darf ein kaputter Ordner fuer temporaere Dateien nichts ausmachen; ohne
    /dev/shm geht es ueber diesen Ordner."""
    if ordner_da:
        monkeypatch.setattr(hermes.tempfile, "tempdir", str(tmp_path / "gibt-es-nicht"))
    else:
        monkeypatch.setattr(hermes, "EINGABE_ORDNER", tmp_path / "gibt-es-nicht")
    code = "import sys; print(sys.stdin.read())"
    assert echt_starten(code, input="Käse").stdout == "Käse\n"
    assert echt_starten(code).stdout == "\n"


def test_volles_shm_weicht_auf_den_ueblichen_ordner_aus(echt_starten, monkeypatch):
    echt = hermes.tempfile.TemporaryFile
    versuche = []

    def voll(dir=None, **kw):
        versuche.append(dir)
        datei = echt(**kw)
        if dir is None:
            return datei

        class Voll:
            close = datei.close

            def write(self, _):
                raise OSError(28, "No space left on device")

        return Voll()

    monkeypatch.setattr(hermes.tempfile, "TemporaryFile", voll)
    assert echt_starten("import sys; print(sys.stdin.read())", input="Käse").stdout == "Käse\n"
    assert versuche == [hermes.EINGABE_ORDNER, None]


# --- Chat-Id im Protokoll -----------------------------------------------------------------

CHAT = "987654321"


@pytest.mark.parametrize("scheitert", ["chat", "--file", "MEDIA"])
def test_chat_id_aus_fehlertexten_steht_nicht_im_protokoll(client, monkeypatch, caplog, scheitert):
    monkeypatch.setenv("HERMES_CHAT_ID", CHAT)

    def starten(cmd, **_):
        if any(scheitert in teil for teil in cmd[1:]):
            # Die zweite Id liegt auf der Kürzung bei 200 Zeichen: auch ein Rest darf nicht bleiben.
            text = f"chat {CHAT} not found ".ljust(195, ".") + CHAT
            return subprocess.CompletedProcess(cmd, 1, "", text)
        return subprocess.CompletedProcess(cmd, 0, "Erledigt.", "")

    monkeypatch.setattr(hermes, "_starten", starten)
    with caplog.at_level("DEBUG", logger="hermes-bridge"):
        client.post("/v1/task", content=koerper(200), headers=KOPF)
    assert "not found" in caplog.text, "der Fehlertext selbst bleibt im Protokoll"
    assert CHAT[:4] not in caplog.text


# --- Lock ---------------------------------------------------------------------------------

def pakete(datei):
    """{Paket: (Version, Anzahl Prüfsummen)} aus einer Lock-Datei."""
    text = (REPO / datei).read_text(encoding="utf-8").replace("\\\n", " ")
    zeilen = [z for z in text.splitlines() if z.strip() and not z.lstrip().startswith("#")]
    treffer = [(re.match(r"([a-z0-9-]+)==(\S+)", z), z.count("--hash=sha256:")) for z in zeilen]
    assert all(m for m, _ in treffer), "jede Zeile nennt eine genaue Version"
    return {m.group(1): (m.group(2), n) for m, n in treffer}


def test_lock_hat_pruefsummen_und_passt_zu_den_vorgaben():
    lock, dev = pakete("requirements.lock"), pakete("requirements-dev.txt")
    assert all(n > 0 for _, n in [*lock.values(), *dev.values()])
    for zeile in (REPO / "requirements.txt").read_text(encoding="utf-8").split():
        name, _, version = zeile.partition("==")
        assert lock[name.partition("[")[0]][0] == version
    assert lock.items() <= dev.items(), "getestet wird mit denselben Paketen, die im Betrieb laufen"


def test_installiert_wird_nur_mit_pruefsummen():
    for datei in ("README.md", ".github/workflows/tests.yml"):
        zeilen = [z for z in (REPO / datei).read_text(encoding="utf-8").splitlines() if "pip install -" in z]
        assert zeilen and all("--require-hashes --only-binary :all:" in z for z in zeilen), datei
