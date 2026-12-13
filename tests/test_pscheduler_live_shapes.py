"""Tests built from what pScheduler 5 really returned (2026-12-13).

A throughput test to a busy remote node 166 ms away showed four problems:

1. the first attempt never ran: the run was a "nonstart" with
   "Gave up after too many scheduling conflicts." (slip PT10M, busy
   remote node), and nothing said why;
2. the scheduling response had no run URL: with a remote participant the
   first run appears after more than the 5 s that were waited;
3. get_test_result returned ``result: null`` and the whole iperf3 report in
   ``diags``: a merged result has ``summary``/``intervals`` at the top level,
   not under ``result``;
4. there was no way to ask for IPv6 or for parallel streams.

The fixtures keep the shape of the real results; hosts and addresses are
replaced by example names and documentation prefixes.
"""

import json

import httpx
import pytest

from perfsonar_mcp import fastmcp_server, pscheduler
from perfsonar_mcp.pscheduler import RUN_WAIT, THROUGHPUT_SLIP, PSchedulerClient
from perfsonar_mcp.results import iso_seconds, summarize

BASE_HOST = "lead.example"
BASE = f"https://{BASE_HOST}/pscheduler"
TASK = f"{BASE}/tasks/2edfafab-07c4-4e5b-9607-278a9b96b3b2"
RUN = f"{TASK}/runs/0e78cb5d-2461-4267-ac1e-7038cc5aa737"

THROUGHPUT = {
    "succeeded": True,
    "diags": (
        "Participant 0:\n/usr/bin/iperf3 -p 5201 -B 2001:db8:1::2b -c 2001:db8:2::3 -t 10 "
        "--json --username EXAMPLEoneTIMEuser000\n\n{ ...the whole iperf3 report... }"
    ),
    "summary": {
        "streams": [
            {
                "end": 10.00109,
                "rtt": 165988,
                "start": 0,
                "stream-id": 5,
                "retransmits": 0,
                "throughput-bits": 1367928003.0476677,
                "throughput-bytes": 1710096384,
            }
        ],
        "summary": {
            "end": 10.00109,
            "start": 0,
            "retransmits": 0,
            "throughput-bits": 1367928003.0476677,
            "throughput-bytes": 1710096384,
            "receiver-throughput-bits": 793531445.518323,
        },
    },
    "intervals": [
        {"streams": [], "summary": {"start": 0, "end": 1.0, "throughput-bits": 97415862.4}},
        {"streams": [], "summary": {"start": 1.0, "end": 2.0, "throughput-bits": 4842573116.8}},
        {"streams": [], "summary": {"start": 2.0, "end": 3.0, "throughput-bits": 0}},
    ],
}

RTT = {
    "max": "PT0.003038S",
    "min": "PT0.002954S",
    "loss": 0.0,
    "lost": 0,
    "mean": "PT0.002999S",
    "sent": 5,
    "schema": 1,
    "stddev": "PT0.000032S",
    "received": 5,
    "reorders": 0,
    "succeeded": True,
    "duplicates": 0,
    "roundtrips": [
        {"ip": "2001:db8:3::6", "rtt": "PT0.00304S", "seq": 1, "ttl": 60, "length": 64,
         "hostname": "dest.example"},
    ],
}

LATENCY = {
    "schema": 1,
    "succeeded": True,
    "packets-lost": 3,
    "packets-sent": 600,
    "histogram-ttl": {"251": 597},
    "max-clock-error": 0.75,
    "packets-received": 597,
    "histogram-latency": {"0.56": 1, "0.61": 300, "0.64": 200, "0.79": 96},
    "packets-reordered": 0,
    "packets-duplicated": 0,
}

TRACE = {
    "succeeded": True,
    "paths": [
        [
            {"as": {"owner": "EXAMPLE-AS", "number": 64496}, "ip": "2001:db8:1::1",
             "rtt": "PT0.0009S", "hostname": "router.example"},
            {"ip": "2001:db8:ff::1", "rtt": "PT0.002S"},
            {},
            {"ip": "2001:db8:3::6", "rtt": "PT0.003S", "hostname": "dest.example"},
        ]
    ],
}


