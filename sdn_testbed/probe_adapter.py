"""
Probe adapter translating active Mininet ping/traceroute telemetry into
the canonical Sintra `measurement_*_result.json` schema.
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from statistics import mean, median
from typing import Any, Dict, List, Optional

from event_manager.anomaly_utils import calculate_jitter, calculate_percentile


_RTT_RE = re.compile(r"time[=<]\s*([0-9]+(?:\.[0-9]+)?)\s*ms", re.IGNORECASE)
_SUMMARY_RE = re.compile(
    r"(\d+)\s+packets\s+transmitted,\s+(\d+)\s+(?:packets\s+)?received.*?([0-9]+(?:\.[0-9]+)?)%\s+packet\s+loss",
    re.IGNORECASE,
)


def parse_ping_output(stdout: str, requested_count: int = 5) -> Dict[str, Any]:
    """Parse Linux iputils-ping output into Sintra latency and loss metrics."""
    rtts = [float(m.group(1)) for m in _RTT_RE.finditer(stdout or "")]
    summary_match = _SUMMARY_RE.search(stdout or "")

    if summary_match:
        packets_sent = int(summary_match.group(1))
        packets_received = int(summary_match.group(2))
        packet_loss_pct = float(summary_match.group(3))
    else:
        packets_sent = max(requested_count, len(rtts))
        packets_received = len(rtts)
        packet_loss_pct = (
            ((packets_sent - packets_received) / packets_sent) * 100.0
            if packets_sent > 0
            else 100.0
        )

    return {
        "rtts": rtts,
        "avg": mean(rtts) if rtts else None,
        "min": min(rtts) if rtts else None,
        "max": max(rtts) if rtts else None,
        "median": median(rtts) if rtts else None,
        "p95": calculate_percentile(rtts, 95) if rtts else None,
        "p99": calculate_percentile(rtts, 99) if rtts else None,
        "jitter_ms": calculate_jitter(rtts),
        "packets_sent": packets_sent,
        "packets_received": packets_received,
        "packet_loss_percentage": round(packet_loss_pct, 2),
    }


def build_sintra_measurement_payload(
    measurement_id: str,
    probe_id: str,
    target_ip: str,
    ping_metrics: Dict[str, Any],
    source_ip: str = "10.0.0.1",
    probe_country: str = "Emulated-AS1",
    timestamp_epoch: Optional[float] = None,
) -> Dict[str, Any]:
    """Wrap parsed ping metrics in Sintra's canonical fetched-measurement JSON schema."""
    ts = time.time() if timestamp_epoch is None else timestamp_epoch
    ts_iso = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    return {
        "measurement_id": str(measurement_id),
        "measurement_type": "ping",
        "target": target_ip,
        "fetched_at": ts_iso,
        "results": [
            {
                "measurement_type": "ping",
                "measurement_id": str(measurement_id),
                "probe_id": str(probe_id),
                "probe_country": probe_country,
                "source_address": source_ip,
                "target_address": target_ip,
                "timestamp": ts_iso,
                "latency_stats": {
                    "rtts": ping_metrics["rtts"],
                    "avg": ping_metrics["avg"],
                    "min": ping_metrics["min"],
                    "max": ping_metrics["max"],
                    "median": ping_metrics["median"],
                    "p95": ping_metrics["p95"],
                    "p99": ping_metrics["p99"],
                },
                "samples": [
                    {
                        "timestamp": ts,
                        "avg_rtt": ping_metrics["avg"],
                        "min_rtt": ping_metrics["min"],
                        "max_rtt": ping_metrics["max"],
                        "packet_loss_percentage": ping_metrics["packet_loss_percentage"],
                    }
                ],
                "packet_loss_percentage": ping_metrics["packet_loss_percentage"],
                "packets_sent": ping_metrics["packets_sent"],
                "packets_received": ping_metrics["packets_received"],
            }
        ],
    }


def run_mininet_ping(
    host: Any,
    target_ip: str = "10.0.0.2",
    count: int = 5,
    interval_s: float = 0.2,
    timeout_s: int = 2,
) -> Dict[str, Any]:
    """Execute an active ICMP ping probe inside a Mininet host and return parsed metrics."""
    cmd = f"ping -c {count} -i {interval_s} -W {timeout_s} {target_ip}"
    stdout = host.cmd(cmd)
    return parse_ping_output(stdout, requested_count=count)


