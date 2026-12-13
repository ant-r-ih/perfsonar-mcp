"""
FastMCP wrapper for perfSONAR MCP Server
Enables web access via SSE and HTTP transports
"""

import hmac
import json
import logging
import os
import re
import sys
from contextlib import asynccontextmanager
from typing import Annotated, Any, Optional

from fastmcp import FastMCP
from pydantic import Field
from fastmcp.server.http import StarletteWithLifespan
from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

# Configure logging before other imports
logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    stream=sys.stderr,
)

from fastmcp.server.dependencies import get_access_token

from perfsonar_mcp.auth import auth_mode, oidc_auth_from_env, token_user
from perfsonar_mcp.archive import ArchiveClient
from perfsonar_mcp.client import PerfSONARClient
from perfsonar_mcp.lookup import LookupServiceClient
from perfsonar_mcp.pscheduler import THROUGHPUT_SLIP, PSchedulerClient, parse_allowed_hosts
from perfsonar_mcp.results import summarize
from perfsonar_mcp.types import (
    IPVersion,
    PSchedulerTaskResponse,
    MeasurementDataParams,
    MeasurementQueryParams,
    PerfSONARConfig,
)

logger = logging.getLogger(__name__)

# Initialize clients - will be set during lifespan
perfsonar_client: Optional[PerfSONARClient] = None
lookup_client: Optional[LookupServiceClient] = None
pscheduler_client: Optional[PSchedulerClient] = None
archive_client: Optional[ArchiveClient] = None


@asynccontextmanager
async def lifespan(app):
    """Initialize and cleanup resources"""
    global perfsonar_client, lookup_client, pscheduler_client, archive_client

    perfsonar_host = os.getenv("PERFSONAR_HOST")
    if not perfsonar_host:
        raise ValueError("PERFSONAR_HOST environment variable is required")

    lookup_service_url = os.getenv("LOOKUP_SERVICE_URL", "http://35.223.142.206:8090/lookup")
    pscheduler_url = os.getenv("PSCHEDULER_URL")
    if not pscheduler_url:
        pscheduler_url = f"https://{perfsonar_host}/pscheduler"

    logger.info("Initializing perfSONAR MCP Server")
    logger.info(f"perfSONAR host: {perfsonar_host}")
    logger.info(f"Lookup service: {lookup_service_url}")
    logger.info(f"pScheduler URL: {pscheduler_url}")

    # Initialize clients
    perfsonar_client = PerfSONARClient(PerfSONARConfig(host=perfsonar_host))
    archive_url = os.getenv("PERFSONAR_ARCHIVE_URL", "").strip()
    if archive_url:
        archive_client = ArchiveClient(
            archive_url,
            os.getenv("PERFSONAR_ARCHIVE_USER", "").strip() or None,
            os.getenv("PERFSONAR_ARCHIVE_PASSWORD") or None,
            ca_bundle=os.getenv("PERFSONAR_ARCHIVE_CA_BUNDLE", "").strip() or None,
        )
        logger.info(f"Measurement archive: {archive_url}")
    else:
        logger.info("No measurement archive configured (PERFSONAR_ARCHIVE_URL)")
    lookup_client = LookupServiceClient(lookup_service_url)
    pscheduler_client = PSchedulerClient(
        pscheduler_url, parse_allowed_hosts(os.getenv("PSCHEDULER_ALLOWED_HOSTS"))
    )

    yield

    # Cleanup
    logger.info("Cleaning up resources")
    if perfsonar_client:
        await perfsonar_client.close()
    if archive_client:
        await archive_client.close()
    if lookup_client:
        await lookup_client.close()
    if pscheduler_client:
        await pscheduler_client.close()


class _BearerAuthMiddleware:
    def __init__(self, app: ASGIApp, token: bytes) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = Headers(scope=scope).getlist("authorization")
            if len(headers) == 1:
                scheme, _, credentials = headers[0].encode("latin-1").partition(b" ")
                if scheme.lower() == b"bearer" and hmac.compare_digest(
                    credentials.lstrip(b" "), self.token
                ):
                    await self.app(scope, receive, send)
                    return
            response = Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


class _AuthenticatedFastMCP(FastMCP):
    def http_app(self, *args: Any, **kwargs: Any) -> StarletteWithLifespan:
        """Require authentication before creating either web transport.

        PERFSONAR_MCP_AUTH_MODE=bearer (default): one shared bearer token.
        PERFSONAR_MCP_AUTH_MODE=oidc: OpenID Connect login, optionally with a
        group check (see perfsonar_mcp.auth).
        """
        if auth_mode() == "oidc":
            if self.auth is None:
                self.auth = oidc_auth_from_env()
            return super().http_app(*args, **kwargs)

        token = os.getenv("PERFSONAR_MCP_AUTH_TOKEN", "")
        if not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
            raise ValueError("PERFSONAR_MCP_AUTH_TOKEN must be set to a valid bearer token")
        app = super().http_app(*args, **kwargs)
        app.add_middleware(_BearerAuthMiddleware, token=token.encode("ascii"))
        return app


