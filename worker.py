"""
Chimaera MTG Market Surveillance // Standalone Background Worker
================================================================
Independent background service that scans vendor prices (Scryfall/TCGplayer,
Mighty Meeple, eBay), triggers Discord deal notifications, and synchronizes
telemetry with the database.

Can be deployed on VPS, Docker, Render Worker, Fly.io, Railway, Kubernetes,
or executed as a serverless cron job (AWS Lambda / GitHub Actions).

Usage:
    python worker.py                 # Runs in continuous surveillance daemon mode
    python worker.py --once          # Runs a single scan cycle and exits (cron mode)
    python worker.py --interval 1.5  # Overrides polling cadence (in hours)
    python worker.py --no-notify     # Suppresses Discord webhook deal dispatches
"""

import argparse
import logging
import signal
import sys
import time
from datetime import datetime, timezone
from app import create_app
from config import Config
from deal_engine import DealEngine
from models import db, SystemSetting

# Configure Logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [WORKER] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("chimaera.worker")

# Global stop flag for graceful shutdown
running = True


def signal_handler(signum, frame):
    """Graceful termination handler for SIGINT/SIGTERM."""
    global running
    sig_name = signal.Signals(signum).name if hasattr(signal, "Signals") else str(signum)
    logger.info(f"Received termination signal {sig_name}. Initiating graceful shutdown...")
    running = False


def setup_signal_handlers():
    """Binds OS termination signals."""
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)


def run_worker_cycle(deal_engine: DealEngine, notify: bool = True, once_mode: bool = False) -> dict:
    """Executes a single surveillance sweep across all watchlist targets."""
    start_time = datetime.now(timezone.utc)
    logger.info("Executing surveillance cycle across monitored target registry...")

    try:
        # In --once cron mode, defer DB telemetry writes until after scraping so Neon isn't woken early
        if not once_mode:
            SystemSetting.set_many({
                "worker_heartbeat": start_time.isoformat(),
                "worker_status": "running",
            })

        results = deal_engine.poll_all_cards(notify=notify)

        # MicroCenter Charlotte Surveillance Sync
        mc_summary = None
        if SystemSetting.get_bool("microcenter_poll_enabled", default=True):
            try:
                logger.info("Executing MicroCenter Charlotte inventory sweep in worker...")
                mc_summary = deal_engine.sync_microcenter(notify=notify)
                logger.info(f"MicroCenter sync finished: {mc_summary.get('message', 'Complete')}")
            except Exception as mc_err:
                logger.error(f"Error syncing MicroCenter in worker cycle: {mc_err}")

        duration = (datetime.now(timezone.utc) - start_time).total_seconds()

        deals_count = sum(1 for r in results if r.get("is_deal"))
        logger.info(
            f"Surveillance cycle completed in {duration:.2f}s: "
            f"{len(results)} targets scanned, {deals_count} active deals detected."
        )

        if once_mode:
            SystemSetting.set_many({
                "worker_heartbeat": datetime.now(timezone.utc).isoformat(),
                "worker_status": "idle",
            })
        else:
            SystemSetting.set_val("worker_status", "idle")
        return {
            "success": True,
            "count": len(results),
            "deals": deals_count,
            "microcenter": mc_summary,
            "duration": duration,
        }
    except Exception as e:
        logger.error(f"Error during surveillance cycle: {e}", exc_info=True)
        try:
            SystemSetting.set_many({
                "worker_status": "error",
                "last_poll_status": f"Worker error: {str(e)}",
            })
        except Exception:
            pass
        return {"success": False, "error": str(e)}


