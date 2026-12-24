"""Sicherheitsprüfung vom 24.12.2026: Token, gleichzeitige Läufe, still verlorene Aufträge.

Jeder Test ist ohne die zugehörige Änderung rot. Hermes ist überall eine Attrappe.
"""

import errno
import importlib
import os
import stat
import subprocess
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config, hermes, main

REPO = Path(__file__).resolve().parent.parent
TOKEN = os.environ["BRIDGE_TOKEN"]
KOPF = {"Authorization": f"Bearer {TOKEN}"}
BEISPIEL = "hier-ein-langes-zufaelliges-token"


@pytest.fixture
def client():
    main.store._seen.clear()
    main.limiter._hits.clear()
    # Unbehandelte Fehler sollen als 500 ankommen wie beim echten Server, nicht als Ausnahme im Test.
    return TestClient(main.app, raise_server_exceptions=False)


def auftrag(request_id="r1", transcript="Erinnere mich an den Zahnarzt"):
    return {"transcript": transcript, "request_id": request_id}


def senden(client, request_id="r1", transcript="Erinnere mich an den Zahnarzt", kopf=None):
    return client.post("/v1/task", json=auftrag(request_id, transcript), headers=kopf or KOPF)


class Hermes:
    """Steht für `subprocess.run`: merkt sich jeden Aufruf und antwortet je nach Befehl."""

    def __init__(self, antwort="Erledigt.", zustellung=lambda text: 0):
        self.antwort, self.zustellung = antwort, zustellung
        self.nachrichten, self.umgebungen, self.dokumente = [], [], []

    def __call__(self, cmd, **kw):
        self.umgebungen.append(kw.get("env"))
        if "chat" in cmd:
            if isinstance(self.antwort, Exception):
                raise self.antwort
            return subprocess.CompletedProcess(cmd, 0, self.antwort, "")
        if "MEDIA:" in cmd[-1]:
            pfad = Path(cmd[-1].partition("MEDIA:")[2])
            self.dokumente.append((pfad, stat.S_IMODE(pfad.parent.stat().st_mode), pfad.read_text(encoding="utf-8")))
            return subprocess.CompletedProcess(cmd, 0, "", "")
        text = kw.get("input") or cmd[-1]
        self.nachrichten.append(text)
        return subprocess.CompletedProcess(cmd, self.zustellung(text), "", "Telegram antwortet nicht")


@pytest.fixture
def attrappe(monkeypatch):
    def setzen(**kw):
        h = Hermes(**kw)
        monkeypatch.setattr(subprocess, "run", h)
        return h
    return setzen


# --- M2: Beispielwert und kurze Tokens -------------------------------------

@pytest.mark.parametrize("token", [BEISPIEL, "kurz", "x" * 31])
def test_unsicheres_token_oeffnet_den_dienst_nicht(client, attrappe, monkeypatch, token):
    hermes_attrappe = attrappe()
    monkeypatch.setenv("BRIDGE_TOKEN", token)
    antwort = senden(client, kopf={"Authorization": f"Bearer {token}"})
    assert antwort.status_code == 401
    assert client.get("/health").json()["configured"] is False
    assert hermes_attrappe.dokumente == []


def test_token_ab_32_zeichen_gilt(client, attrappe, monkeypatch):
    attrappe()
    monkeypatch.setenv("BRIDGE_TOKEN", "x" * 32)
    assert senden(client, kopf={"Authorization": "Bearer " + "x" * 32}).status_code == 202


@pytest.mark.parametrize("token", [BEISPIEL, "kurz-und-geheim", ""])
def test_start_meldet_ein_unbrauchbares_token_ohne_den_wert(monkeypatch, caplog, token):
    monkeypatch.setenv("BRIDGE_TOKEN", token)
    monkeypatch.setattr(config, "load_env", lambda path=None: None)
    with caplog.at_level("WARNING", logger="hermes-bridge"):
        importlib.reload(main)
    assert "BRIDGE_TOKEN" in caplog.text and "401" in caplog.text
    assert not token or token not in caplog.text


def test_vorlage_enthaelt_kein_token():
    zeilen = (REPO / ".env.example").read_text(encoding="utf-8").splitlines()
    assert [z for z in zeilen if z.startswith("BRIDGE_TOKEN")] == ["BRIDGE_TOKEN="]


