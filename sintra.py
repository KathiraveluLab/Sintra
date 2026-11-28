import argparse
import sys
import json
import logging
import re
import time
from pathlib import Path
from datetime import datetime, timedelta, timezone
from measurement_client.client import SintraMeasurementClient
from measurement_client.logger import logger
from event_manager.eventmanager import SintraEventManager
from event_manager.anomaly_types import ANOMALY_TYPES


def setup_logging(log_level: str) -> None:
    numeric_level = getattr(logging, log_level.upper(), None)
    if not isinstance(numeric_level, int):
        raise ValueError(f'Invalid log level: {log_level}')
    
    logging.getLogger().setLevel(numeric_level)
    logger.setLevel(numeric_level)


def create_parser():
    parser = argparse.ArgumentParser(
        prog="sintra",
        description='Sintra Network Measurement & Event Management Tool',
        epilog='Use "sintra <command> --help" for command-specific options.'
    )
    
    # Global options
    parser.add_argument(
        '--log-level',
        choices=['DEBUG', 'INFO', 'WARNING', 'ERROR'],
        default='INFO',
        help='Set logging level (default: INFO)'
    )
    
    subparsers = parser.add_subparsers(dest='command', required=True, help='Available commands')
    
    # Measurement commands
    create_parser = subparsers.add_parser('create', help='Create RIPE Atlas measurements')
    create_parser.add_argument(
        '--config', 
        default='measurement_client/create_config.yaml',
        help='Configuration file path (default: measurement_client/create_config.yaml)'
    )
    create_parser.add_argument(
        '--dry-run',
        action='store_true',
        help='Validate configuration without creating measurements'
    )

    stop_parser = subparsers.add_parser('stop', help='Stop an ongoing RIPE Atlas measurement')
    stop_parser.add_argument(
        '--measurement-id',
        type=int,
        required=True,
        help='ID of the ongoing RIPE Atlas measurement to stop'
    )
    
    fetch_parser = subparsers.add_parser('fetch', help='Fetch measurement results from RIPE Atlas')
    fetch_parser.add_argument(
        '--config', 
        default='measurement_client/fetch_config.yaml',
        help='Configuration file path (default: measurement_client/fetch_config.yaml)'
    )
    fetch_parser.add_argument(
        '--measurement-id', 
        type=int, 
        help='Specific measurement ID to fetch (overrides config file)'
    )
    fetch_parser.add_argument(
        '--all',
        action='store_true',
        help='Fetch all saved measurements (ignores config file measurement_ids)'
    )
    fetch_parser.add_argument(
        '--since',
        type=str,
        help='Fetch results from the last N time units (e.g., 30m, 24h, 7d, 2w)'
    )
    
    # Event management commands
    detect_parser = subparsers.add_parser('detect', help='Detect anomalies in measurement results')
    detect_parser.add_argument(
        '--config',
        default='event_manager/config.json',
        help='Event manager configuration file path (default: event_manager/config.json)'
    )
    
    # Alerts command
    for alert_cmd in ['alerts', 'alert']:
        alerts_parser = subparsers.add_parser(alert_cmd, help='Show summary of detected alerts')
        alerts_parser.add_argument(
            '--detailed',
            action='store_true',
            help='Show detailed alert information'
        )
        alerts_parser.add_argument(
            '--measurement-id',
            type=str,
            help='Show alerts for specific measurement ID only'
        )
    
    # Plots commands
    plots_parser = subparsers.add_parser('plots', help='Generate visualization plots for all measurements')
    plots_parser.add_argument(
        '--mode',
        choices=['regional', 'comprehensive', 'all'],
        default='regional',
        help='Plot generation mode: regional (default), comprehensive (measurement/traceroute/event), or all'
    )
    subparsers.add_parser(
        'plot',
        help='Generate comprehensive measurement, time-series, traceroute, and anomaly plots'
    )
    
    # Status command
    status_parser = subparsers.add_parser('status', help='Show current status of Sintra measurements and alerts')

    # Continuous monitoring / closed-loop daemon command
    monitor_parser = subparsers.add_parser(
        'monitor',
        help='Continuously analyze measurement files and notify configured webhooks/SDN controller'
    )
    monitor_parser.add_argument(
        '--config',
        default='event_manager/config.json',
        help='Event manager configuration file path (default: event_manager/config.json)'
    )
    monitor_parser.add_argument(
        '--results-dir',
        default='measurement_client/results/fetched_measurements',
        help='Directory containing measurement_*_result.json files to watch'
    )
    monitor_parser.add_argument(
        '--interval',
        type=float,
        default=5.0,
        help='Polling interval in seconds (default: 5.0)'
    )
    monitor_parser.add_argument(
        '--iterations',
        type=int,
        default=0,
        help='Maximum polling iterations (0 = run continuously until interrupted)'
    )
    monitor_parser.add_argument(
        '--controller-url',
        type=str,
        default=None,
        help='Override SDN controller URL and enable controller dispatch'
    )
    monitor_parser.add_argument(
        '--always-analyze',
        action='store_true',
        help='Re-analyze files on every cycle even if file mtime has not changed'
    )
    
    return parser

