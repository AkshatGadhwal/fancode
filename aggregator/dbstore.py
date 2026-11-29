"""

- All database operations. 
- Ordering and duplicate rules handled in SQL
- Handles for concurrent requests
- Application Lock free architecture

"""

from pathlib import Path

import asyncpg

from aggregator.domain import ApplyResult, ProviderUpdate, UnknownMatch

_SCHEMA = (Path(__file__).parent / "schema.sql").read_text()
_STARTUP_LOCK = 1001  # any fixed number; only one process may create the tables at a time
_TIMEOUT_SECONDS = 5  # for connecting and for each query

_UPSERT_MATCH = """
    INSERT INTO matches (match_id, primary_provider) VALUES ($1, $2)
    ON CONFLICT (match_id) DO UPDATE SET primary_provider = excluded.primary_provider
"""

# The foreign keys reject moving a mapping that already has data stored under it.
_UPSERT_MAPPING = """
    INSERT INTO match_providers (provider, provider_match_id, match_id) VALUES ($1, $2, $3)
    ON CONFLICT (provider, provider_match_id) DO UPDATE SET match_id = excluded.match_id
"""

_SELECT_MATCH_ID = """
    SELECT match_id FROM match_providers WHERE provider = $1 AND provider_match_id = $2
"""

# No row comes back if this delivery was already processed.
_CLAIM_DELIVERY = """
    INSERT INTO processed_deliveries (provider, delivery_id) VALUES ($1, $2)
    ON CONFLICT DO NOTHING
    RETURNING true
"""

_UPSERT_SNAPSHOT = """
    INSERT INTO snapshots (match_id, provider, sequence, revision, status,
                           innings, runs, wickets, overs, source_time)
    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
    ON CONFLICT (match_id, provider) DO UPDATE SET
        sequence    = excluded.sequence,
        revision    = excluded.revision,
        status      = excluded.status,
        innings     = excluded.innings,
        runs        = excluded.runs,
        wickets     = excluded.wickets,
        overs       = excluded.overs,
        source_time = excluded.source_time,
        updated_at  = now()
    WHERE (excluded.sequence, excluded.revision) > (snapshots.sequence, snapshots.revision)
    RETURNING true
"""

_UPSERT_BALLS = """
    INSERT INTO commentary (match_id, provider, ball_id, sequence, revision,
                            innings, over_no, ball_no, text, source_time)
    SELECT $1, $2, item.*
    FROM unnest($3::text[], $4::bigint[], $5::int[], $6::int[], $7::int[], $8::int[],
                $9::text[], $10::timestamptz[]) AS item
    ON CONFLICT (match_id, provider, ball_id) DO UPDATE SET
        sequence    = excluded.sequence,
        revision    = excluded.revision,
        innings     = excluded.innings,
        over_no     = excluded.over_no,
        ball_no     = excluded.ball_no,
        text        = excluded.text,
        source_time = excluded.source_time,
        updated_at  = now()
    WHERE excluded.revision > commentary.revision
    RETURNING ball_id
"""

_SELECT_MATCHES = """
    SELECT m.match_id, m.primary_provider, s.sequence, s.revision, s.status, s.innings,
           s.runs, s.wickets, s.overs, s.source_time, s.updated_at
    FROM matches m
    LEFT JOIN snapshots s ON s.match_id = m.match_id AND s.provider = m.primary_provider
    WHERE $1::text IS NULL OR m.match_id = $1
    ORDER BY m.match_id
"""

_SELECT_COMMENTARY = """
    SELECT ball_id, sequence, revision, innings, over_no, ball_no, text, source_time
    FROM commentary
    WHERE match_id = $1 AND provider = $2
    ORDER BY sequence, ball_id COLLATE "C"
"""

_SELECT_PROVIDERS = """
    SELECT p.provider, p.provider_match_id, s.sequence, s.revision, s.status, s.innings,
           s.runs, s.wickets, s.overs, s.source_time, s.updated_at
    FROM match_providers p
    LEFT JOIN snapshots s ON s.match_id = p.match_id AND s.provider = p.provider
    WHERE p.match_id = $1
    ORDER BY p.provider
"""


