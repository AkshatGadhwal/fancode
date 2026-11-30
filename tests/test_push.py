import asyncio
import itertools
import json

import httpx
import pytest

from mocks import provider_a
from mocks.provider_a import SCENARIOS, WORKED_EXAMPLE, ball, deliver, event, play, snapshot

from tests.conftest import MATCH, Aggregator


async def test_ordered_ingestion(aggregator: Aggregator):
    for body in SCENARIOS["ordered"]:
        response = await aggregator.push(body)
        assert response.status_code == 200
        assert response.json() == {
            "result": "processed", "snapshotApplied": True, "commentaryApplied": True,
        }  # fmt: skip
    assert await aggregator.score_text() == "15/1"
    assert await aggregator.ball_ids() == ["b10", "b11", "b12"]


async def test_worked_example_step_by_step(aggregator: Aggregator):
    expected = [
        ("4/0", ["b1"]),
        ("4/1", ["b1", "b2"]),
        ("4/1", ["b1", "b2"]),
        ("10/1", ["b1", "b2", "b4"]),
        ("10/1", ["b1", "b2", "b3", "b4"]),
        ("10/1", ["b1", "b2", "b3", "b4"]),
    ]
    for body, (score, balls) in zip(WORKED_EXAMPLE, expected, strict=True):
        assert (await aggregator.push(body)).status_code == 200
        assert await aggregator.score_text() == score
        assert await aggregator.ball_ids() == balls
    b2 = (await aggregator.commentary())[1]
    assert (b2["revision"], b2["text"]) == (2, "out, review stays out")


async def test_duplicate_delivery_leaves_state_unchanged(aggregator: Aggregator):
    body = SCENARIOS["duplicate"][0]
    assert (await aggregator.push(body)).json()["result"] == "processed"
    before = await aggregator.state()
    response = await aggregator.push(body)
    assert response.status_code == 200
    assert response.json()["result"] == "duplicate"
    assert await aggregator.state() == before
    assert len(await aggregator.rows("processed_deliveries")) == 1


async def test_reused_delivery_id_with_newer_content_is_ignored(aggregator: Aggregator):
    await aggregator.push(event("d1", snapshot(1, 1, "4/0", "0.4"), ball("b1", 1, "0.4", "four")))
    before = await aggregator.state()
    response = await aggregator.push(
        event("d1", snapshot(9, 9, "99/9", "9.9"), ball("b1", 1, "0.4", "changed", revision=9))
    )
    assert response.json()["result"] == "duplicate"
    assert await aggregator.state() == before


async def test_older_snapshot_after_newer_still_stores_the_late_ball(aggregator: Aggregator):
    for body in SCENARIOS["delayed-snapshot"]:
        response = await aggregator.push(body)
    assert response.json() == {
        "result": "processed", "snapshotApplied": False, "commentaryApplied": True,
    }  # fmt: skip
    assert await aggregator.score_text() == "23/1"
    assert await aggregator.ball_ids() == ["b40", "b41"]


async def test_score_is_served_while_a_ball_is_missing(aggregator: Aggregator):
    for body in SCENARIOS["out-of-order"][:2]:
        await aggregator.push(body)
    assert await aggregator.ball_ids() == ["b30", "b32"]
    await aggregator.push(SCENARIOS["out-of-order"][2])
    assert await aggregator.ball_ids() == ["b30", "b31", "b32"]


async def test_commentary_correction(aggregator: Aggregator):
    for body in SCENARIOS["correction"]:
        await aggregator.push(body)
    [item] = await aggregator.commentary()
    assert item["revision"] == 2
    assert item["text"] == "FOUR over long-on, one bounce"
    assert await aggregator.score_text() == "27/1"  # (50, 2) beats (50, 1)


async def test_correction_arriving_before_the_original(aggregator: Aggregator):
    await aggregator.push(event("d2", None, ball("b1", 1, "0.1", "corrected", revision=2)))
    await aggregator.push(event("d1", None, ball("b1", 1, "0.1", "original", revision=1)))
    [item] = await aggregator.commentary()
    assert item["text"] == "corrected"


async def test_equal_revision_keeps_the_stored_text(aggregator: Aggregator):
    await aggregator.push(event("d1", None, ball("b1", 1, "0.1", "first")))
    await aggregator.push(event("d2", None, ball("b1", 1, "0.1", "second")))
    [item] = await aggregator.commentary()
    assert item["text"] == "first"


@pytest.mark.parametrize(
    ("stored", "incoming", "applies"),
    [
        ((4, 9), (5, 1), True),
        ((4, 1), (4, 2), True),
        ((4, 1), (4, 1), False),
        ((4, 2), (4, 1), False),
        ((5, 1), (4, 9), False),
        ((9, 1), (10, 1), True),  # numbers, not text
    ],
)
async def test_snapshot_comparison(aggregator: Aggregator, stored, incoming, applies):
    await aggregator.push(event("d1", snapshot(*stored, "1/0", "0.1")))
    await aggregator.push(event("d2", snapshot(*incoming, "2/0", "0.2")))
    assert await aggregator.score_text() == ("2/0" if applies else "1/0")


