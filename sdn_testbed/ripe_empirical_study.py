"""
Live Public RIPE Atlas 10-Category Empirical Study & Trace Extractor.

Queries public RIPE Atlas v2 unicast Anchor measurements (paired IPv4 ping and
IPv4 traceroute targeting the same unicast host with known GPS coordinates),
groups raw records into sequential time bins, and executes Sintra's real
SintraEventManager across all bins to empirically validate all 10 anomaly
categories—including route_change (with Jaccard similarity), path_flapping,
geo_anomaly (Haversine distance), and correlated_routing_event.

Also extracts a real volatile probe latency/loss time series into
`sdn_testbed/traces/ripe_atlas_replay_trace.json` for Mininet tc-netem replay.
"""

from __future__ import annotations

import argparse
import json
import math
import tempfile
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean, median
from typing import Any, Dict, List, Optional, Tuple

import requests

from event_manager.anomaly_types import ANOMALY_TYPES
from event_manager.anomaly_utils import calculate_distance_km, calculate_percentile
from event_manager.eventmanager import SintraEventManager

RIPE_API_BASE = "https://atlas.ripe.net/api/v2"


def _http_get_json(url: str, params: Optional[Dict[str, Any]] = None, timeout: int = 45) -> Any:
    for attempt in range(4):
        resp = requests.get(url, params=params, timeout=timeout)
        if resp.status_code == 429 or resp.status_code >= 500:
            time.sleep(2.0 * (2 ** attempt))
            continue
        resp.raise_for_status()
        return resp.json()
    resp.raise_for_status()
    return None


def discover_paired_anchor_measurements(
    max_anchors_to_scan: int = 40,
    preferred_countries: Tuple[str, ...] = ("SG", "JP", "IN", "DE", "NL", "US", "GB", "AU", "BR"),
) -> List[Dict[str, Any]]:
    """Find active RIPE Atlas unicast anchors with both IPv4 ping and traceroute ongoing."""
    candidates: List[Dict[str, Any]] = []
    # Query active IPv4 anchoring ping measurements directly from RIPE Atlas v2
    data = _http_get_json(
        f"{RIPE_API_BASE}/measurements/",
        params={
            "type": "ping",
            "af": 4,
            "status": 2,  # Ongoing
            "is_public": "true",
            "tags": "anchoring",
            "page_size": 100,
        },
    )
    ping_msms = data.get("results", [])

    # Also query ongoing IPv4 anchoring traceroute measurements
    tr_data = _http_get_json(
        f"{RIPE_API_BASE}/measurements/",
        params={
            "type": "traceroute",
            "af": 4,
            "status": 2,
            "is_public": "true",
            "tags": "anchoring",
            "page_size": 200,
        },
    )
    tr_by_target: Dict[str, Dict[str, Any]] = {}
    for m in tr_data.get("results", []):
        tgt = m.get("target_ip") or m.get("target")
        if tgt and tgt not in tr_by_target:
            tr_by_target[tgt] = m

    # Fetch anchor coordinates lookup
    anchors_by_ip: Dict[str, Dict[str, Any]] = {}
    anchor_resp = _http_get_json(f"{RIPE_API_BASE}/anchors/", params={"page_size": 200})
    for anc in anchor_resp.get("results", []):
        ip4 = anc.get("ip_v4")
        if ip4:
            anchors_by_ip[ip4] = anc

    for pm in ping_msms:
        tgt = pm.get("target_ip") or pm.get("target")
        if not tgt or tgt not in tr_by_target:
            continue
        tm = tr_by_target[tgt]
        anc = anchors_by_ip.get(tgt)
        # Try fetching anchor info via target_asn/fqdn or geometry if not in page 1
        lat, lon, country, fqdn = None, None, None, pm.get("target", tgt)
        if anc:
            geom = anc.get("geometry") or {}
            coords = geom.get("coordinates") or []
            if len(coords) == 2:
                lon, lat = float(coords[0]), float(coords[1])
            country = anc.get("country")
            fqdn = anc.get("fqdn") or fqdn

        score = (1 if country in preferred_countries else 0) * 1000 + int(pm.get("participant_count") or 0)
        candidates.append({
            "target_ip": tgt,
            "fqdn": fqdn,
            "country": country,
            "latitude": lat,
            "longitude": lon,
            "ping_msm_id": int(pm["id"]),
            "traceroute_msm_id": int(tm["id"]),
            "ping_participants": int(pm.get("participant_count") or 0),
            "traceroute_participants": int(tm.get("participant_count") or 0),
            "score": score,
        })
        if len(candidates) >= max_anchors_to_scan:
            break

    candidates.sort(key=lambda c: (c["latitude"] is not None, c["score"]), reverse=True)
    return candidates