# Initialize FastMCP server with lifespan
mcp = _AuthenticatedFastMCP(
    name="perfsonar-mcp",
    instructions="""MCP Server for perfSONAR - Query network measurements, discover testpoints, and schedule tests.
    
Available capabilities:
- Query historical measurements with filters
- Get throughput, latency, and packet loss data
- Discover perfSONAR testpoints globally
- Schedule and monitor network tests via pScheduler
""",
    lifespan=lifespan,
)


# Measurement Archive Tools (perfSONAR 4: esmond)


@mcp.tool(tags={"archive-esmond"}, annotations={"readOnlyHint": True})
async def query_measurements(
    source: Optional[str] = None,
    destination: Optional[str] = None,
    eventType: Optional[str] = None,
    toolName: Optional[str] = None,
    timeRange: Optional[int] = None,
) -> str:
    """Query perfSONAR measurements with optional filters. Returns metadata about available measurements.

    Args:
        source: Source host/IP address
        destination: Destination host/IP address
        eventType: Event type to filter (e.g., 'throughput', 'histogram-owdelay')
        toolName: Tool name to filter (e.g., 'bwctl/iperf3', 'powstream')
        timeRange: Time range in seconds from now

    Returns:
        JSON string with measurement metadata
    """
    params = MeasurementQueryParams(
        source=source,
        destination=destination,
        event_type=eventType,
        tool_name=toolName,
        time_range=timeRange,
    )
    results = await perfsonar_client.query_measurements(params)
    return json.dumps([r.model_dump(by_alias=True) for r in results], indent=2)


@mcp.tool(tags={"archive-esmond"}, annotations={"readOnlyHint": True})
async def get_measurement_data(
    metadataKey: str,
    eventType: str,
    summaryType: Optional[str] = None,
    summaryWindow: Optional[int] = None,
    timeRange: Optional[int] = None,
) -> str:
    """Get raw time-series data for a specific measurement.

    Args:
        metadataKey: Metadata key from query results
        eventType: Event type (e.g., 'throughput', 'histogram-owdelay')
        summaryType: Summary type (e.g., 'average', 'aggregation')
        summaryWindow: Summary window in seconds
        timeRange: Time range in seconds from now

    Returns:
        JSON string with time-series measurement data
    """
    params = MeasurementDataParams(
        metadata_key=metadataKey,
        event_type=eventType,
        summary_type=summaryType,
        summary_window=summaryWindow,
        time_range=timeRange,
    )
    results = await perfsonar_client.get_measurement_data(params)
    return json.dumps([r.model_dump() for r in results], indent=2)


@mcp.tool(tags={"archive-esmond"}, annotations={"readOnlyHint": True})
async def get_throughput(
    source: str,
    destination: str,
    timeRange: int = 86400,
    summaryWindow: Optional[int] = None,
) -> str:
    """Get throughput measurements between source and destination.

    Args:
        source: Source host/IP address
        destination: Destination host/IP address
        timeRange: Time range in seconds (default: 86400 = 24 hours)
        summaryWindow: Summary window in seconds for aggregation

    Returns:
        JSON string with throughput measurement data
    """
    results = await perfsonar_client.get_throughput(source, destination, timeRange, summaryWindow)
    return json.dumps([r.model_dump(by_alias=True) for r in results], indent=2)


@mcp.tool(tags={"archive-esmond"}, annotations={"readOnlyHint": True})
async def get_latency(
    source: str,
    destination: str,
    timeRange: int = 86400,
    summaryWindow: Optional[int] = None,
) -> str:
    """Get latency/delay measurements between source and destination.

    Args:
        source: Source host/IP address
        destination: Destination host/IP address
        timeRange: Time range in seconds (default: 86400 = 24 hours)
        summaryWindow: Summary window in seconds for aggregation

    Returns:
        JSON string with latency measurement data
    """
    results = await perfsonar_client.get_latency(source, destination, timeRange, summaryWindow)
    return json.dumps([r.model_dump(by_alias=True) for r in results], indent=2)


