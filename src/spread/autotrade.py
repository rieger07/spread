"""Paper-only guarded auto-trading triggered by Watcher scans and live WS spikes."""

from __future__ import annotations

import logging
import threading
from collections import deque
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from spread import db, time_utils
from spread import kalshi as kalshi_mod
from spread.config import settings
from spread.kalshi import kalshi_client
from spread.strategy import (
    STRATEGIES,
    compute_kelly_sizing,
    kalshi_fee_per_contract,
)

logger = logging.getLogger(__name__)

VALID_AUTO_TRADE_STYLES = ("taker", "maker")
VALID_AUTO_TRADE_SIZINGS = ("kelly", "fixed")


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or not str(raw).strip():
        return default
    val = str(raw).strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    return default


def resolve_auto_trade_config(
    saved: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Resolve persisted auto-trade settings with safe env defaults."""
    prefs = db.get_app_settings() if saved is None else saved
    paper_mode = kalshi_mod.TRADING_MODE == "paper"

    enabled = _parse_bool(
        prefs.get("auto_trade_enabled"), bool(settings.auto_trade_enabled)
    )

    min_edge = float(settings.auto_trade_min_edge)
    raw_min_edge = prefs.get("auto_trade_min_edge")
    if raw_min_edge is not None and str(raw_min_edge).strip():
        try:
            parsed = float(raw_min_edge)
            if 0.005 <= parsed <= 0.99:
                min_edge = parsed
        except ValueError:
            pass

    style = str(prefs.get("auto_trade_style") or settings.auto_trade_style).strip().lower()
    if style not in VALID_AUTO_TRADE_STYLES:
        style = settings.auto_trade_style

    sizing = str(prefs.get("auto_trade_sizing") or settings.auto_trade_sizing).strip().lower()
    if sizing not in VALID_AUTO_TRADE_SIZINGS:
        sizing = settings.auto_trade_sizing

    fixed_stake = Decimal(str(settings.auto_trade_fixed_stake)).quantize(Decimal("0.01"))
    raw_fixed = prefs.get("auto_trade_fixed_stake")
    if raw_fixed is not None and str(raw_fixed).strip():
        try:
            parsed_dec = Decimal(str(raw_fixed)).quantize(Decimal("0.01"))
            if parsed_dec > Decimal("0.00"):
                fixed_stake = parsed_dec
        except InvalidOperation:
            pass

    max_lockup_hours = float(settings.auto_trade_max_lockup_hours)
    raw_lockup = prefs.get("auto_trade_max_lockup_hours")
    if raw_lockup is not None and str(raw_lockup).strip():
        try:
            parsed_lh = float(raw_lockup)
            if 0.0 <= parsed_lh <= 720.0:
                max_lockup_hours = parsed_lh
        except ValueError:
            pass

    max_fair_age_mins = int(settings.auto_trade_max_fair_age_mins)
    raw_age = prefs.get("auto_trade_max_fair_age_mins")
    if raw_age is not None and str(raw_age).strip():
        try:
            parsed_age = int(float(raw_age))
            if 1 <= parsed_age <= 1440:
                max_fair_age_mins = parsed_age
        except ValueError:
            pass

    max_daily_trades = int(settings.auto_trade_max_daily_trades)
    raw_daily = prefs.get("auto_trade_max_daily_trades")
    if raw_daily is not None and str(raw_daily).strip():
        try:
            parsed_daily = int(float(raw_daily))
            if 0 <= parsed_daily <= 500:
                max_daily_trades = parsed_daily
        except ValueError:
            pass

    return {
        "enabled": enabled,
        "paper_mode": paper_mode,
        "effective_enabled": bool(enabled and paper_mode),
        "min_edge": min_edge,
        "min_edge_pct": round(min_edge * 100.0, 2),
        "style": style,
        "sizing": sizing,
        "fixed_stake_dollars": fixed_stake,
        "fixed_stake_str": f"{fixed_stake:.2f}",
        "max_lockup_hours": max_lockup_hours,
        "max_fair_age_mins": max_fair_age_mins,
        "max_daily_trades": max_daily_trades,
    }


def _strategy_for_style(style: str) -> tuple[str, Any]:
    if style == "maker":
        return "maker_1c_2pct", STRATEGIES["maker_1c_2pct"]
    return "taker_3pct", STRATEGIES["taker_3pct"]


def _estimate_net_edge(
    *,
    fair_prob: float,
    side_ask: float,
    style: str,
) -> tuple[Decimal | None, float | None]:
    _, strat = _strategy_for_style(style)
    if not (0.01 <= side_ask <= 0.99):
        return None, None
    ask_dec = Decimal(f"{side_ask:.2f}")
    if style == "maker":
        price_dec = max(Decimal("0.01"), ask_dec - strat.maker_price_offset)
        if price_dec >= ask_dec:
            return None, None
        fee_coeff = strat.maker_fee_rate
    else:
        price_dec = ask_dec
        fee_coeff = strat.taker_fee_coeff

    fee_per_contract = kalshi_fee_per_contract(
        float(price_dec),
        reference_stake=kalshi_mod.MAX_ORDER_DOLLARS,
        coeff=fee_coeff,
        subcent=bool(kalshi_mod.SUBCENT_FEES),
    )
    net_edge = float(fair_prob) - float(price_dec) - fee_per_contract
    return price_dec, net_edge


class AutoTrader:
    """Paper-only guarded auto-executor for Watcher and WebSocket edge triggers."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.last_trade_at: str | None = None
        self.last_summary: str = ""
        self._decisions: deque[dict[str, Any]] = deque(maxlen=40)

    def _record_decision(
        self,
        *,
        ref_now: datetime,
        source: str,
        ticker: str,
        side: str,
        action: str,
        reason_code: str,
        detail: str,
    ) -> None:
        """Append a recent decision, deduping identical non-placed ticks within 60s."""
        ts_iso = ref_now.isoformat()
        if action != "placed":
            for entry in reversed(self._decisions):
                if (
                    entry["source"] == source
                    and entry["ticker"] == ticker
                    and entry["side"] == side
                    and entry["action"] == action
                    and entry["reason_code"] == reason_code
                ):
                    prev_dt = time_utils.parse_utc_dt(entry["ts"])
                    if prev_dt is not None and (ref_now - prev_dt) <= timedelta(seconds=60):
                        entry["ts"] = ts_iso
                        entry["detail"] = detail
                        entry["count"] = int(entry.get("count", 1)) + 1
                        return
                    break

        self._decisions.append(
            {
                "ts": ts_iso,
                "source": source,
                "ticker": ticker,
                "side": side,
                "action": action,
                "reason_code": reason_code,
                "detail": detail,
                "count": 1,
            }
        )

    def get_recent_decisions(
        self, *, limit: int = 25, tz_name: str | None = None
    ) -> list[dict[str, Any]]:
        """Return newest-first recent auto-trade decisions formatted in display timezone."""
        active_tz = tz_name or time_utils.get_display_timezone_name()
        with self._lock:
            items = list(self._decisions)[-limit:]
        items.reverse()
        out: list[dict[str, Any]] = []
        for item in items:
            out.append(
                {
                    **item,
                    "ts_display": time_utils.format_display_short_ts(
                        item["ts"], tz_name=active_tz
                    ),
                }
            )
        return out

    def clear_decisions(self) -> None:
        with self._lock:
            self._decisions.clear()

    def get_config(self) -> dict[str, Any]:
        return resolve_auto_trade_config()

    def is_effectively_enabled(self) -> bool:
        if kalshi_mod.TRADING_MODE != "paper":
            return False
        return bool(self.get_config()["effective_enabled"])

    def toggle(self) -> dict[str, Any]:
        if kalshi_mod.TRADING_MODE != "paper":
            return {
                **self.status(),
                "ok": False,
                "error": "Auto-trade is restricted to PAPER mode.",
            }
        cfg = self.get_config()
        new_enabled = not bool(cfg["enabled"])
        db.set_app_setting("auto_trade_enabled", "true" if new_enabled else "false")
        return {**self.status(), "ok": True}

    def status(self, *, now: datetime | None = None) -> dict[str, Any]:
        ref_now = time_utils.parse_utc_dt(now) or datetime.now(UTC)
        cfg = self.get_config()
        daily_used = db.count_daily_paper_auto_trades(ref_now.strftime("%Y-%m-%d"))
        return {
            **cfg,
            "daily_trades_used": daily_used,
            "last_trade_at": self.last_trade_at,
            "last_summary": self.last_summary,
        }

    def _compute_stake(
        self,
        cfg: dict[str, Any],
        *,
        fair_prob: float,
        price_dec: Decimal,
        style: str,
        ticker: str,
    ) -> Decimal:
        max_order = kalshi_mod.MAX_ORDER_DOLLARS
        if cfg["sizing"] == "fixed":
            stake = Decimal(str(cfg["fixed_stake_dollars"])).quantize(Decimal("0.01"))
            return min(stake, max_order)

        bal = kalshi_client.get_balance()
        if bal.get("cash") in (None, "—"):
            return Decimal("0.00")
        cash = Decimal(str(bal["cash"]))
        portfolio = Decimal(str(bal.get("portfolio") or "0.00"))
        bankroll = (cash + portfolio).quantize(Decimal("0.01"))
        deployable_cash = max(Decimal("0.00"), cash - kalshi_mod.MIN_CASH_RESERVE_DOLLARS)
        spent = kalshi_client.get_daily_spend_dollars(fail_closed=True)
        daily_cap = kalshi_client.get_effective_daily_spend_cap(balance=bal, fail_closed=True)
        remaining_daily = max(Decimal("0.00"), daily_cap - spent)

        _, strat = _strategy_for_style(style)
        fee_coeff = strat.maker_fee_rate if style == "maker" else strat.taker_fee_coeff
        quote_snap = db.get_kalshi_quote(ticker)
        allow_frac = bool(kalshi_mod.ALLOW_FRACTIONAL_CONTRACTS) and bool(
            quote_snap.get("fractional_enabled")
        )
        sized = compute_kelly_sizing(
            fair_prob=fair_prob,
            price=price_dec,
            bankroll=bankroll,
            fee_coeff=fee_coeff,
            kelly_fraction=float(kalshi_mod.KELLY_FRACTION),
            max_order=max_order,
            remaining_daily=remaining_daily,
            deployable_cash=deployable_cash,
            allow_fractional=allow_frac,
            subcent_fees=bool(kalshi_mod.SUBCENT_FEES),
        )
        return Decimal(str(sized["stake_dollars"])).quantize(Decimal("0.01"))

    def _try_execute_candidate(
        self,
        *,
        cfg: dict[str, Any],
        source: str,
        ticker: str,
        side: str,
        fair_prob: float,
        side_ask: float,
        commence_time: Any,
        updated_at: Any,
        ref_now: datetime,
    ) -> dict[str, Any]:
        # Hard paper-only guard.
        if kalshi_mod.TRADING_MODE != "paper":
            return {"action": "skipped", "reason": "paper_only"}

        max_daily = int(cfg["max_daily_trades"])
        if max_daily > 0:
            used_today = db.count_daily_paper_auto_trades(ref_now.strftime("%Y-%m-%d"))
            if used_today >= max_daily:
                self._record_decision(
                    ref_now=ref_now,
                    source=source,
                    ticker=ticker,
                    side=side,
                    action="skipped",
                    reason_code="daily_trade_cap",
                    detail=f"Daily auto-trade cap reached ({used_today}/{max_daily})",
                )
                return {"action": "skipped", "reason": "daily_trade_cap"}

        commence_dt = time_utils.parse_utc_dt(commence_time)
        if commence_dt is None or commence_dt <= ref_now:
            self._record_decision(
                ref_now=ref_now,
                source=source,
                ticker=ticker,
                side=side,
                action="skipped",
                reason_code="started_or_missing_commence",
                detail="Event already started or missing start time",
            )
            return {"action": "skipped", "reason": "started_or_missing_commence"}

        max_lockup = float(cfg["max_lockup_hours"])
        if max_lockup > 0.0:
            lockup_hours = (commence_dt - ref_now).total_seconds() / 3600.0
            if lockup_hours > max_lockup:
                self._record_decision(
                    ref_now=ref_now,
                    source=source,
                    ticker=ticker,
                    side=side,
                    action="skipped",
                    reason_code="lockup_exceeded",
                    detail=f"Lockup {lockup_hours:.1f}h > {max_lockup:g}h max",
                )
                return {"action": "skipped", "reason": "lockup_exceeded"}

        if source == "ws":
            updated_dt = time_utils.parse_utc_dt(updated_at)
            if updated_dt is None:
                self._record_decision(
                    ref_now=ref_now,
                    source=source,
                    ticker=ticker,
                    side=side,
                    action="skipped",
                    reason_code="missing_fair_timestamp",
                    detail="Missing sportsbook fair_prob timestamp",
                )
                return {"action": "skipped", "reason": "missing_fair_timestamp"}
            age_mins = int((ref_now - updated_dt).total_seconds() // 60)
            if (ref_now - updated_dt) > timedelta(minutes=int(cfg["max_fair_age_mins"])):
                self._record_decision(
                    ref_now=ref_now,
                    source=source,
                    ticker=ticker,
                    side=side,
                    action="skipped",
                    reason_code="stale_fair_prob",
                    detail=f"Fair prob stale ({age_mins}m > {cfg['max_fair_age_mins']}m max)",
                )
                return {"action": "skipped", "reason": "stale_fair_prob"}

        style = str(cfg["style"])
        price_dec, est_net_edge = _estimate_net_edge(
            fair_prob=fair_prob,
            side_ask=side_ask,
            style=style,
        )
        if price_dec is None or est_net_edge is None or est_net_edge < float(cfg["min_edge"]):
            edge_desc = (
                f"Net edge {est_net_edge * 100:+.1f}% < {cfg['min_edge_pct']:g}% min "
                f"(fair {fair_prob * 100:.1f}% vs ask ${side_ask:.2f})"
                if est_net_edge is not None
                else f"Invalid live quote (ask ${side_ask:.2f})"
            )
            self._record_decision(
                ref_now=ref_now,
                source=source,
                ticker=ticker,
                side=side,
                action="skipped",
                reason_code="below_min_edge",
                detail=edge_desc,
            )
            return {"action": "skipped", "reason": "below_min_edge"}

        try:
            stake = self._compute_stake(
                cfg,
                fair_prob=fair_prob,
                price_dec=price_dec,
                style=style,
                ticker=ticker,
            )
        except Exception as exc:
            logger.warning("Auto-trade sizing failed for %s (%s): %s", ticker, side, exc)
            self._record_decision(
                ref_now=ref_now,
                source=source,
                ticker=ticker,
                side=side,
                action="blocked",
                reason_code="sizing_error",
                detail=f"Sizing failed: {exc}",
            )
            return {"action": "blocked", "reason": str(exc)}

        if stake <= Decimal("0.00"):
            self._record_decision(
                ref_now=ref_now,
                source=source,
                ticker=ticker,
                side=side,
                action="skipped",
                reason_code="zero_stake",
                detail=f"Computed {cfg['sizing']} stake $0.00 (bankroll/cap limit)",
            )
            return {"action": "skipped", "reason": "zero_stake"}

        strat_name, _ = _strategy_for_style(style)
        res = kalshi_client.place_guarded_order(
            ticker=ticker,
            max_cost=stake,
            strategy_name=strat_name,
            side=side,
            fair_prob=fair_prob,
            min_net_edge=float(cfg["min_edge"]),
            prefer_maker=(style == "maker"),
            strategy_group_id=f"auto_trade:{source}",
        )
        if not res.get("ok"):
            err_text = str(res.get("error") or "blocked")
            logger.debug(
                "Auto-trade (%s) blocked for %s (%s): %s",
                source,
                ticker,
                side,
                err_text,
            )
            self._record_decision(
                ref_now=ref_now,
                source=source,
                ticker=ticker,
                side=side,
                action="blocked",
                reason_code="guardrail_blocked",
                detail=err_text,
            )
            return {"action": "blocked", "reason": err_text}

        self.last_trade_at = ref_now.isoformat()
        self.last_summary = (
            f"Auto {style} {side} {ticker} @ ${res['price']} "
            f"({res['contracts']}x, ${res['cost']}) [{source}]"
        )
        self._record_decision(
            ref_now=ref_now,
            source=source,
            ticker=ticker,
            side=side,
            action="placed",
            reason_code="placed",
            detail=(
                f"{style.capitalize()} @ ${res['price']} ({res['contracts']}x, ${res['cost']}) · "
                f"{est_net_edge * 100:+.1f}% edge (fair {fair_prob * 100:.1f}%)"
            ),
        )
        logger.info("Paper auto-trade placed: %s", self.last_summary)
        return {"action": "placed", "order": res}

    def evaluate_watcher_edges(
        self,
        opportunities: list[Any],
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Evaluate newly scanned Watcher edges and place guarded paper orders."""
        if not opportunities or kalshi_mod.TRADING_MODE != "paper":
            return {"placed": [], "skipped": 0, "blocked": 0}

        ref_now = time_utils.parse_utc_dt(now) or datetime.now(UTC)
        with self._lock:
            cfg = self.get_config()
            if not cfg["effective_enabled"]:
                return {"placed": [], "skipped": 0, "blocked": 0}

            style = str(cfg["style"])
            scored: list[tuple[float, Any]] = []
            for opp in opportunities:
                fair_prob = float(getattr(opp, "fair_prob", 0.0) or 0.0)
                side_ask = float(getattr(opp, "kalshi_ask", 0.0) or 0.0)
                _, est_edge = _estimate_net_edge(
                    fair_prob=fair_prob,
                    side_ask=side_ask,
                    style=style,
                )
                scored.append((est_edge if est_edge is not None else -1.0, opp))
            scored.sort(key=lambda item: item[0], reverse=True)

            placed: list[dict[str, Any]] = []
            skipped = 0
            blocked = 0
            for _, opp in scored:
                outcome = self._try_execute_candidate(
                    cfg=cfg,
                    source="watcher",
                    ticker=str(getattr(opp, "kalshi_ticker", "") or ""),
                    side=str(getattr(opp, "side", "YES") or "YES").strip().upper(),
                    fair_prob=float(getattr(opp, "fair_prob", 0.0) or 0.0),
                    side_ask=float(getattr(opp, "kalshi_ask", 0.0) or 0.0),
                    commence_time=getattr(opp, "commence_time", None),
                    updated_at=ref_now.isoformat(),
                    ref_now=ref_now,
                )
                if outcome["action"] == "placed":
                    placed.append(outcome["order"])
                elif outcome["action"] == "blocked":
                    blocked += 1
                else:
                    skipped += 1
                    if outcome.get("reason") == "daily_trade_cap":
                        break

            return {"placed": placed, "skipped": skipped, "blocked": blocked}

    def evaluate_ws_quote(
        self,
        ticker: str,
        yes_bid: float | None,
        yes_ask: float | None,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Evaluate live WS quote improvements on open edges for paper auto-trading."""
        if not ticker or kalshi_mod.TRADING_MODE != "paper":
            return {"placed": [], "skipped": 0, "blocked": 0}

        ref_now = time_utils.parse_utc_dt(now) or datetime.now(UTC)
        with self._lock:
            cfg = self.get_config()
            if not cfg["effective_enabled"]:
                return {"placed": [], "skipped": 0, "blocked": 0}

            rows = db.get_open_edges_for_ticker(ticker, now_iso=ref_now.isoformat())
            if not rows:
                return {"placed": [], "skipped": 0, "blocked": 0}

            placed: list[dict[str, Any]] = []
            skipped = 0
            blocked = 0
            for row in rows:
                side = str(row["side"] or "YES").strip().upper()
                if side == "NO":
                    side_ask = (
                        round(1.0 - float(yes_bid), 4)
                        if yes_bid is not None and 0.01 <= float(yes_bid) <= 0.99
                        else None
                    )
                else:
                    side_ask = (
                        float(yes_ask)
                        if yes_ask is not None and 0.01 <= float(yes_ask) <= 0.99
                        else None
                    )
                if side_ask is None:
                    skipped += 1
                    continue

                outcome = self._try_execute_candidate(
                    cfg=cfg,
                    source="ws",
                    ticker=ticker,
                    side=side,
                    fair_prob=float(row["fair_prob"]),
                    side_ask=side_ask,
                    commence_time=row["commence_time"],
                    updated_at=row["updated_at"],
                    ref_now=ref_now,
                )
                if outcome["action"] == "placed":
                    placed.append(outcome["order"])
                elif outcome["action"] == "blocked":
                    blocked += 1
                else:
                    skipped += 1
                    if outcome.get("reason") == "daily_trade_cap":
                        break

            return {"placed": placed, "skipped": skipped, "blocked": blocked}


auto_trader = AutoTrader()
