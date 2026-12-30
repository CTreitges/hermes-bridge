#!/usr/bin/env bash
# Erzeugt requirements.lock (Betrieb) und requirements-dev.txt (Tests) neu, beide mit Pruefsummen
# fuer alle Plattformen. Braucht uv. Schon festgelegte Versionen bleiben; alles anheben: ./lock.sh --upgrade
set -euo pipefail
cd "$(dirname "$0")"
sperren() { uv pip compile -q --universal --python-version 3.11 --generate-hashes --custom-compile-command ./lock.sh "$@"; }
sperren requirements.txt -o requirements.lock "$@"
sperren requirements-dev.in -o requirements-dev.txt "$@"
