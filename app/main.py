"""HTTP-Schnittstelle der Bridge.

Ein Endpunkt: die App schickt ein Transkript, der Dienst legt es als Dokument in den
Telegram-Chat und uebergibt den Auftrag an Hermes. Die Antwort kommt spaeter ueber
Telegram — die App wartet nicht darauf, sie bekommt nur die Annahme bestaetigt.

Gebunden wird ausschliesslich auf 127.0.0.1; nach aussen fuehrt Caddy mit TLS.
"""

from __future__ import annotations

import hmac
import logging
import threading
from typing import Annotated

from fastapi import BackgroundTasks, Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import config, hermes
from .idempotency import IdempotencyStore, RateLimiter

# Ohne eigene Konfiguration verschluckt uvicorn alles, was dieser Logger sagt: der
# Wurzel-Logger hat dort keinen Handler. Unter systemd landet stdout im Journal —
# genau dort will man beim Fehlersuchen nachsehen. (Genau das hat einmal eine halbe
# Stunde gekostet: der Hintergrundlauf lief, war aber unsichtbar.)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("hermes-bridge")

config.load_env()
if config.settings().token_problem:
    log.error("BRIDGE_TOKEN %s: jeder Auftrag wird mit 401 abgelehnt", config.settings().token_problem)

# openapi_url=None: die Beschreibung der Schnittstelle braucht niemand von aussen.
# max_body_size: gilt auch ohne Reverse-Proxy und zaehlt die wirklich empfangenen Bytes.
# Context7: starlette v1.11 (routing, "Request body size limits")
app = FastAPI(
    title="WhisperLoom → Hermes Bridge",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    max_body_size=config.MAX_BODY_BYTES,
)

store = IdempotencyStore(config.IDEMPOTENCY_TTL_S)
limiter = RateLimiter(config.RATE_LIMIT_PER_MIN)
#: Ein Platz je Auftrag, von der Annahme bis zum Ende des Agentenlaufs.
plaetze = threading.BoundedSemaphore(config.MAX_PARALLEL_RUNS)


class Task(BaseModel):
    transcript: str = Field(max_length=config.MAX_TRANSCRIPT_CHARS)
    # Steht in jeder Protokollzeile: ein Zeilenumbruch darin koennte Zeilen vortaeuschen.
    request_id: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9_-]+$")
    recorded_at: str = Field(default="", max_length=64)
    duration_ms: int = Field(default=0, ge=0)
    source: str = Field(default="widget", max_length=32)


def fehler(status: int, meldung: str) -> JSONResponse:
    """Fehler als brauchbares JSON — die App zeigt diese Meldung an, und
    "Internal Server Error" hilft am Homescreen niemandem."""
    return JSONResponse(status_code=status, content={"status": "error", "detail": meldung})


def pruefe_token(authorization: Annotated[str, Header()] = "") -> None:
    """Bearer-Token in fester Zeit vergleichen."""
    eingestellt = config.settings()
    if not eingestellt.configured:
        raise PermissionError("Der Dienst hat kein brauchbares Token konfiguriert")
    schema, _, mitgegeben = authorization.partition(" ")
    # Als Bytes: mit Text wirft compare_digest bei Zeichen ausserhalb von ASCII einen TypeError.
    gleich = hmac.compare_digest(mitgegeben.strip().encode("utf-8"), eingestellt.token.encode("utf-8"))
    if schema.lower() != "bearer" or not gleich:
        raise PermissionError("Token fehlt oder stimmt nicht")


@app.exception_handler(PermissionError)
async def _auth_fehler(_: Request, exc: PermissionError) -> JSONResponse:
    return fehler(401, str(exc))


# Context7: fastapi (Handling Errors, "Override request validation exceptions")
@app.exception_handler(RequestValidationError)
async def _eingabe_fehler(_: Request, exc: RequestValidationError) -> JSONResponse:
    """422 ohne die Eingabe: die Vorgabe von FastAPI schickt sie zurueck und scheitert mit 500,
    wenn sie sich nicht als JSON schreiben laesst (einzelnes Surrogat, NaN)."""
    return JSONResponse(
        status_code=422,
        content={"detail": [{k: f[k] for k in ("type", "loc", "msg")} for f in exc.errors()]},
    )


