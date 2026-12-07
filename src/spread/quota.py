import math
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from spread import db
from spread.config import settings
from spread.time_utils import utc_today_str

MONTHLY_BUDGET = settings.odds_monthly_budget
DAILY_MAX_CREDITS = settings.odds_daily_max_credits


class QuotaManager:
    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if self.db_path is None:
            with db.get_conn() as conn:
                self._ensure_table(conn)
                yield conn
            return

        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 5000")
            self._ensure_table(conn)
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _ensure_table(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS odds_quota (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                requests_remaining INTEGER,
                requests_used INTEGER,
                updated_at TEXT
            );
            CREATE TABLE IF NOT EXISTS odds_credit_usage (
                usage_date TEXT PRIMARY KEY,
                credits_used INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );
            """
        )

    def record_headers(
        self, headers: dict[str, str], fallback_cost: int = 0
    ) -> dict[str, int | None]:
        lower_headers = {k.lower(): str(v) for k, v in headers.items()}
        rem_raw = lower_headers.get("x-requests-remaining")
        used_raw = lower_headers.get("x-requests-used")
        last_raw = lower_headers.get("x-requests-last")

        rem = int(rem_raw) if rem_raw is not None and rem_raw.isdigit() else None
        used = int(used_raw) if used_raw is not None and used_raw.isdigit() else None
        last_cost = (
            int(last_raw) if last_raw is not None and last_raw.isdigit() else None
        )
        spent = last_cost if last_cost is not None else max(0, int(fallback_cost))

        if rem is not None or used is not None or spent > 0:
            now = datetime.now(UTC).isoformat()
            with self._connect() as conn:
                if rem is not None or used is not None:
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
                if spent > 0:
                    today_utc = utc_today_str()
                    conn.execute(
                        """
                        INSERT INTO odds_credit_usage (usage_date, credits_used, updated_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(usage_date) DO UPDATE SET
                            credits_used = odds_credit_usage.credits_used + excluded.credits_used,
                            updated_at = excluded.updated_at
                        """,
                        (today_utc, spent, now),
                    )
        if spent > 0 and self.db_path is None:
            try:
                from spread.alerts import alert_manager

                alert_manager.notify_quota_status(
                    self.status(), monthly_budget=MONTHLY_BUDGET
                )
            except Exception:
                pass
        return {"remaining": rem, "used": used, "last": last_cost}

    def status(self) -> dict[str, Any]:
        today_utc = utc_today_str()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM odds_quota WHERE id = 1").fetchone()
            credit_row = conn.execute(
                "SELECT credits_used FROM odds_credit_usage WHERE usage_date = ?",
                (today_utc,),
            ).fetchone()

        now = datetime.now(UTC)
        if now.month == 12:
            next_month = now.replace(year=now.year + 1, month=1, day=1)
        else:
            next_month = now.replace(month=now.month + 1, day=1)
        days_left = max(1, (next_month.date() - now.date()).days)

        remaining = (
            int(row["requests_remaining"])
            if row and row["requests_remaining"] is not None
            else MONTHLY_BUDGET
        )
        daily_allowance = Decimal(remaining) / Decimal(days_left)

        if daily_allowance < Decimal(6):
            cooldown_minutes = 180
            throttle_mode = "CRITICAL"
        elif daily_allowance < Decimal(16):
            cooldown_minutes = 90
            throttle_mode = "THROTTLED"
        else:
            cooldown_minutes = 30
            throttle_mode = "NORMAL"

        daily_used = int(credit_row["credits_used"]) if credit_row else 0
        daily_cap = max(0, min(DAILY_MAX_CREDITS, remaining))
        daily_remaining = max(0, daily_cap - daily_used)

        return {
            "remaining": remaining,
            "used": row["requests_used"] if row else None,
            "days_left": days_left,
            "daily_allowance": f"{daily_allowance:.1f}",
            "daily_used": daily_used,
            "daily_cap": daily_cap,
            "daily_remaining": daily_remaining,
            "cooldown_minutes": cooldown_minutes,
            "throttle_mode": throttle_mode,
            "updated_at": row["updated_at"] if row else None,
        }

    def can_spend(self, credits: int) -> tuple[bool, str | None]:
        if credits <= 0:
            return True, None
        st = self.status()
        if st["remaining"] < credits:
            return (
                False,
                f"Monthly Odds API quota exhausted ({st['remaining']} left; need {credits})",
            )
        if st["daily_used"] + credits > st["daily_cap"]:
            return (
                False,
                f"Daily Odds API cap reached ({st['daily_used']}/{st['daily_cap']} used today; need {credits})",
            )
        return True, None

    def check_sport_cooldown(self, sport_key: str) -> tuple[bool, int]:
        st = self.status()
        cooldown = timedelta(minutes=int(st["cooldown_minutes"]))
        last_scan = db.get_last_sport_scan(sport_key)
        if not last_scan:
            return False, 0
        try:
            last_dt = datetime.fromisoformat(last_scan.replace("Z", "+00:00"))
        except ValueError:
            return False, 0
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=UTC)
        elapsed = datetime.now(UTC) - last_dt
        if elapsed < cooldown:
            rem_mins = max(1, math.ceil((cooldown - elapsed).total_seconds() / 60))
            return True, rem_mins
        return False, 0


quota_manager = QuotaManager()
