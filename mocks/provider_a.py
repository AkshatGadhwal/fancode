"""
Mock Provider A: POSTs a fixed script of webhook events to a configurable URL.

Nothing here is random. Each segment is a list of events in DELIVERY order, which is deliberately
not always sequence order.
"""

import argparse
import asyncio
import sys
from collections.abc import Callable
from typing import Any

import httpx

Event = dict[str, Any]


def snapshot(
    sequence: int, revision: int, score: str, overs: str, status: str = "live", innings: int = 1
) -> Event:
    runs, wickets = score.split("/")
    return {
        "sequence": sequence, "revision": revision, "status": status, "innings": innings,
        "runs": int(runs), "wickets": int(wickets), "overs": overs,
    }  # fmt: skip


def ball(ball_id: str, sequence: int, at: str, text: str, revision: int = 1, innings: int = 1) -> Event:
    over, number = at.split(".")
    return {
        "ballId": ball_id, "sequence": sequence, "revision": revision, "innings": innings,
        "over": int(over), "ball": int(number), "text": text,
    }  # fmt: skip


def event(delivery_id: str, snapshot: Event | None = None, commentary: Event | None = None) -> Event:
    number = int("".join(c for c in delivery_id if c.isdigit()))
    body: Event = {
        "provider": "provider-a",
        "deliveryId": delivery_id,
        "occurredAt": f"2026-10-22T14:{number // 60:02d}:{number % 60:02d}.000Z",
        "providerMatchId": "a-match-1001",
    }
    if snapshot:
        body["snapshot"] = snapshot
    if commentary:
        body["commentary"] = commentary
    return body


# The example from ASSIGNMENT.md, step by step.
WORKED_EXAMPLE = [
    event("d1", snapshot(1, 1, "4/0", "0.4"), ball("b1", 1, "0.4", "four")),
    event("d2", snapshot(2, 1, "4/1", "0.5"), ball("b2", 2, "0.5", "out")),
    event("d2", snapshot(2, 1, "4/1", "0.5"), ball("b2", 2, "0.5", "out")),
    event("d4", snapshot(4, 1, "10/1", "1.1"), ball("b4", 4, "1.1", "six")),
    event("d3", snapshot(3, 1, "8/1", "1.0"), ball("b3", 3, "1.0", "four more")),
    event("d5", snapshot(4, 1, "10/1", "1.1"), ball("b2", 2, "0.5", "out, review stays out", 2)),
]

ORDERED = [
    event("d10", snapshot(10, 1, "11/1", "1.2"), ball("b10", 10, "1.2", "single to cover")),
    event("d11", snapshot(11, 1, "11/1", "1.3"), ball("b11", 11, "1.3", "dot ball")),
    event("d12", snapshot(12, 1, "15/1", "1.4"), ball("b12", 12, "1.4", "driven for four")),
]

_REPEATED = event("d20", snapshot(20, 1, "16/1", "1.5"), ball("b20", 20, "1.5", "quick single"))
DUPLICATE = [_REPEATED, _REPEATED, _REPEATED]

# Ball 32 arrives before ball 31. Neither event carries a snapshot.
OUT_OF_ORDER = [
    event("d30", snapshot(30, 1, "17/1", "2.0"), ball("b30", 30, "2.0", "pushed for one")),
    event("d32", None, ball("b32", 32, "2.2", "beaten outside off")),
    event("d31", None, ball("b31", 31, "2.1", "left alone")),
]

# Snapshot 40 arrives after snapshot 41: the score must not go back, the ball must still appear.
DELAYED_SNAPSHOT = [
    event("d41", snapshot(41, 1, "23/1", "2.4"), ball("b41", 41, "2.4", "four through point")),
    event("d40", snapshot(40, 1, "19/1", "2.3"), ball("b40", 40, "2.3", "two to deep square")),
]

# A ball's text is corrected, then a score is corrected, then an old revision turns up late.
CORRECTION = [
    event("d50", snapshot(50, 1, "29/1", "2.5"), ball("b50", 50, "2.5", "SIX over long-on")),
    event("d51", None, ball("b50", 50, "2.5", "FOUR over long-on, one bounce", 2)),
    event("d52", snapshot(50, 2, "27/1", "2.5")),
    event("d53", snapshot(50, 1, "29/1", "2.5"), ball("b50", 50, "2.5", "SIX over long-on")),
]

