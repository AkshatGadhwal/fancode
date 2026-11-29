"""Restarts of a real aggregator process: SIGKILL, so nothing gets a chance to flush on exit."""

import socket
import subprocess
import sys
import time
from contextlib import contextmanager

import httpx

from mocks.provider_a import WORKED_EXAMPLE, event, snapshot

from tests.conftest import MATCH


@contextmanager
def process():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "aggregator.app:app",
         "--port", str(port), "--log-level", "warning"],
    )  # fmt: skip
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}") as client:
            deadline = time.monotonic() + 20
            while True:
                try:
                    if client.get("/healthz").status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                assert server.poll() is None and time.monotonic() < deadline, "did not start"
                time.sleep(0.1)
            yield client
    finally:
        server.kill()
        server.wait()


def read(client: httpx.Client) -> list:
    paths = ("/matches", f"/matches/{MATCH}", f"/matches/{MATCH}/score",
             f"/matches/{MATCH}/commentary")  # fmt: skip
    return [client.get(path).json() for path in paths]


def test_restart_keeps_score_status_commentary_and_rules():
    with process() as client:
        for body in WORKED_EXAMPLE:
            assert client.post("/webhooks/provider-a", json=body).status_code == 200
        before = read(client)
        assert before[2]["runs"] == 10 and len(before[3]["items"]) == 4

    with process() as client:
        assert read(client) == before
        # The rules survive too: a duplicate and an old snapshot still change nothing.
        replay = client.post("/webhooks/provider-a", json=WORKED_EXAMPLE[0])
        assert replay.json()["result"] == "duplicate"
        client.post("/webhooks/provider-a", json=event("d99", snapshot(3, 9, "1/1", "0.1")))
        assert read(client) == before
        client.post("/webhooks/provider-a", json=event("d100", snapshot(5, 1, "11/1", "1.2")))
        assert read(client)[2]["runs"] == 11
