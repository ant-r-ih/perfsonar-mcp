"""
Tests for the perfSONAR 5 (OpenSearch) archive client.

Documents follow the shape logstash writes into pscheduler_<type> on a
perfSONAR 5.2 archive.
"""

import base64
import json

import httpx
import pytest

from perfsonar_mcp import archive
from perfsonar_mcp.archive import ArchiveClient

BASE = "https://archive.example/opensearch"


def doc(test_type, result, source="ps1-100g.example.net", dest="ps2-100g.example.net", **extra):
    d = {
        "@timestamp": "2026-12-13T03:59:54.247Z",
        "meta": {
            "source": {"hostname": source},
            "destination": {"hostname": dest},
            "ip_version": 6,
        },
        "test": {"type": test_type, "spec": {"source": source, "dest": dest}},
        "result": result,
        "pscheduler": {"tool": "iperf3", "run_href": f"https://{source}/pscheduler/tasks/t/runs/r"},
    }
    d.update(extra)
    return {"_source": d}


@pytest.fixture
def opensearch(monkeypatch):
    """Fake OpenSearch: records requests, answers from state['response']."""
    state = {"requests": [], "status": 200, "response": {}}

    def handler(request: httpx.Request) -> httpx.Response:
        state["requests"].append(request)
        return httpx.Response(state["status"], json=state["response"])

    real_client = httpx.AsyncClient

    def client(**kwargs):
        state["verify"] = kwargs.pop("verify", None)
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(archive.httpx, "AsyncClient", client)
    return state


def body(state, i=-1):
    return json.loads(state["requests"][i].content)


@pytest.mark.parametrize(
    "url",
    ["", "ftp://a/opensearch", "https://user:pw@a/opensearch", "https://a/os?x=1", "https:///os"],
)
def test_bad_urls_are_refused(url):
    with pytest.raises(ValueError, match="archive URL"):
        ArchiveClient(url)


@pytest.mark.asyncio
async def test_throughput_query_and_summary(opensearch):
    opensearch["response"] = {
        "hits": {
            "total": {"value": 37},
            "hits": [doc("throughput", {"succeeded": True, "throughput": 944307003.35, "retransmits": 1},
                         test={"type": "throughput", "spec": {"duration": 30.0}})],
        },
        "aggregations": {
            "failed": {"doc_count": 2},
            "value": {"count": 35, "avg": 9.4e8, "min": 5.0e8, "max": 9.9e8},
            "retransmits": {"value": 12.0},
        },
    }
    c = ArchiveClient(BASE, "pscheduler_reader", "s3cret")
    out = await c.results("throughput", "ps1-100g.example.net", "ps2-100g.example.net",
                          hours=6, limit=5, ip_version=6)

    req = opensearch["requests"][0]
    assert req.method == "POST"
    assert str(req.url) == f"{BASE}/pscheduler_throughput/_search"
    assert req.headers["authorization"] == "Basic " + base64.b64encode(b"pscheduler_reader:s3cret").decode()
    q = body(opensearch)
    assert q["size"] == 5 and q["sort"] == [{"@timestamp": "desc"}] and q["track_total_hits"]
    assert q["query"]["bool"]["filter"] == [
        {"range": {"@timestamp": {"gte": "now-360m"}}},
        {"term": {"meta.source.hostname.keyword": "ps1-100g.example.net"}},
        {"term": {"meta.destination.hostname.keyword": "ps2-100g.example.net"}},
        {"term": {"meta.ip_version": 6}},
    ]
    assert q["aggs"]["value"] == {"stats": {"field": "result.throughput"}}

    assert out["count"] == 37
    assert out["summary"] == {
        "failed": 2, "mean_mbps": 940.0, "min_mbps": 500.0, "max_mbps": 990.0, "retransmits": 12,
    }
    r = out["results"][0]
    assert r["mbps"] == 944.3 and r["retransmits"] == 1 and r["duration_s"] == 30.0
    assert r["tool"] == "iperf3" and r["ip_version"] == 6 and r["succeeded"] is True
    assert r["run"].endswith("/runs/r")


@pytest.mark.asyncio
async def test_rtt_seconds_become_ms(opensearch):
    opensearch["response"] = {
        "hits": {"total": {"value": 1}, "hits": [doc("rtt", {
            "succeeded": True,
            "rtt": {"mean": 0.002201, "min": 0.002145, "max": 0.002228},
            "packets": {"sent": 5, "loss": 0.0},
        })]},
        "aggregations": {
            "failed": {"doc_count": 0},
            "value": {"count": 1, "avg": 0.002201, "min": 0.002201, "max": 0.002201},
            "loss": {"value": 0.0},
        },
    }
    out = await ArchiveClient(BASE).results("rtt")
    assert "authorization" not in opensearch["requests"][0].headers
    expected = {"mean_ms": 2.201, "min_ms": 2.145, "max_ms": 2.228, "sent": 5, "loss": 0.0}
    assert {k: out["results"][0][k] for k in expected} == expected
    assert out["summary"]["mean_rtt_ms"] == 2.201 and out["summary"]["mean_loss"] == 0.0