def run_json(state: str, merged=None, errors=None) -> dict:
    """A run as GET <run> returns it (only the fields that matter here)."""
    data = {
        "href": RUN,
        "task-href": TASK,
        "result-href": f"{RUN}/result",
        "state": state,
        "state-display": {"finished": "Finished", "nonstart": "Non-Starter"}.get(state, state),
        "start-time": "2026-12-13T07:14:35+00:00",
        "end-time": "2026-12-13T07:15:04+00:00",
        "participants": [BASE_HOST, "dest.example"],
        "errors": errors,
        "result": merged,
        "result-merged": merged,
        "result-full": [merged] if merged else None,
    }
    return data


@pytest.fixture
def scheduler(monkeypatch):
    """A fake pScheduler: set ``runs`` (task's run list) and ``run`` (GET <run>)."""
    state = {
        "runs": [RUN],  # or a callable returning the list
        "run": run_json("finished", THROUGHPUT),
        "result": None,  # what GET <run>/result returns, if anything
        "seen": [],
        "posts": [],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        state["seen"].append((request.method, str(request.url)))
        if request.method == "POST":
            state["posts"].append(json.loads(request.content))
            return httpx.Response(200, json=TASK)
        if str(request.url) == f"{TASK}/runs":
            runs = state["runs"]
            return httpx.Response(200, json=runs() if callable(runs) else runs)
        if str(request.url) == f"{RUN}/result" and state["result"] is not None:
            return httpx.Response(200, json=state["result"])
        if str(request.url) == RUN:
            return httpx.Response(200, json=state["run"])
        return httpx.Response(404)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        pscheduler.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler)),
    )
    monkeypatch.setattr(
        fastmcp_server, "pscheduler_client", PSchedulerClient(BASE, allowed_hosts={"dest.example"})
    )
    return state


# 3. Results ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_throughput_result_has_the_measurement(scheduler) -> None:
    result = await fastmcp_server.pscheduler_client.get_result(RUN)
    assert result is not None and result.succeeded is True
    assert result.result is not None
    assert result.result["summary"]["summary"]["receiver-throughput-bits"] == 793531445.518323
    assert "diags" not in result.result and "succeeded" not in result.result


@pytest.mark.asyncio
async def test_throughput_tool_output_is_a_short_summary(scheduler) -> None:
    out = json.loads(await fastmcp_server.get_test_result(RUN))
    assert out["succeeded"] is True
    assert out["summary"] == {
        "type": "throughput",
        "mbps": 793.5,  # what the receiver got
        "receiver_mbps": 793.5,
        "sender_mbps": 1367.9,
        "retransmits": 0,
        "streams": 1,
        "duration_s": 10.0,
        "rtt_ms": 166.0,
        "interval_mbps": [97.4, 4842.6, 0.0],
    }
    text = json.dumps(out)
    # No raw iperf3 report and no one-time credentials from the command line
    assert "diags" not in out and "result" not in out
    assert "--username" not in text


@pytest.mark.asyncio
async def test_full_result_on_request(scheduler) -> None:
    out = json.loads(await fastmcp_server.get_test_result(RUN, full=True))
    assert out["result"]["intervals"][1]["summary"]["throughput-bits"] == 4842573116.8
    assert "diags" not in out


@pytest.mark.asyncio
async def test_result_endpoint_shape_is_understood(scheduler) -> None:
    # Some runs carry no embedded result; <run>/result returns the merged one
    scheduler["run"] = run_json("finished", None)
    scheduler["result"] = RTT
    out = json.loads(await fastmcp_server.get_test_result(RUN))
    assert out["summary"]["type"] == "rtt" and out["summary"]["mean_ms"] == 2.999
    assert ("GET", f"{RUN}/result") in scheduler["seen"]


