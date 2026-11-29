"""Tests run against a real Postgres, in a database of their own that is emptied before each test."""

import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from unittest.mock import patch
from urllib.parse import urlsplit

import asyncpg
import httpx
import pytest

DATABASE_URL = os.environ["TEST_DATABASE_URL"]
DATABASE_NAME = urlsplit(DATABASE_URL).path.lstrip("/")
MATCH = "match-1001"

# The tests drop every table, so refuse to run anywhere that is not clearly a test database.
if not DATABASE_NAME.endswith("_test"):
    raise RuntimeError(f"TEST_DATABASE_URL must name a *_test database, got {DATABASE_NAME!r}")


# Set before importing the aggregator, which reads its settings on import. No background polling.
os.environ |= {
    "DATABASE_URL": DATABASE_URL,
    "PRIMARY_PROVIDER": "provider-a",
    "PROVIDER_B_URL": "",
    "POLL_INTERVAL_SECONDS": "0.01",
}

from aggregator import config  # noqa: E402
from aggregator.app import app  # noqa: E402
from aggregator.poller import poll_once, run_poller  # noqa: E402
from mocks import provider_b  # noqa: E402


@pytest.fixture(autouse=True)
async def clean_database() -> None:
    admin_url = DATABASE_URL.removesuffix(DATABASE_NAME) + "postgres"
    admin = await asyncpg.connect(admin_url)
    try:
        exists = await admin.fetchval(
            "SELECT 1 FROM pg_database WHERE datname = $1", DATABASE_NAME
        )
        if not exists:
            await admin.execute(f'CREATE DATABASE "{DATABASE_NAME}"')
    finally:
        await admin.close()
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    finally:
        await conn.close()


class Aggregator:
    """The running app plus shortcuts for what tests do with it."""

    def __init__(self, app, client: httpx.AsyncClient) -> None:
        self.app = app
        self.client = client

    @property
    def store(self):
        return self.app.state.database_store

    async def push(self, body: dict) -> httpx.Response:
        return await self.client.post("/webhooks/provider-a", json=body)

    async def score(self) -> dict:
        return (await self.client.get(f"/matches/{MATCH}/score")).json()

    async def score_text(self) -> str:
        score = await self.score()
        return f"{score['runs']}/{score['wickets']}"

    async def commentary(self) -> list[dict]:
        return (await self.client.get(f"/matches/{MATCH}/commentary")).json()["items"]

    async def ball_ids(self) -> list[str]:
        return [item["ballId"] for item in await self.commentary()]

    async def debug(self) -> dict:
        return (await self.client.get(f"/debug/matches/{MATCH}")).json()

    async def rows(self, table: str) -> list[tuple]:
        """Raw table contents, for asserting that nothing at all was rewritten."""
        conn = await asyncpg.connect(DATABASE_URL)
        try:
            return sorted(tuple(row) for row in await conn.fetch(f"SELECT * FROM {table}"))
        finally:
            await conn.close()

    async def state(self) -> dict[str, list[tuple]]:
        return {name: await self.rows(name) for name in ("snapshots", "commentary")}


@asynccontextmanager
async def running(primary: str = "provider-a") -> AsyncIterator[Aggregator]:
    # Unhandled errors become a 500 response, as they would over the network.
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    with patch.object(config, "PRIMARY_PROVIDER", primary):
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=transport, base_url="http://aggregator") as client:
                yield Aggregator(app, client)


@pytest.fixture
async def aggregator() -> AsyncIterator[Aggregator]:
    async with running() as app:
        yield app


class MockB:
    """The real mock provider app, polled by the real poller, stepped by hand."""

    def __init__(self, aggregator: Aggregator) -> None:
        self.store = aggregator.store
        self.mock = provider_b.create_app()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.mock), base_url="http://provider-b"
        )

    async def poll(self, step: str | None = None) -> dict[str, bool]:
        if step is not None:
            self.mock.state.timeline.go_to(step)
        return {
            resource: await poll_once(self.client, self.store, "b-match-1001", resource)
            for resource in ("score", "commentary")
        }

    async def run(self) -> None:
        await run_poller(self.client, self.store)


@pytest.fixture
async def polled() -> AsyncIterator[tuple[Aggregator, MockB]]:
    """An aggregator whose primary is Provider B, so the client API shows polled data."""
    async with running("provider-b") as app:
        mock = MockB(app)
        async with mock.client:
            yield app, mock


@pytest.fixture
def poll_with(aggregator: Aggregator) -> Callable:
    """Poll a fake Provider B that answers with whatever the given handler returns."""

    async def poll(handler: Callable, resource: str) -> bool:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="http://provider-b") as client:
            return await poll_once(client, aggregator.store, "b-match-1001", resource)

    return poll