# Snapshot-only status changes, through to the end of the match.
STATUS = [
    event("d60", snapshot(60, 1, "27/1", "3.0", status="innings_break")),
    event("d61", snapshot(61, 1, "0/0", "0.0", innings=2)),
    event("d62", snapshot(62, 1, "6/0", "0.1", innings=2), ball("i2-b1", 62, "0.1", "six first ball", innings=2)),
    event("d63", snapshot(63, 1, "28/2", "2.3", status="completed", innings=2)),
]  # fmt: skip

# Every segment's sequences follow the previous one's, so "default" is one continuous match.
SEGMENTS: dict[str, list[Event]] = {
    "worked-example": WORKED_EXAMPLE,
    "ordered": ORDERED,
    "duplicate": DUPLICATE,
    "out-of-order": OUT_OF_ORDER,
    "delayed-snapshot": DELAYED_SNAPSHOT,
    "correction": CORRECTION,
    "status": STATUS,
}
SCENARIOS = SEGMENTS | {"default": [e for events in SEGMENTS.values() for e in events]}


async def deliver(
    client: httpx.AsyncClient, url: str, body: Event, attempts: int = 6, wait: float = 0.5
) -> httpx.Response:
    """Send one event. Retry with the SAME deliveryId on 5xx, timeout or a dropped connection."""
    for attempt in range(1, attempts + 1):
        try:
            response = await client.post(url, json=body)
            if response.status_code < 500:
                return response
            problem = f"HTTP {response.status_code}"
        except httpx.TransportError as error:
            problem = type(error).__name__
        if attempt < attempts:
            print(f"  {body['deliveryId']}: {problem}, retrying in {wait:g}s", flush=True)
            await asyncio.sleep(wait)
            wait *= 2
    raise RuntimeError(f"{body['deliveryId']}: gave up after {attempts} attempts ({problem})")


async def play(
    client: httpx.AsyncClient,
    url: str,
    events: list[Event],
    delay: float = 0,
    report: Callable[[Event, httpx.Response], None] | None = None,
) -> bool:
    """Deliver events in order. Returns False if the aggregator rejected any of them."""
    accepted = True
    for index, body in enumerate(events):
        if index and delay:
            await asyncio.sleep(delay)
        response = await deliver(client, url, body)
        accepted = accepted and response.is_success
        if report:
            report(body, response)
    return accepted


def _describe(body: Event) -> str:
    parts = []
    if "snapshot" in body:
        s = body["snapshot"]
        parts.append(f"snapshot ({s['sequence']},{s['revision']}) {s['runs']}/{s['wickets']}")
    if "commentary" in body:
        c = body["commentary"]
        parts.append(f"ball {c['ballId']} rev {c['revision']}")
    return f"{body['deliveryId']:>4}  {', '.join(parts):<48}"


def _print(body: Event, response: httpx.Response) -> None:
    print(f"{_describe(body)} -> {response.status_code} {response.text}", flush=True)


async def _deliver_once(url: str, body: Event) -> httpx.Response:
    async with httpx.AsyncClient(timeout=10) as client:
        return await deliver(client, url, body)


def step(url: str, events: list[Event]) -> bool:
    """Like play(), but wait for Enter before each event. Returns False if any was rejected."""
    accepted = True
    print("Enter sends the next event, q quits.")
    for number, body in enumerate(events, 1):
        print(f"\n[{number}/{len(events)}] next: {_describe(body).strip()}")
        try:
            if input("> ").strip().lower() == "q":
                return accepted
        except (EOFError, KeyboardInterrupt):  # Ctrl-D, Ctrl-C
            print()
            return accepted
        response = asyncio.run(_deliver_once(url, body))
        accepted = accepted and response.is_success
        print(f"  -> {response.status_code} {response.text}", flush=True)
    print("\nAll events sent.")
    return accepted


async def _play_all(url: str, events: list[Event], delay: float) -> bool:
    async with httpx.AsyncClient(timeout=10) as client:
        return await play(client, url, events, delay, _print)


def _main() -> int:
    parser = argparse.ArgumentParser(description="Mock push provider")
    parser.add_argument("--url", required=True, help="webhook URL of the aggregator")
    parser.add_argument("--scenario", choices=SCENARIOS, default="default")
    parser.add_argument("--delay", type=float, default=0.5, help="seconds between events")
    parser.add_argument("--step", action="store_true", help="wait for Enter before each event (ignores --delay)")  # fmt: skip
    args = parser.parse_args()
    events = SCENARIOS[args.scenario]
    if args.step and not sys.stdin.isatty():
        parser.error("--step needs an interactive terminal")
    accepted = step(args.url, events) if args.step else asyncio.run(_play_all(args.url, events, args.delay))
    return 0 if accepted else 1


if __name__ == "__main__":
    sys.exit(_main())
