"""

Mock Provider B: polling endpoints over a fixed list of steps.

What it returns depends only on the current step, never on time or on how often it is polled.
Steps move with POST /control/advance, or by themselves if MOCK_B_AUTO_ADVANCE_SECONDS is above 0.
Its sequence numbers deliberately differ from Provider A's.
"""

import asyncio
import contextlib
import os
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, HTTPException

MATCH_ID = "b-match-1001"
Item = dict[str, Any]


@dataclass(frozen=True)
class Step:
    name: str
    score: Item | None  # None: the endpoint returns 503
    commentary: list[Item] | None  # None: the endpoint returns 503


def _score(
    sequence: int, revision: int, score: str, overs: str, as_of: str,
    status: str = "live", innings: int = 1,
) -> Item:  # fmt: skip
    runs, wickets = score.split("/")
    return {
        "sequence": sequence, "revision": revision, "status": status, "innings": innings,
        "runs": int(runs), "wickets": int(wickets), "overs": overs,
        "asOf": f"2026-10-22T{as_of}.000Z",
    }  # fmt: skip


def _ball(at: str, sequence: int, text: str, time: str, revision: int = 1) -> Item:
    over, number = at.split(".")
    return {
        "ballId": f"inn1-{at}", "sequence": sequence, "revision": revision, "innings": 1,
        "over": int(over), "ball": int(number), "text": text,
        "occurredAt": f"2026-10-22T{time}.000Z",
    }  # fmt: skip


_B1 = _ball("0.4", 71, "Short and wide, cut away for four.", "14:00:40")
_B2 = _ball("0.5", 72, "Edged and taken at slip.", "14:00:50")
_B3 = _ball("1.0", 74, "Clipped off the pads for four.", "14:01:00")  # 73 is missing on purpose
_B4 = _ball("1.1", 75, "Launched over midwicket for six.", "14:01:10")
_B2_FIXED = _ball("0.5", 72, "Edged and taken at second slip.", "14:00:50", revision=2)

STEPS = [
    Step("scheduled", _score(14, 1, "0/0", "0.0", "13:59:00", status="scheduled"), []),
    Step("first ball", _score(15, 1, "4/0", "0.4", "14:00:40"), [_B1]),
    Step("unchanged", _score(15, 1, "4/0", "0.4", "14:00:40"), [_B1]),
    Step("newer score", _score(16, 1, "4/1", "0.5", "14:00:50"), [_B1]),
    Step("new commentary", _score(16, 1, "4/1", "0.5", "14:00:50"), [_B1, _B2]),
    Step("both fail", None, None),
    Step("recovered", _score(18, 1, "14/1", "1.1", "14:01:10"), [_B1, _B2, _B3]),
    Step("score fails", None, [_B1, _B2, _B3, _B4]),
    # Old tuple and old list, but the newest timestamp of the whole timeline.
    Step("stale", _score(16, 1, "4/1", "0.5", "23:59:59"), [_B1, _B2]),
    Step("correction", _score(18, 1, "14/1", "1.1", "14:01:10"), [_B1, _B2_FIXED, _B3, _B4]),
    Step("score correction", _score(18, 2, "13/1", "1.1", "14:01:11"), [_B1, _B2_FIXED, _B3, _B4]),
    Step(
        "completed",
        _score(20, 1, "28/2", "3.0", "14:30:00", status="completed"),
        [_B1, _B2_FIXED, _B3, _B4],
    ),
]


class Timeline:
    def __init__(self) -> None:
        self.index = 0

    @property
    def step(self) -> Step:
        return STEPS[self.index]

    def advance(self) -> None:
        self.index = min(self.index + 1, len(STEPS) - 1)

    def go_to(self, name: str) -> None:
        self.index = [step.name for step in STEPS].index(name)


def create_app(auto_advance_seconds: float = 0) -> FastAPI:
    timeline = Timeline()

    async def auto_advance() -> None:
        while True:
            await asyncio.sleep(auto_advance_seconds)
            timeline.advance()

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI):
        task = asyncio.create_task(auto_advance()) if auto_advance_seconds > 0 else None
        yield
        if task:
            task.cancel()

    app = FastAPI(title="Mock Provider B", lifespan=lifespan)
    app.state.timeline = timeline
    requests = {"score": 0, "commentary": 0}

    def respond(match_id: str, key: str, value: Any) -> Item:
        if match_id != MATCH_ID:
            raise HTTPException(404, "unknown match")
        if value is None:
            raise HTTPException(503, "temporarily unavailable")
        return {"provider": "provider-b", "providerMatchId": MATCH_ID, key: value}

    @app.get("/provider/matches/{match_id}/score")
    async def score(match_id: str) -> Item:
        requests["score"] += 1
        return respond(match_id, "snapshot", timeline.step.score)

    @app.get("/provider/matches/{match_id}/commentary")
    async def commentary(match_id: str) -> Item:
        requests["commentary"] += 1
        return respond(match_id, "items", timeline.step.commentary)

    def position() -> Item:
        return {
            "index": timeline.index, "lastIndex": len(STEPS) - 1, "step": timeline.step.name,
            "requests": requests,
        }  # fmt: skip

    @app.get("/control")
    async def control() -> Item:
        return position()

    @app.post("/control/advance")
    async def advance() -> Item:
        timeline.advance()
        return position()

    @app.post("/control/reset")
    async def reset() -> Item:
        timeline.index = 0
        return position()

    return app


def app_from_env() -> FastAPI:
    return create_app(float(os.environ.get("MOCK_B_AUTO_ADVANCE_SECONDS", "5")))
