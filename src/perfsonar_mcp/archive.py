"""
Client for the perfSONAR 5 measurement archive (OpenSearch).

perfSONAR 5 replaced esmond with OpenSearch: logstash writes every pScheduler
result into a data stream per test type, ``pscheduler_<type>``. This client
reads the four types a psConfig mesh usually runs (throughput, rtt,
latencybg, trace) through the archive's ``/opensearch`` proxy, typically as
the read-only ``pscheduler_reader`` account, and returns short summaries
instead of raw documents.
"""

import logging
import ssl
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

import httpx

from .tls import tls_verify

logger = logging.getLogger(__name__)

TEST_TYPES = ("throughput", "rtt", "latencybg", "trace")
MAX_HOURS = 24 * 31
MAX_LIMIT = 200

# Numeric field summarised per test type (stats aggregation), and its unit
_SUMMARY_FIELD = {
    "throughput": "result.throughput",  # bit/s
    "rtt": "result.rtt.mean",  # s
    "latencybg": "result.latency.median",  # ms
}
_LOSS_FIELD = {"rtt": "result.packets.loss", "latencybg": "result.packets.loss"}


def _round(value: Any, ndigits: int = 3) -> Any:
    return round(value, ndigits) if isinstance(value, (int, float)) else value


def _get(doc: Dict[str, Any], path: str) -> Any:
    for part in path.split("."):
        if not isinstance(doc, dict):
            return None
        doc = doc.get(part)
    return doc


