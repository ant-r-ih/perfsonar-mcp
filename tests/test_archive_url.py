"""Tests for where the archive client looks for the measurement archive."""

import httpx
import pytest

from perfsonar_mcp.client import PerfSONARClient
from perfsonar_mcp.types import MeasurementDataParams, PerfSONARConfig, TimeSeriesDataPoint


def base_url(**config: str) -> str:
    return PerfSONARClient(PerfSONARConfig(host="ps.example", **config)).base_url


def test_archive_defaults_to_https_on_the_perfsonar_host(monkeypatch) -> None:
    monkeypatch.delenv("PERFSONAR_ARCHIVE_URL", raising=False)
    assert base_url() == "https://ps.example/esmond/perfsonar/archive"


@pytest.mark.parametrize(
    "value", ["http://archive.example:8080/archive", "http://archive.example:8080/archive/"]
)
def test_archive_url_setting_replaces_the_default(monkeypatch, value: str) -> None:
    monkeypatch.setenv("PERFSONAR_ARCHIVE_URL", value)
    assert base_url() == "http://archive.example:8080/archive"


def test_empty_archive_url_setting_means_the_default(monkeypatch) -> None:
    monkeypatch.setenv("PERFSONAR_ARCHIVE_URL", "")
    assert base_url() == "https://ps.example/esmond/perfsonar/archive"


def test_configured_base_url_wins_over_the_setting(monkeypatch) -> None:
    monkeypatch.setenv("PERFSONAR_ARCHIVE_URL", "https://other.example/archive")
    assert base_url(base_url="https://mine.example/archive") == "https://mine.example/archive"


# A metadata record in the shape a perfSONAR 5 archive returns, with example values.
ARCHIVE_RECORD = {
    "destination": "192.0.2.2",
    "event-types": [
        {
            "base-uri": "/esmond/perfsonar/archive/key-1/failures/base/0",
            "event-type": "failures",
            "summaries": [],
            "time-updated": 1700000000,
        }
    ],
    "input-destination": "b.example",
    "input-source": "a.example",
    "measurement-agent": "192.0.2.1",
    "metadata-count-total": 1,
    "metadata-key": "key-1",
    "pscheduler-test-type": "trace",
    "source": "192.0.2.1",
    "subject-type": "point-to-point",
    "time-duration": 8.0,
    "tool-name": "pscheduler/traceroute",
    "uri": "/esmond/perfsonar/archive/key-1",
    "url": "https://archive.example/esmond/perfsonar/archive/key-1",
}


@pytest.mark.asyncio
async def test_query_reads_an_archive_record() -> None:
    client = PerfSONARClient(PerfSONARConfig(host="archive.example"))
    await client.client.aclose()
    client.client = httpx.AsyncClient(
        base_url=client.base_url,
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=[ARCHIVE_RECORD])),
    )

    measurements = await client.query_measurements()

    assert [m.subject_type for m in measurements] == ["point-to-point"]
    await client.close()


# Packet loss as a perfSONAR 5 archive lists it: the data paths are the archive's
# own, and the summary path ("aggregations") is not its summary-type.
LOSS_RECORD = {
    **ARCHIVE_RECORD,
    "event-types": [
        {
            "base-uri": "/esmond/perfsonar/archive/key-1/packet-loss-rate/base/0",
            "event-type": "packet-loss-rate",
            "summaries": [
                {
                    "event-type": "packet-loss-rate",
                    "summary-type": "aggregation",
                    "summary-window": 300,
                    "uri": "/esmond/perfsonar/archive/key-1/packet-loss-rate/aggregations/300",
                }
            ],
            "time-updated": 1700000000,
        }
    ],
}
ARCHIVE = "https://archive.example/esmond/perfsonar/archive"


def archive_client(requests: list) -> PerfSONARClient:
    """An archive client whose archive holds LOSS_RECORD and one data point."""

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        if request.url.path.endswith("/archive/"):
            return httpx.Response(200, json=[LOSS_RECORD])
        if request.url.path.endswith("/key-1"):
            return httpx.Response(200, json=LOSS_RECORD)
        return httpx.Response(200, json=[{"ts": 1700000060, "val": 0.0}])

    client = PerfSONARClient(PerfSONARConfig(host="archive.example"))
    client.client = httpx.AsyncClient(
        base_url=client.base_url, transport=httpx.MockTransport(handler)
    )
    return client


@pytest.mark.asyncio
async def test_data_is_read_from_the_path_the_archive_lists() -> None:
    requests: list = []
    data = await archive_client(requests).get_measurement_data(
        MeasurementDataParams(metadata_key="key-1", event_type="packet-loss-rate")
    )
    assert [(d.ts, d.val) for d in data] == [(1700000060, 0.0)]
    assert requests == [f"{ARCHIVE}/key-1", f"{ARCHIVE}/key-1/packet-loss-rate/base/0"]


@pytest.mark.parametrize("summary_type", ["aggregation", "aggregations"])
@pytest.mark.asyncio
async def test_summary_data_is_read_from_the_path_the_archive_lists(summary_type: str) -> None:
    requests: list = []
    await archive_client(requests).get_measurement_data(
        MeasurementDataParams(
            metadata_key="key-1",
            event_type="packet-loss-rate",
            summary_type=summary_type,
            summary_window=300,
        )
    )
    assert requests[-1] == f"{ARCHIVE}/key-1/packet-loss-rate/aggregations/300"


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"event_type": "throughput"}, "no throughput data"),
        (
            {"event_type": "packet-loss-rate", "summary_type": "average", "summary_window": 60},
            "no average/60 summary.*aggregation/300",
        ),
    ],
)
@pytest.mark.asyncio
async def test_data_the_archive_does_not_list_is_an_error(params: dict, message: str) -> None:
    with pytest.raises(Exception, match=message):
        await archive_client([]).get_measurement_data(
            MeasurementDataParams(metadata_key="key-1", **params)
        )


@pytest.mark.asyncio
async def test_packet_loss_reads_each_series_without_refetching_its_record() -> None:
    requests: list = []
    results = await archive_client(requests).get_packet_loss("a.example", "b.example", 3600)
    assert [d.val for d in results[0].data] == [0.0]
    assert requests == [
        f"{ARCHIVE}/?source=a.example&destination=b.example&event-type=packet-loss-rate",
        f"{ARCHIVE}/key-1/packet-loss-rate/base/0?time-range=3600",
    ]


@pytest.mark.parametrize(
    "val",
    [{"10.1": 4, "10.2": 6}, {"maximum": 10.2, "mean": 10.16, "mode": [10.2]}],
)
def test_histogram_and_statistics_points_are_kept(val: dict) -> None:
    """Latency values are histograms, or statistics objects when summarized."""
    assert TimeSeriesDataPoint.model_validate({"ts": 1700000060, "val": val}).val == val