def test_rtt_summary() -> None:
    assert summarize(RTT) == {
        "type": "rtt",
        "sent": 5,
        "received": 5,
        "loss": 0.0,
        "min_ms": 2.954,
        "mean_ms": 2.999,
        "max_ms": 3.038,
        "stddev_ms": 0.032,
        "dest_ip": "2001:db8:3::6",
    }


def test_latency_summary() -> None:
    assert summarize(LATENCY) == {
        "type": "latency",
        "sent": 600,
        "received": 597,
        "lost": 3,
        "loss": 0.005,
        "max_clock_error_ms": 0.75,
        "min_ms": 0.56,
        "max_ms": 0.79,
        "median_ms": 0.61,
    }


def test_trace_summary() -> None:
    assert summarize(TRACE) == {
        "type": "trace",
        "hops": ["router.example (0.9 ms)", "2001:db8:ff::1 (2.0 ms)", "*", "dest.example (3.0 ms)"],
    }


@pytest.mark.parametrize(
    ("text", "seconds"),
    [("PT0.002999S", 0.002999), ("PT1M30S", 90.0), ("PT1H", 3600.0), (0.5, 0.5),
     ("P", None), ("PT", None), ("bogus", None), (None, None)],
)
def test_iso_seconds(text, seconds) -> None:
    assert iso_seconds(text) == seconds


@pytest.mark.asyncio
async def test_failed_run_reports_error_and_diags(scheduler) -> None:
    scheduler["run"] = run_json(
        "failed", {"succeeded": False, "error": "iperf3 exited 1", "diags": "unable to connect"}
    )
    out = json.loads(await fastmcp_server.get_test_result(RUN))
    assert out == {
        "succeeded": False,
        "error": "iperf3 exited 1",
        "diags": "unable to connect",
    }


# 1. Runs that never start ---------------------------------------------------

CONFLICTS = "Gave up after too many scheduling conflicts."


@pytest.mark.asyncio
async def test_nonstart_status_says_why(scheduler) -> None:
    scheduler["run"] = run_json("nonstart", None, errors=CONFLICTS)
    out = json.loads(await fastmcp_server.get_test_status(RUN))
    assert out["state"] == "nonstart"
    assert out["state-display"] == "Non-Starter"
    assert out["errors"] == CONFLICTS
    assert "slip" in out["hint"]
    # pScheduler's href/task-href are reported as run/task
    assert out["run"] == RUN and out["task"] == TASK


@pytest.mark.asyncio
async def test_nonstart_result_is_a_failure_not_pending(scheduler) -> None:
    scheduler["run"] = run_json("nonstart", None, errors=CONFLICTS)
    out = json.loads(await fastmcp_server.get_test_result(RUN))
    assert out["succeeded"] is False
    assert out["error"] == CONFLICTS
    assert "message" not in out  # not "Test not completed yet"
    assert "result" not in out


@pytest.mark.asyncio
async def test_pending_run_is_not_completed(scheduler) -> None:
    scheduler["run"] = run_json("pending", None)
    out = json.loads(await fastmcp_server.get_test_result(RUN))
    assert out == {"message": "Test not completed yet"}


def test_throughput_has_a_wide_default_slip() -> None:
    assert iso_seconds(THROUGHPUT_SLIP) >= 30 * 60


@pytest.mark.asyncio
async def test_throughput_task_uses_the_default_slip(scheduler) -> None:
    await fastmcp_server.schedule_throughput_test("dest.example")
    assert scheduler["posts"][0]["schedule"] == {"slip": THROUGHPUT_SLIP}


# 2. Run URL of a new task --------------------------------------------------