def lookup_anchor_coords_by_ip(
    target_ip: str,
    target_fqdn: Optional[str] = None,
) -> Tuple[Optional[float], Optional[float], Optional[str], Optional[str]]:
    """Lookup exact GPS coordinates of a RIPE Atlas anchor by IPv4 or FQDN."""
    for params in (
        {"ip_v4": target_ip, "page_size": 10},
        {"search": target_fqdn or target_ip, "page_size": 20},
    ):
        data = _http_get_json(f"{RIPE_API_BASE}/anchors/", params=params)
        for anc in data.get("results", []):
            if anc.get("ip_v4") == target_ip or (target_fqdn and anc.get("fqdn") == target_fqdn):
                coords = (anc.get("geometry") or {}).get("coordinates") or []
                if len(coords) == 2:
                    return float(coords[1]), float(coords[0]), anc.get("country"), anc.get("fqdn")
    return None, None, None, None


def batch_fetch_probe_metadata(probe_ids: List[int]) -> Dict[int, Dict[str, Any]]:
    """Fetch probe country, ASN, and coordinates in 100-probe batches (matches SintraMeasurementClient)."""
    meta: Dict[int, Dict[str, Any]] = {}
    unique_ids = sorted(set(probe_ids))
    for i in range(0, len(unique_ids), 100):
        batch = unique_ids[i : i + 100]
        id_str = ",".join(str(pid) for pid in batch)
        data = _http_get_json(
            f"{RIPE_API_BASE}/probes/",
            params={"id__in": id_str, "page_size": 100},
        )
        for prb in data.get("results", []):
            pid = int(prb["id"])
            coords = (prb.get("geometry") or {}).get("coordinates") or []
            lon = float(coords[0]) if len(coords) == 2 and coords[0] is not None else None
            lat = float(coords[1]) if len(coords) == 2 and coords[1] is not None else None
            meta[pid] = {
                "country": prb.get("country_code"),
                "asn_v4": prb.get("asn_v4"),
                "latitude": lat,
                "longitude": lon,
            }
    return meta


def fetch_window_results(msm_id: int, start_epoch: int, stop_epoch: int) -> List[Dict[str, Any]]:
    """Fetch raw public RIPE Atlas results for a measurement within [start_epoch, stop_epoch]."""
    url = f"{RIPE_API_BASE}/measurements/{msm_id}/results/"
    data = _http_get_json(
        url,
        params={"start": start_epoch, "stop": stop_epoch, "format": "json"},
        timeout=90,
    )
    return data if isinstance(data, list) else []


def _extract_ping_rtts(rec: Dict[str, Any]) -> Tuple[List[float], int, int]:
    sent = int(rec.get("sent") or 0)
    rcvd = int(rec.get("rcvd") or 0)
    rtts: List[float] = []
    for item in rec.get("result") or []:
        if isinstance(item, dict) and isinstance(item.get("rtt"), (int, float)):
            rtts.append(float(item["rtt"]))
    if sent == 0:
        sent = max(len(rtts), 3)
    if rcvd == 0 and rtts:
        rcvd = len(rtts)
    return rtts, sent, rcvd


