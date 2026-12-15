import asyncio
import logging
import os
from datetime import UTC, datetime
from typing import Any

import httpx

from spread import db, pairs, time_utils
from spread.alerts import alert_manager
from spread.autotrade import auto_trader
from spread.config import settings
from spread.quota import quota_manager
from spread.scanner import (
    SPORT_SERIES_MAP,
    _extract_quotes,
    extract_ticker_date,
    fetch_kalshi_markets,
    scan_edges_with_report,
)
from spread.schedule import (
    SPORT_KEY_TO_LABEL,
    resolve_watcher_gate_config,
    schedule_manager,
)

logger = logging.getLogger(__name__)


def detect_kalshi_triggers(
    change_threshold: float = 0.02,
    sports: list[str] | None = None,
    market_types: list[str] | None = None,
    allowed_ticker_dates_by_sport: dict[str, set[str]] | None = None,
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

            allowed_dates = (
                allowed_ticker_dates_by_sport.get(sport_key)
                if allowed_ticker_dates_by_sport
                else None
            )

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
                        if allowed_dates:
                            t_date = extract_ticker_date(str(ticker).upper())
                            if t_date is not None and t_date not in allowed_dates:
                                continue
                        sports_to_scan.add(sport_key)

    return sorted(sports_to_scan)


class WatcherController:
    def __init__(self) -> None:
        self.enabled: bool = settings.watcher_enabled
        self.poll_interval_seconds: int = settings.watcher_interval_seconds
        self.min_edge: float = settings.watcher_min_edge
        self.last_checked_at: str | None = None
        self.last_summary: str = ""
        self.last_window_status: dict[str, Any] = {}
        self.consecutive_errors: int = 0
        self._task: asyncio.Task | None = None

    def get_window_gate_config(self) -> dict[str, Any]:
        return resolve_watcher_gate_config()

    def toggle(self) -> bool:
        self.enabled = not self.enabled
        return self.enabled

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "interval_seconds": self.poll_interval_seconds,
            "last_checked_at": self.last_checked_at,
            "last_summary": self.last_summary,
            "window_gate": self.get_window_gate_config(),
            "last_window_status": self.last_window_status,
        }

    def run_once(
        self,
        *,
        now: datetime | None = None,
        http_client: httpx.Client | None = None,
    ) -> dict[str, Any]:
        ref_now = time_utils.parse_utc_dt(now) or datetime.now(UTC)
        gate_cfg = self.get_window_gate_config()

        if gate_cfg["enabled"]:
            eligibility = schedule_manager.get_watcher_window_eligibility(
                list(SPORT_SERIES_MAP.keys()),
                max_hours_before_tip=float(gate_cfg["pre_tip_max_hours"]),
                min_mins_before_tip=int(gate_cfg["pre_tip_min_mins"]),
                now=ref_now,
                http_client=http_client,
                force_enabled=True,
            )
            self.last_window_status = eligibility
            if not eligibility["eligible_sports"]:
                self.last_checked_at = ref_now.isoformat()
                if eligibility.get("error_sports"):
                    err_labels = ", ".join(
                        SPORT_KEY_TO_LABEL.get(sk, sk)
                        for sk in eligibility["error_sports"]
                    )
                    self.last_summary = (
                        f"Window gated (fail-closed: schedule fetch error for {err_labels})"
                    )
                else:
                    self.last_summary = (
                        f"Window gated: no games in {gate_cfg['pre_tip_min_mins']}m–"
                        f"{gate_cfg['pre_tip_max_hours']:g}h pre-tip window"
                    )
                return {
                    "triggered": [],
                    "credits_used": 0,
                    "edges": 0,
                    "expired": 0,
                    "window_gated": True,
                    "eligible_sports": [],
                    "blocked_sports": eligibility["blocked_sports"],
                }
            triggered = detect_kalshi_triggers(
                sports=eligibility["eligible_sports"],
                allowed_ticker_dates_by_sport=eligibility["in_window_et_dates"],
            )
        else:
            self.last_window_status = {"enabled": False}
            triggered = detect_kalshi_triggers()

        self.last_checked_at = ref_now.isoformat()
        if not triggered:
            self.last_summary = "No price shifts triggered"
            return {
                "triggered": [],
                "credits_used": 0,
                "edges": 0,
                "expired": 0,
                "window_gated": False,
            }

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
        auto_placed = 0
        if report.opportunities:
            try:
                alert_manager.notify_edges(report.opportunities)
            except Exception as exc:
                logger.warning("Watcher alert dispatch failed: %s", exc)
            try:
                auto_res = auto_trader.evaluate_watcher_edges(
                    report.opportunities, now=ref_now
                )
                auto_placed = len(auto_res.get("placed") or [])
            except Exception as exc:
                logger.warning("Watcher auto-trade evaluation failed: %s", exc)
        self.last_summary = (
            f"Scanned {len(report.scanned_sports)} sport(s), "
            f"+{len(report.opportunities)} edges, -{expired} expired ({report.credits_used} cr)"
            + (f", {auto_placed} auto" if auto_placed else "")
        )
        return {
            "triggered": triggered,
            "credits_used": report.credits_used,
            "edges": len(report.opportunities),
            "expired": expired,
            "auto_trades": auto_placed,
            "window_gated": False,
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


class ScheduleAlertController:
    """Background 0-Odds-credit dispatcher for Daily Slate and Pre-Tipoff alerts."""

    def __init__(self) -> None:
        self.poll_interval_seconds: int = settings.schedule_alert_poll_seconds
        self.last_checked_at: str | None = None
        self.last_summary: str = ""
        self.consecutive_errors: int = 0
        self._task: asyncio.Task | None = None

    def status(self) -> dict[str, Any]:
        prefs = db.get_alert_preferences()
        return {
            "poll_interval_seconds": self.poll_interval_seconds,
            "last_checked_at": self.last_checked_at,
            "last_summary": self.last_summary,
            "daily_summary_time": alert_manager.get_daily_summary_time(prefs=prefs),
            "tipoff_lead_mins": alert_manager.get_tipoff_lead_mins(prefs=prefs),
            "tipoff_kalshi_only": alert_manager.get_tipoff_kalshi_only(prefs=prefs),
            "category_enabled": alert_manager.category_enabled("schedule", prefs=prefs),
        }

    def run_once(
        self,
        *,
        now: datetime | None = None,
        http_client: httpx.Client | None = None,
    ) -> dict[str, Any]:
        ref_now = time_utils.parse_utc_dt(now) or datetime.now(UTC)
        if (
            not alert_manager.enabled
            or not alert_manager.category_enabled("schedule")
            or not alert_manager.is_configured()
        ):
            return {"daily_sent": 0, "tipoff_sent": 0, "checked_waves": 0}

        prefs = db.get_alert_preferences()
        daily_time = alert_manager.get_daily_summary_time(prefs=prefs)
        tipoff_lead = alert_manager.get_tipoff_lead_mins(prefs=prefs)
        kalshi_only = alert_manager.get_tipoff_kalshi_only(prefs=prefs)
        if not daily_time and tipoff_lead <= 0:
            return {"daily_sent": 0, "tipoff_sent": 0, "checked_waves": 0}

        sched = schedule_manager.get_weekly_schedule(
            days=2,
            lead_minutes=max(30, tipoff_lead or 90),
            now=ref_now,
            http_client=http_client,
            force_enabled=True,
        )
        quota_status = sched["quota_pacing"]
        tz_name = str(sched.get("display_timezone") or "UTC")
        local_now = ref_now.astimezone(time_utils.get_display_tz(tz_name))

        daily_sent = 0
        if daily_time and sched["days"]:
            try:
                hh, mm = (int(x) for x in daily_time.split(":", 1))
                if (local_now.hour, local_now.minute) >= (hh, mm):
                    today = sched["days"][0]
                    if int(today.get("upcoming_games") or 0) > 0:
                        if alert_manager.notify_daily_slate_summary(
                            today,
                            quota_status=quota_status,
                            now=ref_now,
                            http_client=http_client,
                        ):
                            daily_sent += 1
            except ValueError:
                pass

        tipoff_sent = 0
        checked_waves = 0
        if tipoff_lead > 0:
            has_kalshi_err = bool(sched.get("kalshi_errors"))
            for day in sched["days"]:
                for wave in day.get("waves", []):
                    checked_waves += 1
                    mins = float(wave.get("mins_until_first") or 0.0)
                    if 0.0 < mins <= float(tipoff_lead):
                        if (
                            kalshi_only
                            and not has_kalshi_err
                            and int(wave.get("kalshi_listed_count") or 0) <= 0
                        ):
                            continue
                        if alert_manager.notify_tipoff_wave(
                            wave,
                            quota_status=quota_status,
                            now=ref_now,
                            http_client=http_client,
                        ):
                            tipoff_sent += 1

        self.last_checked_at = ref_now.isoformat()
        self.last_summary = (
            f"Checked {checked_waves} wave(s): {daily_sent} daily, {tipoff_sent} tipoff alert(s)"
        )
        return {
            "daily_sent": daily_sent,
            "tipoff_sent": tipoff_sent,
            "checked_waves": checked_waves,
        }

    def record_loop_error(self, exc: Exception) -> bool:
        self.consecutive_errors += 1
        self.last_summary = f"Error: {exc}"
        try:
            return alert_manager.notify_loop_error(
                "schedule_alerts",
                "Schedule Alerts Loop",
                self.consecutive_errors,
                str(exc),
            )
        except Exception:
            return False

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.run_once)
                self.consecutive_errors = 0
                await asyncio.sleep(self.poll_interval_seconds)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Schedule alert iteration failed: %s", exc)
                await asyncio.to_thread(self.record_loop_error, exc)
                await asyncio.sleep(30)

    def start(self) -> None:
        disable_stream = os.getenv(
            "SPREAD_DISABLE_STREAM",
            "true" if settings.disable_stream else "false",
        ).lower() in ("1", "true", "yes")
        disable_sched = os.getenv(
            "SPREAD_DISABLE_SCHEDULE_ALERTS", "false"
        ).lower() in ("1", "true", "yes")
        if disable_stream or disable_sched:
            return
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(
                self._loop(), name="spread-schedule-alerts"
            )

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass


watcher_controller = WatcherController()
pair_watcher_controller = PairWatcherController()
schedule_alert_controller = ScheduleAlertController()