@mcp.tool(tags={"archive-esmond"}, annotations={"readOnlyHint": True})
async def get_packet_loss(
    source: str,
    destination: str,
    timeRange: int = 86400,
    summaryWindow: Optional[int] = None,
) -> str:
    """Get packet loss measurements between source and destination.

    Args:
        source: Source host/IP address
        destination: Destination host/IP address
        timeRange: Time range in seconds (default: 86400 = 24 hours)
        summaryWindow: Summary window in seconds for aggregation

    Returns:
        JSON string with packet loss measurement data
    """
    results = await perfsonar_client.get_packet_loss(source, destination, timeRange, summaryWindow)
    return json.dumps([r.model_dump(by_alias=True) for r in results], indent=2)


@mcp.tool(tags={"archive-esmond"}, annotations={"readOnlyHint": True})
async def get_available_event_types(
    source: Optional[str] = None,
    destination: Optional[str] = None,
) -> str:
    """Get all available event types in the measurement archive.

    Args:
        source: Optional source filter
        destination: Optional destination filter

    Returns:
        JSON string with list of available event types
    """
    results = await perfsonar_client.get_available_event_types(source, destination)
    return json.dumps(results, indent=2)


# Measurement Archive Tools (perfSONAR 5: OpenSearch)


def _archive() -> ArchiveClient:
    if archive_client is None:
        raise ValueError(
            "No measurement archive configured: set PERFSONAR_ARCHIVE_URL "
            "(e.g. https://archive.example.org/opensearch), PERFSONAR_ARCHIVE_USER "
            "and PERFSONAR_ARCHIVE_PASSWORD"
        )
    return archive_client


@mcp.tool(tags={"archive-opensearch"}, annotations={"readOnlyHint": True})
async def list_archive_hosts(testType: str = "rtt", hours: float = 24) -> str:
    """List source and destination host names recorded in the measurement archive.

    The archive records hosts by the names the tests used (e.g. 'ps1' and
    'ps1-100g.example.net' are different meshes). Use these exact names for
    get_archive_results.

    Args:
        testType: throughput, rtt, latencybg or trace (default: rtt)
        hours: How far back to look (default: 24)

    Returns:
        JSON with sources and destinations, each with a result count
    """
    return json.dumps(await _archive().hosts(testType, hours), indent=2)


@mcp.tool(tags={"archive-opensearch"}, annotations={"readOnlyHint": True})
async def get_archive_results(
    testType: str,
    source: Optional[str] = None,
    dest: Optional[str] = None,
    hours: float = 24,
    limit: int = 20,
    ipVersion: Optional[int] = None,
) -> str:
    """Get recent measurement results from the archive, newest first, with a summary.

    Test types and units: throughput (Mbit/s, retransmits), rtt (ping, ms,
    loss), latencybg (one-way delay from the regular latency tests, ms, loss,
    clock error), trace (hops).

    Args:
        testType: throughput, rtt, latencybg or trace
        source: Exact source host name as recorded (see list_archive_hosts)
        dest: Exact destination host name as recorded
        hours: How far back to look (default: 24, max: 744)
        limit: Number of most recent results to list (default: 20, max: 200);
            the summary covers all matching results
        ipVersion: 4 or 6 to restrict to one address family

    Returns:
        JSON with count, summary (mean/min/max, loss, failures) and results
    """
    return json.dumps(
        await _archive().results(testType, source, dest, hours, limit, ipVersion), indent=2
    )


# Lookup Service Tools


@mcp.tool()
async def lookup_testpoints(
    serviceType: Optional[str] = None,
    locationCity: Optional[str] = None,
    locationCountry: Optional[str] = None,
) -> str:
    """Find perfSONAR testpoints using the lookup service.

    Args:
        serviceType: Service type filter (e.g., 'bwctl', 'owamp')
        locationCity: City filter (e.g., 'Chicago', 'London')
        locationCountry: Country filter (e.g., 'US', 'GB')

    Returns:
        JSON string with list of matching testpoints
    """
    results = await lookup_client.find_testpoints(serviceType, locationCity, locationCountry)
    return json.dumps([r.model_dump(by_alias=True) for r in results], indent=2)


@mcp.tool()
async def find_pscheduler_services(
    locationCity: Optional[str] = None,
    locationCountry: Optional[str] = None,
) -> str:
    """Find pScheduler services for running tests.

    Args:
        locationCity: City filter (e.g., 'Chicago', 'London')
        locationCountry: Country filter (e.g., 'US', 'GB')

    Returns:
        JSON string with list of pScheduler services
    """
    results = await lookup_client.find_pscheduler_services(locationCity, locationCountry)
    return json.dumps([r.model_dump(by_alias=True) for r in results], indent=2)


# pScheduler Tools


