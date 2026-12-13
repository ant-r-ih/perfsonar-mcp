"""
Client for perfSONAR pScheduler API
"""

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, FrozenSet, Iterable, List, Optional
from urllib.parse import unquote, urlsplit

import httpx

from .results import measurement
from .tls import tls_verify
from .types import (
    LatencyTestSpec,
    PSchedulerResult,
    PSchedulerRunStatus,
    PSchedulerTaskRequest,
    PSchedulerTaskResponse,
    PSchedulerTestSpec,
    RTTTestSpec,
    ThroughputTestSpec,
    TraceTestSpec,
)

logger = logging.getLogger(__name__)

# Seconds to wait for the first run of a new task. A test with a remote
# participant (throughput, latency) is only scheduled after the lead has
# agreed a time with it, which took over 5 s with a busy node 166 ms away.
RUN_WAIT = 30.0

# Default slip for throughput: busy nodes (a public node runs a throughput
# test every few minutes) need a wide window, or pScheduler gives up with
# "too many scheduling conflicts" (a nonstart run).
THROUGHPUT_SLIP = "PT30M"

# Run states that never get a result
NO_RESULT_STATES = ("nonstart", "missed", "canceled", "preempted")


def _to_result(data: Dict[str, Any]) -> PSchedulerResult:
    """A PSchedulerResult from a merged result: envelope fields plus the measurement."""
    return PSchedulerResult(
        succeeded=bool(data.get("succeeded")),
        error=data.get("error"),
        diags=data.get("diags"),
        result=measurement(data),
    )

_HOSTNAME = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*")


def parse_allowed_hosts(value: Optional[str]) -> FrozenSet[str]:
    """Parse PSCHEDULER_ALLOWED_HOSTS: comma-separated hostnames, nothing else."""
    hosts = {h.strip().lower() for h in (value or "").split(",")} - {""}
    for host in hosts:
        if not _HOSTNAME.fullmatch(host):
            raise ValueError(f"PSCHEDULER_ALLOWED_HOSTS entry is not a hostname: {host!r}")
    return frozenset(hosts)


