# Sintra

**Self-adaptive Interdomain Network Transport for Real-Time Applications**

Sintra is an open-source modular Python framework that unifies **RIPE Atlas** active Internet measurement orchestration, **10-category anomaly detection** with oscillation damping, Matplotlib/Seaborn visualization, HTTPS webhook alerting, and a **closed-loop Software-Defined Networking (SDN) control plane** (supporting both OpenFlow 1.0 via POX and OpenFlow 1.3 via OS-Ken over Mininet/Open vSwitch).

---

## Features

- **Declarative Active Measurement Orchestration**: Create and manage RIPE Atlas IPv4/IPv6 `ping` and `traceroute` campaigns from YAML (`sintra create`, `sintra stop`), or execute self-cleaning end-to-end live runs with [`run_live_experiment.py`](run_live_experiment.py).
- **Rate-Limit-Resilient Fetching & Enrichment**: Fetches RIPE Atlas REST v2 results (`sintra fetch`) with exponential backoff, `Retry-After` handling, 100-probe metadata batching (country, ASN, GPS coordinates, Haversine distance), per-round time-series sampling, and tail-latency percentiles (`p95`/`p99`). Supports unauthenticated read-only fetching of public RIPE Atlas measurements with zero credits.
- **10-Category Anomaly Detection & Root-Cause Correlation**: Detects `latency_spike` (static, per-target, and 10-sample rolling baseline), `outlier_probe_latency`, `packet_loss`, `outlier_probe_loss`, `unreachable_host`, `jitter_spike`, `route_change` (hop sequence + Jaccard similarity), persisted `path_flapping`, Haversine `geo_anomaly`, and `correlated_routing_event`.
- **Damped Closed-Loop SDN Actuation**: Connects `SintraEventManager` via northbound HTTP/JSON REST (`POST /sintra/events`, `POST /sintra/recheck`) to a weighted-Dijkstra `AdaptivePathEngine` with consecutive-window hysteresis ($K$), cooldown suppression ($\tau_c$), critical outage bypass, exponential penalty decay ($T_{1/2}$), and make-before-break OpenFlow 1.0 (POX) and OpenFlow 1.3 (OS-Ken) southbound controllers.
- **Visualization, Alerting & Benchmarks**: Publication-grade Matplotlib/Seaborn plots (`sintra plots`, `sintra plot`), terminal alert summaries (`sintra alerts`, `sintra status`), Mininet/OVS/`iperf3` UDP testbed benchmarks, and 61 automated `pytest` tests.

---

## Requirements

- Python 3.9+ (tested on Python 3.12 on Ubuntu 24.04 and Python 3.15 on Windows)
- A **RIPE Atlas API Key** (required only for creating/stopping custom measurements; fetching public measurements requires no key and zero credits)
- Optional (for live SDN data-plane experiments): Ubuntu 22.04/24.04 Linux with Mininet, Open vSwitch, `iperf3`, and POX or OS-Ken (see [`sdn_testbed/README.md`](sdn_testbed/README.md))

---

## Installation

1. Clone the repository and create a virtual environment:
```bash
git clone https://github.com/KathiraveluLab/Sintra.git
cd Sintra
python3 -m venv .venv
source .venv/bin/activate   # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

2. Configure your RIPE Atlas API key securely (see next section).

---

## Creating and Securing a RIPE Atlas API Key

To run custom live RIPE Atlas measurements (`sintra create`, `sintra stop`, or `run_live_experiment.py`), create a **least-privilege scoped API key** on RIPE Atlas:

1. Sign in to [RIPE Atlas](https://atlas.ripe.net/) with a free RIPE NCC Access account.
   - *Need credits?* Academic researchers can earn ~21,600 credits/day automatically by hosting an official free RIPE Atlas Software Probe (Docker/Linux), or request an academic credit grant from RIPE NCC / a RIPE Atlas Ambassador.
2. Navigate to **My Atlas → API Keys → Create a New Key**.
3. Give the key a clear label (e.g., `Sintra-Live-Experiments`), set an **expiration date** (e.g., 30–90 days), and enable **only** the two grants needed by Sintra:
   - **`Create a new measurement`** (required for `sintra create` and `run_live_experiment.py`)
   - **`Stop a measurement`** (required for `sintra stop` and clean auto-stop in `run_live_experiment.py`)
   - *Do not enable* credit-transfer or account-administration grants.
4. Store the key safely using either method below (**never commit keys to Git**):
   - **Option A — Gitignored `.env` file:** Copy `.env.example` to `.env` in the repository root and paste your key:
     ```bash
     cp .env.example .env
     # Edit .env so it contains:
     # RIPE_ATLAS_API_KEY=your-scoped-key-here
     ```
     Both `.env` and `.env.*` are excluded in `.gitignore` (except the placeholder `.env.example`), and Sintra never prints, logs, or writes the key to disk.
   - **Option B — Shell / OS Environment Variable (zero secret file in repo):**
     ```bash
     # Linux / macOS:
     export RIPE_ATLAS_API_KEY="your-scoped-key-here"
     # Windows PowerShell:
     $env:RIPE_ATLAS_API_KEY = "your-scoped-key-here"
     ```
5. Verify your key loads cleanly without spending any credits:
```bash
python run_live_experiment.py --dry-run
```

---

## Running Live RIPE Atlas Experiments (`run_live_experiment.py`)

Sintra provides [`run_live_experiment.py`](run_live_experiment.py), a self-cleaning end-to-end script that executes the full **Create → Wait/Measure → Fetch & Enrich → Detect Anomalies → Clean Stop** lifecycle against live RIPE Atlas probes.

### Lifecycle Guarantees
1. **Create:** Submits an IPv4/IPv6 `ping` or `traceroute` measurement using your scoped `RIPE_ATLAS_API_KEY`.
2. **Wait & Measure:** Polls RIPE Atlas until at least `--min-results` live probe records arrive (up to `--wait-timeout` seconds; RIPE Atlas typically schedules probes and returns first results within 2–4 minutes).
3. **Fetch, Enrich & Detect:** Fetches results via `SintraMeasurementClient`, enriches probe country/ASN/coordinates in 100-probe batches, saves canonical JSON to `measurement_client/results/fetched_measurements/`, runs `SintraEventManager` (and optional SDN controller dispatch via `--controller-url`), and saves detected events to `event_manager/results/`.
4. **Guaranteed Stop:** Automatically invokes `AtlasStopRequest` inside a `finally` block (unless `--no-stop` is passed) so measurements never continue burning credits after completion, timeout, or `Ctrl+C`.

### Examples

```bash
# 1. Validate API key and parameters without creating a measurement
python run_live_experiment.py --dry-run