def run_empirical_study(
    ping_msm_id: Optional[int] = None,
    traceroute_msm_id: Optional[int] = None,
    hours: float = 6.0,
    bin_minutes: int = 30,
    max_probes: int = 120,
    output_json: Path = Path("sdn_testbed/results/ripe_10cat_study.json"),
    trace_out: Path = Path("sdn_testbed/traces/ripe_atlas_replay_trace.json"),
) -> Dict[str, Any]:
    """Run SintraEventManager over sequential real RIPE Atlas ping + traceroute time bins."""
    stop_epoch = int(time.time()) - 300  # 5-minute buffer for API ingestion completeness
    start_epoch = int(stop_epoch - hours * 3600)

    target_ip: Optional[str] = None
    target_lat: Optional[float] = None
    target_lon: Optional[float] = None
    target_country: Optional[str] = None
    target_fqdn: Optional[str] = None

    if ping_msm_id is None or traceroute_msm_id is None:
        candidates = discover_paired_anchor_measurements()
        if not candidates:
            raise RuntimeError("Could not discover paired RIPE Atlas anchoring measurements.")
        chosen = candidates[0]
        ping_msm_id = chosen["ping_msm_id"]
        traceroute_msm_id = chosen["traceroute_msm_id"]
        target_ip = chosen["target_ip"]
        target_lat = chosen["latitude"]
        target_lon = chosen["longitude"]
        target_country = chosen["country"]
        target_fqdn = chosen["fqdn"]
    else:
        pm_info = _http_get_json(f"{RIPE_API_BASE}/measurements/{ping_msm_id}/")
        target_ip = pm_info.get("target_ip") or pm_info.get("target")
        target_fqdn = pm_info.get("target")

    if target_ip and (target_lat is None or target_lon is None):
        target_lat, target_lon, ctry, fqdn = lookup_anchor_coords_by_ip(target_ip, target_fqdn=target_fqdn)
        target_country = target_country or ctry
        target_fqdn = target_fqdn or fqdn

    print(
        f"[RIPE Study] Anchor={target_fqdn} ({target_ip}, {target_country}, "
        f"lat={target_lat}, lon={target_lon}) | ping_msm={ping_msm_id} | tr_msm={traceroute_msm_id}"
    )

    raw_pings = fetch_window_results(ping_msm_id, start_epoch, stop_epoch)
    raw_trs = fetch_window_results(traceroute_msm_id, start_epoch, stop_epoch)
    print(f"[RIPE Study] Fetched {len(raw_pings)} raw ping records and {len(raw_trs)} raw traceroute records.")

    # Prefer probes that appear in BOTH ping and traceroute measurements for true correlation
    ping_probes = {int(r["prb_id"]) for r in raw_pings if r.get("prb_id") is not None}
    tr_probes = {int(r["prb_id"]) for r in raw_trs if r.get("prb_id") is not None}
    overlap_probes = sorted(ping_probes & tr_probes)
    selected_probes = set(overlap_probes[:max_probes])
    if len(selected_probes) < max_probes:
        extras = sorted((ping_probes | tr_probes) - selected_probes)
        selected_probes.update(extras[: max_probes - len(selected_probes)])

    probe_meta = batch_fetch_probe_metadata(list(selected_probes))
    countries_seen = sorted({m["country"] for m in probe_meta.values() if m.get("country")})
    print(
        f"[RIPE Study] Selected {len(selected_probes)} probes ({len(overlap_probes)} overlapping ping+tr) "
        f"across {len(countries_seen)} countries."
    )

    bin_seconds = max(bin_minutes * 60, 300)
    num_bins = max(1, int(math.ceil((stop_epoch - start_epoch) / bin_seconds)))

    ping_by_bin: Dict[int, Dict[int, List[Dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    tr_by_bin: Dict[int, Dict[int, List[Dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))

    for rec in raw_pings:
        pid = rec.get("prb_id")
        ts = rec.get("timestamp")
        if pid is None or ts is None or int(pid) not in selected_probes:
            continue
        bidx = min(num_bins - 1, max(0, int((int(ts) - start_epoch) // bin_seconds)))
        ping_by_bin[bidx][int(pid)].append(rec)

    for rec in raw_trs:
        pid = rec.get("prb_id")
        ts = rec.get("timestamp")
        if pid is None or ts is None or int(pid) not in selected_probes:
            continue
        bidx = min(num_bins - 1, max(0, int((int(ts) - start_epoch) // bin_seconds)))
        tr_by_bin[bidx][int(pid)].append(rec)

    all_events: List[Dict[str, Any]] = []
    bin_summaries: List[Dict[str, Any]] = []
    per_probe_series: Dict[int, List[Dict[str, Any]]] = defaultdict(list)

    with tempfile.TemporaryDirectory() as td:
        em = SintraEventManager(
            fetched_results_dir=str(Path(td) / "fetched"),
            event_results_dir=str(Path(td) / "events"),
            baseline_dir=str(Path(td) / "baseline"),
            config_path="event_manager/config.json",
        )
        if target_ip and target_lat is not None and target_lon is not None:
            em.config["target_coordinates"][target_ip] = {
                "latitude": target_lat,
                "longitude": target_lon,
            }

        for bidx in range(num_bins):
            bin_ts = start_epoch + bidx * bin_seconds
            bin_iso = datetime.fromtimestamp(bin_ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")
            results_payload: List[Dict[str, Any]] = []

            # Add ping results for this bin
            for pid, recs in sorted(ping_by_bin[bidx].items()):
                all_rtts: List[float] = []
                total_sent = 0
                total_rcvd = 0
                for rec in recs:
                    rtts, sent, rcvd = _extract_ping_rtts(rec)
                    all_rtts.extend(rtts)
                    total_sent += sent
                    total_rcvd += rcvd

                loss_pct = (
                    round(((total_sent - total_rcvd) / total_sent) * 100.0, 2)
                    if total_sent > 0
                    else 100.0
                )
                avg_rtt = round(mean(all_rtts), 2) if all_rtts else None
                pm = probe_meta.get(pid, {})
                dist_km = calculate_distance_km(pm.get("latitude"), pm.get("longitude"), target_lat, target_lon)

                per_probe_series[pid].append({
                    "timestamp": bin_ts,
                    "avg_rtt": avg_rtt,
                    "min_rtt": round(min(all_rtts), 2) if all_rtts else None,
                    "max_rtt": round(max(all_rtts), 2) if all_rtts else None,
                    "packet_loss_percentage": loss_pct,
                })

                results_payload.append({
                    "measurement_type": "ping",
                    "measurement_id": f"{ping_msm_id}_bin{bidx}",
                    "probe_id": str(pid),
                    "probe_country": pm.get("country"),
                    "probe_asn": pm.get("asn_v4"),
                    "probe_latitude": pm.get("latitude"),
                    "probe_longitude": pm.get("longitude"),
                    "distance_km": round(dist_km, 2) if dist_km is not None else None,
                    "target_address": target_ip,
                    "timestamp": bin_iso,
                    "latency_stats": {
                        "rtts": all_rtts,
                        "avg": avg_rtt,
                        "min": round(min(all_rtts), 2) if all_rtts else None,
                        "max": round(max(all_rtts), 2) if all_rtts else None,
                        "median": round(median(all_rtts), 2) if all_rtts else None,
                        "p95": round(calculate_percentile(all_rtts, 95), 2) if all_rtts else None,
                        "p99": round(calculate_percentile(all_rtts, 99), 2) if all_rtts else None,
                    },
                    "packet_loss_percentage": loss_pct,
                    "packets_sent": total_sent,
                    "packets_received": total_rcvd,
                })

            # Add traceroute results for this bin (preserves all sequential samples within bin)
            for pid, recs in sorted(tr_by_bin[bidx].items()):
                recs_sorted = sorted(recs, key=lambda r: int(r.get("timestamp") or 0))
                pm = probe_meta.get(pid, {})
                tr_samples = [
                    {
                        "timestamp": r.get("timestamp"),
                        "hops": r.get("result") or [],
                    }
                    for r in recs_sorted
                ]
                results_payload.append({
                    "measurement_type": "traceroute",
                    "measurement_id": f"{traceroute_msm_id}_bin{bidx}",
                    "probe_id": str(pid),
                    "probe_country": pm.get("country"),
                    "target_address": target_ip,
                    "timestamp": bin_iso,
                    "hops": tr_samples[-1]["hops"] if tr_samples else [],
                    "traceroute_samples": tr_samples,
                })

            if not results_payload:
                continue

            combined_msm = {
                "measurement_id": f"anchor_{ping_msm_id}_{traceroute_msm_id}_bin{bidx}",
                "target": target_ip,
                "target_latitude": target_lat,
                "target_longitude": target_lon,
                "results": results_payload,
            }
            events = em.analyze_measurement(combined_msm)
            for ev in events:
                ev["bin_index"] = bidx
                ev["bin_timestamp"] = bin_iso
            all_events.extend(events)
            bin_summaries.append({
                "bin_index": bidx,
                "bin_timestamp": bin_iso,
                "ping_probes": len(ping_by_bin[bidx]),
                "traceroute_probes": len(tr_by_bin[bidx]),
                "event_count": len(events),
                "by_type": dict(Counter(e["anomaly"] for e in events)),
            })

    counts = Counter(e["anomaly"] for e in all_events)
    unique_probes_by_cat: Dict[str, int] = {}
    for cat in ANOMALY_TYPES:
        unique_probes_by_cat[cat] = len({e["probe_id"] for e in all_events if e["anomaly"] == cat})

    jaccard_vals = [
        float(e["jaccard_similarity"])
        for e in all_events
        if e["anomaly"] == "route_change" and e.get("jaccard_similarity") is not None
    ]
    hop_deltas = [
        int(e["hop_count_delta"])
        for e in all_events
        if e["anomaly"] == "route_change" and e.get("hop_count_delta") is not None
    ]

    # Pick representative examples for paper discussion
    examples: Dict[str, Any] = {}
    for cat in ("route_change", "path_flapping", "geo_anomaly", "correlated_routing_event", "jitter_spike", "latency_spike"):
        matching = [e for e in all_events if e["anomaly"] == cat]
        if matching:
            if cat == "geo_anomaly":
                matching.sort(key=lambda x: float(x.get("value") or 0.0), reverse=True)
            elif cat == "route_change":
                matching.sort(key=lambda x: float(x.get("jaccard_similarity") or 1.0))
            examples[cat] = matching[0]

    # Select best real volatile probe trace for Mininet tc-netem replay
    # Prefer raw per-round ping samples from a probe that exhibits genuine
    # wide-area latency excursions (>60 ms swing or spikes above 150-250 ms)
    raw_by_probe: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for rec in raw_pings:
        pid = rec.get("prb_id")
        ts = rec.get("timestamp")
        if pid is None or ts is None or int(pid) not in selected_probes:
            continue
        rtts, sent, rcvd = _extract_ping_rtts(rec)
        loss_pct = round(((sent - rcvd) / sent) * 100.0, 2) if sent > 0 else 100.0
        raw_by_probe[int(pid)].append({
            "timestamp": int(ts),
            "avg_rtt": round(mean(rtts), 2) if rtts else None,
            "min_rtt": round(min(rtts), 2) if rtts else None,
            "max_rtt": round(max(rtts), 2) if rtts else None,
            "packet_loss_percentage": loss_pct,
        })

    best_trace_pid: Optional[int] = None
    best_trace_slice: List[Dict[str, Any]] = []
    best_trace_score = -1.0
    for pid, series in raw_by_probe.items():
        series.sort(key=lambda x: x["timestamp"])
        if len(series) < 12:
            continue
        # Slide a 12-round window to find a real wide-area excursion with sustained volatility
        for idx in range(0, len(series) - 11):
            window = series[idx : idx + 12]
            valid_rtts = [s["avg_rtt"] for s in window if s["avg_rtt"] is not None]
            if len(valid_rtts) < 10:
                continue
            lo, hi = min(valid_rtts), max(valid_rtts)
            spread = hi - lo
            elevated_steps = sum(1 for v in valid_rtts if v >= 80.0)
            high_spike_steps = sum(1 for v in valid_rtts if v >= 150.0)
            # Prefer probes with genuine multi-round wide-area latency (>80ms) and real spikes/swings
            if elevated_steps < 6 or hi > 600.0:
                continue
            loss_events = sum(1 for s in window if s["packet_loss_percentage"] > 0)
            score = spread + high_spike_steps * 15.0 + (30.0 if 1 <= loss_events <= 5 else 0.0)
            if score > best_trace_score:
                best_trace_score = score
                best_trace_pid = pid
                best_trace_slice = window

    trace_metadata: Dict[str, Any] = {}
    if best_trace_pid is not None and best_trace_slice:
        trace_series = best_trace_slice
        pm = probe_meta.get(best_trace_pid, {})
        valid_rtts = [s["avg_rtt"] for s in trace_series if s["avg_rtt"] is not None]
        trace_payload = {
            "measurement_id": ping_msm_id,
            "measurement_type": "ping",
            "target": target_ip,
            "target_fqdn": target_fqdn,
            "source_description": (
                f"Real RIPE Atlas ping series from Probe {best_trace_pid} ({pm.get('country')}) "
                f"to anchor {target_fqdn} ({target_ip})"
            ),
            "results": [
                {
                    "measurement_type": "ping",
                    "measurement_id": ping_msm_id,
                    "probe_id": str(best_trace_pid),
                    "probe_country": pm.get("country"),
                    "target_address": target_ip,
                    "samples": trace_series,
                    "latency_stats": {
                        "rtts": valid_rtts,
                        "avg": round(mean(valid_rtts), 2) if valid_rtts else None,
                        "min": min(valid_rtts) if valid_rtts else None,
                        "max": max(valid_rtts) if valid_rtts else None,
                    },
                    "packet_loss_percentage": round(mean(s["packet_loss_percentage"] for s in trace_series), 2),
                }
            ],
        }
        trace_out.parent.mkdir(parents=True, exist_ok=True)
        trace_out.write_text(json.dumps(trace_payload, indent=2), encoding="utf-8")
        trace_metadata = {
            "trace_file": str(trace_out),
            "probe_id": best_trace_pid,
            "probe_country": pm.get("country"),
            "sample_count": len(trace_series),
            "min_rtt_ms": min(valid_rtts) if valid_rtts else None,
            "max_rtt_ms": max(valid_rtts) if valid_rtts else None,
            "mean_rtt_ms": round(mean(valid_rtts), 2) if valid_rtts else None,
        }

    report = {
        "anchor": {
            "fqdn": target_fqdn,
            "target_ip": target_ip,
            "country": target_country,
            "latitude": target_lat,
            "longitude": target_lon,
            "ping_measurement_id": ping_msm_id,
            "traceroute_measurement_id": traceroute_msm_id,
        },
        "collection_window": {
            "start_epoch": start_epoch,
            "stop_epoch": stop_epoch,
            "start_utc": datetime.fromtimestamp(start_epoch, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
            "stop_utc": datetime.fromtimestamp(stop_epoch, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
            "hours": hours,
            "bin_minutes": bin_minutes,
            "num_bins": num_bins,
        },
        "dataset_scale": {
            "raw_ping_records": len(raw_pings),
            "raw_traceroute_records": len(raw_trs),
            "selected_probes": len(selected_probes),
            "overlapping_ping_traceroute_probes": len(overlap_probes),
            "countries_represented": len(countries_seen),
            "countries": countries_seen,
        },
        "anomaly_summary": {
            "total_events": len(all_events),
            "unique_probes_affected": len({e["probe_id"] for e in all_events}),
            "categories_observed": len([k for k, v in counts.items() if v > 0]),
            "counts_by_category": {cat: counts.get(cat, 0) for cat in ANOMALY_TYPES},
            "unique_probes_by_category": unique_probes_by_cat,
        },
        "route_change_jaccard_stats": {
            "count": len(jaccard_vals),
            "mean": round(mean(jaccard_vals), 4) if jaccard_vals else None,
            "median": round(median(jaccard_vals), 4) if jaccard_vals else None,
            "min": round(min(jaccard_vals), 4) if jaccard_vals else None,
            "max": round(max(jaccard_vals), 4) if jaccard_vals else None,
            "p10": round(calculate_percentile(jaccard_vals, 10), 4) if jaccard_vals else None,
            "p90": round(calculate_percentile(jaccard_vals, 90), 4) if jaccard_vals else None,
            "mean_abs_hop_delta": round(mean(abs(d) for d in hop_deltas), 2) if hop_deltas else None,
        },
        "representative_examples": examples,
        "extracted_replay_trace": trace_metadata,
        "bin_summaries": bin_summaries,
    }

    output_json.parent.mkdir(parents=True, exist_ok=True)
    output_json.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Live RIPE Atlas 10-category empirical study")
    parser.add_argument("--ping-msm", type=int, default=None)
    parser.add_argument("--tr-msm", type=int, default=None)
    parser.add_argument("--hours", type=float, default=6.0)
    parser.add_argument("--bin-minutes", type=int, default=30)
    parser.add_argument("--max-probes", type=int, default=120)
    parser.add_argument("--output", default="sdn_testbed/results/ripe_10cat_study.json")
    parser.add_argument("--trace-out", default="sdn_testbed/traces/ripe_atlas_replay_trace.json")
    args = parser.parse_args()

    report = run_empirical_study(
        ping_msm_id=args.ping_msm,
        traceroute_msm_id=args.tr_msm,
        hours=args.hours,
        bin_minutes=args.bin_minutes,
        max_probes=args.max_probes,
        output_json=Path(args.output),
        trace_out=Path(args.trace_out),
    )
    print(json.dumps(report["anomaly_summary"], indent=2))
    print("Jaccard stats:", json.dumps(report["route_change_jaccard_stats"], indent=2))
    print("Extracted trace:", json.dumps(report["extracted_replay_trace"], indent=2))


if __name__ == "__main__":
    main()
