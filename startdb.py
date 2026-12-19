import asyncio
import datetime
import gzip
import json
import logging
import shutil
from pathlib import Path

from sqlalchemy import delete, exists
from sqlalchemy.engine.url import make_url

from meshview import migrations, models, mqtt_database, mqtt_reader, mqtt_store
from meshview.config import CONFIG
from meshview.deps import check_optional_deps

# -------------------------
# Basic logging configuration
# -------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(filename)s:%(lineno)d [pid:%(process)d] %(levelname)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

# -------------------------
# Logging for cleanup
# -------------------------
cleanup_logger = logging.getLogger("dbcleanup")
cleanup_logger.setLevel(logging.INFO)
cleanup_logfile = CONFIG.get("logging", {}).get("db_cleanup_logfile", "dbcleanup.log")
file_handler = logging.FileHandler(cleanup_logfile)
file_handler.setLevel(logging.INFO)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s')
file_handler.setFormatter(formatter)
cleanup_logger.addHandler(file_handler)
cleanup_status_file = str(Path(cleanup_logfile).with_suffix(".status.json"))
backup_status_file = str(Path(cleanup_logfile).with_name("dbbackup.status.json"))


# -------------------------
# Helper functions
# -------------------------
def get_bool(config, section, key, default=False):
    return str(config.get(section, {}).get(key, default)).lower() in ("1", "true", "yes", "on")


def get_int(config, section, key, default=0):
    try:
        return int(config.get(section, {}).get(key, default))
    except ValueError:
        return default


def _rowcount(value):
    return value if value is not None and value >= 0 else None