# This function handles the create measurements command
# It initializes the SintraMeasurementClient and creates measurements based on the provided configuration
def handle_create_command(args):
    try:
        logger.info("=== Creating RIPE Atlas Measurements ===")
        
        # Check if config file exists
        if not Path(args.config).exists():
            logger.error(f"Configuration file not found: {args.config}")
            logger.info("Please create the configuration file or check the path")
            return
        
        client = SintraMeasurementClient(config_path=args.config)
        
        if args.dry_run:
            logger.info("Dry-run mode: Validating configuration only")
            client.load_config("create")
            logger.info("Configuration validation successful")
            return
        
        client.create_measurements()
        logger.info("Measurement creation process completed")
        
    except Exception as e:
        logger.error(f"Failed to create measurements: {e}")
        raise


def handle_stop_command(args):
    """Stop an ongoing RIPE Atlas measurement by ID."""
    logger.info(f"=== Stopping RIPE Atlas Measurement {args.measurement_id} ===")
    client = SintraMeasurementClient(require_api_key=True)
    ok, resp = client.stop_measurement(args.measurement_id)
    if not ok:
        raise RuntimeError(f"Failed to stop measurement {args.measurement_id}: {resp}")
    logger.info(f"Measurement {args.measurement_id} stopped cleanly.")

def parse_since_duration(since_str: str) -> int:
    """Parse a duration string like '30m', '24h', '7d', or '2w' into a Unix timestamp.
    
    Supported units: m (minutes), h (hours), d (days), w (weeks).
    Returns the Unix timestamp for (now - duration).
    """
    match = re.match(r'^(\d+)([mhdw])$', since_str.strip().lower())
    if not match:
        raise ValueError(
            f"Invalid --since format: '{since_str}'. "
            "Use format like '30m', '24h', '7d', or '2w'"
        )
    
    value = int(match.group(1))
    unit = match.group(2)
    
    if value <= 0:
        raise ValueError(
            f"Invalid --since value: '{since_str}'. "
            "Duration must be greater than zero (e.g., '1h', not '0h')"
        )
    
    unit_map = {
        'm': 60,
        'h': 60 * 60,
        'd': 24 * 60 * 60,
        'w': 7 * 24 * 60 * 60
    }
    
    start_time = datetime.now(timezone.utc) - timedelta(seconds=value * unit_map[unit])
    return int(start_time.timestamp())