class DatabaseStore:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    @classmethod
    async def connect(cls, database_url: str) -> "DatabaseStore":
        pool = await asyncpg.create_pool(
            database_url, min_size=1, timeout=_TIMEOUT_SECONDS, command_timeout=_TIMEOUT_SECONDS
        )
        return cls(pool)

    async def close(self) -> None:
        await self._pool.close()

    async def ping(self) -> None:
        await self._pool.execute("SELECT 1")

    async def prepare_db(self, matches: list[dict], primary_provider: str) -> None:
        """Create tables and record the configured matches. Safe to run on every start."""
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", _STARTUP_LOCK)
            await conn.execute(_SCHEMA)
            for match in matches:
                await conn.execute(_UPSERT_MATCH, match["matchId"], primary_provider)
                for provider, provider_match_id in match["providers"].items():
                    await conn.execute(
                        _UPSERT_MAPPING, provider, provider_match_id, match["matchId"]
                    )

    # ---- writes ----

    async def apply_provider_update(self, update: ProviderUpdate) -> ApplyResult:
        """Apply one provider message atomically"""
        # Every writer takes locks in the same order (delivery, snapshot, balls by id), so
        # concurrent writers cannot deadlock.
        async with self._pool.acquire() as conn, conn.transaction():
            match_id = await conn.fetchval(
                _SELECT_MATCH_ID, update.provider, update.provider_match_id
            )
            if match_id is None:
                raise UnknownMatch(f"{update.provider}/{update.provider_match_id}")

            if update.delivery_id is not None:
                # A concurrent copy waits here until the first one commits or rolls back.
                claimed = await conn.fetchval(_CLAIM_DELIVERY, update.provider, update.delivery_id)
                if not claimed:
                    return ApplyResult(duplicate=True, snapshot_applied=False, balls_applied=0)

            snapshot_applied = None
            if s := update.snapshot:
                snapshot_applied = await conn.fetchval(
                    _UPSERT_SNAPSHOT, match_id, update.provider, s.sequence, s.revision, s.status,
                    s.innings, s.runs, s.wickets, s.overs, s.source_time,
                )  # fmt: skip

            balls_applied = []
            if update.balls:
                # One statement may not touch a row twice, so keep the newest revision per ball.
                # Reversing first makes the earliest one win when revisions are equal.
                ordered = sorted(reversed(update.balls), key=lambda b: (b.ball_id, b.revision))
                balls = list({b.ball_id: b for b in ordered}.values())
                balls_applied = await conn.fetch(
                    _UPSERT_BALLS, match_id, update.provider,
                    [b.ball_id for b in balls], [b.sequence for b in balls],
                    [b.revision for b in balls], [b.innings for b in balls],
                    [b.over for b in balls], [b.ball for b in balls],
                    [b.text for b in balls], [b.source_time for b in balls],
                )  # fmt: skip
        return ApplyResult(False, bool(snapshot_applied), len(balls_applied))

    # ---- reads ----

    async def get_matches(self) -> list[asyncpg.Record]:
        return await self._pool.fetch(_SELECT_MATCHES, None)

    async def get_match(self, match_id: str) -> asyncpg.Record:
        if "\x00" in match_id:  # Postgres would reject the query itself
            raise UnknownMatch("invalid match id")
        row = await self._pool.fetchrow(_SELECT_MATCHES, match_id)
        if row is None:
            raise UnknownMatch(match_id)
        return row

    async def get_commentary(self, match_id: str, provider: str) -> list[asyncpg.Record]:
        return await self._pool.fetch(_SELECT_COMMENTARY, match_id, provider)

    async def get_providers(self, match_id: str) -> list[asyncpg.Record]:
        return await self._pool.fetch(_SELECT_PROVIDERS, match_id)