def main():
    """Main worker entry point."""
    parser = argparse.ArgumentParser(
        description="Chimaera MTG Market Surveillance - Standalone Daemon / Cron Worker"
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single surveillance sweep and exit immediately (ideal for serverless cron).",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=None,
        help="Override polling interval in hours (default: dynamically read from database).",
    )
    parser.add_argument(
        "--no-notify",
        action="store_true",
        help="Disable Discord webhook notifications during price polling.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable detailed debug-level logging output.",
    )

    args = parser.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    setup_signal_handlers()

    logger.info("=" * 65)
    logger.info("CHIMAERA // STANDALONE TACTICAL INTELLIGENCE WORKER")
    logger.info("Sector: MTG-Core | Version: 1.0")
    logger.info("=" * 65)

    # Initialize Flask app context for DB access
    app = create_app()
    notify = not args.no_notify

    with app.app_context():
        deal_engine = DealEngine(app=app)

        # Single cycle mode
        if args.once:
            logger.info("Operating Mode: SINGLE SWEEP (--once)")
            res = run_worker_cycle(deal_engine, notify=notify, once_mode=True)
            sys.exit(0 if res.get("success") else 1)

        # Continuous daemon mode
        is_neon_db = "neon.tech" in (Config.SQLALCHEMY_DATABASE_URI or "").lower()
        if is_neon_db:
            logger.warning(
                "Continuous daemon mode detected against Neon Postgres! "
                "Periodic DB polling prevents Neon scale-to-zero; prefer `python worker.py --once` via cron."
            )
        import os as _os
        default_idle_sleep = 300 if is_neon_db else 30
        try:
            idle_sleep_seconds = max(30, int(_os.getenv("WORKER_IDLE_SLEEP_SECONDS", default_idle_sleep)))
        except (ValueError, TypeError):
            idle_sleep_seconds = default_idle_sleep

        logger.info(f"Operating Mode: CONTINUOUS DAEMON (Adaptive Database Cadence, idle_sleep={idle_sleep_seconds}s)")
        SystemSetting.set_val("worker_status", "online")

        last_run_timestamp = 0.0
        last_heartbeat_timestamp = 0.0

        while running:
            with app.app_context():
                current_time = time.time()

                # Batch query all required system settings in a single query every cycle
                settings = SystemSetting.get_many([
                    "auto_poll_enabled",
                    "poll_interval_hours",
                    "manual_poll_requested",
                ])

                auto_raw = settings.get("auto_poll_enabled")
                auto_enabled = True if auto_raw is None else (auto_raw.strip().lower() in ("true", "1", "yes", "on"))

                # Determine interval (CLI override > DB setting > Config fallback)
                if args.interval is not None and args.interval > 0:
                    interval_hours = args.interval
                else:
                    try:
                        interval_hours = float(settings.get("poll_interval_hours", Config.POLL_INTERVAL_HOURS))
                    except (ValueError, TypeError):
                        interval_hours = Config.POLL_INTERVAL_HOURS

                # Ensure minimum sanity interval (0.01 hours = ~36 seconds)
                interval_hours = max(0.01, interval_hours)
                interval_seconds = interval_hours * 3600.0

                time_since_last_run = current_time - last_run_timestamp

                # Check if manual poll requested via DB flag
                manual_requested = settings.get("manual_poll_requested", "").strip().lower() == "true"

                should_run = False
                if manual_requested:
                    logger.info("Manual surveillance trigger detected in database.")
                    SystemSetting.set_val("manual_poll_requested", "false")
                    should_run = True
                elif auto_enabled and (time_since_last_run >= interval_seconds or last_run_timestamp == 0.0):
                    should_run = True

                if should_run:
                    run_worker_cycle(deal_engine, notify=notify, once_mode=False)
                    last_run_timestamp = time.time()
                    last_heartbeat_timestamp = time.time()
                elif (current_time - last_heartbeat_timestamp) >= max(60.0, float(idle_sleep_seconds)):
                    # Throttle worker heartbeat to reduce Neon wakeups/writes
                    SystemSetting.set_val("worker_heartbeat", datetime.now(timezone.utc).isoformat())
                    last_heartbeat_timestamp = current_time

            # Sleep in responsive 1-second ticks to allow graceful shutdown
            for _ in range(int(idle_sleep_seconds)):
                if not running:
                    break
                time.sleep(1)

        logger.info("Worker process terminated cleanly.")
        with app.app_context():
            try:
                SystemSetting.set_val("worker_status", "offline")
            except Exception:
                pass


if __name__ == "__main__":
    main()