# 2. Run a live 3-probe worldwide ping to the Vienna RIPE Atlas Anchor, analyze, and stop cleanly
python run_live_experiment.py \
    --type ping --target 94.136.2.190 --area WW --probes 3 \
    --interval 60 --duration-minutes 15 --min-results 2 --wait-timeout 300 \
    --output-summary live_ping_summary.json

# 3. Run a live country-scoped ICMP traceroute from US probes and dispatch anomalies to a local SDN controller
python run_live_experiment.py \
    --type traceroute --protocol ICMP --target 94.136.2.190 \
    --country US --probes 5 --interval 120 --duration-minutes 20 \
    --controller-url http://127.0.0.1:8080/sintra/events
```

> **Note on popular targets:** RIPE Atlas enforces a global cap of 25 concurrent measurements to the same target (so widely targeted IPs such as `1.1.1.1` or `8.8.8.8` may return HTTP 400). Use a dedicated RIPE Atlas Anchor (default `94.136.2.190`, `at-vie-as48943.anchors.atlas.ripe.net`) or your own research host.

### Key `run_live_experiment.py` Options

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--type` | `ping` | Measurement type (`ping` or `traceroute`) |
| `--target` | `94.136.2.190` | Destination IPv4/IPv6 address or hostname |
| `--area` / `--country` | `WW` / `None` | RIPE Atlas area (`WW`, `West`, `North-Central`, etc.) or ISO-3166 alpha-2 country code (overrides `--area`) |
| `--probes` | `3` | Number of requested RIPE Atlas probes |
| `--interval` | `60` | Probing interval in seconds |
| `--duration-minutes` | `15` | Maximum scheduled duration before RIPE Atlas auto-stops |
| `--min-results` | `2` | Wait until at least this many live results arrive before fetching |
| `--wait-timeout` | `300` | Maximum seconds to wait for live probe results |
| `--controller-url` | `None` | Optional SDN northbound REST endpoint (`POST /sintra/events`) |
| `--output-summary` | `None` | Optional JSON file path to save the full experiment summary |
| `--no-stop` | `False` | Keep the measurement running after fetching instead of stopping it |
| `--dry-run` | `False` | Validate key and configuration without creating a measurement |

---

## Unified CLI Reference (`sintra.py`)

```bash
# Validate and launch YAML-defined measurement campaigns
python sintra.py create --dry-run
python sintra.py create --config measurement_client/create_config.yaml

# Manually stop an ongoing measurement by ID
python sintra.py stop --measurement-id <MEASUREMENT_ID>

# Fetch results (specific ID, configured YAML batch, all saved IDs, or time window)
python sintra.py fetch --measurement-id <MEASUREMENT_ID>
python sintra.py fetch --all --since 24h

# Run 10-category anomaly detection and inspect alerts/status
python sintra.py detect
python sintra.py alerts --detailed
python sintra.py status

# Continuous closed-loop monitoring daemon (polling + webhook / SDN controller dispatch)
python sintra.py monitor --interval 30 --controller-url http://127.0.0.1:8080/sintra/events

# Generate regional, time-series, traceroute, and anomaly plots
python sintra.py plots --mode all
```

Configuration templates and schema details are documented in [docs/configuration.md](docs/configuration.md) and [docs/results.md](docs/results.md).

---

## Public Zero-Credit Studies, SDN Testbed & Tests

- **Zero-credit public RIPE Atlas 10-category study** (reproduces paired ping/traceroute validation across 42 countries without an API key):
  ```bash
  python -m sdn_testbed.ripe_empirical_study --hours 6 --bin-minutes 30 --max-probes 120
  ```
- **Closed-loop SDN testbed (Mininet + Open vSwitch + POX / OS-Ken OpenFlow 1.3 + `iperf3` UDP)**: See [`sdn_testbed/README.md`](sdn_testbed/README.md).
- **Large-topology & multi-flow scalability benchmark (6–100 switches, 1–100 flows)**:
  ```bash
  python -m sdn_testbed.scalability_benchmark --iterations 200
  ```
- **Automated test suite (61 unit & live-loopback integration tests)**:
  ```bash
  pytest -v
  ```
