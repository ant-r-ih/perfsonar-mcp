"""Tests for the static allowlist of pScheduler hosts."""

import httpx
import pytest

from perfsonar_mcp import fastmcp_server, pscheduler
from perfsonar_mcp.pscheduler import PSchedulerClient, parse_allowed_hosts
from perfsonar_mcp.server import PerfSONARMCPServer

BASE = "https://base.example/pscheduler"
TASK_URL = "https://listed.example/pscheduler/tasks/task-1"


@pytest.fixture
def requests(monkeypatch) -> list[httpx.Request]:
    """Record every HTTP request made by any pScheduler client."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(200, json=f"https://{request.url.host}/pscheduler/tasks/task-1")
        if request.url.path.endswith("/runs"):
            return httpx.Response(200, json=[f"{TASK_URL}/runs/run-1"])
        return httpx.Response(
            200, json={"state": "finished", "result": {"succeeded": True, "result": {"v": 1}}}
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        pscheduler.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler)),
    )
    return seen


def test_parse_allowed_hosts_splits_trims_and_lowercases() -> None:
    assert parse_allowed_hosts(" A.example ,b.example,, ") == frozenset({"a.example", "b.example"})


@pytest.mark.parametrize("value", [None, "", " , "])
def test_parse_allowed_hosts_empty_means_no_extra_hosts(value) -> None:
    assert parse_allowed_hosts(value) == frozenset()


@pytest.mark.parametrize(
    "entry",
    ["https://a.example", "a.example:8443", "a.example/pscheduler", "user@a.example", "a b"],
)
def test_parse_allowed_hosts_rejects_non_hostnames(entry: str) -> None:
    with pytest.raises(ValueError, match="PSCHEDULER_ALLOWED_HOSTS"):
        parse_allowed_hosts(f"ok.example,{entry}")


@pytest.mark.asyncio
async def test_schedule_on_listed_host_posts_to_that_host(requests) -> None:
    client = PSchedulerClient(BASE, allowed_hosts={"listed.example"})
    result = await client.schedule_latency_test("Listed.Example", "dest.example")
    assert result.task == TASK_URL
    assert [str(r.url) for r in requests] == ["https://listed.example/pscheduler/tasks"]


@pytest.mark.asyncio
async def test_schedule_on_base_host_needs_no_allowlist(requests) -> None:
    client = PSchedulerClient(BASE)
    await client.schedule_throughput_test("base.example", "dest.example")
    assert [str(r.url) for r in requests] == ["https://base.example/pscheduler/tasks"]


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.schedule_throughput_test(None, "anywhere.example"),
        lambda c: c.schedule_latency_test(None, "anywhere.example"),
        lambda c: c.schedule_rtt_test("anywhere.example"),
    ],
)
@pytest.mark.asyncio
async def test_no_source_runs_on_base_host_not_on_dest(requests, call) -> None:
    """Without a source the base host leads; dest need not be allowed (or be pScheduler)."""
    client = PSchedulerClient(BASE)
    await call(client)
    assert str(requests[0].url) == "https://base.example/pscheduler/tasks"
    assert "source" not in __import__("json").loads(requests[0].content)["test"]["spec"]


@pytest.mark.asyncio
async def test_rtt_runs_on_source(requests) -> None:
    client = PSchedulerClient(BASE, allowed_hosts={"listed.example"})
    await client.schedule_rtt_test("dest.example", source="listed.example")
    post = requests[0]
    assert str(post.url) == "https://listed.example/pscheduler/tasks"
    spec = __import__("json").loads(post.content)["test"]["spec"]
    assert spec["source"] == "listed.example" and spec["dest"] == "dest.example"


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.schedule_throughput_test("other.example", "dest.example"),
        lambda c: c.schedule_latency_test("other.example", "dest.example"),
        lambda c: c.schedule_rtt_test("dest.example", source="other.example"),
        lambda c: c.schedule_rtt_test("dest.example", source="listed.example/x?"),
    ],
)
@pytest.mark.asyncio
async def test_schedule_on_unlisted_host_is_refused_without_a_request(requests, call) -> None:
    client = PSchedulerClient(BASE, allowed_hosts={"listed.example"})
    with pytest.raises(ValueError, match="not an allowed pScheduler host"):
        await call(client)
    assert requests == []


@pytest.mark.asyncio
async def test_result_is_retrieved_from_listed_host(requests) -> None:
    client = PSchedulerClient(BASE, allowed_hosts={"listed.example"})
    result = await client.get_result(TASK_URL)
    assert result is not None and result.result == {"v": 1}
    assert [str(r.url) for r in requests] == [f"{TASK_URL}/runs", f"{TASK_URL}/runs/run-1"]


@pytest.mark.asyncio
async def test_relative_run_path_resolves_against_task_scheduler(monkeypatch) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path.endswith("/runs"):
            return httpx.Response(200, json=["/tasks/task-1/runs/run-1"])
        return httpx.Response(
            200, json={"state": "finished", "result": {"succeeded": True, "result": {"v": 1}}}
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        pscheduler.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler)),
    )
    client = PSchedulerClient(BASE, allowed_hosts={"listed.example"})
    result = await client.get_result(TASK_URL)
    assert result is not None and result.result == {"v": 1}
    assert seen == [f"{TASK_URL}/runs", f"{TASK_URL}/runs/run-1"]


@pytest.mark.parametrize(
    "url",
    [
        "https://other.example/pscheduler/tasks/task-1",
        "http://listed.example/pscheduler/tasks/task-1",
        "https://listed.example:8443/pscheduler/tasks/task-1",
        "https://listed.example/other/tasks/task-1",
        "https://listed.example/pschedulerx/tasks/task-1",
    ],
)
@pytest.mark.asyncio
async def test_status_outside_allowlist_is_refused_without_a_request(requests, url: str) -> None:
    client = PSchedulerClient(BASE, allowed_hosts={"listed.example"})
    with pytest.raises(ValueError, match="untrusted pScheduler URL"):
        await client.get_run_status(url)
    assert requests == []


@pytest.mark.asyncio
async def test_server_reads_allowlist_from_environment(monkeypatch) -> None:
    monkeypatch.setenv("PERFSONAR_HOST", "base.example")
    monkeypatch.delenv("PSCHEDULER_URL", raising=False)
    monkeypatch.setenv("PSCHEDULER_ALLOWED_HOSTS", "listed.example, two.example")
    async with fastmcp_server.lifespan(None):
        assert fastmcp_server.pscheduler_client.allowed_hosts == frozenset(
            {"base.example", "listed.example", "two.example"}
        )


@pytest.mark.asyncio
async def test_stdio_server_reads_allowlist_from_environment(monkeypatch) -> None:
    monkeypatch.setenv("PERFSONAR_HOST", "base.example")
    monkeypatch.delenv("PSCHEDULER_URL", raising=False)
    monkeypatch.setenv("PSCHEDULER_ALLOWED_HOSTS", "listed.example, two.example")
    # Handler registration depends on the installed mcp version and is not under test.
    monkeypatch.setattr(PerfSONARMCPServer, "setup_handlers", lambda self: None)
    server = PerfSONARMCPServer()
    try:
        assert server.pscheduler_client.allowed_hosts == frozenset(
            {"base.example", "listed.example", "two.example"}
        )
    finally:
        await server.pscheduler_client.close()