def write_cleanup_status(status: dict) -> None:
    status_path = Path(cleanup_status_file)
    tmp_path = status_path.with_suffix(f"{status_path.suffix}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(status, f, indent=2)
        tmp_path.replace(status_path)
    except Exception as e:
        cleanup_logger.warning(f"Failed to write cleanup status file: {e}")


def write_backup_status(status: dict) -> None:
    status_path = Path(backup_status_file)
    tmp_path = status_path.with_suffix(f"{status_path.suffix}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(status, f, indent=2)
        tmp_path.replace(status_path)
    except Exception as e:
        cleanup_logger.warning(f"Failed to write backup status file: {e}")


# -------------------------
# Shared DB lock
# -------------------------
db_lock = asyncio.Lock()


# -------------------------
# Database backup function
# -------------------------
async def backup_database(database_url: str, backup_dir: str = ".") -> None:
    """
    Create a compressed backup of the database file.

    Args:
        database_url: SQLAlchemy connection string
        backup_dir: Directory to store backups (default: current directory)
    """
    backup_status = {
        "status": "running",
        "started_at": datetime.datetime.now(datetime.UTC).isoformat(),
        "completed_at": None,
        "backup_dir": backup_dir,
        "database_path": None,
        "backup_file": None,
        "original_size_bytes": None,
        "compressed_size_bytes": None,
        "compression_percent": None,
        "error": None,
    }
    write_backup_status(backup_status)

    try:
        url = make_url(database_url)
        if not url.drivername.startswith("sqlite"):
            cleanup_logger.warning("Backup only supported for SQLite databases")
            backup_status["status"] = "unsupported"
            backup_status["error"] = "Backup only supported for SQLite databases"
            return

        if not url.database or url.database == ":memory:":
            cleanup_logger.error("Could not extract database path from connection string")
            backup_status["status"] = "error"
            backup_status["error"] = "Could not extract database path from connection string"
            return

        db_file = Path(url.database)
        backup_status["database_path"] = str(db_file)
        if not db_file.exists():
            cleanup_logger.error(f"Database file not found: {db_file}")
            backup_status["status"] = "error"
            backup_status["error"] = f"Database file not found: {db_file}"
            return

        # Create backup directory if it doesn't exist
        backup_path = Path(backup_dir)
        backup_path.mkdir(parents=True, exist_ok=True)

        # Generate backup filename with timestamp
        timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_filename = f"{db_file.stem}_backup_{timestamp}.db.gz"
        backup_file = backup_path / backup_filename
        backup_status["backup_file"] = str(backup_file)

        cleanup_logger.info(f"Creating backup: {backup_file}")

        # Copy and compress the database file
        with open(db_file, 'rb') as f_in:
            with gzip.open(backup_file, 'wb', compresslevel=9) as f_out:
                shutil.copyfileobj(f_in, f_out)

        # Get file sizes for logging
        original_size_bytes = db_file.stat().st_size
        compressed_size_bytes = backup_file.stat().st_size
        original_size = original_size_bytes / (1024 * 1024)  # MB
        compressed_size = compressed_size_bytes / (1024 * 1024)  # MB
        compression_ratio = (1 - compressed_size / original_size) * 100 if original_size > 0 else 0
        backup_status["original_size_bytes"] = original_size_bytes
        backup_status["compressed_size_bytes"] = compressed_size_bytes
        backup_status["compression_percent"] = round(compression_ratio, 1)
        backup_status["status"] = "ok"

        cleanup_logger.info(
            f"Backup created successfully: {backup_file.name} "
            f"({original_size:.2f} MB -> {compressed_size:.2f} MB, "
            f"{compression_ratio:.1f}% compression)"
        )

    except Exception as e:
        cleanup_logger.error(f"Error creating database backup: {e}")
        backup_status["status"] = "error"
        backup_status["error"] = str(e)
    finally:
        backup_status["completed_at"] = datetime.datetime.now(datetime.UTC).isoformat()
        write_backup_status(backup_status)


# -------------------------
# Database backup scheduler
# -------------------------
async def daily_backup_at(hour: int = 2, minute: int = 0, backup_dir: str = "."):
    while True:
        now = datetime.datetime.now()
        next_run = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if next_run <= now:
            next_run += datetime.timedelta(days=1)
        delay = (next_run - now).total_seconds()
        cleanup_logger.info(f"Next backup scheduled at {next_run}")
        await asyncio.sleep(delay)

        database_url = CONFIG["database"]["connection_string"]
        await backup_database(database_url, backup_dir)


# -------------------------
# Daily snapshot scheduler
# -------------------------
async def daily_snapshot_at(hour: int = 1, minute: int = 0):
    while True:
        now = datetime.datetime.now()
        next_run = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if next_run <= now:
            next_run += datetime.timedelta(days=1)
        delay = (next_run - now).total_seconds()
        cleanup_logger.info(f"Next daily snapshot scheduled at {next_run}")
        await asyncio.sleep(delay)

        try:
            async with db_lock:
                await mqtt_store.capture_daily_snapshot()
            cleanup_logger.info("Daily snapshot captured successfully.")
        except Exception as e:
            cleanup_logger.error(f"Error capturing daily snapshot: {e}")


# -------------------------
# Database cleanup using ORM
# -------------------------
async def daily_cleanup_at(
    hour: int = 2,
    minute: int = 0,
    days_to_keep: int = 14,
    vacuum_db: bool = True,
    wait_for_backup: bool = False,
):
    while True:
        now = datetime.datetime.now()
        next_run = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if next_run <= now:
            next_run += datetime.timedelta(days=1)
        delay = (next_run - now).total_seconds()
        cleanup_logger.info(f"Next cleanup scheduled at {next_run}")
        await asyncio.sleep(delay)

        # If backup is enabled, wait a bit to let backup complete first
        if wait_for_backup:
            cleanup_logger.info("Waiting 60 seconds for backup to complete...")
            await asyncio.sleep(60)

        cutoff_dt = (
            datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=days_to_keep)
        ).replace(tzinfo=None)
        cutoff_us = int(cutoff_dt.timestamp() * 1_000_000)
        cleanup_logger.info(f"Running cleanup for records older than {cutoff_dt.isoformat()}...")
        rows_deleted = {
            "packet": None,
            "packet_seen": None,
            "traceroute": None,
            "node": None,
        }
        cleanup_status = {
            "status": "running",
            "started_at": datetime.datetime.now(datetime.UTC).isoformat(),
            "completed_at": None,
            "cutoff_at": cutoff_dt.replace(tzinfo=datetime.UTC).isoformat(),
            "days_to_keep": days_to_keep,
            "vacuum_requested": vacuum_db,
            "vacuum_completed": False,
            "rows_deleted": rows_deleted,
            "error": None,
        }
        write_cleanup_status(cleanup_status)

        try:
            async with db_lock:  # Pause ingestion
                cleanup_logger.info("Ingestion paused for cleanup.")

                async with mqtt_database.async_session() as session:
                    # Rows that point at a packet go first, so the packet delete does not
                    # trip the foreign keys on databases that enforce them.

                    # -------------------------
                    # PacketSeen
                    # -------------------------
                    result = await session.execute(
                        delete(models.PacketSeen).where(
                            models.PacketSeen.import_time_us < cutoff_us
                        )
                    )
                    rows_deleted["packet_seen"] = _rowcount(result.rowcount)
                    cleanup_logger.info(f"Deleted {result.rowcount} rows from PacketSeen")

                    # -------------------------
                    # Traceroute
                    # -------------------------
                    result = await session.execute(
                        delete(models.Traceroute).where(
                            models.Traceroute.import_time_us < cutoff_us
                        )
                    )
                    rows_deleted["traceroute"] = _rowcount(result.rowcount)
                    cleanup_logger.info(f"Deleted {result.rowcount} rows from Traceroute")

                    # -------------------------
                    # Packet
                    # -------------------------
                    packet_delete = delete(models.Packet).where(
                        models.Packet.import_time_us < cutoff_us
                    )
                    if mqtt_database.engine.dialect.name != "sqlite":
                        # MySQL and PostgreSQL enforce the foreign keys: an old packet that
                        # was seen again or traced after the cutoff stays until those rows
                        # age out too.
                        packet_delete = packet_delete.where(
                            ~exists().where(models.PacketSeen.packet_id == models.Packet.id),
                            ~exists().where(models.Traceroute.packet_id == models.Packet.id),
                        )
                    result = await session.execute(packet_delete)
                    rows_deleted["packet"] = _rowcount(result.rowcount)
                    cleanup_logger.info(f"Deleted {result.rowcount} rows from Packet")

                    # -------------------------
                    # Node
                    # -------------------------
                    result = await session.execute(
                        delete(models.Node).where(models.Node.last_seen_us < cutoff_us)
                    )
                    rows_deleted["node"] = _rowcount(result.rowcount)
                    cleanup_logger.info(f"Deleted {result.rowcount} rows from Node")

                    await session.commit()

                if vacuum_db and mqtt_database.engine.dialect.name == "sqlite":
                    cleanup_logger.info("Running VACUUM...")
                    async with mqtt_database.engine.begin() as conn:
                        await conn.exec_driver_sql("VACUUM;")
                    cleanup_logger.info("VACUUM completed.")
                    cleanup_status["vacuum_completed"] = True
                elif vacuum_db:
                    cleanup_logger.info("VACUUM skipped (not supported for this database).")

                cleanup_logger.info("Cleanup completed successfully.")
                cleanup_logger.info("Ingestion resumed after cleanup.")
                cleanup_status["status"] = "ok"

        except Exception as e:
            cleanup_logger.error(f"Error during cleanup: {e}")
            cleanup_status["status"] = "error"
            cleanup_status["error"] = str(e)
        finally:
            cleanup_status["completed_at"] = datetime.datetime.now(datetime.UTC).isoformat()
            write_cleanup_status(cleanup_status)


# -------------------------
# MQTT loading
# -------------------------
async def load_database_from_mqtt(
    mqtt_server: str,
    mqtt_port: int,
    topics: list,
    mqtt_user: str | None = None,
    mqtt_passwd: str | None = None,
):
    logger = logging.getLogger(__name__)
    async for topic, env in mqtt_reader.get_topic_envelopes(
        mqtt_server, mqtt_port, topics, mqtt_user, mqtt_passwd
    ):
        async with db_lock:  # Block if cleanup is running
            try:
                await mqtt_store.process_envelope(topic, env)
            except Exception:
                # One bad or unexpected message must not stop ingestion for everyone.
                logger.exception("Failed to store a message from topic %r; skipping it", topic)


# -------------------------
# Main function
# -------------------------
async def main():
    check_optional_deps()
    logger = logging.getLogger(__name__)

    # Initialize database
    database_url = CONFIG["database"]["connection_string"]
    mqtt_database.init_database(database_url)

    # Create migration status table
    await migrations.create_migration_status_table(mqtt_database.engine)

    # Set migration in progress flag
    await migrations.set_migration_in_progress(mqtt_database.engine, True)
    logger.info("Migration status set to 'in progress'")

    try:
        # Check if migrations are needed before running them
        logger.info("Checking for pending database migrations...")
        if await migrations.is_database_up_to_date(mqtt_database.engine, database_url):
            logger.info("Database schema is already up to date, skipping migrations")
        else:
            logger.info("Database schema needs updating, running migrations...")
            migrations.run_migrations(database_url)
            logger.info("Database migrations completed")

        # Create tables if needed (for backwards compatibility)
        logger.info("Creating database tables...")
        await mqtt_database.create_tables()
        logger.info("Database tables created")

        # Load MQTT gateway cache after DB init/migrations
        await mqtt_store.load_gateway_cache()

    finally:
        # Clear migration in progress flag
        logger.info("Clearing migration status...")
        await migrations.set_migration_in_progress(mqtt_database.engine, False)
        logger.info("Migration status cleared - database ready")

    mqtt_user = CONFIG["mqtt"].get("username") or None
    mqtt_passwd = CONFIG["mqtt"].get("password") or None
    mqtt_topics = json.loads(CONFIG["mqtt"]["topics"])

    cleanup_enabled = get_bool(CONFIG, "cleanup", "enabled", False)
    cleanup_days = get_int(CONFIG, "cleanup", "days_to_keep", 14)
    vacuum_db = get_bool(CONFIG, "cleanup", "vacuum", False)
    cleanup_hour = get_int(CONFIG, "cleanup", "hour", 2)
    cleanup_minute = get_int(CONFIG, "cleanup", "minute", 0)

    backup_enabled = get_bool(CONFIG, "cleanup", "backup_enabled", False)
    backup_dir = CONFIG.get("cleanup", {}).get("backup_dir", "./backups")
    backup_hour = get_int(CONFIG, "cleanup", "backup_hour", cleanup_hour)
    backup_minute = get_int(CONFIG, "cleanup", "backup_minute", cleanup_minute)
    snapshot_hour = get_int(CONFIG, "snapshot", "hour", 1)
    snapshot_minute = get_int(CONFIG, "snapshot", "minute", 0)

    logger.info(f"Starting MQTT ingestion from {CONFIG['mqtt']['server']}:{CONFIG['mqtt']['port']}")
    if cleanup_enabled:
        logger.info(
            f"Daily cleanup enabled: keeping {cleanup_days} days of data at {cleanup_hour:02d}:{cleanup_minute:02d}"
        )
    if backup_enabled:
        logger.info(
            f"Daily backups enabled: storing in {backup_dir} at {backup_hour:02d}:{backup_minute:02d}"
        )
    logger.info(f"Daily snapshots enabled: capturing at {snapshot_hour:02d}:{snapshot_minute:02d}")

    async with asyncio.TaskGroup() as tg:
        tg.create_task(
            load_database_from_mqtt(
                CONFIG["mqtt"]["server"],
                int(CONFIG["mqtt"]["port"]),
                mqtt_topics,
                mqtt_user,
                mqtt_passwd,
            )
        )

        # Start backup task if enabled
        if backup_enabled:
            tg.create_task(daily_backup_at(backup_hour, backup_minute, backup_dir))

        # Start cleanup task if enabled (waits for backup if both run at same time)
        if cleanup_enabled:
            wait_for_backup = (
                backup_enabled
                and (backup_hour == cleanup_hour)
                and (backup_minute == cleanup_minute)
            )
            tg.create_task(
                daily_cleanup_at(
                    cleanup_hour, cleanup_minute, cleanup_days, vacuum_db, wait_for_backup
                )
            )

        tg.create_task(daily_snapshot_at(snapshot_hour, snapshot_minute))

        if not cleanup_enabled and not backup_enabled:
            cleanup_logger.info("Daily cleanup and backups are both disabled by configuration.")
            cleanup_logger.info("Daily snapshots remain enabled by schedule configuration.")


# -------------------------
# Entry point
# -------------------------
if __name__ == '__main__':
    asyncio.run(main())
