"""Hot online SQLite backup, integrity check, and retention management."""

from __future__ import annotations

import argparse
import logging
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

from spread import db
from spread.config import configure_logging, settings

logger = logging.getLogger(__name__)


def _prune_old_backups(backup_dir: Path, retain: int) -> list[Path]:
    """Delete oldest spread-*.db snapshots beyond the retention count."""
    if retain < 1:
        raise ValueError(f"retain must be >= 1 (got {retain})")
    snapshots = sorted(
        backup_dir.glob("spread-*.db"),
        key=lambda p: (p.name, p.stat().st_mtime_ns),
        reverse=True,
    )
    removed: list[Path] = []
    for stale in snapshots[retain:]:
        stale.unlink(missing_ok=True)
        removed.append(stale)
    return removed


def create_backup(
    db_path: Path | None = None,
    backup_dir: Path | None = None,
    retain: int | None = None,
) -> Path:
    """Create a hot online SQLite backup using sqlite3.Connection.backup().

    Verifies the resulting snapshot with PRAGMA integrity_check before renaming
    it into place and prunes snapshots exceeding the retention limit.
    """
    source_path = Path(db_path) if db_path is not None else Path(db.DB_PATH)
    target_dir = Path(backup_dir) if backup_dir is not None else Path(settings.backup_dir)
    keep_count = settings.backup_retain if retain is None else retain
    if keep_count < 1:
        raise ValueError(f"retain must be >= 1 (got {keep_count})")

    if not source_path.is_file():
        raise FileNotFoundError(f"Source SQLite database does not exist: {source_path}")

    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S-%fZ")
    dest_path = target_dir / f"spread-{stamp}.db"
    tmp_path = target_dir / f".tmp-spread-{stamp}.db"

    try:
        with sqlite3.connect(f"file:{source_path.resolve()}?mode=ro", uri=True, timeout=30.0) as src:
            with sqlite3.connect(tmp_path) as dst:
                src.backup(dst)
                dst.commit()

        with sqlite3.connect(tmp_path) as verify_conn:
            row = verify_conn.execute("PRAGMA integrity_check").fetchone()
            status = row[0] if row else None
            if status != "ok":
                raise RuntimeError(f"Backup failed PRAGMA integrity_check: {status!r}")

        tmp_path.replace(dest_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    pruned = _prune_old_backups(target_dir, keep_count)
    logger.info(
        "Created verified SQLite backup %s (%d pruned, retaining %d)",
        dest_path,
        len(pruned),
        keep_count,
    )
    return dest_path


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for `python -m spread.backup`."""
    configure_logging()
    parser = argparse.ArgumentParser(
        prog="python -m spread.backup",
        description="Take a hot online SQLite backup of Spread's database with integrity verification.",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Path to SQLite database (default: SPREAD_DB_PATH or spread.db)",
    )
    parser.add_argument(
        "--dir",
        type=Path,
        default=None,
        help="Backup output directory (default: SPREAD_BACKUP_DIR or backups)",
    )
    parser.add_argument(
        "--retain",
        type=int,
        default=None,
        help="Number of recent backups to keep (default: SPREAD_BACKUP_RETAIN or 14)",
    )
    args = parser.parse_args(argv)
    backup_path = create_backup(db_path=args.db, backup_dir=args.dir, retain=args.retain)
    print(str(backup_path))
    return 0


if __name__ == "__main__":
    sys.exit(main())