class PSchedulerClient:
    """Client for perfSONAR pScheduler API"""

    def __init__(self, base_url: str, allowed_hosts: Iterable[str] = ()):
        """
        Initialize pScheduler client

        Args:
            base_url: Base URL for pScheduler API (e.g., https://host/pscheduler)
            allowed_hosts: Other pScheduler hosts tasks may be submitted to and read from
        """
        if not base_url:
            raise ValueError("base_url cannot be empty")
        self.base_url = base_url.rstrip("/")
        try:
            parts = urlsplit(self.base_url)
            self._base = httpx.URL(self.base_url)
            if (
                self._base.scheme not in ("http", "https")
                or not self._base.host
                or parts.username is not None
                or parts.password is not None
                or "?" in self.base_url
                or "#" in self.base_url
                or "\\" in self.base_url
                or any(c.isspace() or ord(c) < 32 for c in self.base_url)
            ):
                raise ValueError("Invalid pScheduler base URL")
        except (ValueError, httpx.InvalidURL) as e:
            raise ValueError("Invalid pScheduler base URL") from e
        self.allowed_hosts = frozenset(h.lower() for h in allowed_hosts) | {self._base.host}
        logger.info(f"Initializing PSchedulerClient with base URL: {self.base_url}")
        self.client = httpx.AsyncClient(
            timeout=60.0,
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            verify=tls_verify(),
        )

    def _scheduler_url(self, host: str) -> str:
        """Return the pScheduler URL for a host, which must be an allowed host."""
        if host.lower() not in self.allowed_hosts:
            raise ValueError(f"{host!r} is not an allowed pScheduler host")
        return f"https://{host.lower()}/pscheduler"

    def _is_base_origin(self, target: httpx.URL) -> bool:
        return (target.scheme, target.host, target.port) == (
            self._base.scheme,
            self._base.host,
            self._base.port,
        )

    def _scheduler_base(self, trusted_url: str) -> str:
        """Return the base URL of the scheduler that owns a URL accepted by _trusted_url."""
        target = httpx.URL(trusted_url)
        if self._is_base_origin(target):
            return self.base_url
        return self._scheduler_url(target.host)

    def _trusted_url(self, url: str, scheduler_base: Optional[str] = None) -> str:
        """
        Resolve a pScheduler URL and require an allowed origin and base path.

        Relative paths are resolved against scheduler_base, which defaults to the
        configured base URL.
        """
        try:
            if (
                not url
                or "\\" in url
                or "?" in url
                or "#" in url
                or any(c.isspace() or ord(c) < 32 for c in url)
            ):
                raise ValueError("Invalid pScheduler URL")
            parts = urlsplit(url)
            if parts.username is not None or parts.password is not None:
                raise ValueError("Invalid pScheduler URL")
            if (
                not parts.scheme
                and not parts.netloc
                and url.startswith("/")
                and not url.startswith("//")
            ):
                url = f"{scheduler_base or self.base_url}{url}"
            target = httpx.URL(url)
            on_base = self._is_base_origin(target)
            on_listed = (
                target.scheme == "https"
                and target.port is None
                and target.host in self.allowed_hosts
            )
            if target.scheme not in ("http", "https") or not (on_base or on_listed):
                raise ValueError("pScheduler URL is not on an allowed origin")

            path = target.raw_path.decode("ascii")
            while True:
                decoded = unquote(path)
                if decoded == path:
                    break
                if (
                    decoded.count("/") != path.count("/")
                    or any(c in "\\?#" or c.isspace() or ord(c) < 32 for c in decoded)
                ):
                    raise ValueError("Invalid pScheduler URL path")
                path = decoded
            if any(part in (".", "..") for part in path.split("/")):
                raise ValueError("Invalid pScheduler URL path")
            base_path = self._base.path.rstrip("/") if on_base else "/pscheduler"
            if base_path and path != base_path and not path.startswith(f"{base_path}/"):
                raise ValueError("pScheduler URL is outside the configured base path")
            return str(target)
        except (ValueError, httpx.InvalidURL) as e:
            raise ValueError(f"Invalid or untrusted pScheduler URL: {e}") from e

    async def close(self):
        """Close the HTTP client"""
        logger.debug("Closing PSchedulerClient HTTP connection")
        await self.client.aclose()

    async def create_task(
        self, task_request: PSchedulerTaskRequest, run_wait: float = RUN_WAIT
    ) -> PSchedulerTaskResponse:
        """
        Create a new pScheduler task

        Args:
            task_request: The task request specification
            run_wait: Seconds to wait for pScheduler to schedule the first run
                (its URL is returned as ``run``); 0 to not wait. With a remote
                participant this takes a while: the lead asks it for free time.

        Returns:
            Task response with task URL and, when available, the first run URL
        """
        logger.info(f"Creating pScheduler task of type: {task_request.test.type}")
        logger.debug(f"Task request: {task_request}")
        try:
            url = f"{self.base_url}/tasks"
            payload = task_request.model_dump(exclude_none=True)
            logger.info(f"POST {url}")
            logger.debug(f"Request payload: {json.dumps(payload, indent=2)}")

            response = await self.client.post(url, json=payload)
            logger.debug(f"Response status: {response.status_code}")
            response.raise_for_status()

            data = response.json()
            if isinstance(data, str):
                data = {"task": data}
            result = PSchedulerTaskResponse.model_validate(data)
            logger.info(f"Task created successfully: {result.task}")
        except httpx.HTTPStatusError as e:
            logger.error(f"HTTP error creating task: {e.response.status_code}")
            raise Exception(f"Failed to create task: {e.response.status_code} - {e.response.text}")
        except Exception as e:
            logger.error(f"Error creating task: {str(e)}")
            raise Exception(f"Failed to create task: {str(e)}")

        if result.run is None and run_wait > 0:
            result.run = await self._first_run(result.task, run_wait)
        return result

    async def _first_run(self, task_url: str, wait: float) -> Optional[str]:
        """The first run URL of a task, polling up to ``wait`` seconds; None if none yet."""
        try:
            runs_url = self._trusted_url(f"{task_url.rstrip('/')}/runs")
        except ValueError:
            logger.warning(f"Task URL is not on an allowed origin: {task_url!r}")
            return None
        deadline = asyncio.get_running_loop().time() + wait
        while True:
            try:
                response = await self.client.get(runs_url, follow_redirects=False)
                if response.status_code == 200:
                    runs = response.json()
                    if isinstance(runs, dict):
                        runs = runs.get("runs", [])
                    if runs:
                        return self._trusted_url(runs[0], self._scheduler_base(runs_url))
            except Exception as e:  # the task exists; the run URL is a convenience
                logger.debug(f"Could not list runs of {task_url}: {e}")
            if asyncio.get_running_loop().time() >= deadline:
                return None
            await asyncio.sleep(0.5)

    def _lead_url(self, lead: Optional[str]) -> str:
        """pScheduler URL of the host that leads a test: ``lead``, else the base host."""
        return self._scheduler_url(lead) if lead else self.base_url

    async def _schedule(
        self,
        test_type: str,
        spec: Dict[str, Any],
        lead: Optional[str],
        slip: str,
        reference: Optional[Dict[str, Any]],
    ) -> PSchedulerTaskResponse:
        scheduler_url = self._lead_url(lead)
        logger.info(f"Using pScheduler at: {scheduler_url}")
        task_request = PSchedulerTaskRequest(
            test=PSchedulerTestSpec(type=test_type, spec=spec),
            schedule={"slip": slip},
            reference=reference,
        )
        # A temporary client for this scheduler, limited to the same hosts
        client = PSchedulerClient(scheduler_url, self.allowed_hosts)
        try:
            return await client.create_task(task_request)
        finally:
            await client.close()

    async def schedule_throughput_test(
        self,
        source: Optional[str],
        dest: str,
        duration: str = "PT30S",
        slip: str = THROUGHPUT_SLIP,
        reference: Optional[Dict[str, Any]] = None,
        ip_version: Optional[int] = None,
        parallel: Optional[int] = None,
    ) -> PSchedulerTaskResponse:
        """
        Schedule a throughput test

        The task is submitted to the source's pScheduler, or to the base host
        when no source is given (the base host is then the sender).

        Args:
            source: Source host (None for the base host)
            dest: Destination host
            duration: Test duration in ISO 8601 format (e.g., PT30S for 30 seconds)
            slip: Schedule slip time in ISO 8601 format (e.g., PT10M for 10 minutes)
            reference: Free-form JSON stored with the task (e.g. who asked for it)
            ip_version: 4 or 6 to force the address family (None: as resolved)
            parallel: Number of parallel TCP streams, 1-16 (None: the tool's default, 1)

        Returns:
            Task response
        """
        logger.info(
            f"Scheduling throughput test from {source or 'base host'} to {dest} with duration {duration}"
        )
        spec = ThroughputTestSpec(
            source=source, dest=dest, duration=duration, ip_version=ip_version, parallel=parallel
        )
        return await self._schedule(
            "throughput", spec.model_dump(by_alias=True, exclude_none=True), source, slip, reference
        )

    async def schedule_latency_test(
        self,
        source: Optional[str],
        dest: str,
        packet_count: int = 600,
        packet_interval: float = 0.1,
        slip: str = "PT10M",
        reference: Optional[Dict[str, Any]] = None,
        ip_version: Optional[int] = None,
    ) -> PSchedulerTaskResponse:
        """
        Schedule a latency (one-way delay) test

        Args:
            source: Source host (None for the base host)
            dest: Destination host
            packet_count: Number of packets to send
            packet_interval: Interval between packets in seconds
            slip: Schedule slip time in ISO 8601 format (e.g., PT10M for 10 minutes)
            reference: Free-form JSON stored with the task
            ip_version: 4 or 6 to force the address family (None: as resolved)

        Returns:
            Task response
        """
        logger.info(
            f"Scheduling latency test from {source or 'base host'} to {dest} ({packet_count} packets)"
        )
        spec = LatencyTestSpec(
            source=source,
            dest=dest,
            packet_count=packet_count,
            packet_interval=packet_interval,
            ip_version=ip_version,
        )
        return await self._schedule(
            "latency", spec.model_dump(by_alias=True, exclude_none=True), source, slip, reference
        )

    async def schedule_rtt_test(
        self,
        dest: str,
        count: int = 10,
        slip: str = "PT10M",
        source: Optional[str] = None,
        reference: Optional[Dict[str, Any]] = None,
        ip_version: Optional[int] = None,
    ) -> PSchedulerTaskResponse:
        """
        Schedule an RTT (round-trip time, ping) test from source to dest

        The ping runs on the source's pScheduler, or on the base host when no
        source is given. (It used to be submitted to dest, which pinged itself.)

        Args:
            dest: Destination host
            count: Number of pings
            slip: Schedule slip time in ISO 8601 format (e.g., PT10M for 10 minutes)
            source: Host that sends the pings (None for the base host)
            reference: Free-form JSON stored with the task
            ip_version: 4 or 6 to force the address family (None: as resolved)

        Returns:
            Task response
        """
        logger.info(f"Scheduling RTT test from {source or 'base host'} to {dest} ({count} pings)")
        spec = RTTTestSpec(source=source, dest=dest, count=count, ip_version=ip_version)
        return await self._schedule(
            "rtt", spec.model_dump(by_alias=True, exclude_none=True), source, slip, reference
        )

    async def schedule_trace_test(
        self,
        dest: str,
        source: Optional[str] = None,
        slip: str = "PT10M",
        reference: Optional[Dict[str, Any]] = None,
        ip_version: Optional[int] = None,
    ) -> PSchedulerTaskResponse:
        """
        Schedule a trace (traceroute) test from source to dest

        Args:
            dest: Destination host
            source: Host that runs the trace (None for the base host)
            slip: Schedule slip time in ISO 8601 format (e.g., PT10M for 10 minutes)
            reference: Free-form JSON stored with the task
            ip_version: 4 or 6 to force the address family (None: as resolved)

        Returns:
            Task response
        """
        logger.info(f"Scheduling trace test from {source or 'base host'} to {dest}")
        spec = TraceTestSpec(source=source, dest=dest, ip_version=ip_version)
        return await self._schedule(
            "trace", spec.model_dump(by_alias=True, exclude_none=True), source, slip, reference
        )

    async def get_schedule(self, host: Optional[str] = None, hours: float = 1.0) -> List[Dict[str, Any]]:
        """
        Runs on a host's pScheduler schedule from now for ``hours`` hours

        Args:
            host: pScheduler host (None for the base host)
            hours: How far ahead to look (0 < hours <= 24)

        Returns:
            One entry per run: start, end, state, test type, participants' spec
            summary (source, dest) and the task URL
        """
        if not 0 < hours <= 24:
            raise ValueError("hours must be > 0 and <= 24")
        base = self._lead_url(host)
        url = self._trusted_url(f"{base}/schedule", base)
        now = datetime.now(timezone.utc).replace(microsecond=0)
        params = {
            "start": now.isoformat(),
            "end": (now + timedelta(hours=hours)).isoformat(),
        }
        response = await self.client.get(url, params=params, follow_redirects=False)
        response.raise_for_status()
        entries = []
        for run in response.json() or []:
            task = run.get("task") or {}
            test = task.get("test") or {}
            spec = test.get("spec") or {}
            tool = run.get("tool") or task.get("tool")
            if isinstance(tool, dict):
                tool = tool.get("name")
            entries.append(
                {
                    "start": run.get("start-time"),
                    "end": run.get("end-time"),
                    "state": run.get("state"),
                    "test": test.get("type"),
                    "source": spec.get("source"),
                    "dest": spec.get("dest"),
                    "tool": tool,
                    "task": (task.get("href") or run.get("task-href")),
                }
            )
        return entries

    async def get_task_info(self, task_url: str) -> Dict[str, Any]:
        """
        Get information about a task

        Args:
            task_url: Full URL or path to the task

        Returns:
            Task information
        """
        logger.debug(f"Getting task info: {task_url}")
        try:
            # If it's a relative URL, prepend base_url
            if not task_url.startswith("http"):
                task_url = f"{self.base_url}{task_url}"

            response = await self.client.get(task_url)
            response.raise_for_status()

            return response.json()
        except httpx.HTTPStatusError as e:
            logger.error(f"HTTP error getting task info: {e.response.status_code}")
            raise Exception(
                f"Failed to get task info: {e.response.status_code} - {e.response.text}"
            )
        except Exception as e:
            logger.error(f"Error getting task info: {str(e)}")
            raise Exception(f"Failed to get task info: {str(e)}")

    async def get_runs(self, task_url: str) -> List[str]:
        """
        Get list of runs for a task

        Args:
            task_url: Task URL

        Returns:
            List of run URLs
        """
        task_info = await self.get_task_info(task_url)
        return task_info.get("detail", {}).get("runs", [])

    async def _resolve_run(self, url: str) -> Optional[str]:
        """A trusted run URL: ``url`` itself, or a task's latest run; None if it has none yet."""
        url = self._trusted_url(url)
        if "/tasks/" not in url or "/runs/" in url:
            return url
        runs_url = self._trusted_url(f"{url.rstrip('/')}/runs")
        logger.info(f"Fetching runs list from: {runs_url}")
        response = await self.client.get(runs_url, follow_redirects=False)
        if response.status_code == 404:
            logger.info("No runs found for task yet")
            return None
        response.raise_for_status()
        runs = response.json()
        if isinstance(runs, dict) and "runs" in runs:
            runs = runs.get("runs", [])
        if not runs:
            logger.info("No runs returned for task")
            return None
        # Use the most recent run; relative run paths belong to the task's scheduler
        run_url = self._trusted_url(runs[-1], self._scheduler_base(url))
        logger.info(f"Using run URL: {run_url}")
        return run_url

    async def get_run_status(self, run_url: str) -> PSchedulerRunStatus:
        """
        Get status of a specific run

        Args:
            run_url: Full URL or path to the run, or a task URL for its latest run

        Returns:
            Run status information (state "unscheduled" if a task has no run yet)
        """
        logger.debug(f"Getting run status: {run_url}")
        run_url = await self._resolve_run(run_url)
        if run_url is None:
            return PSchedulerRunStatus(state="unscheduled", state_display="No run scheduled yet")
        try:
            response = await self.client.get(run_url, follow_redirects=False)
            response.raise_for_status()

            data = response.json()
            status = PSchedulerRunStatus.model_validate(data)
            logger.info(f"Run status: {status.state}")
            return status
        except httpx.HTTPStatusError as e:
            logger.error(f"HTTP error getting run status: {e.response.status_code}")
            raise Exception(
                f"Failed to get run status: {e.response.status_code} - {e.response.text}"
            )
        except Exception as e:
            logger.error(f"Error getting run status: {str(e)}")
            raise Exception(f"Failed to get run status: {str(e)}")

    async def get_result(self, run_url: str) -> Optional[PSchedulerResult]:
        """
        Get result of a completed run

        Args:
            run_url: Run URL

        Returns:
            Test result or None if not available yet
        """
        logger.debug(f"Getting result for run: {run_url}")
        run_url = await self._resolve_run(run_url)
        if run_url is None:
            return None

        status = await self.get_run_status(run_url)
        logger.info(f"Run state: {status.state}")

        if status.state in NO_RESULT_STATES and not status.result:
            # It will never have a result; say why instead of "not completed yet"
            return PSchedulerResult(
                succeeded=False,
                error=status.errors or f"Run {status.state_display or status.state}",
            )

        if status.state not in ["finished", "failed"]:
            if status.result:
                logger.info("Run state not reported as finished, but result is present")
            else:
                logger.info(f"Run not completed yet, state: {status.state}")
                return None

        if status.result:
            logger.info("Test result available in status")
            return _to_result(status.result)

        # Fallback: try the /result endpoint directly
        result_url = run_url
        if not result_url.endswith("/result"):
            result_url = f"{result_url}/result"
        result_url = self._trusted_url(result_url)

        logger.info(f"Fetching result from: {result_url}")
        try:
            response = await self.client.get(result_url, follow_redirects=False)
            if response.status_code == 404 or response.status_code == 202:
                logger.info("Result not available yet")
                return None
            response.raise_for_status()
            data = response.json()
            logger.info("Test result available from /result endpoint")
            return _to_result(data)
        except httpx.HTTPStatusError as e:
            logger.error(f"HTTP error getting result: {e.response.status_code}")
            raise Exception(
                f"Failed to get test result: {e.response.status_code} - {e.response.text}"
            )
        except Exception as e:
            logger.error(f"Error getting result: {str(e)}")
            raise Exception(f"Failed to get test result: {str(e)}")

    async def cancel_task(self, task_url: str) -> bool:
        """
        Cancel a task

        Args:
            task_url: Task URL

        Returns:
            True if successfully cancelled
        """
        logger.info(f"Cancelling task: {task_url}")
        task_url = self._trusted_url(task_url)
        if not re.search(r"/tasks/[0-9a-fA-F-]{36}/?$", httpx.URL(task_url).path):
            raise ValueError("Not a pScheduler task URL")
        try:
            response = await self.client.delete(task_url, follow_redirects=False)
            response.raise_for_status()

            logger.info("Task cancelled successfully")
            return True
        except Exception as e:
            logger.error(f"Error cancelling task: {str(e)}")
            raise Exception(f"Failed to cancel task: {str(e)}")

    async def wait_for_result(
        self, run_url: str, max_wait: int = 300, poll_interval: int = 5
    ) -> PSchedulerResult:
        """
        Wait for a run to complete and return the result

        Args:
            run_url: Run URL
            max_wait: Maximum time to wait in seconds
            poll_interval: How often to check status in seconds

        Returns:
            Test result
        """
        logger.info(
            f"Waiting for test result, max_wait={max_wait}s, poll_interval={poll_interval}s"
        )
        waited = 0
        while waited < max_wait:
            result = await self.get_result(run_url)
            if result:
                logger.info(f"Test completed after {waited}s")
                return result

            await asyncio.sleep(poll_interval)
            waited += poll_interval

        logger.error(f"Test did not complete within {max_wait}s")
        raise TimeoutError(f"Test did not complete within {max_wait} seconds")
