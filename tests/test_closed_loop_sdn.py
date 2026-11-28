"""
Unit and live-loopback integration tests for Sintra's closed-loop SDN control plane:
  - SintraEventManager.send_to_controller() hysteresis, cooldown, critical bypass, URL hygiene
  - AdaptivePathEngine weighted Dijkstra solver, policies (static / threshold / sintra), decay
  - NorthboundRESTServer live HTTP closed loop with SintraEventManager
  - Mininet probe_adapter ping parser, RIPE trace loader, and `sintra monitor` CLI
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

import sintra
from event_manager.eventmanager import SintraEventManager
from sdn_testbed.osken_sintra_controller import SintraOpenFlow13Adapter
from sdn_testbed.path_engine import AdaptivePathEngine, NorthboundRESTServer
from sdn_testbed.probe_adapter import (
    build_sintra_measurement_payload,
    parse_iperf3_udp_json,
    parse_ping_output,
)
from sdn_testbed.run_experiments import _step_impairment_state
from sdn_testbed.scalability_benchmark import (
    build_abilene_links,
    build_geant_links,
    build_synthetic_isp_mesh,
)
from sdn_testbed.topology import load_ripe_atlas_trace


@pytest.fixture
def em(tmp_path):
    return SintraEventManager(
        fetched_results_dir=str(tmp_path / "fetched"),
        event_results_dir=str(tmp_path / "events"),
        baseline_dir=str(tmp_path / "baseline"),
    )


def _sample_warning_event(target="10.0.0.2", anomaly="latency_spike", value=320.0):
    return {
        "timestamp": "2026-11-27T18:00:00Z",
        "anomaly": anomaly,
        "probe_id": "mininet_h1",
        "probe_country": "Emulated-AS1",
        "target": target,
        "metric": "ping_rtt_ms",
        "value": value,
        "threshold": 250.0,
        "units": "ms",
        "severity": "warning",
    }


def _sample_critical_outage(target="10.0.0.2"):
    return {
        "timestamp": "2026-11-27T18:00:00Z",
        "anomaly": "unreachable_host",
        "probe_id": "mininet_h1",
        "probe_country": "Emulated-AS1",
        "target": target,
        "metric": "reachability",
        "value": 0,
        "threshold": 1,
        "units": "reachable_flag",
        "severity": "critical",
    }


# === Test: SintraEventManager.send_to_controller() ===

class TestSendToController:
    @patch("event_manager.eventmanager.requests.post")
    def test_disabled_by_default_does_not_post(self, mock_post, em):
        res = em.send_to_controller("msm_1", [_sample_warning_event()])
        assert res["sent"] is False
        assert res["reason"] == "disabled"
        mock_post.assert_not_called()

    @patch("event_manager.eventmanager.requests.post")
    def test_non_loopback_http_blocked_unless_opt_in(self, mock_post, em):
        em.config["controller"] = {
            "enabled": True,
            "url": "http://192.0.2.10:8080/sintra/events",
            "allow_insecure_http": False,
        }
        res = em.send_to_controller("msm_2", [_sample_warning_event()])
        assert res["sent"] is False
        assert res["reason"] == "insecure_http_blocked"
        mock_post.assert_not_called()

    @patch("event_manager.eventmanager.requests.post")
    def test_hysteresis_requires_consecutive_anomalies(self, mock_post, em):
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"rerouted": True})
        em.config["controller"] = {
            "enabled": True,
            "url": "http://127.0.0.1:8080/sintra/events",
            "min_consecutive_anomalies": 2,
            "cooldown_seconds": 0.0,
        }
        # Round 1: suppressed by hysteresis
        r1 = em.send_to_controller("msm_h1", [_sample_warning_event()])
        assert r1["sent"] is False
        assert r1["reason"] == "suppressed_by_damping"
        mock_post.assert_not_called()

        # Round 2: consecutive count reaches 2 -> dispatches
        r2 = em.send_to_controller("msm_h2", [_sample_warning_event()])
        assert r2["sent"] is True
        assert r2["action"] == "reroute"
        mock_post.assert_called_once()

    @patch("event_manager.eventmanager.requests.post")
    def test_clean_round_resets_hysteresis(self, mock_post, em):
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"rerouted": True})
        em.config["controller"] = {
            "enabled": True,
            "url": "http://127.0.0.1:8080/sintra/events",
            "min_consecutive_anomalies": 2,
            "cooldown_seconds": 0.0,
        }
        em.send_to_controller("m1", [_sample_warning_event()])
        # Clean round resets consecutive count back to 0
        em.send_to_controller("m2", [])
        # Next single warning should again be suppressed (1/2)
        r3 = em.send_to_controller("m3", [_sample_warning_event()])
        assert r3["sent"] is False
        mock_post.assert_not_called()

    @patch("event_manager.eventmanager.requests.post")
    def test_cooldown_damps_warning_but_critical_outage_bypasses(self, mock_post, em):
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"rerouted": True})
        em.config["controller"] = {
            "enabled": True,
            "url": "http://127.0.0.1:8080/sintra/events",
            "min_consecutive_anomalies": 1,
            "cooldown_seconds": 60.0,
        }
        r1 = em.send_to_controller("m1", [_sample_warning_event()])
        assert r1["sent"] is True

        # Immediate second warning is suppressed by 60s cooldown
        r2 = em.send_to_controller("m2", [_sample_warning_event()])
        assert r2["sent"] is False
        assert r2["reason"] == "suppressed_by_damping"

        # Critical unreachable_host bypasses cooldown immediately
        r3 = em.send_to_controller("m3", [_sample_critical_outage()])
        assert r3["sent"] is True
        assert mock_post.call_count == 2

    @patch("event_manager.eventmanager.requests.post")
    def test_loads_events_from_disk_when_omitted(self, mock_post, em):
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"rerouted": True})
        em.config["controller"] = {
            "enabled": True,
            "url": "http://127.0.0.1:8080/sintra/events",
            "cooldown_seconds": 0.0,
        }
        em.save_events("disk_42", [_sample_warning_event()])
        res = em.send_to_controller("disk_42")
        assert res["sent"] is True
        mock_post.assert_called_once()


# === Test: AdaptivePathEngine ===

class TestAdaptivePathEngine:
    def test_default_shortest_path_is_path_a(self):
        engine = AdaptivePathEngine(policy="sintra", cooldown_seconds=0.0)
        assert engine.active_path == [1, 2, 5]
        # Verify deterministic port mapping for all 3 paths
        assert engine.get_path_ports([1, 2, 5]) == [(1, 1, 2), (2, 1, 2), (5, 2, 1)]
        assert engine.get_path_ports([1, 3, 5]) == [(1, 1, 3), (3, 1, 2), (5, 3, 1)]
        assert engine.get_path_ports([1, 4, 6, 5]) == [(1, 1, 4), (4, 1, 2), (6, 1, 2), (5, 4, 1)]

    def test_sintra_policy_cascades_path_a_to_b_to_c(self):
        engine = AdaptivePathEngine(policy="sintra", cooldown_seconds=0.0)
        d1 = engine.handle_sintra_event({"anomalies": [{"type": "latency_spike", "value": 300.0}]})
        assert d1["rerouted"] is True
        assert d1["active_path"] == [1, 3, 5]

        d2 = engine.handle_sintra_event({"anomalies": [{"type": "packet_loss", "value": 20.0}]})
        assert d2["rerouted"] is True
        assert d2["active_path"] == [1, 4, 6, 5]
        assert engine.switchover_count == 2

    def test_static_policy_never_reroutes(self):
        engine = AdaptivePathEngine(policy="static", cooldown_seconds=0.0)
        d = engine.handle_sintra_event({"anomalies": [{"type": "unreachable_host", "severity": "critical"}]})
        assert d["rerouted"] is False
        assert engine.active_path == [1, 2, 5]

    def test_threshold_policy_ignores_jitter_and_moderate_spike(self):
        engine = AdaptivePathEngine(policy="threshold", cooldown_seconds=0.0)
        # Jitter spike ignored by threshold-only policy
        d_jit = engine.handle_sintra_event({"anomalies": [{"type": "jitter_spike", "value": 45.0}]})
        assert d_jit["rerouted"] is False
        assert engine.active_path == [1, 2, 5]

        # Moderate latency spike (180ms <= 250ms) ignored by threshold-only policy
        d_mod = engine.handle_sintra_event({"anomalies": [{"type": "latency_spike", "value": 180.0}]})
        assert d_mod["rerouted"] is False

        # >250ms static spike triggers threshold-only reroute
        d_hi = engine.handle_sintra_event({"anomalies": [{"type": "latency_spike", "value": 290.0}]})
        assert d_hi["rerouted"] is True
        assert d_hi["active_path"] == [1, 3, 5]

    def test_sintra_policy_reacts_to_jitter_spike(self):
        engine = AdaptivePathEngine(policy="sintra", cooldown_seconds=0.0)
        d = engine.handle_sintra_event({"anomalies": [{"type": "jitter_spike", "value": 45.0}]})
        assert d["rerouted"] is True
        assert d["active_path"] == [1, 3, 5]

    def test_penalty_exponential_decay_allows_eventual_recovery(self):
        engine = AdaptivePathEngine(policy="sintra", cooldown_seconds=0.0, penalty_decay_half_life_s=1.0)
        engine.handle_sintra_event({"anomalies": [{"type": "latency_spike", "value": 260.0}]})
        assert engine.active_path == [1, 3, 5]
        # Evaluate path cost far in the future after penalty decays to ~0
        future = time.monotonic() + 30.0
        assert engine.compute_best_path(now=future) == [1, 2, 5]


# === Test: Live Local HTTP Closed Loop ===

class TestLiveClosedLoopREST:
    def test_end_to_end_event_manager_to_rest_controller(self, em):
        reroute_calls = []
        engine = AdaptivePathEngine(policy="sintra", cooldown_seconds=0.0)

        def _fake_of_install(old_path, new_path, decision):
            reroute_calls.append((old_path, new_path))
            return 1.25

        server = NorthboundRESTServer(engine=engine, host="127.0.0.1", port=0, on_reroute=_fake_of_install)
        host, port = server.start()
        base_url = f"http://{host}:{port}"

        try:
            em.config["controller"] = {
                "enabled": True,
                "url": f"{base_url}/sintra/events",
                "cooldown_seconds": 0.0,
                "min_consecutive_anomalies": 1,
            }

            # Feed a degraded ping sample through SintraEventManager -> real HTTP POST -> controller
            ping_metrics = {
                "rtts": [280.0, 290.0, 310.0],
                "avg": 293.33,
                "min": 280.0,
                "max": 310.0,
                "median": 290.0,
                "p95": 308.0,
                "p99": 309.6,
                "jitter_ms": 15.28,
                "packets_sent": 3,
                "packets_received": 3,
                "packet_loss_percentage": 0.0,
            }
            payload = build_sintra_measurement_payload("live_loop_1", "h1", "10.0.0.2", ping_metrics)
            events = em.analyze_measurement(payload)
            assert any(e["anomaly"] == "latency_spike" for e in events)

            dispatch = em.send_to_controller("live_loop_1", events)
            assert dispatch["sent"] is True
            assert dispatch["response"]["rerouted"] is True
            assert dispatch["response"]["active_path"] == [1, 3, 5]
            assert dispatch["response"]["rule_install_time_ms"] == 1.25
            assert reroute_calls == [([1, 2, 5], [1, 3, 5])]

            # Verify GET /sintra/status and POST /sintra/reset
            status = requests.get(f"{base_url}/sintra/status", timeout=5).json()
            assert status["active_path"] == [1, 3, 5]
            assert status["switchover_count"] == 1

            reset_status = requests.post(f"{base_url}/sintra/reset", json={"policy": "threshold"}, timeout=5).json()
            assert reset_status["active_path"] == [1, 2, 5]
            assert reset_status["policy"] == "threshold"
            assert reset_status["switchover_count"] == 0
        finally:
            server.stop()


# === Test: Ping Parser, RIPE Trace Loader, and `sintra monitor` CLI ===

class TestProbeAdapterAndMonitorCLI:
    def test_parse_ping_output_healthy_and_loss(self):
        sample = """
