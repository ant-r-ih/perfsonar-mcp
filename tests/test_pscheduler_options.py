"""Tests for the ipVersion and parallel options of the schedule tools."""

import json

import httpx
import pytest

from perfsonar_mcp import fastmcp_server, pscheduler
from perfsonar_mcp.pscheduler import PSchedulerClient
from perfsonar_mcp.types import MAX_PARALLEL_STREAMS

BASE = "https://lead.example/pscheduler"
SOURCE = "lead.example"
DEST = "dest.example"


@pytest.fixture
def posts(monkeypatch) -> list[dict]:
    """Record the bodies of task POSTs; answer with a task URL."""
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            bodies.append(json.loads(request.content))
            return httpx.Response(200, json=f"https://{request.url.host}/pscheduler/tasks/t1")
        return httpx.Response(404)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        pscheduler.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler)),
    )
    # dest is allowed so the RTT test (submitted to dest) is not refused
    monkeypatch.setattr(
        fastmcp_server, "pscheduler_client", PSchedulerClient(BASE, allowed_hosts={DEST})
    )
    return bodies


def spec(posts: list[dict]) -> dict:
    assert len(posts) == 1
    return posts[0]["test"]["spec"]


@pytest.mark.asyncio
async def test_throughput_ip_version_and_parallel_reach_the_spec(posts) -> None:
    await fastmcp_server.schedule_throughput_test(
        DEST, source=SOURCE, duration="PT10S", ipVersion=6, parallel=4
    )
    assert spec(posts) == {
        "source": SOURCE,
        "dest": DEST,
        "duration": "PT10S",
        "parallel": 4,
        "ip-version": 6,
    }


@pytest.mark.parametrize(
    ("call", "test_type"),
    [
        (lambda: fastmcp_server.schedule_latency_test(DEST, source=SOURCE, ipVersion=4), "latency"),
        (lambda: fastmcp_server.schedule_rtt_test(DEST, ipVersion=4), "rtt"),
    ],
)
@pytest.mark.asyncio
async def test_latency_and_rtt_take_ip_version(posts, call, test_type) -> None:
    await call()
    assert posts[0]["test"]["type"] == test_type
    assert spec(posts)["ip-version"] == 4


@pytest.mark.parametrize(
    "call",
    [
        lambda: fastmcp_server.schedule_throughput_test(DEST, source=SOURCE),
        lambda: fastmcp_server.schedule_latency_test(DEST, source=SOURCE),
        lambda: fastmcp_server.schedule_rtt_test(DEST),
    ],
)
@pytest.mark.asyncio
async def test_without_the_options_the_spec_is_unchanged(posts, call) -> None:
    await call()
    assert "ip-version" not in spec(posts)
    assert "parallel" not in spec(posts)


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.schedule_throughput_test(SOURCE, DEST, ip_version=5),
        lambda c: c.schedule_throughput_test(SOURCE, DEST, ip_version=0),
        lambda c: c.schedule_throughput_test(SOURCE, DEST, parallel=0),
        lambda c: c.schedule_throughput_test(SOURCE, DEST, parallel=MAX_PARALLEL_STREAMS + 1),
        lambda c: c.schedule_latency_test(SOURCE, DEST, ip_version=46),
        lambda c: c.schedule_rtt_test(DEST, ip_version=-6),
    ],
)
@pytest.mark.asyncio
async def test_bad_values_are_refused_before_posting(posts, call) -> None:
    with pytest.raises(ValueError):
        await call(fastmcp_server.pscheduler_client)
    assert posts == []


@pytest.mark.asyncio
async def test_tool_schemas_carry_the_limits() -> None:
    tools = {t.name: t for t in await fastmcp_server.mcp.list_tools()}
    for name in ("schedule_throughput_test", "schedule_latency_test", "schedule_rtt_test"):
        ip_version = json.dumps(tools[name].parameters["properties"]["ipVersion"])
        assert '"enum": [4, 6]' in ip_version, name
    parallel = json.dumps(tools["schedule_throughput_test"].parameters["properties"]["parallel"])
    assert '"minimum": 1' in parallel
    assert f'"maximum": {MAX_PARALLEL_STREAMS}' in parallel