# This function handles the fetch measurements command
# It fetches measurement results based on the provided configuration or specific measurement ID
def handle_fetch_command(args):
    try:
        logger.info("=== Fetching Measurement Results ===")
        
        client = SintraMeasurementClient(config_path=args.config)
        
        # Parse --since flag and set on client
        if args.since:
            try:
                since_timestamp = parse_since_duration(args.since)
                client.since_timestamp = since_timestamp
                logger.info(f"Filtering results since: {datetime.fromtimestamp(since_timestamp, timezone.utc).isoformat().replace('+00:00', 'Z')}")
            except ValueError as e:
                logger.error(str(e))
                return
        
        if args.all:
            # Fetch all saved measurements, ignore config
            saved_ids = client._get_saved_measurement_ids()
            if saved_ids:
                logger.info(f"Fetching all {len(saved_ids)} saved measurements")
                for measurement_id in saved_ids:
                    client.fetch_measurements(measurement_id)
            else:
                logger.warning("No saved measurements found")
        elif args.measurement_id:
            # Fetch specific measurement ID
            client.fetch_measurements(args.measurement_id)
        else:
            # Use config file
            if not Path(args.config).exists():
                logger.error(f"Configuration file not found: {args.config}")
                logger.info("Please create the configuration file, use --measurement-id, or use --all")
                return
            client.fetch_measurements()
            
        logger.info("Fetch process completed")
        
    except Exception as e:
        logger.error(f"Failed to fetch measurements: {e}")
        raise

# This function handles the anomaly detection command
# It initializes the event manager and runs the analysis on fetched measurement results
def handle_detect_command(args):
    try:
        logger.info("=== Running Anomaly Detection ===")
        
        # Check if config file exists, create default if not
        config_path = args.config
        if not Path(config_path).exists():
            logger.warning(f"Configuration file not found: {config_path}")
            logger.info("Using default configuration")
            config_path = None
        
        # Initialize Event Manager
        event_manager = SintraEventManager(config_path=config_path)
        
        # Check if results directory exists and has files
        results_dir = Path("measurement_client/results/fetched_measurements")
        if not results_dir.exists():
            logger.error(f"Results directory does not exist: {results_dir}")
            logger.info("Please run 'sintra fetch' first to get measurement results")
            return
        
        result_files = list(results_dir.glob("measurement_*_result.json"))
        if not result_files:
            logger.warning(f"No measurement result files found in {results_dir}")
            logger.info("Please run 'sintra fetch' first to get measurement results")
            return
        
        logger.info(f"Found {len(result_files)} measurement result files to analyze")
        
        # Run analysis
        event_manager.analyze_all()
        
        logger.info("Anomaly detection complete. Results saved to: event_manager/results/")
        logger.info("Use 'sintra alerts' to view detected anomalies")
        
    except Exception as e:
        logger.error(f"Failed to run anomaly detection: {e}")
        raise

