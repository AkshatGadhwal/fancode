"""

- validations & normalization
- Validation Rules so that app does not throw 5xx else the provider A (pusher) will retry

"""

import logging
from datetime import datetime, timezone
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, model_validator
from pydantic.alias_generators import to_camel

from aggregator.config import PROVIDER_A, PROVIDER_B
from aggregator.domain import Ball, ProviderUpdate, Snapshot

log = logging.getLogger(__name__)


def _no_null_character(value: str) -> str:
    if "\x00" in value:
        raise ValueError("must not contain a null character")  # Postgres text cannot hold one
    return value


def _to_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    try:
        return value.astimezone(timezone.utc)
    except OverflowError:
        raise ValueError("timestamp out of range") from None


Text = Annotated[str, AfterValidator(_no_null_character)]
Id = Annotated[Text, Field(min_length=1, max_length=200)]
Sequence = Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]
Positive = Annotated[int, Field(strict=True, ge=1, le=2**31 - 1)]
Count = Annotated[int, Field(strict=True, ge=0, le=2**31 - 1)]
Timestamp = Annotated[datetime, AfterValidator(_to_utc)]
Status = Literal["scheduled", "live", "innings_break", "completed", "abandoned"]

# Base class
class Payload(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, extra="ignore")

# Push
class SnapshotPayload(Payload):
    sequence: Sequence
    revision: Positive
    status: Status
    innings: Positive
    runs: Count
    wickets: Count
    overs: Text
    as_of: Timestamp | None = None  # Provider B only

    def to_domain(self, source_time: datetime | None) -> Snapshot:
        return Snapshot(
            self.sequence, self.revision, self.status, self.innings,
            self.runs, self.wickets, self.overs, source_time,
        )  # fmt: skip

# Push
class BallPayload(Payload):
    ball_id: Id
    sequence: Sequence
    revision: Positive
    innings: Positive
    over: Count
    ball: Count
    text: Text
    occurred_at: Timestamp | None = None  # Provider B only

    def to_domain(self, source_time: datetime | None) -> Ball:
        return Ball(
            self.ball_id, self.sequence, self.revision, self.innings,
            self.over, self.ball, self.text, source_time,
        )  # fmt: skip

# webhook validations and normalization to internal domain models
class PushEvent(Payload):
    """Provider A webhook body."""

    provider: Literal["provider-a"]
    delivery_id: Id
    occurred_at: Timestamp | None = None
    provider_match_id: Id
    snapshot: SnapshotPayload | None = None
    commentary: BallPayload | None = None

    @model_validator(mode="after")
    def _has_content(self) -> "PushEvent":
        if self.snapshot is None and self.commentary is None:
            raise ValueError("snapshot or commentary is required")
        return self

    def to_update(self) -> ProviderUpdate:
        return ProviderUpdate(
            provider=PROVIDER_A,
            provider_match_id=self.provider_match_id,
            delivery_id=self.delivery_id,
            snapshot=self.snapshot.to_domain(self.occurred_at) if self.snapshot else None,
            balls=(self.commentary.to_domain(self.occurred_at),) if self.commentary else (),
        )

# poll response
class _PollResponse(Payload):
    provider: Literal["provider-b"]
    provider_match_id: Id

    def _check_match(self, requested: str) -> None:
        if self.provider_match_id != requested:
            raise ValueError(f"asked for {requested!r}, got {self.provider_match_id!r}")

# polled score data
class ScoreResponse(_PollResponse):
    snapshot: SnapshotPayload | None = None

# polled commentary data
class CommentaryResponse(_PollResponse):
    items: list[Any]  # validated one by one, so one bad item does not block the rest

# for polled data
def normalize_update_from_score(body: Any, requested_match_id: str) -> ProviderUpdate:
    response = ScoreResponse.model_validate(body)
    response._check_match(requested_match_id)
    snapshot = response.snapshot.to_domain(response.snapshot.as_of) if response.snapshot else None
    return ProviderUpdate(PROVIDER_B, requested_match_id, None, snapshot, ())

# for polled data
def normalize_update_from_commentary(body: Any, requested_match_id: str) -> ProviderUpdate:
    response = CommentaryResponse.model_validate(body)
    response._check_match(requested_match_id)
    balls = []
    for index, item in enumerate(response.items):
        try:
            ball = BallPayload.model_validate(item)
        except ValidationError as error:
            log.warning("skipping invalid commentary item %d: %s", index, error.errors()[0]["msg"])
            continue
        balls.append(ball.to_domain(ball.occurred_at))
    return ProviderUpdate(PROVIDER_B, requested_match_id, None, None, tuple(balls))
