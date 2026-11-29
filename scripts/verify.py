"""End-to-end check against running containers. Use scripts/verify.sh, which supplies a clean stack."""

import asyncio
import sys
import time

import httpx

from mocks.provider_a import WORKED_EXAMPLE, deliver
from mocks.provider_b import STEPS

AGGREGATOR = "http://aggregator:8000"
PROVIDER_B = "http://provider-b:8001"
MATCH = "match-1001"

# (score, commentary) after each step of the worked example in ASSIGNMENT.md
PUSH_EXPECTED = [
    ("4/0", "b1"),
    ("4/1", "b1 b2"),
    ("4/1", "b1 b2"),
    ("10/1", "b1 b2 b4"),
    ("10/1", "b1 b2 b3 b4"),
    ("10/1", "b1 b2 b3 b4"),
]

# (score, number of balls) after polling each step of mock Provider B
POLL_EXPECTED = {
    "scheduled": ("0/0", 0),
    "first ball": ("4/0", 1),
    "unchanged": ("4/0", 1),
    "newer score": ("4/1", 1),
    "new commentary": ("4/1", 2),
    "both fail": ("4/1", 2),
    "recovered": ("14/1", 3),
    "score fails": ("14/1", 4),
    "stale": ("14/1", 4),
    "correction": ("14/1", 4),
    "score correction": ("13/1", 4),
    "completed": ("28/2", 4),
}

failures = 0


def check(name: str, actual: object, expected: object) -> None:
    global failures
    ok = actual == expected
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {name}: {actual}" + ("" if ok else f", expected {expected}"))


def get(client: httpx.Client, path: str) -> dict:
    response = client.get(f"{AGGREGATOR}{path}")
    response.raise_for_status()
    return response.json()


async def push(bodies: list[dict], after) -> None:
    async with httpx.AsyncClient(timeout=10) as client:
        for index, body in enumerate(bodies):
            response = await deliver(client, f"{AGGREGATOR}/webhooks/provider-a", body)
            after(index, body, response)


def verify_push(client: httpx.Client) -> None:
    print("Provider A: worked example")

    def after(index: int, body: dict, response: httpx.Response) -> None:
        score = get(client, f"/matches/{MATCH}/score")
        items = get(client, f"/matches/{MATCH}/commentary")["items"]
        actual = (f"{score['runs']}/{score['wickets']}", " ".join(i["ballId"] for i in items))
        check(f"step {index + 1} ({body['deliveryId']})", actual, PUSH_EXPECTED[index])

    asyncio.run(push(WORKED_EXAMPLE, after))
    items = get(client, f"/matches/{MATCH}/commentary")["items"]
    check("b2 text corrected", items[1]["text"], "out, review stays out")


def wait_for_polls(client: httpx.Client) -> dict:
    """Wait until both resources are requested twice more. The first of those polls began after
    now, and a second one only starts once the first has been stored."""

    def requests() -> dict[str, int]:
        return client.get(f"{PROVIDER_B}/control").json()["requests"]

    start = requests()
    deadline = time.monotonic() + 30
    while any(count < start[name] + 2 for name, count in requests().items()):
        if time.monotonic() > deadline:
            sys.exit("FAIL the aggregator stopped polling")
        time.sleep(0.1)
    return get(client, f"/debug/matches/{MATCH}")


def verify_poll(client: httpx.Client) -> None:
    print("Provider B: every mock step, polled by the running aggregator")
    client.post(f"{PROVIDER_B}/control/reset").raise_for_status()
    for step in STEPS:
        debug = wait_for_polls(client)
        provider = debug["providers"]["provider-b"]
        s = provider["snapshot"]
        actual = (f"{s['runs']}/{s['wickets']}", len(provider["commentary"]))
        check(step.name, actual, POLL_EXPECTED[step.name])
        client.post(f"{PROVIDER_B}/control/advance").raise_for_status()

    print("Precedence")
    score = get(client, f"/matches/{MATCH}/score")
    check("clients still see Provider A", (score["provider"], score["runs"]), ("provider-a", 10))


def main() -> int:
    with httpx.Client(timeout=10) as client:
        verify_push(client)
        verify_poll(client)
    print("FAILED" if failures else "All checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