# This function handles the alerts command to show a summary of detected alerts
def handle_alerts_command(args):
    try:
        logger.info("=== Alerts Summary ===")
        
        events_dir = Path("event_manager/results")
        if not events_dir.exists():
            logger.error(f"Events directory does not exist: {events_dir}")
            logger.info("Please run 'sintra detect' first to generate events")
            return
        
        event_files = list(events_dir.glob("*.json"))
        if not event_files:
            logger.warning(f"No event files found in {events_dir}")
            logger.info("Please run 'sintra detect' first to generate events")
            return
        
        total_measurements = 0
        total_anomalies = 0
        global_anomaly_counts = {}
        
        for result_file in event_files:
            try:
                with open(result_file, "r") as f:
                    data = json.load(f)
                
                measurement_id = data.get("measurement_id")
                events = data.get("events", [])
                analysis = data.get("analysis", {})
                
                # Filter by measurement ID if specified
                if args.measurement_id and str(measurement_id) != args.measurement_id:
                    continue
                
                total_measurements += 1
                total_anomalies += len(events)
                
                logger.info(f"\nMeasurement {measurement_id}:")
                logger.info(f"  Total anomalies: {len(events)}")
                
                if analysis:
                    unique_probes = analysis.get("unique_probes_affected", 0)
                    logger.info(f"  Probes affected: {unique_probes}")
                
                # Show anomaly breakdown
                anomaly_summary = analysis.get("anomaly_summary", {})
                if anomaly_summary:
                    logger.info("  Anomaly breakdown:")
                    for anomaly, count in sorted(anomaly_summary.items()):
                        description = ANOMALY_TYPES.get(anomaly, {}).get("description", "Unknown")
                        logger.info(f"    {anomaly}: {count} events - {description}")
                        global_anomaly_counts[anomaly] = global_anomaly_counts.get(anomaly, 0) + count
                
                # Show detailed events if requested
                if args.detailed:
                    logger.info("  Detailed events:")
                    for i, event in enumerate(events[:5]):  # Show first 5 events
                        probe_id = event.get("probe_id")
                        target = event.get("target")
                        anomaly_type = event.get("anomaly")
                        value = event.get("value")
                        threshold = event.get("threshold")
                        severity = event.get("severity")
                        units = event.get("units", "")
                        
                        if units:
                            value_str = f"{value} {units}" if value is not None else "N/A"
                            threshold_str = f"{threshold} {units}" if threshold is not None else "N/A"
                        else:
                            value_str = str(value) if value is not None else "N/A"
                            threshold_str = str(threshold) if threshold is not None else "N/A"
                        
                        logger.info(f"    {i+1}. Probe {probe_id} -> {target}:")
                        logger.info(f"        Anomaly: {anomaly_type}")
                        logger.info(f"        Value: {value_str}, Threshold: {threshold_str}")
                        logger.info(f"        Severity: {severity}")
                        
                    if len(events) > 5:
                        logger.info(f"    ... and {len(events) - 5} more events")
                        
            except (json.JSONDecodeError, IOError) as e:
                logger.error(f"Failed to read {result_file}: {e}")
        
        # Global summary (only if not filtering by measurement ID)
        if not args.measurement_id and total_measurements > 0:
            logger.info(f"\n=== Global Summary ===")
            logger.info(f"Total measurements analyzed: {total_measurements}")
            logger.info(f"Total anomalies detected: {total_anomalies}")
            
            if total_measurements > 0:
                logger.info(f"Average anomalies per measurement: {total_anomalies / total_measurements:.1f}")
            
            if global_anomaly_counts:
                logger.info("\nGlobal anomaly breakdown:")
                for anomaly, count in sorted(global_anomaly_counts.items(), key=lambda x: x[1], reverse=True):
                    description = ANOMALY_TYPES.get(anomaly, {}).get("description", "Unknown")
                    percentage = (count / total_anomalies) * 100 if total_anomalies > 0 else 0
                    logger.info(f"  {anomaly}: {count} events ({percentage:.1f}%) - {description}")
        elif args.measurement_id and total_measurements == 0:
            logger.info(f"No events found for measurement ID: {args.measurement_id}")
        
    except Exception as e:
        logger.error(f"Failed to show alerts: {e}")
        raise


def handle_plots_command(args):
    """Handle the plots command for generating visualizations."""
    try:
        logger.info("=== Generating Visualization Plots ===")
        mode = getattr(args, 'mode', 'regional')
        
        # Check if results exist
        results_dir = Path("measurement_client/results/fetched_measurements")
        
        if not results_dir.exists() or not list(results_dir.glob("measurement_*_result.json")):
            logger.error("No measurement results found. Please run 'sintra fetch' first.")
            return
        
        if mode in ('regional', 'all'):
            # Import here to avoid requiring matplotlib if not using plots
            try:
                from visualization.plotter import SintraPlotter
            except ImportError:
                logger.error("Failed to import plotting dependencies. Please install matplotlib and seaborn:")
                logger.error("pip install matplotlib seaborn")
                return
            plotter = SintraPlotter()
            plotter.plot_all_measurements()
        
        if mode in ('comprehensive', 'all'):
            plot()
        
        logger.info("Plot generation complete. Check 'visualization/plots/' directory for results.")
        
    except Exception as e:
        logger.error(f"Failed to generate plots: {e}")
        raise

