"""
Automated closed-loop SDN experiment runner for Sintra (Mininet + POX + iperf3 UDP).

Compares up to four control policies across controlled and trace-driven scenarios:
  - static:    Shortest-hop BGP-like baseline (never reroutes)
  - threshold: Static threshold-only rerouting (>250 ms RTT or 100% outage)
  - greedy:    Undamped greedy adaptive baseline (zero cooldown / instant failback)
  - sintra:    Full Sintra multi-anomaly engine + hysteresis/cooldown/decay damping

Suites:
  --suite core      Original 5 step-impairment scenarios across static/threshold/sintra
  --suite journal   Journal-extension suite:
                      (1) New dynamic scenarios: oscillating_flapping, cascading_recovery
                          (Path A -> B -> C -> A), and ripe_trace_replay across 4 policies
                      (2) Concurrent 2 Mbps iperf3 UDP real-time media stream (QoE metrics)
                      (3) Parameter ablation sweep over hysteresis K, cooldown tau_c,
                          and exponential decay half-life T_1/2
  --suite all       Both core and journal suites

Modes:
  --mode mininet   (Ubuntu/Linux + root + POX running): real OpenFlow 1.0 + tc netem + iperf3 UDP
  --mode simulate  (Any OS, CI/smoke testing): exercises real SintraEventManager + HTTP REST +
                   AdaptivePathEngine loop with synthetic link telemetry.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import tempfile
import time
from pathlib import Path
from statistics import mean, median, stdev
from typing import Any, Dict, List, Optional, Sequence, Tuple

import requests

from event_manager.anomaly_utils import calculate_jitter, calculate_percentile
from event_manager.eventmanager import SintraEventManager
from sdn_testbed.path_engine import AdaptivePathEngine, NorthboundRESTServer, PATH_NAMES
from sdn_testbed.probe_adapter import (
    build_sintra_measurement_payload,
    collect_iperf3_udp_results,
    run_mininet_ping,
    start_iperf3_udp_client,
    start_iperf3_udp_server,
)
from sdn_testbed.topology import (
    ImpairmentController,
    MININET_AVAILABLE,
    create_sintra_network,
    load_ripe_atlas_trace,
)


SCENARIOS: Dict[str, Dict[str, Any]] = {
    "latency_spike": {
        "label": "Latency Spike (+270 ms on Path A)",
        "extra_rtt_ms": 270.0,
        "jitter_ms": 0.0,
        "loss_pct": 0.0,
        "rounds": 18,
        "impair_start": 5,
        "impair_end": 13,
        "kind": "step",
        "enable_recovery": False,
    },
    "moderate_degradation": {
        "label": "Moderate Degradation (+160 ms on Path A)",
        "extra_rtt_ms": 160.0,
        "jitter_ms": 0.0,
        "loss_pct": 0.0,
        "rounds": 18,
        "impair_start": 5,
        "impair_end": 13,
        "kind": "step",
        "enable_recovery": False,
    },
    "packet_loss": {
        "label": "Packet Loss (15% on Path A)",
        "extra_rtt_ms": 0.0,
        "jitter_ms": 0.0,
        "loss_pct": 15.0,
        "rounds": 18,
        "impair_start": 5,
        "impair_end": 13,
        "kind": "step",
        "enable_recovery": False,
    },
    "jitter_spike": {
        "label": "Jitter Spike (50 ms +/- 40 ms on Path A)",
        "extra_rtt_ms": 50.0,
        "jitter_ms": 40.0,
        "loss_pct": 0.0,
        "rounds": 18,
        "impair_start": 5,
        "impair_end": 13,
        "kind": "step",
        "enable_recovery": False,
    },
    "link_outage": {
        "label": "Link Outage (100% Loss on Path A)",
        "extra_rtt_ms": 0.0,
        "jitter_ms": 0.0,
        "loss_pct": 100.0,
        "rounds": 18,
        "impair_start": 5,
        "impair_end": 13,
        "kind": "step",
        "enable_recovery": False,
    },
    "oscillating_flapping": {
        "label": "Oscillating Impairment (Intermittent +180 ms on Path A)",
        "extra_rtt_ms": 180.0,
        "jitter_ms": 0.0,
        "loss_pct": 0.0,
        "rounds": 20,
        "impair_steps": [4, 5, 8, 9, 12, 13],
        "kind": "oscillating",
        "enable_recovery": True,
    },
    "cascading_recovery": {
        "label": "Cascading Multi-Path Failover (A->B->C) & Decay Recovery (C->A)",
        "path_a_extra_rtt_ms": 200.0,
        "path_b_extra_rtt_ms": 220.0,
        "extra_rtt_ms": 200.0,
        "jitter_ms": 0.0,
        "loss_pct": 0.0,
        "rounds": 26,
        "path_a_start": 4,
        "path_a_end": 14,
        "path_b_start": 9,
        "path_b_end": 14,
        "default_decay_half_life_s": 6.0,
        "kind": "cascading",
        "enable_recovery": True,
    },
    "ripe_trace_replay": {
        "label": "Real RIPE Atlas Trace Replay on Path A",
        "extra_rtt_ms": 180.0,
        "jitter_ms": 0.0,
        "loss_pct": 0.0,
        "rounds": 20,
        "impair_start": 4,
        "impair_end": 16,
        "kind": "trace",
        "enable_recovery": False,
    },
}

CORE_SCENARIOS = (
    "latency_spike",
    "moderate_degradation",
    "packet_loss",
    "jitter_spike",
    "link_outage",
)
JOURNAL_SCENARIOS = (
    "oscillating_flapping",
    "cascading_recovery",
    "ripe_trace_replay",
)
UDP_SCENARIOS = (
    "moderate_degradation",
    "packet_loss",
    "jitter_spike",
    "link_outage",
    "oscillating_flapping",
)

POLICIES = ("static", "threshold", "sintra")
JOURNAL_POLICIES = ("static", "threshold", "greedy", "sintra")

DEFAULT_RIPE_TRACE_PATH = "sdn_testbed/traces/ripe_atlas_replay_trace.json"


def _make_event_manager(
    tmp_dir: Path,
    controller_url: str,
    cooldown_s: float,
    min_consecutive: int,
) -> SintraEventManager:
    em = SintraEventManager(
        fetched_results_dir=str(tmp_dir / "fetched"),
        event_results_dir=str(tmp_dir / "events"),
        baseline_dir=str(tmp_dir / "baseline"),
    )
    em.config["controller"] = {
        "enabled": True,
        "url": controller_url,
        "timeout_seconds": 5,
        "cooldown_seconds": cooldown_s,
        "min_consecutive_anomalies": min_consecutive,
        "min_severity": "warning",
        "allow_insecure_http": True,
    }
    return em


def _step_impairment_state(
    scenario_name: str,
    step: int,
    ripe_trace: Optional[List[Dict[str, float]]] = None,
) -> Dict[str, Any]:
    """Return active link impairment state for Path A and Path B at a given probe step."""
    scen = SCENARIOS[scenario_name]
    kind = scen.get("kind", "step")

    state: Dict[str, Any] = {
        "path_a": {"extra_rtt_ms": 0.0, "jitter_ms": 0.0, "loss_pct": 0.0, "impaired": False},
        "path_b": {"extra_rtt_ms": 0.0, "jitter_ms": 0.0, "loss_pct": 0.0, "impaired": False},
        "any_impaired": False,
    }

    if kind == "step":
        if scen["impair_start"] <= step < scen["impair_end"]:
            state["path_a"] = {
                "extra_rtt_ms": scen["extra_rtt_ms"],
                "jitter_ms": scen["jitter_ms"],
                "loss_pct": scen["loss_pct"],
                "impaired": True,
            }
            state["any_impaired"] = True
    elif kind == "oscillating":
        if step in scen["impair_steps"]:
            state["path_a"] = {
                "extra_rtt_ms": scen["extra_rtt_ms"],
                "jitter_ms": scen["jitter_ms"],
                "loss_pct": scen["loss_pct"],
                "impaired": True,
            }
            state["any_impaired"] = True
    elif kind == "cascading":
        if scen["path_a_start"] <= step < scen["path_a_end"]:
            state["path_a"] = {
                "extra_rtt_ms": scen["path_a_extra_rtt_ms"],
                "jitter_ms": 0.0,
                "loss_pct": 0.0,
                "impaired": True,
            }
            state["any_impaired"] = True
        if scen["path_b_start"] <= step < scen["path_b_end"]:
            state["path_b"] = {
                "extra_rtt_ms": scen["path_b_extra_rtt_ms"],
                "jitter_ms": 0.0,
                "loss_pct": 0.0,
                "impaired": True,
            }
            state["any_impaired"] = True
    elif kind == "trace":
        if scen["impair_start"] <= step < scen["impair_end"]:
            if ripe_trace:
                sample = ripe_trace[(step - scen["impair_start"]) % len(ripe_trace)]
                state["path_a"] = {
                    "extra_rtt_ms": max(0.0, float(sample["rtt_ms"]) - 20.0),
                    "jitter_ms": 0.0,
                    "loss_pct": float(sample.get("loss_pct", 0.0)),
                    "impaired": True,
                }
            else:
                state["path_a"] = {
                    "extra_rtt_ms": scen["extra_rtt_ms"],
                    "jitter_ms": 0.0,
                    "loss_pct": 0.0,
                    "impaired": True,
                }
            state["any_impaired"] = True

    return state


def _simulate_probe_metrics(
    active_path: List[int],
    imp_state: Dict[str, Any],
    rng: random.Random,
) -> Dict[str, Any]:
    """Generate synthetic RTT/loss sample for CI smoke testing (--mode simulate only)."""
    path_tuple = tuple(active_path)
    path_base_rtt = {
        (1, 2, 5): 20.0,
        (1, 3, 5): 36.0,
        (1, 4, 6, 5): 54.0,
    }.get(path_tuple, 20.0)

    if path_tuple == (1, 2, 5) and imp_state["path_a"]["impaired"]:
        active_imp = imp_state["path_a"]
    elif path_tuple == (1, 3, 5) and imp_state["path_b"]["impaired"]:
        active_imp = imp_state["path_b"]
    else:
        active_imp = {"extra_rtt_ms": 0.0, "jitter_ms": 0.5, "loss_pct": 0.0}

    extra_rtt = float(active_imp["extra_rtt_ms"])
    jitter = float(active_imp["jitter_ms"]) if active_imp["jitter_ms"] > 0.0 else 0.5
    loss_pct = float(active_imp["loss_pct"])

    packets_sent = 5
    if loss_pct >= 100.0:
        return {
            "rtts": [],
            "avg": None,
            "min": None,
            "max": None,
            "median": None,
            "p95": None,
            "p99": None,
            "jitter_ms": 0.0,
            "packets_sent": packets_sent,
            "packets_received": 0,
            "packet_loss_percentage": 100.0,
        }

    rtts: List[float] = []
    for _ in range(packets_sent):
        if loss_pct > 0.0 and rng.random() * 100.0 < loss_pct:
            continue
        sample_rtt = max(1.0, path_base_rtt + extra_rtt + rng.gauss(0.0, max(jitter, 0.5)))
        rtts.append(round(sample_rtt, 2))

    if loss_pct > 0.0 and len(rtts) == packets_sent:
        rtts.pop()

    actual_loss = round(((packets_sent - len(rtts)) / packets_sent) * 100.0, 2)
    return {
        "rtts": rtts,
        "avg": round(mean(rtts), 2) if rtts else None,
        "min": min(rtts) if rtts else None,
        "max": max(rtts) if rtts else None,
        "median": round(median(rtts), 2) if rtts else None,
        "p95": round(calculate_percentile(rtts, 95), 2) if rtts else None,
        "p99": round(calculate_percentile(rtts, 99), 2) if rtts else None,
        "jitter_ms": round(calculate_jitter(rtts), 2),
        "packets_sent": packets_sent,
        "packets_received": len(rtts),
        "packet_loss_percentage": actual_loss,
    }


def run_single_trial(
    mode: str,
    scenario_name: str,
    policy: str,
    trial_idx: int,
    rest_base_url: str,
    rounds: Optional[int] = None,
    cooldown_s: float = 2.0,
    min_consecutive: int = 1,
    decay_half_life_s: Optional[float] = None,
    probe_interval_s: float = 0.0,
    mininet_net: Any = None,
    impairment_ctl: Optional[ImpairmentController] = None,
    ripe_trace: Optional[List[Dict[str, float]]] = None,
    with_udp: bool = False,
    udp_bandwidth: str = "2M",
    simulated_step_s: float = 1.4,
) -> Dict[str, Any]:
    """Execute one closed-loop trial and return per-round telemetry + summary stats."""
    scenario = SCENARIOS[scenario_name]
    total_rounds = int(rounds if rounds is not None else scenario.get("rounds", 18))
    effective_hl = (
        float(decay_half_life_s)
        if decay_half_life_s is not None
        else float(scenario.get("default_decay_half_life_s", 45.0))
    )
    effective_cooldown = 0.0 if policy == "greedy" else float(cooldown_s)
    effective_k = 1 if policy == "greedy" else int(min_consecutive)
    enable_recovery = bool(scenario.get("enable_recovery", False))

    requests.post(
        f"{rest_base_url}/sintra/reset",
        json={
            "policy": policy,
            "cooldown_seconds": effective_cooldown,
            "decay_half_life_s": effective_hl,
        },
        timeout=5,
    )
    if impairment_ctl is not None:
        impairment_ctl.reset_all_paths()

    rng = random.Random(1000 + trial_idx * 31 + abs(hash((scenario_name, policy, effective_k, effective_cooldown, effective_hl))) % 997)
    records: List[Dict[str, Any]] = []
    detect_times_ms: List[float] = []
    dispatch_times_ms: List[float] = []
    compute_times_ms: List[float] = []
    rule_times_ms: List[float] = []

    udp_metrics: Dict[str, Any] = {}

    with tempfile.TemporaryDirectory() as td:
        em = _make_event_manager(
            Path(td),
            controller_url=f"{rest_base_url}/sintra/events",
            cooldown_s=effective_cooldown,
            min_consecutive=effective_k,
        )

        h1 = mininet_net.get("h1") if mininet_net is not None else None
        h2 = mininet_net.get("h2") if mininet_net is not None else None

        # Start concurrent real-time CBR UDP stream (VoIP/WebRTC-like) if requested in Mininet
        if mode == "mininet" and with_udp and h1 is not None and h2 is not None:
            est_duration = max(12, int(round(total_rounds * (1.0 + probe_interval_s))) + 2)
            start_iperf3_udp_server(h2, port=5201)
            time.sleep(0.35)
            start_iperf3_udp_client(h1, target_ip="10.0.0.2", port=5201, duration_s=est_duration, bandwidth=udp_bandwidth)

        last_a_cfg: Optional[Tuple[float, float, float]] = None
        last_b_cfg: Optional[Tuple[float, float, float]] = None
        first_impair_step: Optional[int] = None
        first_reroute_step: Optional[int] = None
        paths_visited: List[str] = []

        for step in range(total_rounds):
            imp_state = _step_impairment_state(scenario_name, step, ripe_trace=ripe_trace)
            if imp_state["any_impaired"] and first_impair_step is None:
                first_impair_step = step

            if mode == "mininet" and impairment_ctl is not None:
                pa = imp_state["path_a"]
                pb = imp_state["path_b"]
                a_cfg = (round(pa["extra_rtt_ms"], 2), round(pa["jitter_ms"], 2), round(pa["loss_pct"], 2))
                b_cfg = (round(pb["extra_rtt_ms"], 2), round(pb["jitter_ms"], 2), round(pb["loss_pct"], 2))
                if a_cfg != last_a_cfg:
                    if pa["impaired"]:
                        impairment_ctl.inject_path_a_impairment(
                            extra_rtt_ms=pa["extra_rtt_ms"],
                            jitter_ms=pa["jitter_ms"],
                            loss_pct=pa["loss_pct"],
                        )
                    else:
                        impairment_ctl.reset_path_a()
                    last_a_cfg = a_cfg
                if b_cfg != last_b_cfg:
                    if pb["impaired"]:
                        impairment_ctl.inject_path_b_impairment(
                            extra_rtt_ms=pb["extra_rtt_ms"],
                            jitter_ms=pb["jitter_ms"],
                            loss_pct=pb["loss_pct"],
                        )
                    else:
                        impairment_ctl.reset_path_b()
                    last_b_cfg = b_cfg

            status_before = requests.get(f"{rest_base_url}/sintra/status", timeout=5).json()
            active_path = status_before["active_path"]

            if mode == "mininet":
                ping_metrics = run_mininet_ping(h1, target_ip="10.0.0.2", count=5, interval_s=0.2)
            else:
                ping_metrics = _simulate_probe_metrics(active_path, imp_state, rng)

            msm_id = f"{scenario_name}_{policy}_t{trial_idx}_s{step}"
            payload = build_sintra_measurement_payload(
                measurement_id=msm_id,
                probe_id="mininet_h1",
                target_ip="10.0.0.2",
                ping_metrics=ping_metrics,
            )

            t_det = time.perf_counter()
            events = em.analyze_measurement(payload)
            det_ms = (time.perf_counter() - t_det) * 1000.0
            detect_times_ms.append(det_ms)

            ctrl_res = em.send_to_controller(msm_id, events)
            rerouted = False
            if ctrl_res.get("sent"):
                dispatch_times_ms.append(float(ctrl_res.get("dispatch_latency_ms", 0.0)))
                resp = ctrl_res.get("response") or {}
                if isinstance(resp, dict):
                    compute_times_ms.append(float(resp.get("compute_time_ms", 0.0)))
                    rule_times_ms.append(float(resp.get("rule_install_time_ms", 0.0)))
                    rerouted = bool(resp.get("rerouted", False))
            elif enable_recovery and not events:
                # On clean rounds in recovery/oscillating scenarios, ask controller to recheck
                # whether exponential penalty decay (or greedy reset) favors returning to Path A
                recheck_resp = requests.post(f"{rest_base_url}/sintra/recheck", json={}, timeout=5).json()
                if isinstance(recheck_resp, dict) and recheck_resp.get("rerouted"):
                    rerouted = True
                    compute_times_ms.append(float(recheck_resp.get("compute_time_ms", 0.0)))
                    rule_times_ms.append(float(recheck_resp.get("rule_install_time_ms", 0.0)))

            if rerouted and first_reroute_step is None and first_impair_step is not None:
                first_reroute_step = step

            status_after = requests.get(f"{rest_base_url}/sintra/status", timeout=5).json()
            pname = status_after["active_path_name"]
            if not paths_visited or paths_visited[-1] != pname:
                paths_visited.append(pname)

            records.append({
                "mode": mode,
                "scenario": scenario_name,
                "policy": policy,
                "trial": trial_idx,
                "step": step,
                "impaired": imp_state["any_impaired"],
                "path_a_impaired": imp_state["path_a"]["impaired"],
                "path_b_impaired": imp_state["path_b"]["impaired"],
                "active_path": pname,
                "avg_rtt_ms": ping_metrics["avg"],
                "p95_rtt_ms": ping_metrics["p95"],
                "jitter_ms": ping_metrics["jitter_ms"],
                "packet_loss_pct": ping_metrics["packet_loss_percentage"],
                "anomalies": ",".join(sorted({e["anomaly"] for e in events})),
                "rerouted": rerouted,
                "detect_ms": round(det_ms, 3),
                "hysteresis_k": effective_k,
                "cooldown_s": effective_cooldown,
                "decay_half_life_s": effective_hl,
            })

            if mode == "mininet" and probe_interval_s > 0.0:
                time.sleep(probe_interval_s)
            elif mode == "simulate" and enable_recovery and simulated_step_s > 0.0:
                # Advance real wall-clock lightly in simulation only when testing decay/cooldown
                time.sleep(min(simulated_step_s, 0.05))

        if mode == "mininet" and with_udp and h1 is not None and h2 is not None:
            udp_metrics = collect_iperf3_udp_results(h2, h1, port=5201)

        if impairment_ctl is not None:
            impairment_ctl.reset_all_paths()

        final_status = requests.get(f"{rest_base_url}/sintra/status", timeout=5).json()

    impair_rtts = [r["avg_rtt_ms"] for r in records if r["impaired"] and r["avg_rtt_ms"] is not None]
    impair_loss = [r["packet_loss_pct"] for r in records if r["impaired"]]
    impair_jitter = [r["jitter_ms"] for r in records if r["impaired"]]
    all_rtts = [r["avg_rtt_ms"] for r in records if r["avg_rtt_ms"] is not None]
    reaction_steps = (
        (first_reroute_step - first_impair_step)
        if (first_reroute_step is not None and first_impair_step is not None)
        else None
    )

    summary: Dict[str, Any] = {
        "mode": mode,
        "scenario": scenario_name,
        "policy": policy,
        "trial": trial_idx,
        "hysteresis_k": effective_k,
        "cooldown_s": effective_cooldown,
        "decay_half_life_s": effective_hl,
        "switchover_count": final_status["switchover_count"],
        "paths_visited": " -> ".join(paths_visited),
        "reaction_steps": reaction_steps,
        "mean_impaired_rtt_ms": round(mean(impair_rtts), 2) if impair_rtts else None,
        "p95_impaired_rtt_ms": round(calculate_percentile(impair_rtts, 95), 2) if impair_rtts else None,
        "mean_overall_rtt_ms": round(mean(all_rtts), 2) if all_rtts else None,
        "mean_impaired_loss_pct": round(mean(impair_loss), 2) if impair_loss else 0.0,
        "mean_impaired_jitter_ms": round(mean(impair_jitter), 2) if impair_jitter else 0.0,
        "mean_detect_ms": round(mean(detect_times_ms), 3) if detect_times_ms else 0.0,
        "mean_dispatch_ms": round(mean(dispatch_times_ms), 3) if dispatch_times_ms else 0.0,
        "mean_compute_ms": round(mean(compute_times_ms), 3) if compute_times_ms else 0.0,
        "mean_rule_install_ms": round(mean(rule_times_ms), 3) if rule_times_ms else 0.0,
        "records": records,
    }
    if with_udp:
        summary["udp_throughput_mbps"] = udp_metrics.get("throughput_mbps")
        summary["udp_jitter_ms"] = udp_metrics.get("udp_jitter_ms")
        summary["udp_loss_pct"] = udp_metrics.get("udp_loss_pct")
        summary["udp_lost_packets"] = udp_metrics.get("udp_lost_packets")
        summary["udp_total_packets"] = udp_metrics.get("udp_total_packets")
        summary["udp_intervals"] = udp_metrics.get("intervals", [])
    return summary


def _resolve_writable_dir(primary: Path) -> Path:
    """Return `primary` if writable, else fall back to /tmp so results are never lost."""
    try:
        primary.mkdir(parents=True, exist_ok=True)
        probe = primary / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return primary
    except OSError as exc:
        fallback = Path(tempfile.gettempdir()) / "sintra_results_fallback"
        fallback.mkdir(parents=True, exist_ok=True)
        print(f"[WARN] Output dir '{primary}' unavailable ({exc}); saving safely to '{fallback}'.")
        return fallback


def _save_csv_safe(rows: List[Dict[str, Any]], out_dir: Path, filename: str, exclude_keys: Tuple[str, ...] = ()) -> Optional[Path]:
    if not rows:
        return None
    target_dir = _resolve_writable_dir(out_dir)
    path = target_dir / filename
    fields = [k for k in rows[0].keys() if k not in exclude_keys]
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k) for k in fields})
        f.flush()
    return path


def _save_json_safe(data: Any, out_dir: Path, filename: str) -> Path:
    target_dir = _resolve_writable_dir(out_dir)
    path = target_dir / filename
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def run_ablation_suite(
    mode: str,
    rest_base_url: str,
    trials: int = 3,
    probe_interval_s: float = 0.35,
    mininet_net: Any = None,
    impairment_ctl: Optional[ImpairmentController] = None,
    output_dir: Path = Path("sdn_testbed/results"),
) -> List[Dict[str, Any]]:
    """Run parameter sensitivity & ablation sweeps over K, cooldown tau_c, and decay T_1/2."""
    ablation_rows: List[Dict[str, Any]] = []

    # 1. Hysteresis (K) x Cooldown (tau_c) sweep on oscillating_flapping
    damping_grid: List[Tuple[int, float]] = [
        (1, 0.0), (1, 2.0), (1, 5.0), (1, 15.0),
        (2, 0.0), (2, 2.0), (2, 5.0), (2, 15.0),
        (3, 5.0),
    ]
    for k_val, tau_val in damping_grid:
        for t in range(1, trials + 1):
            res = run_single_trial(
                mode=mode,
                scenario_name="oscillating_flapping",
                policy="sintra",
                trial_idx=t,
                rest_base_url=rest_base_url,
                cooldown_s=tau_val,
                min_consecutive=k_val,
                decay_half_life_s=0.8,
                probe_interval_s=probe_interval_s,
                mininet_net=mininet_net,
                impairment_ctl=impairment_ctl,
            )
            row = {k: v for k, v in res.items() if k not in ("records", "udp_intervals")}
            row["ablation_group"] = "damping_oscillation"
            ablation_rows.append(row)
            _save_csv_safe(ablation_rows, output_dir, f"sdn_{mode}_ablation.csv")
            _save_json_safe(ablation_rows, output_dir, f"sdn_{mode}_ablation_summary.json")
            print(
                f"[ablation:{mode}] oscillating | K={k_val} tau={tau_val:4.1f}s | t{t} | "
                f"impaired_rtt={row['mean_impaired_rtt_ms']}ms | switches={row['switchover_count']} | "
                f"react={row['reaction_steps']}"
            )

    # 2. Penalty decay half-life (T_1/2) sweep on cascading_recovery
    for hl_val in (2.0, 6.0, 15.0, 45.0):
        for t in range(1, trials + 1):
            res = run_single_trial(
                mode=mode,
                scenario_name="cascading_recovery",
                policy="sintra",
                trial_idx=t,
                rest_base_url=rest_base_url,
                cooldown_s=2.0,
                min_consecutive=1,
                decay_half_life_s=hl_val,
                probe_interval_s=probe_interval_s,
                mininet_net=mininet_net,
                impairment_ctl=impairment_ctl,
            )
            row = {k: v for k, v in res.items() if k not in ("records", "udp_intervals")}
            row["ablation_group"] = "decay_recovery"
            ablation_rows.append(row)
            _save_csv_safe(ablation_rows, output_dir, f"sdn_{mode}_ablation.csv")
            _save_json_safe(ablation_rows, output_dir, f"sdn_{mode}_ablation_summary.json")
            print(
                f"[ablation:{mode}] cascading   | T1/2={hl_val:4.1f}s | t{t} | "
                f"impaired_rtt={row['mean_impaired_rtt_ms']}ms | switches={row['switchover_count']} | "
                f"paths={row['paths_visited']}"
            )

    return ablation_rows


def plot_experiment_results(
    all_records: List[Dict[str, Any]],
    output_dir: Path,
    mode: str,
    policies: Sequence[str] = JOURNAL_POLICIES,
) -> List[Path]:
    """Generate publication-grade comparison figures with external legends."""
    os.environ["MPLBACKEND"] = "Agg"
    import matplotlib.pyplot as plt

    output_dir.mkdir(parents=True, exist_ok=True)
    generated: List[Path] = []
    tag = "Mininet + POX" if mode == "mininet" else "Simulated Control-Loop Smoke Test"
    policy_styles = {
        "static": ("#d62728", "--", "s", 6.5, 3, "Static Shortest-Path (BGP-like)"),
        "threshold": ("#ff7f0e", "-.", "^", 7.5, 4, "Threshold-Only (>250ms / Outage)"),
        "greedy": ("#9467bd", ":", "D", 6.0, 4, "Greedy Undamped (K=1, tau=0)"),
        "sintra": ("#1f77b4", "-", "o", 5.5, 5, "Sintra Closed-Loop Adaptive"),
    }

    scenarios_present = sorted({r["scenario"] for r in all_records})
    for scen in scenarios_present:
        fig, ax = plt.subplots(figsize=(10.0, 6.2))
        scen_rows = [r for r in all_records if r["scenario"] == scen]
        impaired_steps = sorted({int(r["step"]) for r in scen_rows if str(r["impaired"]).lower() == "true"})

        # Shade contiguous impairment spans cleanly (supports oscillating & cascading windows)
        if impaired_steps:
            spans: List[Tuple[int, int]] = []
            span_start = impaired_steps[0]
            prev_s = impaired_steps[0]
            for s in impaired_steps[1:]:
                if s == prev_s + 1:
                    prev_s = s
                else:
                    spans.append((span_start, prev_s))
                    span_start = prev_s = s
            spans.append((span_start, prev_s))
            for idx, (s0, s1) in enumerate(spans):
                ax.axvspan(
                    s0 - 0.35, s1 + 0.35, color="red", alpha=0.10,
                    label="Impairment Window" if idx == 0 else None,
                )

        max_step = 0
        for pol in policies:
            if pol not in policy_styles:
                continue
            pol_rows = [r for r in scen_rows if r["policy"] == pol]
            if not pol_rows:
                continue
            color, ls, marker, msize, zord, label = policy_styles[pol]
            by_step: Dict[int, List[float]] = {}
            for r in pol_rows:
                raw_val = r["packet_loss_pct"] if scen in ("packet_loss", "link_outage") else r["avg_rtt_ms"]
                if raw_val not in (None, "", "None"):
                    step_i = int(r["step"])
                    max_step = max(max_step, step_i)
                    by_step.setdefault(step_i, []).append(float(raw_val))
            if by_step:
                xs = sorted(by_step.keys())
                ys = [mean(by_step[s]) for s in xs]
                sds = [stdev(by_step[s]) if len(by_step[s]) > 1 else 0.0 for s in xs]
                ax.plot(
                    xs, ys, color=color, linestyle=ls, linewidth=2.6,
                    marker=marker, markersize=msize, zorder=zord, label=label,
                )
                if any(sd > 0.0 for sd in sds):
                    low = [max(0.0, y - sd) for y, sd in zip(ys, sds)]
                    high = [y + sd for y, sd in zip(ys, sds)]
                    ax.fill_between(xs, low, high, color=color, alpha=0.14, zorder=zord - 1)

        ylabel = "Packet Loss (%)" if scen in ("packet_loss", "link_outage") else "Average RTT (ms)"
        ax.set_xlabel("Probe Interval Step", fontsize=15, fontweight="bold", labelpad=8)
        ax.set_ylabel(ylabel, fontsize=15, fontweight="bold", labelpad=8)
        ax.set_xticks(range(0, max_step + 1, 2))
        ax.tick_params(labelsize=13)
        ax.grid(True, alpha=0.35)

        ax.legend(
            fontsize=12,
            loc="lower center",
            bbox_to_anchor=(0.5, 1.02),
            ncol=2,
            frameon=True,
            facecolor="white",
            framealpha=0.95,
        )
        fig.suptitle(
            f"{SCENARIOS[scen]['label']} ({tag})",
            fontsize=16,
            fontweight="bold",
            y=1.04,
        )
        fig.tight_layout()
        out_path = output_dir / f"sdn_{mode}_{scen}.png"
        fig.savefig(out_path, dpi=300, bbox_inches="tight")
        plt.close(fig)
        generated.append(out_path)

    return generated


def main() -> None:
    parser = argparse.ArgumentParser(description="Sintra Mininet + POX Closed-Loop Experiment Runner")
    parser.add_argument("--mode", choices=["mininet", "simulate"], default="mininet")
    parser.add_argument("--suite", choices=["core", "journal", "ablation", "all"], default="core")
    parser.add_argument("--rest-url", default="http://127.0.0.1:8080")
    parser.add_argument("--controller-ip", default="127.0.0.1")
    parser.add_argument("--controller-port", type=int, default=6633)
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--ablation-trials", type=int, default=3)
    parser.add_argument("--rounds", type=int, default=None)
    parser.add_argument("--cooldown", type=float, default=2.0)
    parser.add_argument("--min-consecutive", type=int, default=1)
    parser.add_argument("--interval", type=float, default=0.4)
    parser.add_argument("--scenarios", nargs="+", default=None, choices=list(SCENARIOS.keys()))
    parser.add_argument("--policies", nargs="+", default=None, choices=list(JOURNAL_POLICIES))
    parser.add_argument("--ripe-trace", type=str, default=DEFAULT_RIPE_TRACE_PATH)
    parser.add_argument("--with-udp", action="store_true", help="Run concurrent 2 Mbps iperf3 UDP stream per trial")
    parser.add_argument("--udp-bandwidth", default="2M")
    parser.add_argument("--output-dir", default="sdn_testbed/results")
    args = parser.parse_args()

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ripe_trace = None
    if args.ripe_trace and Path(args.ripe_trace).exists():
        ripe_trace = load_ripe_atlas_trace(args.ripe_trace)

    # Resolve scenario & policy selections based on --suite
    if args.scenarios is not None:
        scenarios_to_run = list(args.scenarios)
    elif args.suite == "core":
        scenarios_to_run = list(CORE_SCENARIOS)
    elif args.suite == "journal":
        scenarios_to_run = list(JOURNAL_SCENARIOS)
    elif args.suite == "ablation":
        scenarios_to_run = []
    else:
        scenarios_to_run = list(CORE_SCENARIOS) + list(JOURNAL_SCENARIOS)

    if args.policies is not None:
        policies_to_run = list(args.policies)
    elif args.suite in ("journal", "all"):
        policies_to_run = list(JOURNAL_POLICIES)
    else:
        policies_to_run = list(POLICIES)

    sim_server: Optional[NorthboundRESTServer] = None
    mininet_net: Any = None
    impairment_ctl: Optional[ImpairmentController] = None
    rest_url = args.rest_url.rstrip("/")

    if args.mode == "simulate":
        engine = AdaptivePathEngine(policy="sintra", cooldown_seconds=args.cooldown)
        sim_server = NorthboundRESTServer(engine=engine, host="127.0.0.1", port=0)
        host, port = sim_server.start()
        rest_url = f"http://{host}:{port}"
        probe_interval = 0.0
    else:
        if not MININET_AVAILABLE:
            raise SystemExit("Mininet is not available. Run on Ubuntu/Linux with Mininet installed, or use --mode simulate.")
        mininet_net = create_sintra_network(args.controller_ip, args.controller_port)
        mininet_net.start()
        time.sleep(2.0)  # Wait for OVS switches to connect to POX
        impairment_ctl = ImpairmentController(mininet_net)
        probe_interval = args.interval

    all_summaries: List[Dict[str, Any]] = []
    all_records: List[Dict[str, Any]] = []
    udp_summaries: List[Dict[str, Any]] = []
    prefix = f"sdn_{args.mode}_journal" if args.suite == "journal" else f"sdn_{args.mode}"

    try:
        # Part 1: Main scenarios (checkpointed to disk after every single trial)
        for scenario_name in scenarios_to_run:
            for policy in policies_to_run:
                # For oscillating_flapping, use cooldown=5.0s for sintra so damping clearly spans multi-step bursts
                scen_cooldown = 5.0 if (scenario_name == "oscillating_flapping" and policy == "sintra") else args.cooldown
                for trial in range(1, args.trials + 1):
                    res = run_single_trial(
                        mode=args.mode,
                        scenario_name=scenario_name,
                        policy=policy,
                        trial_idx=trial,
                        rest_base_url=rest_url,
                        rounds=args.rounds,
                        cooldown_s=scen_cooldown,
                        min_consecutive=args.min_consecutive,
                        probe_interval_s=probe_interval,
                        mininet_net=mininet_net,
                        impairment_ctl=impairment_ctl,
                        ripe_trace=ripe_trace,
                        with_udp=args.with_udp,
                        udp_bandwidth=args.udp_bandwidth,
                    )
                    all_records.extend(res["records"])
                    summary = {k: v for k, v in res.items() if k != "records"}
                    all_summaries.append(summary)
                    _save_csv_safe(all_records, out_dir, f"{prefix}_records.csv")
                    _save_json_safe(all_summaries, out_dir, f"{prefix}_summary.json")
                    print(
                        f"[{args.mode}] {scenario_name:20s} | {policy:9s} | trial {trial} | "
                        f"impaired_rtt={summary['mean_impaired_rtt_ms']}ms | "
                        f"loss={summary['mean_impaired_loss_pct']}% | "
                        f"switches={summary['switchover_count']} | paths={summary['paths_visited']}"
                    )

        # Part 2 (journal / all suite in mininet): Real-Time 2 Mbps iperf3 UDP QoE Benchmark
        if args.suite in ("journal", "all") and args.mode == "mininet":
            udp_trials = min(args.trials, 3)
            for scenario_name in UDP_SCENARIOS:
                for policy in ("static", "threshold", "sintra"):
                    scen_cooldown = 5.0 if (scenario_name == "oscillating_flapping" and policy == "sintra") else args.cooldown
                    for trial in range(1, udp_trials + 1):
                        res = run_single_trial(
                            mode="mininet",
                            scenario_name=scenario_name,
                            policy=policy,
                            trial_idx=trial,
                            rest_base_url=rest_url,
                            rounds=args.rounds,
                            cooldown_s=scen_cooldown,
                            min_consecutive=args.min_consecutive,
                            probe_interval_s=probe_interval,
                            mininet_net=mininet_net,
                            impairment_ctl=impairment_ctl,
                            ripe_trace=ripe_trace,
                            with_udp=True,
                            udp_bandwidth=args.udp_bandwidth,
                        )
                        usum = {k: v for k, v in res.items() if k != "records"}
                        udp_summaries.append(usum)
                        _save_json_safe(udp_summaries, out_dir, f"sdn_{args.mode}_udp_summary.json")
                        _save_csv_safe(
                            udp_summaries, out_dir, f"sdn_{args.mode}_udp.csv", exclude_keys=("udp_intervals",)
                        )
                        print(
                            f"[udp:mininet] {scenario_name:20s} | {policy:9s} | t{trial} | "
                            f"mbps={usum.get('udp_throughput_mbps')} | "
                            f"udp_jitter={usum.get('udp_jitter_ms')}ms | "
                            f"udp_loss={usum.get('udp_loss_pct')}% | "
                            f"switches={usum['switchover_count']}"
                        )

        # Part 3 (journal / ablation / all suite): Parameter Sensitivity & Ablation Sweep
        if args.suite in ("journal", "ablation", "all"):
            run_ablation_suite(
                mode=args.mode,
                rest_base_url=rest_url,
                trials=args.ablation_trials,
                probe_interval_s=probe_interval,
                mininet_net=mininet_net,
                impairment_ctl=impairment_ctl,
                output_dir=out_dir,
            )
    finally:
        if mininet_net is not None:
            mininet_net.stop()
        if sim_server is not None:
            sim_server.stop()

    safe_dir = _resolve_writable_dir(out_dir)
    if all_records:
        csv_path = _save_csv_safe(all_records, safe_dir, f"{prefix}_records.csv")
        summary_path = _save_json_safe(all_summaries, safe_dir, f"{prefix}_summary.json")
        plots = plot_experiment_results(all_records, safe_dir / "plots", args.mode, policies=policies_to_run)
        print(f"Saved CSV ({csv_path}), summary ({summary_path}), and {len(plots)} plot(s).")

    if udp_summaries:
        udp_json = _save_json_safe(udp_summaries, safe_dir, f"sdn_{args.mode}_udp_summary.json")
        udp_csv = _save_csv_safe(udp_summaries, safe_dir, f"sdn_{args.mode}_udp.csv", exclude_keys=("udp_intervals",))
        print(f"Saved UDP QoE benchmark ({udp_csv} and {udp_json}).")


if __name__ == "__main__":
    main()
