import asyncio
import logging
import os
from datetime import UTC, datetime
from typing import Any

import httpx

from spread import db, pairs
from spread.alerts import alert_manager
from spread.config import settings
from spread.quota import quota_manager
from spread.scanner import (
    SPORT_SERIES_MAP,
    _extract_quotes,
    fetch_kalshi_markets,
    scan_edges_with_report,
)

logger = logging.getLogger(__name__)


def detect_kalshi_triggers(
    change_threshold: float = 0.02,
    sports: list[str] | None = None,
    market_types: list[str] | None = None,
) -> list[str]:
    """Return sport keys that have Kalshi price shifts needing an Odds API check."""
    q = quota_manager.status()
    if q["remaining"] <= 0 or q["daily_remaining"] <= 0:
        return []

    now = datetime.now(UTC)
    target_sports = sports or list(SPORT_SERIES_MAP.keys())
    target_mtypes = [m.upper() for m in (market_types or ["ML", "SPREAD", "TOTAL"])]
    sports_to_scan: set[str] = set()

    with httpx.Client(timeout=15.0) as client:
        for sport_key in target_sports:
            series_by_type = SPORT_SERIES_MAP.get(sport_key)
            if not series_by_type:
                continue

            in_cooldown, _ = quota_manager.check_sport_cooldown(sport_key)
            if in_cooldown:
                continue

            for mtype in target_mtypes:
                series = series_by_type.get(mtype)
                if not series:
                    continue
                markets = fetch_kalshi_markets(client, series)
                for m in markets:
                    ticker = m.get("ticker")
                    if not ticker:
                        continue
                    quotes = _extract_quotes(m)
                    yes_ask = quotes["yes_ask"]
                    yes_bid = quotes["yes_bid"]
                    if yes_ask is None:
                        continue

                    prev_ask = db.get_last_kalshi_ask(ticker)
                    db.upsert_kalshi_snapshot(
                        ticker=ticker,
                        ask=yes_ask,
                        bid=yes_bid,
                        sport_key=sport_key,
                        updated_at=now.isoformat(),
                    )
                    if (
                        prev_ask is not None
                        and abs(yes_ask - prev_ask) >= change_threshold
                    ):
                        sports_to_scan.add(sport_key)

    return sorted(sports_to_scan)


class WatcherController:
    def __init__(self) -> None:
        self.enabled: bool = settings.watcher_enabled
        self.poll_interval_seconds: int = settings.watcher_interval_seconds
        self.min_edge: float = settings.watcher_min_edge
        self.last_checked_at: str | None = None
        self.last_summary: str = ""
        self.consecutive_errors: int = 0
        self._task: asyncio.Task | None = None

    def toggle(self) -> bool:
        self.enabled = not self.enabled
        return self.enabled

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "interval_seconds": self.poll_interval_seconds,
            "last_checked_at": self.last_checked_at,
            "last_summary": self.last_summary,
        }

    def run_once(self) -> dict[str, Any]:
        triggered = detect_kalshi_triggers()
        self.last_checked_at = datetime.now(UTC).isoformat()
        if not triggered:
            self.last_summary = "No price shifts triggered"
            return {"triggered": [], "credits_used": 0, "edges": 0, "expired": 0}

        report = scan_edges_with_report(
            sports=triggered,
            min_edge=self.min_edge,
            force=False,
            respect_quota=True,
        )
        expired = db.upsert_edges(
            report.opportunities,
            scanned_sports=report.scanned_sports,
        )
        if report.opportunities:
            try:
                alert_manager.notify_edges(report.opportunities)
            except Exception as exc:
                logger.warning("Watcher alert dispatch failed: %s", exc)
        self.last_summary = (
            f"Scanned {len(report.scanned_sports)} sport(s), "
            f"+{len(report.opportunities)} edges, -{expired} expired ({report.credits_used} cr)"
        )
        return {
            "triggered": triggered,
            "credits_used": report.credits_used,
            "edges": len(report.opportunities),
            "expired": expired,
        }

    def record_loop_error(self, exc: Exception) -> bool:
        self.consecutive_errors += 1
        self.last_summary = f"Error: {exc}"
        try:
            return alert_manager.notify_loop_error(
                "watcher", "Watcher Loop", self.consecutive_errors, str(exc)
            )
        except Exception:
            return False

    async def _loop(self) -> None:
        while True:
            try:
                if not self.enabled:
                    await asyncio.sleep(5)
                    continue
                await asyncio.to_thread(self.run_once)
                self.consecutive_errors = 0
                await asyncio.sleep(self.poll_interval_seconds)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Watcher iteration failed: %s", exc)
                await asyncio.to_thread(self.record_loop_error, exc)
                await asyncio.sleep(30)

    def start(self) -> None:
        disable_stream = os.getenv(
            "SPREAD_DISABLE_STREAM",
            "true" if settings.disable_stream else "false",
        ).lower() in (
            "1",
            "true",
            "yes",
        )
        disable_watcher = os.getenv("SPREAD_DISABLE_WATCHER", "false").lower() in (
            "1",
            "true",
            "yes",
        )
        if disable_stream or disable_watcher:
            return
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="spread-watcher")

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass


