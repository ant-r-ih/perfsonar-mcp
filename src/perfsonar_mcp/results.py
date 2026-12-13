"""
Short summaries of pScheduler results, for a person or a model to read.

A finished run carries the tool's merged result (the run's ``result`` or
``result-merged``, or ``<run>/result``). Its shape depends on the test:

- throughput: ``summary.summary`` (sender ``throughput-bits``,
  ``receiver-throughput-bits``, ``retransmits``), ``summary.streams``
  (``rtt`` in microseconds), ``intervals``
- rtt: ``sent``/``received``/``loss`` and ``min``/``mean``/``max`` as ISO 8601
  durations, ``roundtrips``
- latency (owping, powstream): ``packets-sent``/``packets-lost``,
  ``histogram-latency`` (milliseconds -> count), ``max-clock-error``
- trace: ``paths``, a list of paths, each a list of hops

``diags`` holds the tool's raw output (for iperf3 its whole JSON report and
the one-time ``--username``), so it is never part of a summary.
"""

import re
from typing import Any, Dict, List, Optional

_ISO_SECONDS = re.compile(r"^P(?:T(?:(\d+(?:\.\d+)?)H)?(?:(\d+(?:\.\d+)?)M)?(?:(\d+(?:\.\d+)?)S)?)?$")

# Kept out of the measurement itself
_ENVELOPE = ("succeeded", "error", "diags", "schema")


def iso_seconds(value: Any) -> Optional[float]:
    """Seconds in an ISO 8601 duration such as ``PT0.002999S``; None if not one."""
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return None
    match = _ISO_SECONDS.match(value.strip())
    if not match or value.strip() in ("P", "PT"):
        return None
    hours, minutes, seconds = (float(x) if x else 0.0 for x in match.groups())
    return hours * 3600 + minutes * 60 + seconds


def _round(value: Optional[float], digits: int = 3) -> Optional[float]:
    return round(value, digits) if isinstance(value, (int, float)) else None


def _ms(value: Any) -> Optional[float]:
    seconds = iso_seconds(value)
    return _round(seconds * 1e3) if seconds is not None else None


def _mbps(bits: Any) -> Optional[float]:
    return _round(bits / 1e6, 1) if isinstance(bits, (int, float)) else None


def measurement(data: Dict[str, Any]) -> Dict[str, Any]:
    """The measurement part of a merged result: everything but the envelope.

    Older code expected it nested under ``result``; accept that too.
    """
    nested = data.get("result")
    if isinstance(nested, dict) and set(data) <= set(_ENVELOPE) | {"result"}:
        return nested
    return {k: v for k, v in data.items() if k not in _ENVELOPE}


def test_type_of(result: Dict[str, Any]) -> Optional[str]:
    """Guess the test type from the shape of a merged result."""
    if isinstance(result.get("summary"), dict) and "intervals" in result:
        return "throughput"
    if "roundtrips" in result or ("sent" in result and "mean" in result):
        return "rtt"
    if "paths" in result:
        return "trace"
    if "histogram-latency" in result or "packets-sent" in result:
        return "latency"
    return None


def _throughput(result: Dict[str, Any]) -> Dict[str, Any]:
    outer = result.get("summary") or {}
    total = outer.get("summary") or {}
    streams = outer.get("streams") or []
    rtts = [s["rtt"] for s in streams if isinstance(s, dict) and isinstance(s.get("rtt"), (int, float))]
    receiver = total.get("receiver-throughput-bits")
    summary: Dict[str, Any] = {
        # What arrived at the receiver; the sender figure counts data that
        # only reached the local socket buffer, and is higher on long paths.
        "mbps": _mbps(receiver if receiver is not None else total.get("throughput-bits")),
        "receiver_mbps": _mbps(receiver),
        "sender_mbps": _mbps(total.get("throughput-bits")),
        "retransmits": total.get("retransmits"),
        "streams": len(streams) or None,
        "duration_s": _round(total.get("end"), 1),
        # iperf3 reports the TCP RTT in microseconds
        "rtt_ms": _round(sum(rtts) / len(rtts) / 1e3, 1) if rtts else None,
    }
    intervals = result.get("intervals") or []
    per_second = [
        _mbps((i.get("summary") or {}).get("throughput-bits"))
        for i in intervals[:120]
        if isinstance(i, dict)
    ]
    if per_second:
        summary["interval_mbps"] = per_second
    return summary


def _rtt(result: Dict[str, Any]) -> Dict[str, Any]:
    roundtrips = result.get("roundtrips") or []
    first = next((r for r in roundtrips if isinstance(r, dict) and r.get("ip")), {})
    return {
        "sent": result.get("sent"),
        "received": result.get("received"),
        "loss": result.get("loss"),
        "min_ms": _ms(result.get("min")),
        "mean_ms": _ms(result.get("mean")),
        "max_ms": _ms(result.get("max")),
        "stddev_ms": _ms(result.get("stddev")),
        "dest_ip": first.get("ip"),
    }


def _latency(result: Dict[str, Any]) -> Dict[str, Any]:
    sent = result.get("packets-sent")
    lost = result.get("packets-lost")
    histogram: List[tuple] = []
    for key, count in (result.get("histogram-latency") or {}).items():
        try:
            histogram.append((float(key), int(count)))
        except (TypeError, ValueError):
            continue
    histogram.sort()
    summary: Dict[str, Any] = {
        "sent": sent,
        "received": result.get("packets-received"),
        "lost": lost,
        "loss": _round(lost / sent, 6) if isinstance(lost, int) and isinstance(sent, int) and sent else None,
        "max_clock_error_ms": result.get("max-clock-error"),
    }
    total = sum(c for _, c in histogram)
    if total:
        summary["min_ms"] = histogram[0][0]
        summary["max_ms"] = histogram[-1][0]
        seen = 0
        for value, count in histogram:
            seen += count
            if seen * 2 >= total:
                summary["median_ms"] = value
                break
    return summary


def _trace(result: Dict[str, Any]) -> Dict[str, Any]:
    paths = [p for p in result.get("paths") or [] if isinstance(p, list)]
    path = paths[0] if paths else []
    hops = []
    for hop in path:
        if not isinstance(hop, dict) or not (hop.get("ip") or hop.get("hostname")):
            hops.append("*")
            continue
        name = hop.get("hostname") or hop.get("ip")
        rtt = _ms(hop.get("rtt"))
        hops.append(f"{name} ({rtt} ms)" if rtt is not None else name)
    summary: Dict[str, Any] = {"hops": hops}
    if len(paths) > 1:
        summary["paths"] = len(paths)
    return summary


_SUMMARIES = {"throughput": _throughput, "rtt": _rtt, "latency": _latency, "trace": _trace}


def summarize(result: Dict[str, Any], test_type: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """A short summary of a merged result's measurement, or None if the type is unknown."""
    test_type = test_type or test_type_of(result)
    make = _SUMMARIES.get(test_type or "")
    if make is None:
        return None
    summary = {k: v for k, v in make(result).items() if v is not None}
    return {"type": test_type, **summary}