async def test_newer_timestamp_does_not_make_a_snapshot_newer(aggregator: Aggregator):
    await aggregator.push(event("d1", snapshot(5, 1, "50/0", "5.0")))
    late = event("d2", snapshot(4, 1, "40/0", "4.0")) | {"occurredAt": "2099-01-01T00:00:00Z"}
    await aggregator.push(late)
    assert await aggregator.score_text() == "50/0"


async def test_snapshot_only_and_commentary_only(aggregator: Aggregator):
    await aggregator.push(event("d1", None, ball("b1", 1, "0.1", "dot")))
    score = await aggregator.score()
    assert (score["status"], score["runs"]) == ("scheduled", None)
    await aggregator.push(event("d2", snapshot(1, 1, "0/0", "0.1", status="innings_break")))
    assert (await aggregator.score())["status"] == "innings_break"
    assert await aggregator.ball_ids() == ["b1"]


async def test_failure_part_way_stores_nothing_and_the_retry_succeeds(aggregator: Aggregator):
    body = event("d1", snapshot(1, 1, "4/0", "0.4"), ball("b1", 1, "0.4", "four"))

    # Postgres itself rejects the last write, after the claim and the snapshot have succeeded.
    pool = aggregator.store._pool
    await pool.execute("ALTER TABLE commentary ADD CONSTRAINT broken CHECK (false)")
    assert (await aggregator.push(body)).status_code == 503
    await pool.execute("ALTER TABLE commentary DROP CONSTRAINT broken")
    assert await aggregator.rows("processed_deliveries") == []
    assert await aggregator.state() == {"snapshots": [], "commentary": []}

    assert (await aggregator.push(body)).json()["result"] == "processed"
    assert await aggregator.score_text() == "4/0"
    assert await aggregator.ball_ids() == ["b1"]


async def test_concurrent_copies_of_one_delivery(aggregator: Aggregator):
    body = event("d1", snapshot(1, 1, "4/0", "0.4"), ball("b1", 1, "0.4", "four"))
    responses = await asyncio.gather(*(aggregator.push(body) for _ in range(30)))
    results = [response.json()["result"] for response in responses]
    assert results.count("processed") == 1
    assert results.count("duplicate") == 29


async def test_concurrent_updates_end_at_the_newest(aggregator: Aggregator):
    tuples = list(itertools.product(range(1, 11), range(1, 4)))  # sequence, revision
    events = [
        event(
            f"d{sequence * 10 + revision}",
            snapshot(sequence, revision, f"{sequence}/{revision}", "1.0"),
            ball(f"b{sequence}", sequence, "1.0", f"rev {revision}", revision),
        )
        for sequence, revision in tuples
    ]
    events = [events[i * 7 % len(events)] for i in range(len(events))]  # fixed shuffle
    responses = await asyncio.gather(*(aggregator.push(body) for body in events))
    assert {response.status_code for response in responses} == {200}
    assert await aggregator.score_text() == "10/3"
    items = await aggregator.commentary()
    assert [item["sequence"] for item in items] == list(range(1, 11))
    assert {item["text"] for item in items} == {"rev 3"}


async def test_every_arrival_order_gives_the_same_result(aggregator: Aggregator):
    parts = [
        (snapshot(1, 1, "1/0", "0.1"), ball("b1", 1, "0.1", "one")),
        (snapshot(2, 1, "2/0", "0.2"), ball("b2", 2, "0.2", "two")),
        (snapshot(2, 2, "3/0", "0.2"), ball("b1", 1, "0.1", "one fixed", revision=2)),
        (snapshot(3, 1, "7/0", "0.3"), None),
    ]
    results = set()
    for run, order in enumerate(itertools.permutations(range(len(parts)))):
        await aggregator.store._pool.execute("TRUNCATE snapshots, commentary, processed_deliveries")
        for index in order:
            await aggregator.push(event(f"d{run * 10 + index}", *parts[index]))
        texts = tuple(item["text"] for item in await aggregator.commentary())
        results.add((await aggregator.score_text(), texts))
    assert results == {("7/0", ("one fixed", "two"))}


async def test_unknown_match_is_rejected_and_not_claimed(aggregator: Aggregator):
    body = event("d1", snapshot(1, 1, "4/0", "0.4"))
    assert (await aggregator.push(body | {"providerMatchId": "nope"})).status_code == 404
    assert (await aggregator.push(body)).json()["result"] == "processed"


