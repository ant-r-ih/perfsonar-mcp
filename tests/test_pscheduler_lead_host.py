"""Regression tests: which pScheduler leads a test scheduled without a source.

Since 1ff1478 a test without a source was POSTed to the destination's
pScheduler, with no source in the spec, so the destination measured itself:
an rtt to a remote host ran ``ping ... 127.0.0.2`` on that host (RTT
0.02 ms). The test must be led by the configured base host and aimed at dest.

These tests use only the API that existed before the fix, so they can be run
against the old code to show the failure.
"""

import json

import httpx
import pytest

from perfsonar_mcp import pscheduler
from perfsonar_mcp.pscheduler import PSchedulerClient

BASE_HOST = "base.example"
DEST_HOST = "dest.example"
BASE = f"https://{BASE_HOST}/pscheduler"


@pytest.fixture
def posts(monkeypatch) -> list[httpx.Request]:
    """Record task POSTs; answer like pScheduler (task URL, one run)."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if request.method == "POST":
            seen.append(request)
            return httpx.Response(200, json=f"https://{host}/pscheduler/tasks/t1")
        if request.url.path.endswith("/runs"):
            return httpx.Response(200, json=[f"https://{host}/pscheduler/tasks/t1/runs/r1"])
        return httpx.Response(404)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        pscheduler.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler)),
    )
    return seen


# dest is allowed too, so the old code would not refuse it before posting
CALLS = {
    "rtt": lambda c: c.schedule_rtt_test(DEST_HOST),
    "throughput": lambda c: c.schedule_throughput_test(None, DEST_HOST),
    "latency": lambda c: c.schedule_latency_test(None, DEST_HOST),
}


@pytest.mark.parametrize("test_type", sorted(CALLS))
@pytest.mark.asyncio
async def test_without_source_the_base_host_leads(posts, test_type) -> None:
    client = PSchedulerClient(BASE, allowed_hosts={DEST_HOST})
    await CALLS[test_type](client)

    assert len(posts) == 1
    post = posts[0]
    test = json.loads(post.content)["test"]
    assert test["type"] == test_type
    assert test["spec"]["dest"] == DEST_HOST
    # The host that receives the task runs it. If that were dest, with no
    # source in the spec, dest would measure itself.
    assert post.url.host == BASE_HOST, (
        f"{test_type} task was submitted to {post.url.host}, so it would run there; "
        f"with dest={DEST_HOST} and no source that is a self-measurement"
    )
