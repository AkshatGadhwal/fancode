import asyncio
import os
import subprocess
import sys

import asyncpg
import httpx
import pytest

from aggregator.dbstore import DatabaseStore
from mocks.provider_a import SCENARIOS, ball, event, snapshot

from tests.conftest import DATABASE_URL, MATCH, Aggregator, MockB, config, running

OK = {"score": True, "commentary": True}


async def test_new_score_and_new_commentary(polled):
    app, mock = polled
    for step in ("scheduled", "first ball", "newer score", "new commentary"):
        assert await mock.poll(step) == OK
    assert await app.score_text() == "4/1"
    assert await app.ball_ids() == ["inn1-0.4", "inn1-0.5"]


async def test_repeated_identical_polls_change_nothing(polled):
    app, mock = polled
    await mock.poll("first ball")
    before = await app.state()
    for _ in range(5):
        assert await mock.poll("unchanged") == OK
    assert await app.state() == before  # includes updated_at: no row was rewritten
    assert len(await app.commentary()) == 1
    assert await app.rows("processed_deliveries") == []


async def test_stale_poll_loses_despite_a_newer_timestamp(polled):
    app, mock = polled
    await mock.poll("recovered")
    await mock.poll("score fails")
    before = await app.state()
    assert await mock.poll("stale") == OK
    assert await app.state() == before
    assert await app.score_text() == "14/1"
    assert len(await app.commentary()) == 4  # balls missing from the response are kept


async def test_provider_error_keeps_the_last_good_state(polled):
    app, mock = polled
    await mock.poll("new commentary")
    before = await app.state()
    assert await mock.poll("both fail") == {"score": False, "commentary": False}
    assert await app.state() == before
    assert await app.score_text() == "4/1"
    assert (await app.client.get(f"/matches/{MATCH}")).status_code == 200

    assert await mock.poll("recovered") == OK
    assert await app.score_text() == "14/1"


async def test_score_failure_does_not_block_commentary(polled):
    app, mock = polled
    await mock.poll("recovered")
    assert await mock.poll("score fails") == {"score": False, "commentary": True}
    assert await app.score_text() == "14/1"
    assert "inn1-1.1" in await app.ball_ids()


async def test_polled_corrections(polled):
    app, mock = polled
    for step in ("score fails", "recovered", "correction", "score correction"):
        await mock.poll(step)
    texts = {item["ballId"]: item["text"] for item in await app.commentary()}
    assert texts["inn1-0.5"] == "Edged and taken at second slip."
    assert await app.score_text() == "13/1"


async def test_overlapping_polls_agree(polled):
    app, mock = polled
    mock.mock.state.timeline.go_to("correction")
    results = await asyncio.gather(*(mock.poll() for _ in range(10)))
    assert all(result == OK for result in results)
    assert len(await app.commentary()) == 4


@pytest.mark.parametrize(
    "handler",
    [
        lambda _: httpx.Response(500),
        lambda _: httpx.Response(  # an error is an error even if its body looks valid
            503,
            json={"provider": "provider-b", "providerMatchId": "b-match-1001",
                  "snapshot": snapshot(99, 1, "99/9", "9.9")},
        ),
        lambda _: httpx.Response(302, headers={"location": "/elsewhere"}),
        lambda _: httpx.Response(200, text="<html>not json</html>"),
        lambda _: httpx.Response(200, json=[]),
        lambda _: httpx.Response(
            200,
            json={"provider": "provider-b", "providerMatchId": "another-match",
                  "snapshot": snapshot(99, 1, "99/9", "9.9")},
        ),
    ],
)  # fmt: skip
async def test_bad_responses_are_failures_not_crashes(aggregator: Aggregator, poll_with, handler):
    assert await poll_with(handler, "score") is False
    assert await aggregator.state() == {"snapshots": [], "commentary": []}


async def test_timeout_is_a_failure(poll_with):
    def handler(_):
        raise httpx.ReadTimeout("slow")

    assert await poll_with(handler, "commentary") is False


def _items(*items) -> httpx.Response:
    body = {"provider": "provider-b", "providerMatchId": "b-match-1001", "items": list(items)}
    return httpx.Response(200, json=body)