def _with(path: str, value) -> dict:
    body = event("d1", snapshot(1, 1, "4/0", "0.4"), ball("b1", 1, "0.4", "four"))
    body = json.loads(json.dumps(body))
    target = body
    *parents, last = path.split(".")
    for key in parents:
        target = target[key]
    target[last] = value
    return body


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("provider", "provider-b"),
        ("deliveryId", ""),
        ("deliveryId", "x" * 201),
        ("deliveryId", None),
        ("occurredAt", "yesterday"),
        ("occurredAt", "0001-01-01T00:00:00+23:00"),
        ("snapshot.sequence", "1"),
        ("snapshot.sequence", True),
        ("snapshot.sequence", 2**63),
        ("snapshot.revision", 0),
        ("snapshot.runs", 2**31),
        ("snapshot.status", "paused"),
        ("commentary.revision", 1.5),
        ("commentary.ballId", "x" * 201),
        ("commentary.text", "null \x00 character"),
    ],
)
async def test_malformed_events_are_rejected_and_not_claimed(aggregator: Aggregator, path, value):
    assert (await aggregator.push(_with(path, value))).status_code == 422
    assert await aggregator.rows("processed_deliveries") == []


@pytest.mark.parametrize(
    "raw",
    [b"{", b"[]", b"\xff\xfe", b'{"provider": NaN}', b'{"provider": "\\ud800"}',
     json.dumps(event("d1")).encode()],
)  # fmt: skip
async def test_bodies_that_are_not_events_are_client_errors(aggregator: Aggregator, raw):
    response = await aggregator.client.post(
        "/webhooks/provider-a", content=raw, headers={"content-type": "application/json"}
    )
    assert 400 <= response.status_code < 500


async def test_unusual_text_is_stored_as_given(aggregator: Aggregator):
    text = "  “छक्का!” 🏏\n\tit's <b>'); DROP TABLE commentary;--  "
    await aggregator.push(event("d1", None, ball("b1", 1, "0.1", text)))
    [item] = await aggregator.commentary()
    assert item["text"] == text


async def test_generator_plays_the_default_match(aggregator: Aggregator):
    assert await play(aggregator.client, "/webhooks/provider-a", SCENARIOS["default"])
    score = await aggregator.score()
    assert (score["status"], score["innings"], score["overs"]) == ("completed", 2, "2.3")
    assert await aggregator.score_text() == "28/2"
    sequences = [item["sequence"] for item in await aggregator.commentary()]
    assert sequences == sorted(sequences) and len(sequences) == len(set(sequences))

    # Playing it again is entirely duplicates.
    before = await aggregator.state()
    assert await play(aggregator.client, "/webhooks/provider-a", SCENARIOS["default"])
    assert await aggregator.state() == before


async def test_generator_retries_with_the_same_delivery_id(aggregator: Aggregator):
    seen = []

    def flaky(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content)["deliveryId"])
        if len(seen) == 1:
            raise httpx.ReadTimeout("no answer")
        return httpx.Response(503 if len(seen) == 2 else 200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(flaky)) as client:
        response = await deliver(client, "http://x/", event("d7"), wait=0)
    assert response.status_code == 200
    assert seen == ["d7", "d7", "d7"]


async def test_unknown_match_in_read_api(aggregator: Aggregator):
    for path in ("/matches/nope", "/matches/nope/score", "/matches/nope/commentary",
                 "/debug/matches/nope", "/matches/%00"):  # fmt: skip
        assert (await aggregator.client.get(path)).status_code == 404


async def test_match_before_any_data(aggregator: Aggregator):
    expected = {"matchId": MATCH, "status": "scheduled", "score": None, "updatedAt": None}
    assert (await aggregator.client.get(f"/matches/{MATCH}")).json() == expected
    assert (await aggregator.client.get("/matches")).json() == {"matches": [expected]}
    assert await aggregator.commentary() == []


async def test_match_list_has_a_summary_score(aggregator: Aggregator):
    await aggregator.push(event("d1", snapshot(42, 1, "98/2", "12.4")))
    [match] = (await aggregator.client.get("/matches")).json()["matches"]
    assert match["status"] == "live"
    assert match["score"] == {
        "innings": 1, "runs": 98, "wickets": 2, "overs": "12.4", "display": "98/2",
    }  # fmt: skip


@pytest.mark.parametrize(
    ("keys", "sent"),
    [
        (["", "", ""], ["d10", "d11", "d12"]),
        (["", "q"], ["d10"]),
        (["", EOFError()], ["d10"]),
        (["", KeyboardInterrupt()], ["d10"]),
    ],
)
def test_step_mode_sends_one_event_per_enter(monkeypatch, keys, sent):
    seen, pressed = [], []

    async def fake_deliver(client, url, body):
        seen.append(body["deliveryId"])
        return httpx.Response(200)

    def press(prompt):
        # Nothing may be sent before its key press.
        assert len(seen) == len(pressed)
        key = keys[len(pressed)]
        pressed.append(key)
        if isinstance(key, BaseException):
            raise key
        return key

    monkeypatch.setattr(provider_a, "deliver", fake_deliver)
    monkeypatch.setattr("builtins.input", press)
    assert provider_a.step("http://x/", SCENARIOS["ordered"])
    assert seen == sent


def test_step_mode_reports_a_rejected_event(monkeypatch):
    async def reject(client, url, body):
        return httpx.Response(422)

    monkeypatch.setattr(provider_a, "deliver", reject)
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    assert not provider_a.step("http://x/", SCENARIOS["ordered"])