@app.get("/health")
def health() -> dict[str, object]:
    """Fuer den Health-Check nach dem Deploy. Verraet nichts Geheimes."""
    return {"status": "ok", "configured": config.settings().configured}


@app.post("/v1/task", status_code=202)
def task(
    auftrag: Task,
    hintergrund: BackgroundTasks,
    _: Annotated[None, Depends(pruefe_token)] = None,
) -> JSONResponse:
    if not auftrag.transcript.strip():
        return fehler(400, "Das Transkript ist leer")
    if not limiter.allow():
        return fehler(429, "Zu viele Auftraege — kurz warten")

    # Reservieren VOR der Bearbeitung: zwei gleichzeitige Retries derselben Id duerfen
    # nicht beide durchlaufen. Und vor dem Platz: ein Retry eines laufenden Auftrags ist kein neuer.
    if not store.claim(auftrag.request_id):
        if not store.confirmed(auftrag.request_id):
            # Der erste Versuch wird gerade noch uebergeben (oder ist eben gescheitert). Ein 202
            # waere eine Zusage, die er noch brechen kann: die App loeschte den Auftrag dann.
            log.info("Auftrag %s wird gerade angenommen, Wiederholung vertroestet", auftrag.request_id)
            return fehler(503, "Der Auftrag wird gerade angenommen — gleich noch einmal versuchen")
        log.info("Auftrag %s war schon da — nichts wiederholt", auftrag.request_id)
        return JSONResponse(
            status_code=202,
            content={"status": "accepted", "request_id": auftrag.request_id, "duplicate": True},
        )
    if not plaetze.acquire(blocking=False):
        store.release(auftrag.request_id)
        log.warning("Auftrag %s abgewiesen: schon %d in Arbeit", auftrag.request_id, config.MAX_PARALLEL_RUNS)
        return fehler(429, "Es laufen schon genug Auftraege — kurz warten")

    text = auftrag.transcript.strip()
    try:
        chat_id = hermes.resolve_chat_id(config.settings().chat_id)
        # Schritt 1 noch hier: scheitert die Zustellung, soll die App es erfahren und
        # erneut versuchen koennen.
        hermes.dokument_uebergeben(
            transcript=text,
            recorded_at=auftrag.recorded_at,
            duration_ms=auftrag.duration_ms,
            chat_id=chat_id,
        )
    except Exception as e:  # auch volle Platte oder fehlende Rechte, nicht nur HermesError
        # Freigeben, damit die App es erneut versuchen kann — sonst waere der Auftrag
        # fuer eine Stunde gesperrt, obwohl nichts passiert ist.
        store.release(auftrag.request_id)
        plaetze.release()
        # Der Grund kann Pfade enthalten: ins Protokoll, nicht in die Antwort.
        log.warning("Auftrag %s nicht uebergeben: %s: %s", auftrag.request_id, type(e).__name__, e)
        return fehler(503, "Hermes nicht erreichbar — Einzelheiten im Protokoll des Dienstes")

    # Schritt 2 im Hintergrund: der Agent darf Minuten brauchen, das Telefon soll nicht
    # so lange auf die Bestaetigung warten. Scheitert er, erfaehrt es der Auftraggeber
    # im Chat (hermes.beantworten), nicht die App — sie ist da laengst fertig.
    hintergrund.add_task(_bearbeiten, auftrag.request_id, text, chat_id)
    store.confirm(auftrag.request_id)

    log.info("Auftrag %s angenommen, Agent laeuft", auftrag.request_id)
    return JSONResponse(
        status_code=202,
        content={"status": "accepted", "request_id": auftrag.request_id},
    )


def _bearbeiten(request_id: str, transcript: str, chat_id: str) -> None:
    """Der Agentenlauf, nach der HTTP-Antwort."""
    try:
        hermes.beantworten(transcript, chat_id)
        log.info("Auftrag %s beantwortet", request_id)
    except Exception as e:
        # beantworten() hat schon versucht, den Auftraggeber im Chat zu informieren.
        # Die Id bleibt belegt: ein Wiederholungsversuch der App wuerde denselben
        # Auftrag ein zweites Mal durch den Agenten schicken.
        log.error("Auftrag %s nicht abgeschlossen: %s: %s", request_id, type(e).__name__, e)
    finally:
        plaetze.release()