def _scheduled(result: PSchedulerTaskResponse) -> str:
    """The scheduling response, with what to do when the run is not known yet."""
    data = result.model_dump()
    if not result.run:
        data["note"] = (
            "pScheduler has not scheduled the run yet; pass the task URL to "
            "get_test_status or get_test_result."
        )
    return json.dumps(data, indent=2)


def _requester(tool: str, **args: Any) -> dict:
    """Log who called a write tool and return the task reference that records it."""
    try:
        user = token_user(get_access_token())
    except Exception:
        user = None
    logger.info("audit: %s by %s %s", tool, user or "unauthenticated", json.dumps(args))
    ref: dict = {"tool": tool}
    if user:
        ref["user"] = user
    return {"perfsonar-mcp": ref}


@mcp.tool()
async def schedule_throughput_test(
    dest: str,
    source: Optional[str] = None,
    duration: str = "PT30S",
    slip: str = THROUGHPUT_SLIP,
    ipVersion: Optional[IPVersion] = None,
    parallel: Optional[Annotated[int, Field(ge=1, le=16)]] = None,
) -> str:
    """Schedule a throughput test using pScheduler.

    On a long path one TCP stream is often limited by the receiver's window
    (window / RTT); use parallel streams to see what the path can carry.

    Args:
        dest: Destination host for the test
        source: Optional source host (if not specified, uses pScheduler host)
        duration: Test duration in ISO 8601 format (e.g., 'PT30S' for 30 seconds)
        slip: How long pScheduler may delay the start to find a time free on
            both hosts, ISO 8601 (default 'PT30M'; busy public nodes need it)
        ipVersion: 4 or 6 to force IPv4 or IPv6 (default: as the names resolve)
        parallel: Number of parallel TCP streams, 1-16 (default: 1)

    Returns:
        JSON with the task URL and the run URL for status checks
    """
    ref = _requester(
        "schedule_throughput_test",
        source=source,
        dest=dest,
        duration=duration,
        ipVersion=ipVersion,
        parallel=parallel,
    )
    result = await pscheduler_client.schedule_throughput_test(
        source, dest, duration, slip, reference=ref, ip_version=ipVersion, parallel=parallel
    )
    return _scheduled(result)


@mcp.tool()
async def schedule_latency_test(
    dest: str,
    source: Optional[str] = None,
    packetCount: int = 600,
    packetInterval: float = 0.1,
    slip: str = "PT10M",
    ipVersion: Optional[IPVersion] = None,
) -> str:
    """Schedule a latency test using pScheduler.

    Args:
        dest: Destination host for the test
        source: Optional source host (if not specified, uses pScheduler host)
        packetCount: Number of packets to send (default: 600)
        packetInterval: Interval between packets in seconds (default: 0.1)
        slip: Schedule slip time in ISO 8601 format (e.g., 'PT10M' for 10 minutes)
        ipVersion: 4 or 6 to force IPv4 or IPv6 (default: as the names resolve)

    Returns:
        JSON with the task URL and the run URL for status checks
    """
    ref = _requester(
        "schedule_latency_test",
        source=source,
        dest=dest,
        packetCount=packetCount,
        ipVersion=ipVersion,
    )
    result = await pscheduler_client.schedule_latency_test(
        source, dest, packetCount, packetInterval, slip, reference=ref, ip_version=ipVersion
    )
    return _scheduled(result)


@mcp.tool()
async def schedule_rtt_test(
    dest: str,
    count: int = 10,
    slip: str = "PT10M",
    source: Optional[str] = None,
    ipVersion: Optional[IPVersion] = None,
) -> str:
    """Schedule an RTT (ping) test from source to dest using pScheduler.

    Args:
        dest: Destination host for the test
        count: Number of pings (default: 10)
        slip: Schedule slip time in ISO 8601 format (e.g., 'PT10M' for 10 minutes)
        source: Host that sends the pings (default: the configured perfSONAR host)
        ipVersion: 4 or 6 to force IPv4 or IPv6 (default: as the names resolve)

    Returns:
        JSON with the task URL and the run URL for status checks
    """
    ref = _requester("schedule_rtt_test", source=source, dest=dest, count=count, ipVersion=ipVersion)
    result = await pscheduler_client.schedule_rtt_test(
        dest, count, slip, source=source, reference=ref, ip_version=ipVersion
    )
    return _scheduled(result)


