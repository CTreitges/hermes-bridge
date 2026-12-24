import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Muss vor dem Import von app.main stehen: die App liest das Token beim Aufruf, aber
# eine echte .env darf in Tests nie mitreden.
os.environ["BRIDGE_TOKEN"] = "test-token-geheim-nur-fuer-die-tests"
os.environ["HERMES_CHAT_ID"] = "4242"

from app import config, hermes  # noqa: E402


@pytest.fixture(autouse=True)
def kein_echtes_hermes(monkeypatch):
    """Vergisst ein Test seine Attrappe, scheitert er hier, statt wirklich etwas zu senden."""
    def verboten(cmd, *_, **__):
        raise AssertionError(f"echter Aufruf im Test: {cmd[:2]}")

    monkeypatch.setattr(subprocess, "run", verboten)
    monkeypatch.setattr(hermes, "_starten", verboten)
    monkeypatch.setattr(config, "HERMES_CLI", Path("/gibt-es-nicht/hermes"))