class ArchiveClient:
    """Read-only client for pScheduler results in a perfSONAR 5 archive."""

    def __init__(
        self,
        base_url: str,
        username: Optional[str] = None,
        password: Optional[str] = None,
        timeout: float = 30.0,
        ca_bundle: Optional[str] = None,
    ):
        """
        Args:
            base_url: The archive's OpenSearch URL, e.g. https://archive/opensearch
            username: OpenSearch user (e.g. pscheduler_reader)
            password: Its password
            ca_bundle: CA file for the archive only (archives often use a private
                CA while the testpoints use public certificates); default: the
                PERFSONAR_TLS_VERIFY / PERFSONAR_CA_BUNDLE settings
        """
        parts = urlsplit(base_url or "")
        if (
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
        ):
            raise ValueError("Invalid archive URL (http(s)://host[/path], no credentials)")
        self.base_url = base_url.rstrip("/")
        auth = httpx.BasicAuth(username, password or "") if username else None
        self.client = httpx.AsyncClient(
            timeout=timeout,
            auth=auth,
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            verify=ssl.create_default_context(cafile=ca_bundle) if ca_bundle else tls_verify(),
        )

    async def close(self) -> None:
        await self.client.aclose()

    @staticmethod
    def _check(test_type: str, hours: float, limit: int = 1) -> None:
        if test_type not in TEST_TYPES:
            raise ValueError(f"test_type must be one of {', '.join(TEST_TYPES)}")
        if not 0 < hours <= MAX_HOURS:
            raise ValueError(f"hours must be > 0 and <= {MAX_HOURS}")
        if not 1 <= limit <= MAX_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")

    @staticmethod
    def _filters(
        hours: float,
        source: Optional[str],
        dest: Optional[str],
        ip_version: Optional[int],
    ) -> List[Dict[str, Any]]:
        filters: List[Dict[str, Any]] = [
            {"range": {"@timestamp": {"gte": f"now-{int(hours * 60)}m"}}}
        ]
        if source:
            filters.append({"term": {"meta.source.hostname.keyword": source}})
        if dest:
            filters.append({"term": {"meta.destination.hostname.keyword": dest}})
        if ip_version is not None:
            if ip_version not in (4, 6):
                raise ValueError("ip_version must be 4 or 6")
            filters.append({"term": {"meta.ip_version": ip_version}})
        return filters

    async def _search(self, test_type: str, body: Dict[str, Any]) -> Dict[str, Any]:
        url = f"{self.base_url}/pscheduler_{test_type}/_search"
        response = await self.client.post(url, json=body, follow_redirects=False)
        if response.status_code == 404:
            return {"hits": {"total": {"value": 0}, "hits": []}, "aggregations": {}}
        if response.status_code >= 400:
            raise Exception(
                f"Archive search failed: {response.status_code} - {response.text[:300]}"
            )
        return response.json()

    async def hosts(self, test_type: str = "rtt", hours: float = 24) -> Dict[str, Any]:
        """
        Source and destination host names seen in the archive, with result counts.

        Use these exact names for the source/dest filters of results().
        """
        self._check(test_type, hours)
        body = {
            "size": 0,
            "query": {"bool": {"filter": self._filters(hours, None, None, None)}},
            "aggs": {
                "sources": {"terms": {"field": "meta.source.hostname.keyword", "size": 200}},
                "destinations": {
                    "terms": {"field": "meta.destination.hostname.keyword", "size": 200}
                },
            },
        }
        data = await self._search(test_type, body)
        aggs = data.get("aggregations") or {}

        def buckets(name: str) -> List[Dict[str, Any]]:
            return [
                {"host": b["key"], "results": b["doc_count"]}
                for b in (aggs.get(name) or {}).get("buckets", [])
            ]

        return {
            "test": test_type,
            "hours": hours,
            "sources": buckets("sources"),
            "destinations": buckets("destinations"),
        }

    async def results(
        self,
        test_type: str,
        source: Optional[str] = None,
        dest: Optional[str] = None,
        hours: float = 24,
        limit: int = 20,
        ip_version: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Recent results of one test type, newest first, with a summary.

        Args:
            test_type: throughput, rtt, latencybg or trace
            source: Exact source host name as recorded (see hosts())
            dest: Exact destination host name as recorded
            hours: How far back to look
            limit: Most recent results to return (the summary covers all matches)
            ip_version: 4 or 6 to restrict to one address family

        Returns:
            {"test", "filters", "count", "summary", "results": [...]}
        """
        self._check(test_type, hours, limit)
        body: Dict[str, Any] = {
            "size": limit,
            "track_total_hits": True,
            "sort": [{"@timestamp": "desc"}],
            "query": {"bool": {"filter": self._filters(hours, source, dest, ip_version)}},
            "_source": [
                "@timestamp",
                "meta.source.hostname",
                "meta.destination.hostname",
                "meta.ip_version",
                "result",
                "test.spec",
                "pscheduler.tool",
                "pscheduler.run_href",
                "reference.perfsonar-mcp",
            ],
            "aggs": {"failed": {"filter": {"term": {"result.succeeded": False}}}},
        }
        if test_type in _SUMMARY_FIELD:
            body["aggs"]["value"] = {"stats": {"field": _SUMMARY_FIELD[test_type]}}
        if test_type in _LOSS_FIELD:
            body["aggs"]["loss"] = {"avg": {"field": _LOSS_FIELD[test_type]}}
        if test_type == "throughput":
            body["aggs"]["retransmits"] = {"sum": {"field": "result.retransmits"}}

        data = await self._search(test_type, body)
        hits = (data.get("hits") or {}).get("hits", [])
        total = ((data.get("hits") or {}).get("total") or {}).get("value", len(hits))
        results = [self._compact(test_type, h.get("_source") or {}) for h in hits]
        return {
            "test": test_type,
            "filters": {
                "source": source,
                "dest": dest,
                "hours": hours,
                "ip_version": ip_version,
            },
            "count": total,
            "summary": self._summary(test_type, data.get("aggregations") or {}, total, results),
            "results": results,
        }

    @staticmethod
    def _summary(
        test_type: str, aggs: Dict[str, Any], total: int, results: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        summary: Dict[str, Any] = {
            "failed": (aggs.get("failed") or {}).get("doc_count", 0),
        }
        stats = aggs.get("value") or {}
        if test_type == "throughput" and stats.get("count"):
            summary.update(
                {
                    "mean_mbps": _round(stats["avg"] / 1e6, 1),
                    "min_mbps": _round(stats["min"] / 1e6, 1),
                    "max_mbps": _round(stats["max"] / 1e6, 1),
                    "retransmits": int((aggs.get("retransmits") or {}).get("value") or 0),
                }
            )
        elif test_type == "rtt" and stats.get("count"):
            summary.update(
                {
                    "mean_rtt_ms": _round(stats["avg"] * 1e3),
                    "min_rtt_ms": _round(stats["min"] * 1e3),
                    "max_rtt_ms": _round(stats["max"] * 1e3),
                }
            )
        elif test_type == "latencybg" and stats.get("count"):
            summary.update(
                {
                    "mean_median_ms": _round(stats["avg"]),
                    "min_median_ms": _round(stats["min"]),
                    "max_median_ms": _round(stats["max"]),
                }
            )
        if "loss" in aggs and (aggs["loss"] or {}).get("value") is not None:
            summary["mean_loss"] = _round(aggs["loss"]["value"], 6)
        if test_type == "trace":
            routes = {tuple(r.get("hops") or []) for r in results if r.get("hops")}
            summary["distinct_routes_in_results"] = len(routes)
        return summary

    @staticmethod
    def _compact(test_type: str, src: Dict[str, Any]) -> Dict[str, Any]:
        result = src.get("result") or {}
        entry: Dict[str, Any] = {
            "time": src.get("@timestamp"),
            "source": _get(src, "meta.source.hostname"),
            "dest": _get(src, "meta.destination.hostname"),
            "ip_version": _get(src, "meta.ip_version"),
            "succeeded": result.get("succeeded"),
        }
        if result.get("succeeded") is False and result.get("error"):
            entry["error"] = str(result.get("error"))[:300]
        if test_type == "throughput":
            bps = result.get("throughput")
            entry.update(
                {
                    "mbps": _round(bps / 1e6, 1) if isinstance(bps, (int, float)) else None,
                    "retransmits": result.get("retransmits"),
                    "duration_s": _get(src, "test.spec.duration"),
                    "tool": _get(src, "pscheduler.tool"),
                }
            )
        elif test_type == "rtt":
            rtt = result.get("rtt") or {}
            packets = result.get("packets") or {}
            entry.update(
                {
                    "mean_ms": _round((rtt.get("mean") or 0) * 1e3) if "mean" in rtt else None,
                    "min_ms": _round((rtt.get("min") or 0) * 1e3) if "min" in rtt else None,
                    "max_ms": _round((rtt.get("max") or 0) * 1e3) if "max" in rtt else None,
                    "sent": packets.get("sent"),
                    "loss": packets.get("loss"),
                }
            )
        elif test_type == "latencybg":
            latency = result.get("latency") or {}
            packets = result.get("packets") or {}
            entry.update(
                {
                    "median_ms": _round(latency.get("median")),
                    "p95_ms": _round(latency.get("p_95")),
                    "min_ms": _round(latency.get("min")),
                    "max_ms": _round(latency.get("max")),
                    "sent": packets.get("sent"),
                    "loss": packets.get("loss"),
                    "max_clock_error_ms": result.get("max_clock_error"),
                }
            )
        elif test_type == "trace":
            # result.json is a list of paths, each a list of hops:
            # [[{"ip", "hostname"?, "rtt"?, "as"?}, ...]]. Report the first path.
            paths = result.get("json") or []
            path = paths[0] if paths and isinstance(paths[0], list) else []
            entry["hops"] = [
                (hop.get("hostname") or hop.get("ip") or "*") if isinstance(hop, dict) else "*"
                for hop in path
            ]
            if len(paths) > 1:
                entry["paths"] = len(paths)
        ref = _get(src, "reference.perfsonar-mcp")
        if isinstance(ref, dict) and ref.get("user"):
            entry["requested_by"] = ref["user"]
        entry["run"] = _get(src, "pscheduler.run_href")
        return entry