@mcp.tool()
async def schedule_trace_test(
    dest: str,
    source: Optional[str] = None,
    slip: str = "PT10M",
    ipVersion: Optional[IPVersion] = None,
) -> str:
    """Schedule a trace (traceroute) test from source to dest using pScheduler.

    Args:
        dest: Destination host for the test
        source: Host that runs the trace (default: the configured perfSONAR host)
        slip: Schedule slip time in ISO 8601 format (e.g., 'PT10M' for 10 minutes)
        ipVersion: 4 or 6 to force IPv4 or IPv6 (default: as the names resolve)

    Returns:
        JSON with the task URL and the run URL for status checks
    """
    ref = _requester("schedule_trace_test", source=source, dest=dest, ipVersion=ipVersion)
    result = await pscheduler_client.schedule_trace_test(
        dest, source, slip, reference=ref, ip_version=ipVersion
    )
    return _scheduled(result)


@mcp.tool(annotations={"readOnlyHint": True})
async def get_schedule(host: Optional[str] = None, hours: float = 1.0) -> str:
    """List runs on a host's pScheduler schedule, from now for the given hours.

    Use it before a throughput test to avoid overlapping the regular mesh tests.

    Args:
        host: pScheduler host (default: the configured perfSONAR host)
        hours: How far ahead to look, up to 24 (default: 1)

    Returns:
        JSON list of runs: start, end, state, test type, source, dest, tool, task URL
    """
    return json.dumps(await pscheduler_client.get_schedule(host, hours), indent=2)


@mcp.tool(annotations={"destructiveHint": True})
async def cancel_test(taskUrl: str) -> str:
    """Cancel (delete) a pScheduler task, e.g. one scheduled by mistake.

    Args:
        taskUrl: Task URL from the test scheduling response

    Returns:
        JSON with the cancelled task URL
    """
    _requester("cancel_test", taskUrl=taskUrl)
    await pscheduler_client.cancel_task(taskUrl)
    return json.dumps({"cancelled": taskUrl})


@mcp.tool()
async def get_test_status(runUrl: str) -> str:
    """Get status of a pScheduler test run.

    Args:
        runUrl: Run URL from the scheduling response, or the task URL for its
            latest run (use it when the response had no run URL yet)

    Returns:
        JSON with the state; "errors" says why a run failed or never started
        (state "nonstart": e.g. no time free on both hosts within the slip)
    """
    status = await pscheduler_client.get_run_status(runUrl)
    data = status.model_dump(by_alias=True, exclude={"result"}, exclude_none=True)
    if status.state == "nonstart" and "conflict" in (status.errors or ""):
        data["hint"] = "Schedule it again with a longer slip, or a shorter duration."
    return json.dumps(data, indent=2)


@mcp.tool()
async def get_test_result(runUrl: str, full: bool = False) -> str:
    """Get result of a completed pScheduler test.

    Args:
        runUrl: Run URL from the scheduling response, or the task URL for its latest run
        full: Also return the tool's full measurement (all intervals, packets, hops)

    Returns:
        JSON with "succeeded" and a short "summary" (throughput in Mbps as
        received, RTT/latency in ms, trace hops); "error" and the tool's
        "diags" if it failed; or a message if the test has not completed yet
    """
    result = await pscheduler_client.get_result(runUrl)
    if not result:
        return json.dumps({"message": "Test not completed yet"})
    data: dict = {"succeeded": result.succeeded}
    if result.error:
        data["error"] = result.error
    if not result.succeeded and result.diags:
        # The tool's own output says why; it is only needed when it failed
        data["diags"] = result.diags[-2000:]
    summary = summarize(result.result or {})
    if summary:
        data["summary"] = summary
    if result.result and (full or not summary):
        data["result"] = result.result
    return json.dumps(data, indent=2)


# Resources


@mcp.resource("perfsonar://archive", tags={"archive-esmond"})
async def get_archive() -> str:
    """Get overview of the perfSONAR measurement archive"""
    measurements = await perfsonar_client.query_measurements()
    return json.dumps([m.model_dump(by_alias=True) for m in measurements], indent=2)


# Archive backend: only the tools that can work are offered


def archive_backend() -> str:
    """'opensearch' when PERFSONAR_ARCHIVE_URL is set (perfSONAR 5), else 'esmond'."""
    return "opensearch" if os.getenv("PERFSONAR_ARCHIVE_URL", "").strip() else "esmond"


def select_archive_tools() -> str:
    """Show the archive tools of the configured backend and hide the other ones."""
    backend = archive_backend()
    other = "esmond" if backend == "opensearch" else "opensearch"
    mcp.enable(tags={f"archive-{backend}"})
    mcp.disable(tags={f"archive-{other}"})
    return backend


select_archive_tools()


def main():
    """Main entry point for web server"""
    mcp.run()


if __name__ == "__main__":
    main()
