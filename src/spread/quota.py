import os
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

DB_PATH = Path("spread.db")
MONTHLY_BUDGET = int(os.getenv("ODDS_MONTHLY_BUDGET", "500"))


class QuotaManager:
    def __init__(self, db_path: Path = DB_PATH) -> None:
        self.db_path = db_path
        self._init_table()

    def _init_table(self) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS odds_quota (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    requests_remaining INTEGER,
                    requests_used INTEGER,
                    updated_at TEXT
                )
                """
            )

    def record_headers(self, headers: dict[str, str]) -> dict[str, int | None]:
        rem_raw = headers.get("x-requests-remaining") or headers.get(
            "X-Requests-Remaining"
        )
        used_raw = headers.get("x-requests-used") or headers.get("X-Requests-Used")
        rem = int(rem_raw) if rem_raw is not None and rem_raw.isdigit() else None
        used = int(used_raw) if used_raw is not None and used_raw.isdigit() else None

        if rem is not None or used is not None:
            now = datetime.now(UTC).isoformat()
            with sqlite3.connect(self.db_path) as conn:
                conn.execute(
                    """
                    INSERT INTO odds_quota (id, requests_remaining, requests_used, updated_at)
                    VALUES (1, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        requests_remaining = COALESCE(excluded.requests_remaining, odds_quota.requests_remaining),
                        requests_used = COALESCE(excluded.requests_used, odds_quota.requests_used),
                        updated_at = excluded.updated_at
                    """,
                    (rem, used, now),
                )
        return {"remaining": rem, "used": used}

    def status(self) -> dict[str, Any]:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM odds_quota WHERE id = 1").fetchone()

        now = datetime.now(UTC)
        # Days remaining in current month (at least 1)
        if now.month == 12:
            next_month = now.replace(year=now.year + 1, month=1, day=1)
        else:
            next_month = now.replace(month=now.month + 1, day=1)
        days_left = max(1, (next_month.date() - now.date()).days)

        remaining = (
            row["requests_remaining"]
            if row and row["requests_remaining"] is not None
            else MONTHLY_BUDGET
        )
        daily_allowance = Decimal(remaining) / Decimal(days_left)

        # Throttle multiplier when daily allowance drops below ~16/day
        if daily_allowance < Decimal(6):
            cooldown_minutes = 180
            throttle_mode = "CRITICAL"
        elif daily_allowance < Decimal(16):
            cooldown_minutes = 90
            throttle_mode = "THROTTLED"
        else:
            cooldown_minutes = 30
            throttle_mode = "NORMAL"

        return {
            "remaining": remaining,
            "used": row["requests_used"] if row else None,
            "days_left": days_left,
            "daily_allowance": f"{daily_allowance:.1f}",
            "cooldown_minutes": cooldown_minutes,
            "throttle_mode": throttle_mode,
            "updated_at": row["updated_at"] if row else None,
        }


quota_manager = QuotaManager()