@pytest.mark.asyncio
async def test_run_url_that_appears_after_5_seconds_is_found(scheduler, monkeypatch) -> None:
    """The remote participant made the first run appear only after ~10 s."""
    clock = {"now": 0.0}
    appears_at = 12.0

    async def fake_sleep(seconds):
        clock["now"] += seconds

    monkeypatch.setattr(pscheduler.asyncio, "sleep", fake_sleep)

    class Loop:
        def time(self):
            return clock["now"]

    monkeypatch.setattr(pscheduler.asyncio, "get_running_loop", lambda: Loop())

    scheduler["runs"] = lambda: [RUN] if clock["now"] >= appears_at else []
    out = json.loads(await fastmcp_server.schedule_throughput_test("dest.example"))
    assert out["run"] == RUN
    assert "note" not in out
    assert appears_at <= clock["now"] <= RUN_WAIT


@pytest.mark.asyncio
async def test_without_run_url_the_task_url_can_be_used(scheduler, monkeypatch) -> None:
    async def fake_sleep(seconds):
        pass

    clock = iter(range(0, 10_000, 5))

    class Loop:
        def time(self):
            return float(next(clock))

    monkeypatch.setattr(pscheduler.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(pscheduler.asyncio, "get_running_loop", lambda: Loop())
    scheduler["runs"] = []
    out = json.loads(await fastmcp_server.schedule_throughput_test("dest.example"))
    assert out["run"] is None
    assert "task URL" in out["note"]

    status = json.loads(await fastmcp_server.get_test_status(TASK))
    assert status["state"] == "unscheduled"

    scheduler["runs"] = [RUN]
    status = json.loads(await fastmcp_server.get_test_status(TASK))
    assert status["state"] == "finished" and status["run"] == RUN
    result = json.loads(await fastmcp_server.get_test_result(TASK))
    assert result["summary"]["receiver_mbps"] == 793.5


# 4. IP version and parallel streams ----------------------------------------


@pytest.mark.asyncio
async def test_throughput_ip_version_and_parallel_reach_the_spec(scheduler) -> None:
    await fastmcp_server.schedule_throughput_test(
        "dest.example", source=BASE_HOST, duration="PT20S", ipVersion=6, parallel=4
    )
    spec = scheduler["posts"][0]["test"]["spec"]
    assert spec == {
        "source": BASE_HOST,
        "dest": "dest.example",
        "duration": "PT20S",
        "parallel": 4,
        "ip-version": 6,
    }


@pytest.mark.asyncio
async def test_defaults_leave_ip_version_and_parallel_out(scheduler) -> None:
    await fastmcp_server.schedule_throughput_test("dest.example")
    spec = scheduler["posts"][0]["test"]["spec"]
    assert "ip-version" not in spec and "parallel" not in spec


@pytest.mark.parametrize(
    ("tool", "kwargs", "test_type"),
    [
        ("schedule_rtt_test", {}, "rtt"),
        ("schedule_trace_test", {}, "trace"),
        ("schedule_latency_test", {}, "latency"),
    ],
)
@pytest.mark.asyncio
async def test_other_tests_take_ip_version(scheduler, tool, kwargs, test_type) -> None:
    await getattr(fastmcp_server, tool)("dest.example", ipVersion=4, **kwargs)
    test = scheduler["posts"][0]["test"]
    assert test["type"] == test_type
    assert test["spec"]["ip-version"] == 4


@pytest.mark.parametrize(
    "kwargs", [{"ip_version": 5}, {"ip_version": 0}, {"parallel": 0}, {"parallel": 17}]
)
@pytest.mark.asyncio
async def test_bad_options_are_refused_before_posting(scheduler, kwargs) -> None:
    with pytest.raises(ValueError):
        await fastmcp_server.pscheduler_client.schedule_throughput_test(
            None, "dest.example", **kwargs
        )
    assert scheduler["posts"] == []


@pytest.mark.asyncio
async def test_tool_schema_limits_the_options() -> None:
    tools = {t.name: t for t in await fastmcp_server.mcp.list_tools()}
    props = tools["schedule_throughput_test"].parameters["properties"]
    assert json.dumps(props["ipVersion"]).count("4") and json.dumps(props["ipVersion"]).count("6")
    parallel = json.dumps(props["parallel"])
    assert '"minimum": 1' in parallel and '"maximum": 16' in parallel
