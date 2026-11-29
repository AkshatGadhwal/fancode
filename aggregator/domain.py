"""
The common internal model. 
Used to normalize provider payloads.
"""

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Snapshot:
    sequence: int
    revision: int
    status: str
    innings: int
    runs: int
    wickets: int
    overs: str
    source_time: datetime | None


@dataclass(frozen=True)
class Ball:
    ball_id: str
    sequence: int
    revision: int
    innings: int
    over: int
    ball: int
    text: str
    source_time: datetime | None


@dataclass(frozen=True)
class ProviderUpdate:
    """One message from a provider: a webhook event or one poll response."""

    provider: str
    provider_match_id: str
    delivery_id: str | None  # push only; a poll response has no message identity
    snapshot: Snapshot | None
    balls: tuple[Ball, ...]


@dataclass(frozen=True)
class ApplyResult:
    duplicate: bool
    snapshot_applied: bool
    balls_applied: int


class UnknownMatch(Exception):
    pass