async def test_one_invalid_item_does_not_block_the_others(aggregator: Aggregator, poll_with):
    good, bad = ball("b1", 1, "0.1", "good"), ball("b2", 2, "0.2", "bad") | {"revision": 0}
    assert await poll_with(lambda _: _items(bad, "junk", good), "commentary")
    stored = (await aggregator.debug())["providers"]["provider-b"]["commentary"]
    assert [item["ballId"] for item in stored] == ["b1"]


async def test_same_ball_twice_in_one_response(aggregator: Aggregator, poll_with):
    response = _items(
        ball("b1", 1, "0.1", "corrected", revision=2),
        ball("b1", 1, "0.1", "original"),
        ball("b1", 1, "0.1", "ignored", revision=2),
    )
    assert await poll_with(lambda _: response, "commentary")
    [item] = (await aggregator.debug())["providers"]["provider-b"]["commentary"]
    assert item["text"] == "corrected"


async def test_background_loop_survives_errors(polled):
    app, mock = polled
    mock.mock.state.timeline.go_to("both fail")
    task = asyncio.create_task(mock.run())
    try:
        async with asyncio.timeout(10):
            while (await mock.client.get("/control")).json()["requests"]["score"] < 3:
                await asyncio.sleep(0.01)
            mock.mock.state.timeline.go_to("recovered")
            while (await app.score())["runs"] is None:
                await asyncio.sleep(0.01)
    finally:
        task.cancel()
    assert await app.score_text() == "14/1"


# ---- precedence ----


async def test_the_primary_decides_both_score_and_commentary():
    """Same ball id from both providers, and B's sequence is far higher. Neither may mix."""
    a = event("d1", snapshot(1, 1, "5/0", "0.4"), ball("inn1-0.4", 1, "0.4", "from A"))
    for primary, score, text in (
        ("provider-a", "5/0", "from A"),
        ("provider-b", "4/0", "Short and wide, cut away for four."),
    ):
        async with running(primary) as app:
            mock = MockB(app)
            async with mock.client:
                await app.push(a)
                await mock.poll("first ball")
            assert await app.score_text() == score
            assert [item["text"] for item in await app.commentary()] == [text]
            both = (await app.debug())["providers"]
            assert both["provider-a"]["snapshot"]["sequence"] == 1
            assert both["provider-b"]["snapshot"]["sequence"] == 15


async def test_no_fallback_to_the_secondary(aggregator: Aggregator):
    mock = MockB(aggregator)
    async with mock.client:
        await mock.poll("recovered")
    assert (await aggregator.score())["runs"] is None
    assert await aggregator.commentary() == []


# ---- startup ----


async def test_two_processes_can_start_together():
    stores = [await DatabaseStore.connect(DATABASE_URL) for _ in range(2)]
    try:
        await asyncio.gather(*(store.prepare_db(config.MATCHES, "provider-a") for store in stores))
    finally:
        for store in stores:
            await store.close()


async def test_mapping_with_stored_data_cannot_be_moved(aggregator: Aggregator):
    await aggregator.push(event("d1", snapshot(1, 1, "4/0", "0.4")))
    moved = {
        "matchId": "another",
        "providers": {"provider-a": "a-match-1001"},
    }
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await aggregator.store.prepare_db([moved], "provider-a")
    assert await aggregator.score_text() == "4/0"


def test_mistyped_primary_refuses_to_start():
    result = subprocess.run(
        [sys.executable, "-c", "import aggregator.config"],
        env=os.environ | {"PRIMARY_PROVIDER": "provider-c"}, capture_output=True, text=True,
    )  # fmt: skip
    assert result.returncode != 0
    assert "PRIMARY_PROVIDER must be" in result.stderr


def test_shipped_config_is_valid():
    [match] = config.MATCHES
    assert match["providers"] == {"provider-a": "a-match-1001", "provider-b": "b-match-1001"}


async def test_default_scenario_is_not_affected_by_polling(aggregator: Aggregator):
    mock = MockB(aggregator)
    async with mock.client:
        for body in SCENARIOS["worked-example"]:
            await asyncio.gather(aggregator.push(body), mock.poll("correction"))
    assert await aggregator.score_text() == "10/1"
    assert await aggregator.ball_ids() == ["b1", "b2", "b3", "b4"]