def plot_json():
    """Generate plots from JSON measurement files."""
    import sys
    from visualization.json_result_plotter import JSONResultPlotter
    
    if len(sys.argv) < 3:
        print("Usage: python sintra.py plot-json <path_to_json_file>")
        print("Example: python sintra.py plot-json measurement_12345_result.json")
        return
    
    json_file_path = sys.argv[2]
    
    if not Path(json_file_path).exists():
        print(f"Error: File {json_file_path} not found")
        return
    
    print(f"Processing JSON file: {json_file_path}")
    
    plotter = JSONResultPlotter()
    plotter.process_measurement_file(json_file_path)
    
    print(f"Plots saved to: {plotter.output_dir}")

def plot_results():
    """Generate plots from automatically fetched measurement results."""
    from visualization.json_result_plotter import JSONResultPlotter
    
    print("Generating plots from fetched measurement results...")
    
    plotter = JSONResultPlotter()
    plotter.auto_process_all_results()

def plot_measurements():
    """Generate plots from measurement results showing network performance."""
    from visualization.measurement_plotter import MeasurementPlotter
    
    print("Creating measurement performance plots...")
    plotter = MeasurementPlotter()
    plotter.process_all_measurement_files()

def plot_events():
    """Generate plots from event manager results showing detected anomalies.""" 
    from visualization.event_plotter import EventPlotter
    
    print("Creating anomaly detection plots...")
    plotter = EventPlotter()
    plotter.process_all_event_files()

def plot():
    """Generate both measurement performance and anomaly detection plots."""
    from visualization.measurement_plotter import MeasurementPlotter
    from visualization.event_plotter import EventPlotter
    from visualization.traceroute_plotter import TraceroutePlotter
    
    logger.info("Creating comprehensive network analysis plots...")
    
    logger.info("1/3 Creating measurement performance plots...")
    measurement_plotter = MeasurementPlotter()
    measurement_plotter.process_all_measurement_files()
    
    logger.info("2/3 Creating traceroute timeline analysis...")
    traceroute_plotter = TraceroutePlotter()
    traceroute_plotter.process_all_traceroute_files()
    
    logger.info("3/3 Checking for anomalies and creating detection plots...")
    event_plotter = EventPlotter()
    event_plotter.process_all_event_files()
    
    logger.info("Plot generation completed!")
    logger.info("Check 'visualization/plots/' directory for results")

def handle_status_command(args):
    """Handle the status command to show a quick overview of Sintra's state."""
    try:
        logger.info("=== Sintra Status ===")
        
        # Check fetched measurements
        fetched_dir = Path("measurement_client/results/fetched_measurements")
        created_dir = Path("measurement_client/results/created_measurements")
        events_dir = Path("event_manager/results")
        
        # Created measurements
        created_count = 0
        if created_dir.exists():
            created_count = len(list(created_dir.glob("measurement_*_info.json")))
        logger.info(f"Created measurements: {created_count}")
        
        # Fetched measurements
        fetched_count = 0
        last_fetch_time = None
        if fetched_dir.exists():
            fetched_files = list(fetched_dir.glob("measurement_*_result.json"))
            fetched_count = len(fetched_files)
            if fetched_files:
                # Get most recent fetch time from file modification time
                latest_file = max(fetched_files, key=lambda f: f.stat().st_mtime)
                last_fetch_time = datetime.fromtimestamp(
                    latest_file.stat().st_mtime, tz=timezone.utc
                ).strftime("%Y-%m-%d %H:%M:%S UTC")
        
        logger.info(f"Fetched measurements: {fetched_count}")
        if last_fetch_time:
            logger.info(f"Last fetch: {last_fetch_time}")
        else:
            logger.info("Last fetch: Never")
        
        # Anomaly detection status
        event_count = 0
        total_anomalies = 0
        critical_alerts = 0
        if events_dir.exists():
            event_files = list(events_dir.glob("*.json"))
            event_count = len(event_files)
            
            for event_file in event_files:
                try:
                    with open(event_file, "r") as f:
                        data = json.load(f)
                    events = data.get("events", [])
                    total_anomalies += len(events)
                    critical_alerts += sum(1 for e in events if e.get("severity") == "critical")
                except (json.JSONDecodeError, IOError):
                    pass
        
        if event_count > 0:
            logger.info(f"Anomaly detection: Run ({event_count} file(s) analyzed)")
        else:
            logger.info("Anomaly detection: Not run yet")
        
        logger.info(f"Total anomalies: {total_anomalies}")
        logger.info(f"Critical alerts: {critical_alerts}")
        
        # Overall health
        if critical_alerts > 0:
            logger.warning(f"[WARN] Network health: {critical_alerts} critical issue(s) detected")
        elif total_anomalies > 0:
            logger.info(f"Network health: {total_anomalies} anomaly(ies) detected, no critical issues")
        elif event_count > 0:
            logger.info("Network health: All clear [OK]")
        else:
            logger.info("Network health: Unknown (run 'sintra detect' first)")
            
    except OSError as e:
        logger.error(f"Failed to show status: {e}")
        return
    except Exception:
        logger.exception("Unexpected error while showing status")
        raise


