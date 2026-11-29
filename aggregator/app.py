"""
HTTP layer: Provider A webhook + client read API
"""

import asyncio
import contextlib
import logging
from typing import Any

import asyncpg
import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from aggregator import config
from aggregator.domain import UnknownMatch
from aggregator.payloads import PushEvent
from aggregator.poller import run_poller
from aggregator.dbstore import DatabaseStore

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger(__name__)


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    database_store = await DatabaseStore.connect(config.DATABASE_URL)
    app.state.database_store = database_store
    try:
        # setup provider 1
        await database_store.prepare_db(config.MATCHES, config.PRIMARY_PROVIDER)
        # setup provider 2 and start polling
        async with httpx.AsyncClient(base_url=config.PROVIDER_B_URL, timeout=2) as client:
            polling = None
            if config.PROVIDER_B_URL:
                polling = asyncio.create_task(run_poller(client, database_store))
            yield
            if polling:
                polling.cancel()
                await asyncio.gather(polling, return_exceptions=True)
    finally:
        await database_store.close()


app = FastAPI(title="Live match aggregator", lifespan=lifespan)


# ---- errors ----

@app.exception_handler(UnknownMatch)
async def unknown_match(_: Request, error: UnknownMatch) -> JSONResponse:
    return JSONResponse({"error": "unknown match"}, status_code=404)


@app.exception_handler(RequestValidationError)
async def invalid_request(_: Request, error: RequestValidationError) -> JSONResponse:
    # The default handler echoes the input, which can itself be impossible to encode as JSON.
    details = [
        {"field": ".".join(str(part) for part in e["loc"]), "message": e["msg"]}
        for e in error.errors()
    ]
    return JSONResponse({"error": "invalid request", "details": details}, status_code=422)


async def database_unavailable(_: Request, error: Exception) -> JSONResponse:
    log.error("database error: %s: %s", type(error).__name__, error)
    return JSONResponse(
        {"error": "temporarily unavailable"}, status_code=503, headers={"Retry-After": "1"}
    )


for error_type in (asyncpg.PostgresError, asyncpg.InterfaceError, OSError):
    app.add_exception_handler(error_type, database_unavailable)


# ---- Provider A webhook ----

@app.post("/webhooks/provider-a")
async def receive_push(event: PushEvent, request: Request) -> dict[str, Any]:
    # Returning 2xx means the event is committed, or was already.
    result = await request.app.state.database_store.apply_provider_update(event.to_update())
    return {
        "result": "duplicate" if result.duplicate else "processed",
        "snapshotApplied": result.snapshot_applied,
        "commentaryApplied": result.balls_applied > 0,
    }


# ---- client API ----

@app.get("/matches")
async def list_matches(request: Request) -> dict[str, Any]:
    rows = await request.app.state.database_store.get_matches()
    return {"matches": [_match_view(row) for row in rows]}


@app.get("/matches/{match_id}")
async def get_match(match_id: str, request: Request) -> dict[str, Any]:
    return _match_view(await request.app.state.database_store.get_match(match_id))


@app.get("/matches/{match_id}/score")
async def get_score(match_id: str, request: Request) -> dict[str, Any]:
    row = await request.app.state.database_store.get_match(match_id)
    return {
        "matchId": row["match_id"],
        "provider": row["primary_provider"],
        "status": row["status"] or "scheduled",
        "innings": row["innings"],
        "runs": row["runs"],
        "wickets": row["wickets"],
        "overs": row["overs"],
        "sequence": row["sequence"],
        "revision": row["revision"],
        "asOf": row["source_time"],
        "updatedAt": row["updated_at"],
    }


@app.get("/matches/{match_id}/commentary")
async def get_commentary(match_id: str, request: Request) -> dict[str, Any]:
    database_store = request.app.state.database_store
    row = await database_store.get_match(match_id)
    balls = await database_store.get_commentary(match_id, row["primary_provider"])
    return {
        "matchId": match_id,
        "provider": row["primary_provider"],
        "items": [_ball_view(ball) for ball in balls],
    }


# ---- operations ----

@app.get("/debug/matches/{match_id}")
async def debug_match(match_id: str, request: Request) -> dict[str, Any]:
    """What each provider has sent, side by side, including the one clients do not see."""
    database_store = request.app.state.database_store
    row = await database_store.get_match(match_id)
    providers = {}
    for provider in await database_store.get_providers(match_id):
        balls = await database_store.get_commentary(match_id, provider["provider"])
        providers[provider["provider"]] = {
            "providerMatchId": provider["provider_match_id"],
            "snapshot": _snapshot_view(provider),
            "commentary": [_ball_view(ball) for ball in balls],
        }
    return {
        "matchId": match_id,
        "primaryProvider": row["primary_provider"],
        "providers": providers,
    }


@app.get("/healthz")
async def healthz(request: Request) -> dict[str, str]:
    await request.app.state.database_store.ping()
    return {"status": "ok"}


def _match_view(row: asyncpg.Record) -> dict[str, Any]:
    score = None
    if row["sequence"] is not None:
        score = {key: row[key] for key in ("innings", "runs", "wickets", "overs")}
        score["display"] = f"{row['runs']}/{row['wickets']}"
    return {
        "matchId": row["match_id"],
        "status": row["status"] or "scheduled",
        "score": score,
        "updatedAt": row["updated_at"],
    }


def _snapshot_view(row: asyncpg.Record) -> dict[str, Any] | None:
    if row["sequence"] is None:
        return None
    keys = ("sequence", "revision", "status", "innings", "runs", "wickets", "overs")
    return {key: row[key] for key in keys} | {"asOf": row["source_time"]}


def _ball_view(row: asyncpg.Record) -> dict[str, Any]:
    return {
        "ballId": row["ball_id"],
        "sequence": row["sequence"],
        "revision": row["revision"],
        "innings": row["innings"],
        "over": row["over_no"],
        "ball": row["ball_no"],
        "text": row["text"],
        "occurredAt": row["source_time"],
    }