PING 10.0.0.2 (10.0.0.2) 56(84) bytes of data.
64 bytes from 10.0.0.2: icmp_seq=1 ttl=64 time=20.1 ms
64 bytes from 10.0.0.2: icmp_seq=2 ttl=64 time=21.5 ms
64 bytes from 10.0.0.2: icmp_seq=4 ttl=64 time=19.9 ms

--- 10.0.0.2 ping statistics ---
4 packets transmitted, 3 received, 25% packet loss, time 602ms
"""
        parsed = parse_ping_output(sample, requested_count=4)
        assert parsed["packets_sent"] == 4
        assert parsed["packets_received"] == 3
        assert parsed["packet_loss_percentage"] == 25.0
        assert abs(parsed["avg"] - 20.5) < 0.01
        assert parsed["p95"] is not None

    def test_parse_ping_output_total_outage(self):
        sample = """
PING 10.0.0.2 (10.0.0.2) 56(84) bytes of data.

--- 10.0.0.2 ping statistics ---
5 packets transmitted, 0 received, 100% packet loss, time 4050ms
"""
        parsed = parse_ping_output(sample, requested_count=5)
        assert parsed["avg"] is None
        assert parsed["packet_loss_percentage"] == 100.0

    def test_load_ripe_atlas_trace(self, tmp_path):
        trace_file = tmp_path / "measurement_123_result.json"
        trace_file.write_text(json.dumps({
            "measurement_id": 123,
            "results": [{
                "measurement_type": "ping",
                "samples": [
                    {"timestamp": 1000, "avg_rtt": 140.5, "packet_loss_percentage": 0.0},
                    {"timestamp": 1300, "avg_rtt": 310.2, "packet_loss_percentage": 10.0},
                ],
            }],
        }), encoding="utf-8")
        trace = load_ripe_atlas_trace(str(trace_file))
        assert len(trace) == 2
        assert trace[1]["rtt_ms"] == 310.2
        assert trace[1]["loss_pct"] == 10.0

    def test_sintra_monitor_cli_single_iteration_with_controller(self, tmp_path):
        fetched_dir = tmp_path / "fetched"
        fetched_dir.mkdir()
        ping_metrics = {
            "rtts": [350.0, 360.0, 355.0],
            "avg": 355.0,
            "min": 350.0,
            "max": 360.0,
            "median": 355.0,
            "p95": 359.5,
            "p99": 359.9,
            "jitter_ms": 5.0,
            "packets_sent": 3,
            "packets_received": 3,
            "packet_loss_percentage": 0.0,
        }
        payload = build_sintra_measurement_payload("mon_1", "h1", "10.0.0.2", ping_metrics)
        (fetched_dir / "measurement_mon_1_result.json").write_text(json.dumps(payload), encoding="utf-8")

        engine = AdaptivePathEngine(policy="sintra", cooldown_seconds=0.0)
        server = NorthboundRESTServer(engine=engine, host="127.0.0.1", port=0)
        host, port = server.start()
        try:
            parser = sintra.create_parser()
            args = parser.parse_args([
                "monitor",
                "--results-dir", str(fetched_dir),
                "--interval", "0.05",
                "--iterations", "1",
                "--controller-url", f"http://{host}:{port}/sintra/events",
            ])
            sintra.handle_monitor_command(args)
            status = requests.get(f"http://{host}:{port}/sintra/status", timeout=5).json()
            assert status["active_path"] == [1, 3, 5]
            assert status["switchover_count"] == 1
        finally:
            server.stop()


# === Test: Greedy Oscillation, Penalty-Decay Recovery & Journal Scenarios ===

class TestJournalPoliciesAndRecovery:
    def test_greedy_policy_flaps_while_sintra_stays_damped(self):
        greedy = AdaptivePathEngine(policy="greedy", cooldown_seconds=10.0)
        sintra_eng = AdaptivePathEngine(
            policy="sintra", cooldown_seconds=10.0, penalty_decay_half_life_s=45.0
        )

        # Cycle 1: degrade Path A -> both switch to Path B
        ev = {"anomalies": [{"type": "latency_spike", "value": 200.0}]}
        assert greedy.handle_sintra_event(ev)["active_path"] == [1, 3, 5]
        assert sintra_eng.handle_sintra_event(ev)["active_path"] == [1, 3, 5]

        # Clean cycle -> greedy snaps back immediately; sintra stays damped on Path B
        assert greedy.recheck_recovery()["active_path"] == [1, 2, 5]
        assert sintra_eng.recheck_recovery()["active_path"] == [1, 3, 5]

        # Cycle 2: Path A degrades again -> greedy flaps again; sintra stays stably on Path B
        assert greedy.handle_sintra_event(ev)["active_path"] == [1, 3, 5]
        assert greedy.switchover_count == 3
        assert sintra_eng.switchover_count == 1

    def test_sintra_cascades_a_to_b_to_c_and_recovers_to_a_after_decay(self):
        engine = AdaptivePathEngine(
            policy="sintra", cooldown_seconds=0.0, penalty_decay_half_life_s=5.0
        )
        # Path A degrades -> B
        d1 = engine.handle_sintra_event({"anomalies": [{"type": "latency_spike", "value": 220.0}]})
        assert d1["active_path"] == [1, 3, 5]
        # Path B degrades -> C
        d2 = engine.handle_sintra_event({"anomalies": [{"type": "latency_spike", "value": 256.0}]})
        assert d2["active_path"] == [1, 4, 6, 5]
        # After sufficient time for exponential penalty decay -> gracefully recovers to Path A
        future = time.monotonic() + 60.0
        d3 = engine.recheck_recovery(now=future)
        assert d3["rerouted"] is True
        assert d3["active_path"] == [1, 2, 5]
        assert engine.switchover_count == 3

    def test_dynamic_reset_params_and_recheck_over_rest(self):
        engine = AdaptivePathEngine(policy="sintra", cooldown_seconds=10.0)
        server = NorthboundRESTServer(engine=engine, host="127.0.0.1", port=0)
        host, port = server.start()
        base = f"http://{host}:{port}"
        try:
            st = requests.post(
                f"{base}/sintra/reset",
                json={"policy": "greedy", "cooldown_seconds": 0.0, "decay_half_life_s": 5.0},
                timeout=5,
            ).json()
            assert st["policy"] == "greedy"
            requests.post(
                f"{base}/sintra/events",
                json={"anomalies": [{"type": "latency_spike", "value": 210.0}]},
                timeout=5,
            )
            rc = requests.post(f"{base}/sintra/recheck", json={}, timeout=5).json()
            assert rc["rerouted"] is True
            assert rc["active_path"] == [1, 2, 5]
        finally:
            server.stop()

    def test_step_impairment_state_oscillating_and_cascading(self):
        assert _step_impairment_state("oscillating_flapping", 4)["path_a"]["impaired"] is True
        assert _step_impairment_state("oscillating_flapping", 6)["path_a"]["impaired"] is False
        assert _step_impairment_state("cascading_recovery", 5)["path_a"]["impaired"] is True
        assert _step_impairment_state("cascading_recovery", 5)["path_b"]["impaired"] is False
        s10 = _step_impairment_state("cascading_recovery", 10)
        assert s10["path_a"]["impaired"] is True and s10["path_b"]["impaired"] is True
        s15 = _step_impairment_state("cascading_recovery", 15)
        assert s15["any_impaired"] is False


# === Test: OpenFlow 1.3 (OS-Ken) Southbound Portability Adapter ===

class _FakeOF13Proto:
    OFPFC_ADD = 0
    OFPFC_DELETE = 3
    OFPIT_APPLY_ACTIONS = 4
    OFPP_CONTROLLER = 0xFFFFFFFD
    OFPCML_NO_BUFFER = 0xFFFF
    OFPP_ANY = 0xFFFFFFFF
    OFPG_ANY = 0xFFFFFFFF


class _FakeOF13Parser:
    def OFPMatch(self, **kwargs):
        return ("MATCH", kwargs)

    def OFPActionOutput(self, port, max_len=None):
        return ("OUT", port)

    def OFPInstructionActions(self, itype, actions):
        return ("INST", itype, actions)

    def OFPFlowMod(self, **kwargs):
        return ("FLOW_MOD", kwargs)


class _FakeOF13Datapath:
    def __init__(self, dpid: int):
        self.id = dpid
        self.ofproto = _FakeOF13Proto()
        self.ofproto_parser = _FakeOF13Parser()
        self.sent_msgs: list = []

    def send_msg(self, msg):
        self.sent_msgs.append(msg)


class TestOpenFlow13Adapter:
    def test_make_before_break_order_and_transit_pruning(self):
        engine = AdaptivePathEngine(policy="sintra", cooldown_seconds=0.0)
        adapter = SintraOpenFlow13Adapter(engine=engine, start_rest=False)
        dps = {dpid: _FakeOF13Datapath(dpid) for dpid in range(1, 7)}
        for dp in dps.values():
            adapter.register_datapath(dp)
        # Clear initial boot messages
        for dp in dps.values():
            dp.sent_msgs.clear()

        # Track global send sequence across datapaths during reroute [1,2,5] -> [1,3,5]
        order: list = []
        for dpid, dp in dps.items():
            orig = dp.send_msg

            def _record(msg, _dpid=dpid, _orig=orig):
                order.append((_dpid, msg[1]["command"], msg[1]["match"][1].get("eth_type")))
                _orig(msg)

            dp.send_msg = _record  # type: ignore[method-assign]

        mods = adapter.install_bidirectional_path([1, 3, 5], old_path=[1, 2, 5])
        # 3 switches * 4 rules (fwd/rev IPv4+ARP) + 1 removed switch (s2) * 4 delete rules = 16
        assert mods == 16
        # Verify make-before-break: forward IPv4 programs egress s5 -> transit s3 -> ingress s1
        fwd_ipv4 = [dpid for dpid, cmd, et in order[:6] if cmd == 0 and et == 0x0800]
        assert fwd_ipv4 == [5, 3, 1]
        # Verify obsolete transit switch s2 received OFPFC_DELETE (command=3)
        deletes = [dpid for dpid, cmd, _ in order if cmd == 3]
        assert deletes == [2, 2, 2, 2]


# === Test: iperf3 UDP Parser & Large-Topology Scalability Graphs ===

class TestUDPParserAndScalabilityGraphs:
    def test_parse_iperf3_udp_json_valid_and_invalid(self):
        sample = json.dumps({
            "intervals": [
                {"sum": {"start": 0.0, "end": 1.0, "bits_per_second": 2000000.0, "jitter_ms": 0.42, "lost_packets": 0, "packets": 208, "lost_percent": 0.0}},
                {"sum": {"start": 1.0, "end": 2.0, "bits_per_second": 1950000.0, "jitter_ms": 1.85, "lost_packets": 5, "packets": 208, "lost_percent": 2.4}},
            ],
            "end": {
                "sum_received": {
                    "bits_per_second": 1975000.0,
                    "jitter_ms": 1.15,
                    "lost_packets": 5,
                    "packets": 416,
                    "lost_percent": 1.20,
                }
            },
        })
        parsed = parse_iperf3_udp_json(sample)
        assert parsed["valid"] is True
        assert parsed["throughput_mbps"] == 1.975
        assert parsed["udp_jitter_ms"] == 1.15
        assert parsed["udp_loss_pct"] == 1.2
        assert len(parsed["intervals"]) == 2

        bad = parse_iperf3_udp_json("not valid json")
        assert bad["valid"] is False
        assert bad["throughput_mbps"] is None

    def test_large_scalability_topologies_are_connected_and_solvable(self):
        for builder, expected_nodes in [
            (build_abilene_links, 11),
            (build_geant_links, 23),
            (lambda: build_synthetic_isp_mesh(50, 5.0, 42), 50),
            (lambda: build_synthetic_isp_mesh(100, 5.0, 42), 100),
        ]:
            links, src, dst = builder()
            eng = AdaptivePathEngine(src_dpid=src, dst_dpid=dst, links=links, cooldown_seconds=0.0)
            assert len(eng.adjacency) == expected_nodes
            path = eng.compute_best_path(src, dst)
            assert path[0] == src and path[-1] == dst and len(path) >= 2