class PairWatcherController:
    """Independent 0-credit background scanner for Kalshi cross-market arbs & pairs."""

    def __init__(self) -> None:
        self.enabled: bool = settings.pair_watcher_enabled
        self.poll_interval_seconds: int = settings.pair_watcher_interval_seconds
        self.last_checked_at: str | None = None
        self.last_summary: str = ""
        self.consecutive_errors: int = 0
        self._task: asyncio.Task | None = None

    def toggle(self) -> bool:
        self.enabled = not self.enabled
        try:
            db.set_alert_preferences(
                {"pair_watcher_enabled": "true" if self.enabled else "false"}
            )
        except Exception:
            pass
        return self.enabled

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "interval_seconds": self.poll_interval_seconds,
            "last_checked_at": self.last_checked_at,
            "last_summary": self.last_summary,
        }

    def run_once(self) -> dict[str, Any]:
        report = pairs.scan_kalshi_pairs(min_ev=0.0)
        expired = db.upsert_pair_opportunities(
            report.opportunities,
            scanned_sports=report.scanned_sports,
        )
        self.last_checked_at = datetime.now(UTC).isoformat()
        alerted = 0
        if report.opportunities:
            try:
                alerted = alert_manager.notify_pairs(report.opportunities)
            except Exception as exc:
                logger.warning("Pair watcher alert dispatch failed: %s", exc)
        self.last_summary = (
            f"Scanned {len(report.scanned_sports)} sport(s) (0 cr), "
            f"+{len(report.opportunities)} pair(s), -{expired} expired"
            + (f", {alerted} alert(s)" if alerted else "")
        )
        return {
            "scanned_sports": report.scanned_sports,
            "pairs": len(report.opportunities),
            "expired": expired,
            "alerted": alerted,
        }

    def record_loop_error(self, exc: Exception) -> bool:
        self.consecutive_errors += 1
        self.last_summary = f"Error: {exc}"
        try:
            return alert_manager.notify_loop_error(
                "pair_watcher", "Pair Watcher Loop", self.consecutive_errors, str(exc)
            )
        except Exception:
            return False

    async def _loop(self) -> None:
        while True:
            try:
                if not self.enabled:
                    await asyncio.sleep(5)
                    continue
                await asyncio.to_thread(self.run_once)
                self.consecutive_errors = 0
                await asyncio.sleep(self.poll_interval_seconds)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Pair watcher iteration failed: %s", exc)
                await asyncio.to_thread(self.record_loop_error, exc)
                await asyncio.sleep(30)

    def start(self) -> None:
        disable_stream = os.getenv(
            "SPREAD_DISABLE_STREAM",
            "true" if settings.disable_stream else "false",
        ).lower() in (
            "1",
            "true",
            "yes",
        )
        disable_pair_watcher = os.getenv(
            "SPREAD_DISABLE_PAIR_WATCHER", "false"
        ).lower() in ("1", "true", "yes")
        if disable_stream or disable_pair_watcher:
            return
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="spread-pair-watcher")

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass


watcher_controller = WatcherController()
pair_watcher_controller = PairWatcherController()