# --- M3: höchstens zwei Läufe zugleich --------------------------------------

def test_dritter_gleichzeitiger_auftrag_bekommt_429(client, attrappe, monkeypatch):
    attrappe()
    laufend, weiter = threading.Semaphore(0), threading.Event()

    def langer_lauf(transcript, chat_id):
        laufend.release()
        weiter.wait(10)

    monkeypatch.setattr(hermes, "beantworten", langer_lauf)
    codes = []
    faeden = [threading.Thread(target=lambda i=i: codes.append(senden(client, f"lang-{i}").status_code)) for i in range(2)]
    try:
        for f in faeden:
            f.start()
        assert laufend.acquire(timeout=10) and laufend.acquire(timeout=10)
        # Im roten Lauf nähme der alte Code auch den dritten an; der Zeitgeber löst ihn dann wieder.
        threading.Timer(3, weiter.set).start()
        assert senden(client, "dritter").status_code == 429
        # Ein Wiederholungsversuch eines laufenden Auftrags ist kein neuer Lauf.
        doppelt = senden(client, "lang-0")
        assert doppelt.status_code == 202 and doppelt.json()["duplicate"] is True
    finally:
        weiter.set()
        for f in faeden:
            f.join(10)
    assert codes == [202, 202]
    # Abgewiesen heisst nicht gemerkt: derselbe Auftrag geht danach durch.
    spaeter = senden(client, "dritter")
    assert spaeter.status_code == 202 and "duplicate" not in spaeter.json()


def test_gescheiterte_laeufe_geben_ihren_platz_zurueck(client, attrappe, monkeypatch):
    attrappe()

    def kaputt(*_):
        raise RuntimeError("unerwartet")

    with monkeypatch.context() as m:
        m.setattr(hermes, "beantworten", kaputt)
        assert [senden(client, f"lauf-{i}").status_code for i in range(3)] == [202] * 3
    with monkeypatch.context() as m:
        m.setattr(hermes, "dokument_uebergeben", kaputt)
        assert [senden(client, f"dok-{i}").status_code for i in range(3)] == [503] * 3
    assert senden(client, "danach").status_code == 202


def test_doppelte_auftraege_verbrauchen_keinen_platz(client, attrappe):
    attrappe()
    for _ in range(4):
        assert senden(client, "gleich").status_code == 202
    assert senden(client, "neu").json() == {"status": "accepted", "request_id": "neu"}


def test_vorlage_der_einheit_begrenzt_speicher_und_prozesse():
    zeilen = (REPO / "deploy" / "hermes-bridge.service").read_text(encoding="utf-8").splitlines()
    assert any(z.startswith("MemoryMax=") for z in zeilen) and any(z.startswith("TasksMax=") for z in zeilen)


# --- M4: nichts geht still verloren -----------------------------------------

@pytest.mark.parametrize("fehler", [
    OSError(errno.ENOSPC, "No space left on device", "/tmp/geheimer-pfad/x.md"),
    PermissionError(errno.EACCES, "Permission denied", "/tmp/geheimer-pfad/x.md"),
    hermes.HermesError("Hermes nicht gefunden: /home/geheimer-pfad/hermes"),
    ValueError("unerwartet /geheimer-pfad"),
], ids=["platte-voll", "kein-recht", "hermes", "sonstiges"])
def test_fehler_beim_annehmen_gibt_503_und_die_id_frei(client, attrappe, monkeypatch, caplog, fehler):
    def kaputt(*_, **__):
        raise fehler

    hermes_attrappe = attrappe()
    with monkeypatch.context() as m, caplog.at_level("INFO", logger="hermes-bridge"):
        m.setattr(hermes, "dokument_schreiben", kaputt)
        antwort = senden(client, "retry")
    assert antwort.status_code == 503
    assert antwort.json()["status"] == "error" and antwort.json()["detail"]
    assert "geheimer-pfad" not in antwort.text
    # Der Grund steht dafür im Protokoll.
    assert "retry" in caplog.text and "geheimer-pfad" in caplog.text
    zweite = senden(client, "retry")
    assert zweite.status_code == 202 and "duplicate" not in zweite.json()
    assert hermes_attrappe.nachrichten == ["Erledigt."]