def parse_iperf3_udp_json(raw_json: str) -> Dict[str, Any]:
    """Parse `iperf3 -u -J` JSON output into real-time UDP QoE metrics.

    Handles both client-side and server-side JSON outputs gracefully, extracting
    throughput (Mbps), RFC 3550 jitter (ms), UDP packet loss (%), and per-second
    interval telemetry for switchover continuity analysis.
    """
    empty: Dict[str, Any] = {
        "valid": False,
        "throughput_mbps": None,
        "udp_jitter_ms": None,
        "udp_lost_packets": None,
        "udp_total_packets": None,
        "udp_loss_pct": None,
        "intervals": [],
    }
    if not raw_json or not raw_json.strip():
        return empty

    # Strip any non-JSON prefix/suffix lines emitted by Mininet shells
    text = raw_json.strip()
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return empty

    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return empty

    if "error" in data and not data.get("end"):
        return empty

    end_block = data.get("end") or {}
    summary = end_block.get("sum_received") or end_block.get("sum") or {}
    if not summary and isinstance(end_block.get("streams"), list) and end_block["streams"]:
        summary = end_block["streams"][0].get("udp") or {}

    bps = summary.get("bits_per_second")
    jitter = summary.get("jitter_ms")
    lost_pkts = summary.get("lost_packets")
    total_pkts = summary.get("packets")
    lost_pct = summary.get("lost_percent")

    intervals: List[Dict[str, Any]] = []
    for idx, item in enumerate(data.get("intervals") or []):
        s = item.get("sum") or {}
        ibps = s.get("bits_per_second")
        intervals.append({
            "second": idx + 1,
            "start_s": round(float(s.get("start", idx)), 2),
            "end_s": round(float(s.get("end", idx + 1)), 2),
            "throughput_mbps": round(float(ibps) / 1e6, 3) if isinstance(ibps, (int, float)) else None,
            "jitter_ms": round(float(s["jitter_ms"]), 3) if isinstance(s.get("jitter_ms"), (int, float)) else None,
            "lost_packets": int(s["lost_packets"]) if isinstance(s.get("lost_packets"), (int, float)) else None,
            "packets": int(s["packets"]) if isinstance(s.get("packets"), (int, float)) else None,
            "lost_percent": round(float(s["lost_percent"]), 2) if isinstance(s.get("lost_percent"), (int, float)) else None,
        })

    # If client summary lacked server-side jitter/loss (e.g. control channel interrupted
    # during 100% blackout), infer received stats from valid intervals if available
    if lost_pct is None and lost_pkts is not None and total_pkts:
        lost_pct = (float(lost_pkts) / float(total_pkts)) * 100.0

    return {
        "valid": bps is not None or bool(intervals),
        "throughput_mbps": round(float(bps) / 1e6, 3) if isinstance(bps, (int, float)) else None,
        "udp_jitter_ms": round(float(jitter), 3) if isinstance(jitter, (int, float)) else None,
        "udp_lost_packets": int(lost_pkts) if isinstance(lost_pkts, (int, float)) else None,
        "udp_total_packets": int(total_pkts) if isinstance(total_pkts, (int, float)) else None,
        "udp_loss_pct": round(float(lost_pct), 2) if isinstance(lost_pct, (int, float)) else None,
        "intervals": intervals,
    }


def start_iperf3_udp_server(host: Any, port: int = 5201, log_path: str = "/tmp/sintra_iperf3_srv.json") -> None:
    """Start a one-shot JSON-logging iperf3 server on a Mininet receiver host."""
    host.cmd(f"pkill -f 'iperf3 -s -p {port}' >/dev/null 2>&1 || true")
    host.cmd(f"rm -f {log_path}")
    host.cmd(f"iperf3 -s -p {port} -1 -J > {log_path} 2>&1 &")


def start_iperf3_udp_client(
    host: Any,
    target_ip: str = "10.0.0.2",
    port: int = 5201,
    duration_s: int = 22,
    bandwidth: str = "2M",
    blksize: int = 1200,
    log_path: str = "/tmp/sintra_iperf3_cli.json",
) -> None:
    """Launch a background constant-bitrate UDP stream (VoIP/WebRTC-like) on a Mininet host."""
    host.cmd(f"rm -f {log_path}")
    host.cmd(
        f"iperf3 -c {target_ip} -p {port} -u -b {bandwidth} -l {blksize} "
        f"-t {duration_s} -i 1 -J > {log_path} 2>&1 &"
    )


def collect_iperf3_udp_results(
    server_host: Any,
    client_host: Any,
    port: int = 5201,
    server_log: str = "/tmp/sintra_iperf3_srv.json",
    client_log: str = "/tmp/sintra_iperf3_cli.json",
    wait_timeout_s: float = 5.0,
) -> Dict[str, Any]:
    """Wait briefly for active iperf3 run to finish and parse server-preferred UDP metrics."""
    deadline = time.monotonic() + wait_timeout_s
    while time.monotonic() < deadline:
        running = client_host.cmd(f"pgrep -f 'iperf3 -c.*-p {port}' || true").strip()
        if not running:
            break
        time.sleep(0.25)

    # Terminate any hung client/server cleanly (e.g. during 100% static blackout)
    client_host.cmd(f"pkill -f 'iperf3 -c.*-p {port}' >/dev/null 2>&1 || true")
    server_host.cmd(f"pkill -f 'iperf3 -s -p {port}' >/dev/null 2>&1 || true")
    time.sleep(0.2)

    srv_raw = server_host.cmd(f"cat {server_log} 2>/dev/null || true")
    cli_raw = client_host.cmd(f"cat {client_log} 2>/dev/null || true")

    # Prefer server-side JSON because it captures exact receiver-observed jitter & drops
    # even when the client control TCP channel was briefly impacted
    srv_parsed = parse_iperf3_udp_json(srv_raw)
    if srv_parsed["valid"] and srv_parsed["udp_jitter_ms"] is not None:
        return srv_parsed
    cli_parsed = parse_iperf3_udp_json(cli_raw)
    return cli_parsed if cli_parsed["valid"] else srv_parsed