def handle_monitor_command(args):
    """Run Sintra in a continuous monitoring and closed-loop controller dispatch loop."""
    logger.info("=== Starting Sintra Continuous Monitor ===")
    config_path = args.config if Path(args.config).exists() else None
    event_manager = SintraEventManager(
        fetched_results_dir=args.results_dir,
        config_path=config_path,
    )
    if args.controller_url:
        event_manager.config.setdefault("controller", {})
        event_manager.config["controller"]["enabled"] = True
        event_manager.config["controller"]["url"] = args.controller_url
        logger.info(f"SDN controller dispatch enabled -> {args.controller_url}")

    results_dir = Path(args.results_dir)
    last_seen_mtimes = {}
    iteration = 0

    try:
        while True:
            iteration += 1
            if results_dir.exists():
                result_files = sorted(results_dir.glob("measurement_*_result.json"))
                for result_file in result_files:
                    mtime = result_file.stat().st_mtime
                    if args.always_analyze or last_seen_mtimes.get(result_file) != mtime:
                        last_seen_mtimes[result_file] = mtime
                        measurement_id, events = event_manager._analyze_single_file(result_file)
                        if measurement_id:
                            if events:
                                event_manager.send_webhook_alert(measurement_id, events)
                            event_manager.send_to_controller(measurement_id, events)

            if args.iterations > 0 and iteration >= args.iterations:
                logger.info(f"Completed {iteration} monitor iteration(s)")
                break
            time.sleep(max(args.interval, 0.05))
    except KeyboardInterrupt:
        logger.info("Continuous monitor stopped by user")


# Main entry point for the Sintra
def main():
    parser = create_parser()
    args = parser.parse_args()
    
    # Set up logging
    try:
        setup_logging(args.log_level)
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    
    logger.info(f"Sintra Network Management Tool - Command: {args.command}")
    
    try:
        if args.command == 'create':
            handle_create_command(args)

        elif args.command == 'stop':
            handle_stop_command(args)
            
        elif args.command == 'fetch':
            handle_fetch_command(args)
        
        elif args.command == 'detect':
            handle_detect_command(args)

        elif args.command == 'alerts' or args.command == 'alert':
            handle_alerts_command(args)
        
        elif args.command == 'plots':
            handle_plots_command(args)

        elif args.command == 'plot':
            plot()
        
        elif args.command == 'status':
            handle_status_command(args)

        elif args.command == 'monitor':
            handle_monitor_command(args)
        else:
            parser.print_help()
            sys.exit(1)
            
        logger.info("Command completed successfully")

    except KeyboardInterrupt:
        logger.info("Operation cancelled by user")
        sys.exit(1)
    except Exception as e:
        logger.error(f"Command failed: {e}")
        if args.log_level == 'DEBUG':
            logger.exception("Full traceback:")
        sys.exit(1)


if __name__ == "__main__":
    main()