def test_gescheiterte_zustellung_der_antwort_wird_gemeldet(client, attrappe, caplog):
    hermes_attrappe = attrappe(antwort="Die Antwort.", zustellung=lambda text: 1 if text == "Die Antwort." else 0)
    with caplog.at_level("WARNING", logger="hermes-bridge"):
        assert senden(client, "r-antwort", "Mein Geheimnis").status_code == 202
    assert "r-antwort" in caplog.text and "Telegram antwortet nicht" in caplog.text
    assert "Mein Geheimnis" not in caplog.text and "Die Antwort." not in caplog.text
    # Der Auftrag IST ausgeführt; die Meldung darf nicht zum Wiederholen verleiten.
    assert len(hermes_attrappe.nachrichten) == 2
    assert "ausgefuehrt" in hermes_attrappe.nachrichten[1] and "nicht bearbeitet" not in hermes_attrappe.nachrichten[1]


@pytest.mark.parametrize("fehler", [
    ValueError("embedded null byte"), OSError(errno.E2BIG, "Argument list too long", "/geheimer-pfad/hermes")])
def test_unerwarteter_fehler_im_lauf_wird_gemeldet(client, attrappe, caplog, fehler):
    hermes_attrappe = attrappe(antwort=fehler)
    with caplog.at_level("WARNING", logger="hermes-bridge"):
        assert senden(client, "r-lauf").status_code == 202
    assert "r-lauf" in caplog.text and str(fehler) in caplog.text
    assert len(hermes_attrappe.nachrichten) == 1
    assert "nicht bearbeitet" in hermes_attrappe.nachrichten[0] and "geheimer-pfad" not in hermes_attrappe.nachrichten[0]


def test_ist_auch_der_chat_weg_bleibt_der_grund_im_protokoll(client, attrappe, caplog):
    attrappe(antwort=ValueError("embedded null byte"), zustellung=lambda text: 1)
    with caplog.at_level("WARNING", logger="hermes-bridge"):
        assert senden(client, "r-stumm").status_code == 202
    assert "r-stumm" in caplog.text and "embedded null byte" in caplog.text and "Telegram antwortet nicht" in caplog.text


# --- L1, L2, L3, L5, L7 -------------------------------------------------------

def test_l1_token_mit_umlaut_ist_401_statt_500(client, attrappe):
    attrappe()
    antwort = client.post("/v1/task", json=auftrag(), headers={b"Authorization": "Bearer tökén".encode()})
    assert antwort.status_code == 401


@pytest.mark.parametrize("text", ["--file=/etc/hostname", "--json", "Zeile eins\nZeile zwei"])
def test_l2_antwort_geht_ueber_stdin_und_kann_keine_option_werden(monkeypatch, text):
    aufrufe = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: aufrufe.append((cmd, kw)) or subprocess.CompletedProcess(cmd, 0, "", ""))
    hermes.nachricht_zustellen(text, "4242")
    (cmd, kw), = aufrufe
    assert text not in cmd and cmd[-2:] == ["--file", "-"]
    assert kw["input"] == text and kw["encoding"] == "utf-8"


def test_l3_dokument_liegt_in_eigenem_privatem_ordner(client, attrappe):
    hermes_attrappe = attrappe()
    senden(client, "a", "Text eins")
    senden(client, "b", "Text zwei")
    (pfad1, rechte1, text1), (pfad2, rechte2, text2) = hermes_attrappe.dokumente
    assert pfad1 != pfad2, "zwei Auftraege in derselben Minute teilen sich keine Datei"
    assert rechte1 == rechte2 == 0o700
    assert "Text eins" in text1 and "Text zwei" in text2
    assert pfad1.name.startswith("sprachauftrag-") and pfad1.suffix == ".md"
    assert not pfad1.parent.exists() and not pfad2.parent.exists()


def test_l5_hermes_erbt_das_token_nicht(client, attrappe):
    hermes_attrappe = attrappe()
    assert senden(client).status_code == 202
    assert len(hermes_attrappe.umgebungen) == 3
    for umgebung in hermes_attrappe.umgebungen:
        assert umgebung is not None and "BRIDGE_TOKEN" not in umgebung and TOKEN not in umgebung.values()
        assert umgebung["PATH"] == os.environ["PATH"]


def test_l7_schnittstellenbeschreibung_ist_nicht_oeffentlich(client):
    assert client.get("/openapi.json").status_code == 404
