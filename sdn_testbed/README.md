# Sintra Closed-Loop SDN Testbed (Mininet + POX / OS-Ken)

This package closes the control loop between `SintraEventManager` and an SDN controller (**POX** OpenFlow 1.0 or **OS-Ken** OpenFlow 1.3) over a multi-path **Mininet** interdomain topology.

## Topology (`topology.py`)

Six OpenFlow switches (`s1`–`s6`) connect `h1` (`10.0.0.1`) and `h2` (`10.0.0.2`) across three disjoint interdomain paths:

| Path | Switch Sequence | Baseline RTT | Role |
|---|---|---|---|
| **Path A** | `s1 -> s2 -> s5` | 20 ms | Default shortest-hop (BGP-like) path |
| **Path B** | `s1 -> s3 -> s5` | 36 ms | Alternate low-latency path |
| **Path C** | `s1 -> s4 -> s6 -> s5` | 54 ms | Backup multi-hop path |

## Components

- `path_engine.py`: Weighted Dijkstra path solver (`AdaptivePathEngine`), four selectable control policies (`static`, `threshold`, `greedy`, `sintra`), exponential penalty decay, cooldown hysteresis, decay-driven recovery (`POST /sintra/recheck`), and `NorthboundRESTServer`.
- `pox_sintra_controller.py`: POX OpenFlow 1.0 controller wrapping `AdaptivePathEngine` + `NorthboundRESTServer` with thread-safe make-before-break `ofp_flow_mod` programming.
- `osken_sintra_controller.py`: OpenFlow 1.3 southbound adapter (OS-Ken / Ryu compatible) reusing the exact same `AdaptivePathEngine` + `NorthboundRESTServer`, demonstrating southbound protocol portability.
- `topology.py`: Mininet `SintraInterdomainTopo`, multi-path `tc netem` `ImpairmentController` (Paths A, B, and C), and `load_ripe_atlas_trace()` for RIPE Atlas trace replay.
- `probe_adapter.py`: Translates Linux `ping` and concurrent `iperf3 -u -J` UDP streams from Mininet hosts into Sintra's canonical telemetry schemas.
- `run_experiments.py`: Automated harness supporting `--suite core` (5 step impairments), `--suite journal` (oscillating flapping, cascading A→B→C→A recovery, real RIPE Atlas trace replay, concurrent 2 Mbps `iperf3` UDP QoE, and $K/\tau_c/T_{1/2}$ parameter ablation), and `--suite all`.
- `ripe_empirical_study.py`: Live public RIPE Atlas unicast Anchor study validating all 10 anomaly categories (including `route_change`, `path_flapping`, `geo_anomaly`, and `correlated_routing_event`) and extracting real replay traces.
- `scalability_benchmark.py`: Multi-topology (Sintra-6, Abilene-11, GÉANT-23, ISP-Mesh-50, ISP-Mesh-100) and multi-flow ($F \in \{1, 10, 50, 100\}$) control-plane scalability benchmark.

## Quick Start on Ubuntu 22.04 / 24.04 VM

```bash
bash sdn_testbed/setup_ubuntu.sh
```

**Terminal 1 — Start the POX controller:**
```bash
ln -sfn "$(pwd)/sdn_testbed/pox_sintra_controller.py" ~/pox/ext/pox_sintra_controller.py
PYTHONPATH=$(pwd) python3 ~/pox/pox.py \
    log.level --INFO \
    pox_sintra_controller \
    --rest_port=8080 --policy=sintra --cooldown=5
```

**Terminal 2 — Run the core 5-scenario Mininet benchmark:**
```bash
sudo ~/sintra-venv/bin/python -m sdn_testbed.run_experiments --mode mininet --suite core --trials 5
```

**Terminal 2 — Run the journal-extension suite (oscillating flapping, cascading A→B→C→A recovery, RIPE trace replay, 2 Mbps `iperf3` UDP QoE, and $K/\tau_c/T_{1/2}$ ablation):**
```bash
sudo ~/sintra-venv/bin/python -m sdn_testbed.run_experiments --mode mininet --suite journal --trials 5 --ablation-trials 3
```

## Local Benchmarks & Smoke Tests (Windows / Linux / CI)

```bash
# Large-topology & multi-flow scalability benchmark
.venv/bin/python -m sdn_testbed.scalability_benchmark --iterations 200

# Live public RIPE Atlas 10-category empirical study (no API key required)
.venv/bin/python -m sdn_testbed.ripe_empirical_study --hours 6 --bin-minutes 30

# Simulated control-loop smoke test (without Mininet)
.venv/bin/python -m sdn_testbed.run_experiments --mode simulate --suite journal --trials 1 --ablation-trials 1
```
