"""Kleine Reste der Sicherheitsprüfung vom 24.12.2026 (L4, L7, L8, L9, L11 und Prüferfunde).

Jeder Test ist ohne die zugehörige Änderung rot. Hermes ist überall eine Attrappe.
"""

import json
import os
import subprocess
from importlib.metadata import version
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import hermes, main

REPO = Path(__file__).resolve().parent.parent
KOPF = {"Authorization": f"Bearer {os.environ['BRIDGE_TOKEN']}"}
README = (REPO / "README.md").read_text(encoding="utf-8")


@pytest.fixture
def client():
    main.store._seen.clear()
    main.limiter._hits.clear()
    return TestClient(main.app, raise_server_exceptions=False)


@pytest.fixture
def aufrufe(monkeypatch):
    gemerkt = []

    def starten(cmd, **kw):
        gemerkt.append((cmd, kw["input"]))
        return subprocess.CompletedProcess(cmd, 0, "Erledigt.", "")

    monkeypatch.setattr(hermes, "_starten", starten)
    return gemerkt


def senden(client, **felder):
    return client.post("/v1/task", json={"transcript": "Kauf Milch", "request_id": "r1", **felder}, headers=KOPF)


def test_l4_transkript_steht_nicht_in_der_prozessliste(client, aufrufe):
    assert senden(client, transcript="Mein Geheimnis").status_code == 202
    for cmd, _ in aufrufe:
        assert not any("Mein Geheimnis" in teil for teil in cmd)
    (chat,) = [(cmd, eingabe) for cmd, eingabe in aufrufe if "chat" in cmd]
    assert chat[0][chat[0].index("--query-file") + 1] == "-"
    assert chat[1].rstrip().endswith("Mein Geheimnis")


def test_l7_health_nennt_keine_auftragszahl(client):
    assert client.get("/health").json() == {"status": "ok", "configured": True}


def test_l8_chat_id_steht_nicht_im_protokoll(client, aufrufe, caplog):
    with caplog.at_level("DEBUG", logger="hermes-bridge"):
        assert senden(client).status_code == 202
    assert "Antwort zugestellt" in caplog.text
    assert "4242" not in caplog.text


@pytest.mark.parametrize("kennung", ["a\nERROR gefaelscht", "a\n", "a b", "../x", "ä", "", "x" * 201])
def test_l8_request_id_nur_aus_einfachen_zeichen(client, aufrufe, caplog, kennung):
    with caplog.at_level("DEBUG", logger="hermes-bridge"):
        assert senden(client, request_id=kennung).status_code == 422
    assert aufrufe == [] and caplog.text == ""


@pytest.mark.parametrize("kennung", ["3f2b8c1e-7d44-4a5b-9c0e-1a2b3c4d5e6f", "abc_123", "x" * 200])
def test_l8_uebliche_request_ids_gelten(client, aufrufe, kennung):
    assert senden(client, request_id=kennung).status_code == 202


def test_l9_starlette_ohne_die_bekannten_luecken():
    """1.3.1 ist die letzte Version, die eine der fünf Lücken aus 0.49.3 schließt."""
    assert tuple(int(t) for t in version("starlette").split(".")[:3]) >= (1, 3, 1)


def test_l11_beispiele_fuer_den_proxy_begrenzen_die_groesse():
    caddy = README.split("```caddyfile")[1].split("```")[0]
    nginx = README.split("```nginx")[1].split("```")[0]
    assert "max_size 256KB" in caddy
    assert "client_max_body_size 256k" in nginx


@pytest.mark.parametrize("token", [
    '"hier-ein-langes-zufaelliges-token"', "hier-ein-langes-zufaelliges-token  # Token", "HIER-EIN-LANGES-ZUFAELLIGES-TOKEN"])
def test_abgewandelter_beispielwert_gilt_nicht(client, aufrufe, monkeypatch, token):
    monkeypatch.setenv("BRIDGE_TOKEN", token)
    antwort = client.post("/v1/task", json={"transcript": "x", "request_id": "r1"}, headers={"Authorization": f"Bearer {token}"})
    assert antwort.status_code == 401
    assert client.get("/health").json()["configured"] is False


@pytest.mark.parametrize("feld", ["transcript", "request_id", "recorded_at", "source"])
def test_einzelnes_surrogat_ist_422_statt_500(client, aufrufe, feld):
    koerper = json.dumps({"transcript": "Kauf Milch", "request_id": "r1", feld: "\ud800"})
    antwort = client.post("/v1/task", content=koerper, headers={**KOPF, "Content-Type": "application/json"})
    assert antwort.status_code == 422
    assert antwort.json()["detail"][0]["loc"][-1] == feld
    assert aufrufe == []


def test_422_wiederholt_die_eingabe_nicht(client, aufrufe):
    antwort = senden(client, transcript="Geheimnis " * 3000)
    assert antwort.status_code == 422 and "Geheimnis" not in antwort.text


def test_nan_ist_422_statt_500(client, aufrufe):
    koerper = '{"transcript": "x", "request_id": "r1", "duration_ms": NaN}'
    antwort = client.post("/v1/task", content=koerper, headers={**KOPF, "Content-Type": "application/json"})
    assert antwort.status_code == 422
