"""
Turnkey Live RIPE Atlas Experiment Runner for Sintra.

Executes a complete, self-cleaning end-to-end live measurement lifecycle:
  1. Loads `RIPE_ATLAS_API_KEY` securely from `.env` or environment variables
     (never prints, logs, or persists the key).
  2. Creates a live RIPE Atlas ping or traceroute measurement (`AtlasCreateRequest`).
  3. Polls until live probe results arrive from RIPE Atlas vantage points.
  4. Fetches, enriches (country/ASN/coordinates), and saves canonical Sintra JSON
     under `measurement_client/results/fetched_measurements/`.
  5. Runs `SintraEventManager` to detect all applicable anomaly categories and
     optionally dispatches damped events to a configured SDN controller.
  6. Explicitly stops the ongoing RIPE Atlas measurement (`AtlasStopRequest`) in a
     `finally` guard so credits are never leaked even on error or Ctrl+C.

Example usage:
    python run_live_experiment.py --type ping --target 1.1.1.1 --area WW --probes 3
    python run_live_experiment.py --type traceroute --target 8.8.8.8 --country US --probes 3
    python run_live_experiment.py --dry-run
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from event_manager.eventmanager import SintraEventManager
from measurement_client.client import SintraMeasurementClient
from measurement_client.logger import logger


def build_measurement_spec(args: argparse.Namespace) -> Dict[str, Any]:
    """Construct a Sintra measurement specification dict from CLI flags."""
    probes: Dict[str, Any] = {"count": int(args.probes)}
    if args.country:
        probes["country"] = str(args.country).upper()
    else:
        probes["area"] = str(args.area)

    spec: Dict[str, Any] = {
        "type": args.type.lower(),
        "target": args.target,
        "description": args.description or f"Sintra live {args.type} experiment to {args.target}",
        "interval": int(args.interval),
        "duration_minutes": int(args.duration_minutes),
        "af": int(args.af),
        "probes": probes,
    }
    if spec["type"] == "traceroute":
        spec["protocol"] = args.protocol.upper()
    return spec


def run_live_experiment(args: argparse.Namespace) -> Dict[str, Any]:
    """Run create -> wait -> fetch -> detect -> stop lifecycle against live RIPE Atlas."""
    spec = build_measurement_spec(args)

    # Validates RIPE_ATLAS_API_KEY presence via dotenv/env without revealing the key
    client = SintraMeasurementClient(require_api_key=True)
    if args.dry_run:
        logger.info("Dry-run succeeded: RIPE_ATLAS_API_KEY is configured and measurement spec is valid.")
        return {"dry_run": True, "spec": spec, "api_key_configured": True}

    msm_id: Optional[int] = None
    stopped_ok = False
    stop_response: Any = None
    fetched_ok = False
    detected_events: list = []
    controller_result: Optional[Dict[str, Any]] = None
    raw_count = 0

    try:
        logger.info(
            f"[1/4] Creating live RIPE Atlas {spec['type']} measurement -> {spec['target']} "
            f"(probes={spec['probes']}, interval={spec['interval']}s, duration={spec['duration_minutes']}m)"
        )
        msm_id = client.create_measurement(
            spec,
            start_delay_seconds=int(args.start_delay),
            duration_minutes=int(args.duration_minutes),
        )
        if msm_id is None:
            raise RuntimeError("Failed to create live RIPE Atlas measurement.")

        logger.info(
            f"[2/4] Measurement {msm_id} created. Polling for at least {args.min_results} live result(s) "
            f"(timeout={args.wait_timeout}s)..."
        )
        raw_results = client.wait_for_measurement_results(
            measurement_id=msm_id,
            min_results=int(args.min_results),
            timeout_seconds=int(args.wait_timeout),
            poll_interval_seconds=int(args.poll_interval),
        )
        raw_count = len(raw_results)

        if raw_count > 0:
            logger.info(f"[3/4] Fetching, enriching, and saving measurement {msm_id}...")
            fetched_ok = client._fetch_single_measurement(msm_id)

            fetched_file = client.fetched_measurements_dir / f"measurement_{msm_id}_result.json"
            if fetched_ok and fetched_file.exists():
                em = SintraEventManager(
                    fetched_results_dir=str(client.fetched_measurements_dir),
                    event_results_dir="event_manager/results",
                    baseline_dir="event_manager/baseline",
                    config_path=args.event_config,
                )
                if args.controller_url:
                    em.config["controller"]["enabled"] = True
                    em.config["controller"]["url"] = args.controller_url
                    em.config["controller"]["allow_insecure_http"] = True

                data = json.loads(fetched_file.read_text(encoding="utf-8"))
                detected_events = em.analyze_measurement(data)
                em.save_events(str(msm_id), detected_events)
                logger.info(
                    f"Anomaly analysis complete for measurement {msm_id}: "
                    f"{len(detected_events)} event(s) detected."
                )
                if args.controller_url:
                    controller_result = em.send_to_controller(str(msm_id), detected_events)
        else:
            logger.warning(
                f"No results arrived within {args.wait_timeout}s for measurement {msm_id}; "
                "proceeding to clean stop."
            )
    finally:
        if msm_id is not None and not args.no_stop:
            logger.info(f"[4/4] Stopping live RIPE Atlas measurement {msm_id}...")
            stopped_ok, stop_response = client.stop_measurement(msm_id)
            if not stopped_ok:
                logger.warning(
                    f"Stop request for measurement {msm_id} returned non-success "
                    f"(verify your RIPE Atlas API key has the 'Stop a measurement' grant): {stop_response}"
                )

    summary: Dict[str, Any] = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "measurement_id": msm_id,
        "spec": spec,
        "raw_results_collected": raw_count,
        "fetched_and_enriched": fetched_ok,
        "fetched_file": (
            str(client.fetched_measurements_dir / f"measurement_{msm_id}_result.json")
            if msm_id and fetched_ok
            else None
        ),
        "events_detected": len(detected_events),
        "anomaly_breakdown": {
            atype: sum(1 for e in detected_events if e.get("anomaly") == atype)
            for atype in sorted({e.get("anomaly") for e in detected_events if e.get("anomaly")})
        },
        "controller_dispatch": controller_result,
        "stop_requested": not args.no_stop,
        "stopped_cleanly": stopped_ok,
        "stop_response": stop_response if isinstance(stop_response, (dict, list, str, int, float, bool)) else str(stop_response),
    }

    if args.output_summary:
        out_path = Path(args.output_summary)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        logger.info(f"Saved live experiment summary to {out_path}")

    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run, measure, analyze, and cleanly stop a live RIPE Atlas experiment in Sintra."
    )
    parser.add_argument("--type", choices=["ping", "traceroute"], default="ping")
    parser.add_argument("--target", default="94.136.2.190", help="Target IPv4/IPv6 address or hostname (default: Vienna RIPE Atlas anchor)")
    parser.add_argument("--description", default=None, help="Human-readable measurement description")
    parser.add_argument("--area", default="WW", help="RIPE Atlas area (e.g., WW, West, North-Central, South-East)")
    parser.add_argument("--country", default=None, help="ISO-3166 alpha-2 country code (overrides --area)")
    parser.add_argument("--probes", type=int, default=3, help="Number of RIPE Atlas probes to request")
    parser.add_argument("--interval", type=int, default=60, help="Measurement interval in seconds (default: 60)")
    parser.add_argument("--duration-minutes", type=int, default=15, help="Scheduled max duration before auto-stop")
    parser.add_argument("--start-delay", type=int, default=30, help="Delay before measurement starts (seconds, default: 30)")
    parser.add_argument("--af", type=int, choices=[4, 6], default=4, help="Address family (4 or 6)")
    parser.add_argument("--protocol", choices=["ICMP", "UDP", "TCP"], default="ICMP", help="Traceroute protocol")
    parser.add_argument("--min-results", type=int, default=2, help="Wait until at least N results arrive")
    parser.add_argument("--wait-timeout", type=int, default=300, help="Max seconds to wait for live results (default: 300)")
    parser.add_argument("--poll-interval", type=int, default=10, help="Polling interval in seconds")
    parser.add_argument("--event-config", default="event_manager/config.json", help="SintraEventManager config path")
    parser.add_argument("--controller-url", default=None, help="Optional SDN northbound REST URL for closed-loop dispatch")
    parser.add_argument("--output-summary", default=None, help="Optional JSON path to save experiment summary")
    parser.add_argument("--no-stop", action="store_true", help="Leave the measurement running instead of stopping it")
    parser.add_argument("--dry-run", action="store_true", help="Verify API key and configuration without creating")
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    summary = run_live_experiment(args)
    print(json.dumps(summary, indent=2))
    if not args.dry_run and (not summary.get("measurement_id") or (not args.no_stop and not summary.get("stopped_cleanly"))):
        sys.exit(1)


if __name__ == "__main__":
    main()
