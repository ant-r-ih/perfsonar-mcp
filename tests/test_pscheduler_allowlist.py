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
            return httpx.Response(
                200, json=[f"https://{request.url.host}/pscheduler/tasks/task-1/runs/run-1"]
            )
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
        lambda c: c.schedule_trace_test("anywhere.example"),
    ],
)
@pytest.mark.asyncio
async def test_no_source_runs_on_base_host_not_on_dest(requests, call) -> None:
    """Without a source the base host leads; dest need not be allowed (or be pScheduler)."""
    client = PSchedulerClient(BASE)
    await call(client)
    assert str(requests[0].url) == "https://base.example/pscheduler/tasks"
    assert "source" not in __import__("json").loads(requests[0].content)["test"]["spec"]


@pytest.mark.parametrize(
    "call, test_type",
    [
        (lambda c: c.schedule_rtt_test("dest.example", source="listed.example"), "rtt"),
        (lambda c: c.schedule_trace_test("dest.example", source="listed.example"), "trace"),
    ],
)
@pytest.mark.asyncio
async def test_rtt_and_trace_run_on_source(requests, call, test_type) -> None:
    client = PSchedulerClient(BASE, allowed_hosts={"listed.example"})
    result = await call(client)
    post = requests[0]
    assert str(post.url) == "https://listed.example/pscheduler/tasks"
    body = __import__("json").loads(post.content)
    assert body["test"] == {
        "type": test_type,
        "spec": {
            "source": "listed.example",
            "dest": "dest.example",
            **({"count": 10, "interval": "PT1S"} if test_type == "rtt" else {}),
        },
    }
    assert result.task == TASK_URL


@pytest.mark.asyncio
async def test_reference_is_sent_with_the_task(requests) -> None:
    client = PSchedulerClient(BASE, allowed_hosts={"listed.example"})
    ref = {"perfsonar-mcp": {"tool": "schedule_rtt_test"}}
    await client.schedule_rtt_test("dest.example", source="listed.example", reference=ref)
    assert __import__("json").loads(requests[0].content)["reference"] == ref


@pytest.mark.parametrize(
    "tool",
    [
        "schedule_throughput_test",
        "schedule_latency_test",
        "schedule_rtt_test",
        "schedule_trace_test",
    ],
)
@pytest.mark.asyncio
async def test_tools_record_themselves_in_the_reference(requests, monkeypatch, tool) -> None:
    from perfsonar_mcp import fastmcp_server

    monkeypatch.setattr(fastmcp_server, "pscheduler_client", PSchedulerClient(BASE))
    await getattr(fastmcp_server, tool)("dest.example")
    body = __import__("json").loads(requests[0].content)
    assert body["reference"] == {"perfsonar-mcp": {"tool": tool}}


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.schedule_throughput_test("other.example", "dest.example"),
        lambda c: c.schedule_latency_test("other.example", "dest.example"),
        lambda c: c.schedule_rtt_test("dest.example", source="other.example"),
        lambda c: c.schedule_rtt_test("dest.example", source="listed.example/x?"),
        lambda c: c.schedule_trace_test("dest.example", source="other.example"),
        lambda c: c.get_schedule("other.example"),
        lambda c: c.cancel_task(
            "https://other.example/pscheduler/tasks/00000000-0000-0000-0000-000000000000"
        ),
    ],
)
@pytest.mark.asyncio
async def test_schedule_on_unlisted_host_is_refused_without_a_request(requests, call) -> None:
    client = PSchedulerClient(BASE, allowed_hosts={"listed.example"})
    with pytest.raises(ValueError, match="not an allowed pScheduler host|not on an allowed origin"):
        await call(client)
    assert requests == []


@pytest.mark.parametrize(
    "url",
    [
        f"{TASK_URL}",  # not a UUID task id
        "https://listed.example/pscheduler/tasks/00000000-0000-0000-0000-000000000000/runs/x",
        "https://listed.example/pscheduler/schedule",
    ],
)
@pytest.mark.asyncio
async def test_cancel_only_deletes_task_urls(requests, url) -> None:
    client = PSchedulerClient(BASE, allowed_hosts={"listed.example"})
    with pytest.raises(ValueError):
        await client.cancel_task(url)
    assert requests == []


@pytest.mark.asyncio
async def test_cancel_deletes_the_task(requests) -> None:
    client = PSchedulerClient(BASE, allowed_hosts={"listed.example"})
    url = "https://listed.example/pscheduler/tasks/0f4e6a8b-1c2d-4e5f-8a9b-0c1d2e3f4a5b"
    assert await client.cancel_task(url) is True
    assert [(r.method, str(r.url)) for r in requests] == [("DELETE", url)]


@pytest.mark.parametrize("hours", [0, -1, 25])
@pytest.mark.asyncio
async def test_schedule_window_is_bounded(requests, hours) -> None:
    with pytest.raises(ValueError, match="hours"):
        await PSchedulerClient(BASE).get_schedule(hours=hours)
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