@pytest.mark.asyncio
async def test_latencybg_stays_in_ms(opensearch):
    opensearch["response"] = {
        "hits": {"total": {"value": 1}, "hits": [doc("latencybg", {
            "succeeded": True,
            "max_clock_error": 0.6,
            "latency": {"median": 2.8500000000000001, "p_95": 4.27, "min": 2.73, "max": 4.47},
            "packets": {"sent": 600, "loss": 0.0},
        }, source="ps2", dest="ps1")]},
        "aggregations": {"failed": {"doc_count": 0}, "value": {"count": 1, "avg": 2.85, "min": 2.85, "max": 2.85}},
    }
    out = await ArchiveClient(BASE).results("latencybg", source="ps2")
    r = out["results"][0]
    assert (r["median_ms"], r["p95_ms"], r["sent"], r["max_clock_error_ms"]) == (2.85, 4.27, 600, 0.6)
    assert out["summary"]["mean_median_ms"] == 2.85
    assert {"term": {"meta.source.hostname.keyword": "ps2"}} in body(opensearch)["query"]["bool"]["filter"]


@pytest.mark.asyncio
async def test_trace_hops_and_route_changes(opensearch):
    # result.json = [path], path = [hop, ...] (as logstash stores traceroute)
    route_a = [[
        {"hostname": "rtr1.example.net", "ip": "2001:db8:1::1", "rtt": "PT0.0012S"},
        {"ip": "2001:db8:ff::1", "rtt": "PT0.0006S"},
        {"hostname": "ps2-100g.example.net", "ip": "2001:db8:2::6"},
    ]]
    route_b = [[{"ip": "10.0.0.1"}, {}, {"hostname": "ps2-100g.example.net"}],
               [{"ip": "10.0.0.2"}]]
    opensearch["response"] = {
        "hits": {"total": {"value": 3}, "hits": [
            doc("trace", {"succeeded": True, "json": route_a}),
            doc("trace", {"succeeded": True, "json": route_a}),
            doc("trace", {"succeeded": True, "json": route_b}),
        ]},
        "aggregations": {"failed": {"doc_count": 0}},
    }
    out = await ArchiveClient(BASE).results("trace")
    assert out["results"][0]["hops"] == [
        "rtr1.example.net", "2001:db8:ff::1", "ps2-100g.example.net"]
    assert "paths" not in out["results"][0]
    assert out["results"][2]["hops"] == ["10.0.0.1", "*", "ps2-100g.example.net"]
    assert out["results"][2]["paths"] == 2
    assert out["summary"] == {"failed": 0, "distinct_routes_in_results": 2}
    assert "value" not in body(opensearch)["aggs"]


@pytest.mark.asyncio
async def test_failed_result_and_requester(opensearch):
    opensearch["response"] = {
        "hits": {"total": {"value": 1}, "hits": [doc(
            "rtt", {"succeeded": False, "error": "ping: unknown host"},
            reference={"perfsonar-mcp": {"tool": "schedule_rtt_test", "user": "alice"}},
        )]},
        "aggregations": {"failed": {"doc_count": 1}, "value": {"count": 0}},
    }
    out = await ArchiveClient(BASE).results("rtt")
    r = out["results"][0]
    assert r["succeeded"] is False and r["error"] == "ping: unknown host"
    assert r["requested_by"] == "alice"
    assert out["summary"]["failed"] == 1 and "mean_rtt_ms" not in out["summary"]


@pytest.mark.asyncio
async def test_missing_data_stream_is_empty(opensearch):
    opensearch["status"] = 404
    opensearch["response"] = {"error": "index_not_found_exception"}
    out = await ArchiveClient(BASE).results("throughput")
    assert out["count"] == 0 and out["results"] == []


@pytest.mark.asyncio
async def test_search_error_is_reported(opensearch):
    opensearch["status"] = 403
    opensearch["response"] = {"error": {"reason": "no permissions"}}
    with pytest.raises(Exception, match="403"):
        await ArchiveClient(BASE, "u", "p").results("rtt")


@pytest.mark.parametrize(
    "kwargs, match",
    [
        ({"test_type": "esmond"}, "test_type"),
        ({"test_type": "rtt", "hours": 0}, "hours"),
        ({"test_type": "rtt", "hours": 24 * 31 + 1}, "hours"),
        ({"test_type": "rtt", "limit": 0}, "limit"),
        ({"test_type": "rtt", "limit": 201}, "limit"),
        ({"test_type": "rtt", "ip_version": 5}, "ip_version"),
    ],
)
@pytest.mark.asyncio
async def test_bad_arguments_send_nothing(opensearch, kwargs, match):
    with pytest.raises(ValueError, match=match):
        await ArchiveClient(BASE).results(**kwargs)
    assert opensearch["requests"] == []


@pytest.mark.asyncio
async def test_hosts(opensearch):
    opensearch["response"] = {
        "hits": {"total": {"value": 0}, "hits": []},
        "aggregations": {
            "sources": {"buckets": [{"key": "ps1", "doc_count": 5763},
                                    {"key": "ps1-100g.example.net", "doc_count": 3833}]},
            "destinations": {"buckets": [{"key": "ps2", "doc_count": 10}]},
        },
    }
    out = await ArchiveClient(BASE).hosts("rtt", hours=1)
    q = body(opensearch)
    assert q["size"] == 0
    assert q["aggs"]["sources"]["terms"]["field"] == "meta.source.hostname.keyword"
    assert out["sources"] == [{"host": "ps1", "results": 5763},
                              {"host": "ps1-100g.example.net", "results": 3833}]
    assert out["destinations"] == [{"host": "ps2", "results": 10}]


def test_archive_ca_bundle_is_separate(opensearch, tmp_path, monkeypatch):
    """A CA for the archive only; the testpoints' settings are not used for it."""
    monkeypatch.setenv("PERFSONAR_TLS_VERIFY", "false")
    ArchiveClient(BASE)
    assert opensearch["verify"] is False
    import ssl

    import certifi

    ArchiveClient(BASE, ca_bundle=certifi.where())
    assert isinstance(opensearch["verify"], ssl.SSLContext)
