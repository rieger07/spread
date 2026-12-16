import hmac
import logging
import os
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import spread.kalshi as kalshi_mod
from spread import analytics, db, options, pairs, paper, schedule, scores, time_utils
from spread.alerts import ALERT_CATEGORIES, alert_manager
from spread.autotrade import (
    VALID_AUTO_TRADE_SIZINGS,
    VALID_AUTO_TRADE_STYLES,
    auto_trader,
)
from spread.config import configure_logging, settings
from spread.kalshi import (
    build_kalshi_market_url,
    kalshi_client,
)
from spread.paper import paper_sim_controller
from spread.quota import quota_manager
from spread.scanner import scan_edges_with_report
from spread.schedule import schedule_manager
from spread.scores import live_score_manager
from spread.security import (
    CSRF_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    SecurityMiddleware,
    create_session_token,
    get_auth_settings,
    get_client_ip,
    get_effective_client_ip,
    login_rate_limiter,
    sanitize_next_path,
    verify_password,
    verify_payload,
)
from spread.strategy import (
    STRATEGIES,
    compute_kelly_sizing,
    format_contracts,
    format_fee_dollars,
    format_kelly_label,
    kalshi_fee_per_contract,
)
from spread.stream import stream_controller
from spread.watcher import (
    pair_watcher_controller,
    schedule_alert_controller,
    watcher_controller,
)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    configure_logging()
    startup_warnings = settings.validate_startup()
    for warning in startup_warnings:
        logger.warning(warning)
    db.init_db()
    alert_manager.load_preferences()
    stream_controller.start()
    watcher_controller.start()
    pair_watcher_controller.start()
    schedule_alert_controller.start()
    paper_sim_controller.start()
    disable_stream = os.getenv(
        "SPREAD_DISABLE_STREAM",
        "true" if settings.disable_stream else "false",
    ).lower() in ("1", "true", "yes")
    if not disable_stream:
        try:
            alert_manager.notify_startup(
                mode=kalshi_mod.TRADING_MODE,
                warnings=startup_warnings,
            )
        except Exception as exc:
            logger.warning("Startup notification failed: %s", exc)
    try:
        yield
    finally:
        await paper_sim_controller.stop()
        await schedule_alert_controller.stop()
        await pair_watcher_controller.stop()
        await watcher_controller.stop()
        await stream_controller.stop()


app = FastAPI(title="Spread", lifespan=lifespan)
app.add_middleware(SecurityMiddleware)
STATIC_DIR = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

ALL_SPORTS = [
    ("basketball_nba", "NBA"),
    ("americanfootball_nfl", "NFL"),
    ("basketball_ncaab", "NCAAB"),
    ("icehockey_nhl", "NHL"),
]
DEFAULT_SPORTS = [s[0] for s in ALL_SPORTS]
ALL_MARKETS = ["ML", "SPREAD", "TOTAL"]
VALID_TABS = {"leads", "schedule", "positions", "orders", "history"}
VALID_SORTS = {"date_edge", "edge", "date"}
VALID_EDGE_VIEWS = {"open", "dismissed"}
VALID_LEAD_MODES = {"directional", "pairs"}
VALID_PAIR_VIEWS = {"open", "dismissed"}
VALID_PAIR_FILTERS = {
    "all",
    "strict_taker",
    "strict_arb",
    "middles",
    "condors",
    "ml_parity",
    "positive_ev",
}
VALID_PAIR_SORTS = {"ev", "date_ev", "date", "taker", "rr", "volume", "delta_neutral"}
VALID_PAIR_MAX_HOURS = {"", "24", "48", "168"}
VALID_PAIR_MIN_VOLUMES = {"", "50", "250", "1000"}
VALID_PAIR_MAX_SPREADS = {"", "2", "5", "10"}
VALID_HISTORY_SECTIONS = {"overview", "diagnostics", "monthly", "journal"}
VALID_DATE_RANGES = {"30d", "90d", "ytd", "1y", "all"}
VALID_HISTORY_MODES = {"prod", "paper", "combined"}


def _sizing_context() -> dict[str, Any]:
    bal = kalshi_client.get_balance()
    spend, verified = kalshi_client.get_daily_spend_status()
    bankroll: Decimal | None = None
    deployable_cash: Decimal | None = None
    cash_dec: Decimal | None = None
    portfolio_dec = Decimal("0.00")

    if bal.get("cash") not in (None, "—"):
        try:
            cash_dec = Decimal(str(bal["cash"]))
            deployable_cash = max(
                Decimal("0.00"), cash_dec - kalshi_mod.MIN_CASH_RESERVE_DOLLARS
            )
        except Exception:
            cash_dec = None
            deployable_cash = None

    if bal.get("portfolio") not in (None, "—"):
        try:
            portfolio_dec = max(Decimal("0.00"), Decimal(str(bal["portfolio"])))
        except Exception:
            portfolio_dec = Decimal("0.00")

    if bal.get("total") not in (None, "—"):
        try:
            bankroll = Decimal(str(bal["total"]))
        except Exception:
            bankroll = None
    if (bankroll is None or bankroll <= Decimal("0.00")) and cash_dec is not None:
        bankroll = (cash_dec + portfolio_dec).quantize(Decimal("0.01"))

    daily_cap = kalshi_client.get_effective_daily_spend_cap(balance=bal)
    remaining_daily = (
        max(Decimal("0.00"), daily_cap - spend)
        if verified
        else daily_cap
    )
    return {
        "bankroll": bankroll,
        "deployable_cash": deployable_cash,
        "remaining_daily": remaining_daily,
        "kelly_fraction": float(kalshi_mod.KELLY_FRACTION),
        "max_order": kalshi_mod.MAX_ORDER_DOLLARS,
    }


def _format_edges(rows: list, sort_by: str = "date_edge") -> list[dict[str, Any]]:
    sort_mode = sort_by if sort_by in VALID_SORTS else "date_edge"
    now = datetime.now(UTC)
    tz_name = time_utils.get_display_timezone_name()
    tz_obj = time_utils.get_zoneinfo(tz_name)
    raw_items = [dict(r) for r in rows]
    snaps = db.get_kalshi_snapshots([item["kalshi_ticker"] for item in raw_items])
    sizing = _sizing_context() if raw_items else None

    maker_strat = STRATEGIES["maker_1c_2pct"]
    taker_strat = STRATEGIES["taker_3pct"]
    use_subcent = bool(kalshi_mod.SUBCENT_FEES)

    formatted: list[dict[str, Any]] = []
    for item in raw_items:
        side = str(item.get("side") or "YES").strip().upper()
        snap = snaps.get(item["kalshi_ticker"], {})
        yes_ask = snap.get("ask")
        yes_bid = snap.get("bid")

        if side == "NO":
            live_side_ask = (
                round(1.0 - float(yes_bid), 4)
                if yes_bid is not None and 0.01 <= float(yes_bid) <= 0.99
                else None
            )
            live_side_bid = (
                round(1.0 - float(yes_ask), 4)
                if yes_ask is not None and 0.01 <= float(yes_ask) <= 0.99
                else None
            )
        else:
            live_side_ask = float(yes_ask) if yes_ask is not None else None
            live_side_bid = float(yes_bid) if yes_bid is not None else None

        if live_side_ask is not None and 0.01 <= live_side_ask <= 0.99:
            item["kalshi_ask"] = live_side_ask
            fee = kalshi_fee_per_contract(
                live_side_ask,
                reference_stake=kalshi_mod.MAX_ORDER_DOLLARS,
                coeff=taker_strat.taker_fee_coeff,
                subcent=use_subcent,
            )
            item["est_fee"] = fee
            item["net_edge"] = float(item["fair_prob"]) - live_side_ask - fee
        else:
            ask_fallback = float(item["kalshi_ask"])
            fee = kalshi_fee_per_contract(
                ask_fallback,
                reference_stake=kalshi_mod.MAX_ORDER_DOLLARS,
                coeff=taker_strat.taker_fee_coeff,
                subcent=use_subcent,
            )
            item["est_fee"] = fee
            item["net_edge"] = float(item["fair_prob"]) - ask_fallback - fee

        item["side"] = side
        item["kalshi_bid"] = live_side_bid
        item["card_dom_id"] = re.sub(
            r"[^A-Za-z0-9_-]", "_", f"{item['kalshi_ticker']}-{side}"
        )
        dt_utc = time_utils.parse_utc_dt(item.get("commence_time")) or now
        dt_local = dt_utc.astimezone(tz_obj)
        delta = dt_utc - now
        days = max(0, delta.days)
        hours = max(0, delta.seconds // 3600)

        rel = f"in {days}d" if days >= 1 else f"in {hours}h"
        item["_dt_utc"] = dt_utc
        item["_local_date"] = dt_local.date()
        item["event_date_display"] = time_utils.format_display_event_dt(
            dt_utc, tz_name=tz_name
        )
        item["event_rel_display"] = rel
        item["is_long_lockup"] = delta > timedelta(days=7)
        item["kalshi_url"] = build_kalshi_market_url(item["kalshi_ticker"])

        ask_num = float(item["kalshi_ask"])
        raw_maker = round(ask_num - 0.01, 2)
        maker_price_dec = Decimal(f"{max(0.01, raw_maker):.2f}")
        taker_price_dec = Decimal(f"{max(0.01, min(0.99, ask_num)):.2f}")

        snap_frac = snap.get("fractional_enabled")
        is_fractional = bool(kalshi_mod.ALLOW_FRACTIONAL_CONTRACTS) and bool(
            snap_frac if snap_frac is not None else item.get("fractional_enabled")
        )
        item["fractional_enabled"] = is_fractional

        maker_fee = kalshi_fee_per_contract(
            float(maker_price_dec),
            reference_stake=kalshi_mod.MAX_ORDER_DOLLARS,
            coeff=maker_strat.maker_fee_rate,
            subcent=use_subcent,
        )
        maker_net_edge = float(item["fair_prob"]) - float(maker_price_dec) - maker_fee
        item["maker_price"] = float(maker_price_dec)
        item["maker_fee"] = maker_fee
        item["maker_net_edge"] = maker_net_edge

        if sizing is not None and sizing["bankroll"] is not None and sizing["bankroll"] > Decimal("0.00"):
            m_kelly = compute_kelly_sizing(
                fair_prob=float(item["fair_prob"]),
                price=maker_price_dec,
                bankroll=sizing["bankroll"],
                fee_coeff=maker_strat.maker_fee_rate,
                kelly_fraction=sizing["kelly_fraction"],
                max_order=sizing["max_order"],
                remaining_daily=sizing["remaining_daily"],
                deployable_cash=sizing["deployable_cash"],
                allow_fractional=is_fractional,
                subcent_fees=use_subcent,
            )
            t_kelly = compute_kelly_sizing(
                fair_prob=float(item["fair_prob"]),
                price=taker_price_dec,
                bankroll=sizing["bankroll"],
                fee_coeff=taker_strat.taker_fee_coeff,
                kelly_fraction=sizing["kelly_fraction"],
                max_order=sizing["max_order"],
                remaining_daily=sizing["remaining_daily"],
                deployable_cash=sizing["deployable_cash"],
                allow_fractional=is_fractional,
                subcent_fees=use_subcent,
            )
            m_contracts_dec = Decimal(str(m_kelly["contracts"]))
            if m_contracts_dec > Decimal("0"):
                eff_maker_fee = float(m_kelly["fee_dollars"]) / float(m_contracts_dec)
                item["maker_fee"] = eff_maker_fee
                item["maker_net_edge"] = (
                    float(item["fair_prob"]) - float(maker_price_dec) - eff_maker_fee
                )
            t_contracts_dec = Decimal(str(t_kelly["contracts"]))
            if t_contracts_dec > Decimal("0"):
                eff_taker_fee = float(t_kelly["fee_dollars"]) / float(t_contracts_dec)
                item["est_fee"] = eff_taker_fee
                item["net_edge"] = (
                    float(item["fair_prob"]) - float(taker_price_dec) - eff_taker_fee
                )
            item["maker_kelly_stake"] = f"{m_kelly['stake_dollars']:.2f}"
            item["maker_kelly_label"] = format_kelly_label(
                m_kelly, maker_price_dec, allow_fractional=is_fractional
            )
            item["maker_kelly_contracts"] = (
                format_contracts(m_kelly["contracts"])
                if m_contracts_dec > Decimal("0")
                else ""
            )
            item["maker_kelly_ev"] = f"{m_kelly['expected_ev_dollars']:+.2f}"
            item["maker_kelly_pct"] = m_kelly["kelly_pct"]
            item["taker_kelly_stake"] = f"{t_kelly['stake_dollars']:.2f}"
            item["taker_kelly_label"] = format_kelly_label(
                t_kelly, taker_price_dec, allow_fractional=is_fractional
            )
            item["taker_kelly_contracts"] = (
                format_contracts(t_kelly["contracts"])
                if t_contracts_dec > Decimal("0")
                else ""
            )
            item["taker_kelly_ev"] = f"{t_kelly['expected_ev_dollars']:+.2f}"
            item["taker_kelly_pct"] = t_kelly["kelly_pct"]
            item["default_stake"] = (
                f"{m_kelly['stake_dollars']:.2f}"
                if m_contracts_dec > Decimal("0")
                and m_kelly["stake_dollars"] > Decimal("0.00")
                else "1.00"
            )
        else:
            fallback_stake = f"{kalshi_mod.MAX_ORDER_DOLLARS:.2f}"
            item["maker_kelly_stake"] = fallback_stake
            item["maker_kelly_label"] = f"${fallback_stake}"
            item["maker_kelly_contracts"] = None
            item["maker_kelly_ev"] = None
            item["maker_kelly_pct"] = None
            item["taker_kelly_stake"] = fallback_stake
            item["taker_kelly_label"] = f"${fallback_stake}"
            item["taker_kelly_contracts"] = None
            item["taker_kelly_ev"] = None
            item["taker_kelly_pct"] = None
            item["default_stake"] = fallback_stake

        formatted.append(item)

    def _rank_edge(x: dict[str, Any]) -> float:
        return float(
            x["maker_net_edge"] if x.get("maker_net_edge") is not None else x["net_edge"]
        )

    if sort_mode == "edge":
        formatted.sort(key=lambda x: (-_rank_edge(x), x["_dt_utc"]))
    elif sort_mode == "date":
        formatted.sort(key=lambda x: (x["_dt_utc"], -_rank_edge(x)))
    else:
        formatted.sort(
            key=lambda x: (x["_local_date"], -_rank_edge(x), x["_dt_utc"])
        )

    for item in formatted:
        item.pop("_dt_utc", None)
        item.pop("_local_date", None)
    return formatted


def _edge_live_payload(e: dict[str, Any]) -> dict[str, Any]:
    """Serialize dynamic edge fields for lightweight in-place DOM updates."""
    ask_num = float(e["kalshi_ask"])
    raw_maker = round(ask_num - 0.01, 2)
    fallback_maker_price = raw_maker if raw_maker > 0.01 else 0.01
    maker_price = float(
        e["maker_price"] if e.get("maker_price") is not None else fallback_maker_price
    )
    maker_edge = (
        float(e["maker_net_edge"]) * 100.0
        if e.get("maker_net_edge") is not None
        else (float(e["fair_prob"]) - maker_price) * 100.0
    )
    taker_edge = float(e["net_edge"]) * 100.0
    return {
        "bid": f"{float(e['kalshi_bid']):.2f}" if e["kalshi_bid"] is not None else "",
        "ask": f"{ask_num:.2f}",
        "fair": f"{float(e['fair_prob']):.4f}",
        "fair_pct": f"{float(e['fair_prob']) * 100.0:.1f}%",
        "maker_price": f"{maker_price:.2f}",
        "maker_edge": f"{maker_edge:+.1f}",
        "taker_edge": f"{taker_edge:+.1f}",
        "maker_kelly": str(e.get("maker_kelly_stake") or ""),
        "taker_kelly": str(e.get("taker_kelly_stake") or ""),
        "maker_kelly_label": str(e.get("maker_kelly_label") or ""),
        "taker_kelly_label": str(e.get("taker_kelly_label") or ""),
        "maker_ev": str(e.get("maker_kelly_ev") or ""),
        "taker_ev": str(e.get("taker_kelly_ev") or ""),
        "maker_contracts": str(e.get("maker_kelly_contracts") or ""),
        "taker_contracts": str(e.get("taker_kelly_contracts") or ""),
        "fractional": bool(e.get("fractional_enabled")),
        "event_rel": str(e.get("event_rel_display") or ""),
        "book_source": str(e.get("book_source") or ""),
    }


def _format_signed_subcent(val: float) -> str:
    d = Decimal(str(val or 0)).quantize(Decimal("0.0001"))
    sign = "+" if d >= Decimal("0") else "-"
    return f"{sign}${format_fee_dollars(abs(d))}"


def _parse_pair_max_hours(raw: str) -> tuple[str, int | None]:
    cleaned = str(raw or "").strip()
    if cleaned and cleaned in VALID_PAIR_MAX_HOURS:
        return cleaned, int(cleaned)
    return "", None


def _parse_pair_min_volume(raw: str) -> tuple[str, float | None]:
    cleaned = str(raw or "").strip()
    if cleaned and cleaned in VALID_PAIR_MIN_VOLUMES:
        return cleaned, float(cleaned)
    return "", None


def _parse_pair_max_spread(raw: str) -> tuple[str, float | None]:
    cleaned = str(raw or "").strip()
    if cleaned and cleaned in VALID_PAIR_MAX_SPREADS:
        return cleaned, float(cleaned)
    return "", None


def _normalize_pair_sport(raw: str) -> str:
    cleaned = str(raw or "").strip().upper()
    valid = {label for _, label in ALL_SPORTS}
    return cleaned if cleaned in valid else ""


def _format_pairs(
    rows: list[Any],
    *,
    pair_filter: str = "all",
    pair_max_hours: int | None = None,
    pair_sport: str = "",
    pair_sort: str = "ev",
    pair_min_volume: float | None = None,
    pair_max_spread: float | None = None,
) -> list[dict[str, Any]]:
    if not rows:
        return []
    active_filter = pair_filter if pair_filter in VALID_PAIR_FILTERS else "all"
    active_sport = _normalize_pair_sport(pair_sport)
    active_sort = pair_sort if pair_sort in VALID_PAIR_SORTS else "ev"
    now = datetime.now(UTC)
    tz_name = time_utils.get_display_timezone_name()
    tz_obj = time_utils.get_zoneinfo(tz_name)
    raw_items = [dict(r) for r in rows]
    all_tickers: list[str] = []
    for item in raw_items:
        all_tickers.append(str(item["leg1_ticker"]))
        all_tickers.append(str(item["leg2_ticker"]))
    active_qty_map = db.get_active_ticker_contracts(kalshi_mod.TRADING_MODE, all_tickers)

    formatted: list[dict[str, Any]] = []
    for item in raw_items:
        item["card_dom_id"] = re.sub(
            r"[^A-Za-z0-9_-]", "_", str(item["pair_key"])
        )
        item["leg1_url"] = build_kalshi_market_url(str(item["leg1_ticker"]))
        item["leg2_url"] = build_kalshi_market_url(str(item["leg2_ticker"]))

        dt_utc = time_utils.parse_utc_dt(item.get("commence_time")) or now
        dt_local = dt_utc.astimezone(tz_obj)
        delta = dt_utc - now
        hours_to_start = delta.total_seconds() / 3600.0
        days = max(0, delta.days)
        hours = max(0, delta.seconds // 3600)
        rel = f"in {days}d" if days >= 1 else f"in {hours}h"
        item["event_date_display"] = time_utils.format_display_event_dt(
            dt_utc, tz_name=tz_name
        )
        item["event_rel_display"] = rel
        item["is_long_lockup"] = delta > timedelta(days=7)

        item["is_strict_arb"] = bool(item.get("is_strict_arb"))
        item["is_strict_maker_arb"] = bool(item.get("is_strict_maker_arb"))
        item["is_strict_taker_arb"] = bool(item.get("is_strict_taker_arb"))

        ptype = str(item.get("pair_type") or "")
        if active_sport and str(item.get("sport") or "").upper() != active_sport:
            continue
        if pair_max_hours is not None and hours_to_start > float(pair_max_hours):
            continue
        if active_filter == "strict_taker" and not item["is_strict_taker_arb"]:
            continue
        if active_filter == "strict_arb" and not item["is_strict_arb"]:
            continue
        if active_filter == "middles" and ptype not in (
            "ml_spread_middle",
            "spread_ladder_middle",
            "spread_condor",
        ):
            continue
        if active_filter == "condors" and ptype != "spread_condor":
            continue
        if active_filter == "ml_parity" and ptype != "ml_parity":
            continue
        if active_filter == "positive_ev" and not (
            float(item["maker_middle_ev"]) > 0.0
            or float(item["taker_middle_ev"]) > 0.0
        ):
            continue

        min_vol = float(item.get("min_volume") or 0.0)
        max_sp_c = float(item.get("max_spread_cents") or 0.0)
        if pair_min_volume is not None and min_vol < pair_min_volume:
            continue
        if pair_max_spread is not None and max_sp_c > pair_max_spread:
            continue

        mlabel_low = str(item.get("middle_label") or "").lower()
        if ptype == "ml_parity":
            item["pair_type_badge"] = "Box / Arb"
        elif ptype == "spread_condor":
            item["pair_type_badge"] = "Long Condor"
        elif ptype == "ml_spread_middle":
            item["pair_type_badge"] = "Long Pin (1-Pt)"
        elif "key #" in mlabel_low or "key margin" in mlabel_low:
            item["pair_type_badge"] = "Long Pin · Key #"
        else:
            item["pair_type_badge"] = "Long Pin / Butterfly"

        item["min_volume_display"] = options.format_compact_number(min_vol)
        item["leg1_volume_display"] = options.format_compact_number(
            float(item.get("leg1_volume") or 0.0)
        )
        item["leg2_volume_display"] = options.format_compact_number(
            float(item.get("leg2_volume") or 0.0)
        )
        min_oi = min(
            float(item.get("leg1_open_interest") or 0.0),
            float(item.get("leg2_open_interest") or 0.0),
        )
        item["min_oi_display"] = options.format_compact_number(min_oi)
        item["max_spread_cents"] = round(max_sp_c, 1)
        strat_delta = float(item.get("strategy_delta") or 0.0)
        strat_gamma = float(item.get("strategy_gamma") or 0.0)
        item["strategy_delta"] = round(strat_delta, 2)
        item["strategy_gamma"] = round(strat_gamma, 2)
        item["is_delta_neutral"] = abs(strat_delta) <= 0.75
        item["lockup_display"] = options.format_lockup_hours(hours_to_start)
        ann_roc = item.get("annualized_roc")
        item["annualized_roc_display"] = (
            f"{float(ann_roc):+.0f}% ann" if ann_roc is not None else "—"
        )
        rr_val = item.get("rr_ratio")
        if item["is_strict_maker_arb"] or item["is_strict_taker_arb"]:
            item["rr_display"] = "ARB"
        elif rr_val is not None and float(rr_val) > 0:
            rr_f = float(rr_val)
            item["rr_display"] = f"{rr_f:.1f}:1" if rr_f < 100 else f"{rr_f:.0f}:1"
        else:
            item["rr_display"] = "—"

        item["maker_total_cost_display"] = f"${float(item['maker_total_cost']):.2f}"
        item["maker_total_fee_display"] = (
            f"${format_fee_dollars(Decimal(str(item['maker_total_fee'])))}"
        )
        item["maker_floor_pnl_display"] = _format_signed_subcent(
            float(item["maker_floor_pnl"])
        )
        item["maker_middle_ev_display"] = _format_signed_subcent(
            float(item["maker_middle_ev"])
        )
        item["taker_total_cost_display"] = f"${float(item['taker_total_cost']):.2f}"
        item["taker_total_fee_display"] = (
            f"${format_fee_dollars(Decimal(str(item['taker_total_fee'])))}"
        )
        item["taker_floor_pnl_display"] = _format_signed_subcent(
            float(item["taker_floor_pnl"])
        )
        item["taker_middle_ev_display"] = _format_signed_subcent(
            float(item["taker_middle_ev"])
        )
        prior_prob = float(item.get("middle_prior_prob") or 0.0)
        item["middle_prior_display"] = (
            f"{prior_prob * 100.0:.1f}%" if prior_prob > 0.0 else "—"
        )

        q1_active = active_qty_map.get(str(item["leg1_ticker"]))
        q2_active = active_qty_map.get(str(item["leg2_ticker"]))
        item["leg1_active_qty"] = (
            format_contracts(q1_active) if q1_active is not None else ""
        )
        item["leg2_active_qty"] = (
            format_contracts(q2_active) if q2_active is not None else ""
        )

        leg1_frac = bool(
            kalshi_mod.ALLOW_FRACTIONAL_CONTRACTS and item.get("leg1_fractional")
        )
        leg2_frac = bool(
            kalshi_mod.ALLOW_FRACTIONAL_CONTRACTS and item.get("leg2_fractional")
        )
        item["leg1_fractional"] = leg1_frac
        item["leg2_fractional"] = leg2_frac
        item["both_fractional"] = bool(leg1_frac and leg2_frac)
        item["leg1_step"] = "0.01" if leg1_frac else "1"
        item["leg2_step"] = "0.01" if leg2_frac else "1"

        if q1_active is not None and q2_active is None:
            default_qty_dec = q1_active
        elif q2_active is not None and q1_active is None:
            default_qty_dec = q2_active
        else:
            max_leg_price = max(
                Decimal(str(item["leg1_maker_price"])),
                Decimal(str(item["leg2_maker_price"])),
                Decimal("0.01"),
            )
            whole_cap = (
                kalshi_mod.MAX_ORDER_DOLLARS / max_leg_price
            ).to_integral_value(rounding=ROUND_DOWN)
            if whole_cap >= Decimal("1"):
                default_qty_dec = min(Decimal("5"), whole_cap)
            elif item["both_fractional"]:
                default_qty_dec = max(
                    Decimal("0.01"),
                    (kalshi_mod.MAX_ORDER_DOLLARS / max_leg_price).quantize(
                        Decimal("0.01"), rounding=ROUND_DOWN
                    ),
                )
            else:
                default_qty_dec = Decimal("1")
        item["default_qty"] = format_contracts(default_qty_dec)
        item["_dt_utc"] = dt_utc
        item["_local_date"] = dt_local.date()
        formatted.append(item)

    if active_sort == "date_ev":
        formatted.sort(
            key=lambda x: (
                x["_local_date"],
                -int(x["is_strict_taker_arb"]),
                -float(x["maker_middle_ev"]),
                x["_dt_utc"],
            )
        )
    elif active_sort == "date":
        formatted.sort(
            key=lambda x: (x["_dt_utc"], -float(x["maker_middle_ev"]))
        )
    elif active_sort == "taker":
        formatted.sort(
            key=lambda x: (
                -int(x["is_strict_taker_arb"]),
                -float(x["taker_middle_ev"]),
                -float(x["taker_floor_pnl"]),
                x["_dt_utc"],
            )
        )
    elif active_sort == "rr":
        formatted.sort(
            key=lambda x: (
                -int(x["is_strict_taker_arb"]),
                -int(x["is_strict_maker_arb"]),
                -(float(x["rr_ratio"]) if x.get("rr_ratio") is not None else -1.0),
                -float(x["maker_middle_ev"]),
                x["_dt_utc"],
            )
        )
    elif active_sort == "volume":
        formatted.sort(
            key=lambda x: (
                -float(x.get("min_volume") or 0.0),
                -float(x["maker_middle_ev"]),
                x["_dt_utc"],
            )
        )
    elif active_sort == "delta_neutral":
        formatted.sort(
            key=lambda x: (
                abs(float(x.get("strategy_delta") or 0.0)),
                -float(x["maker_middle_ev"]),
                x["_dt_utc"],
            )
        )
    else:
        formatted.sort(
            key=lambda x: (
                -int(x["is_strict_taker_arb"]),
                -int(x["is_strict_maker_arb"]),
                -float(x["maker_middle_ev"]),
                x["_dt_utc"],
            )
        )

    for item in formatted:
        item.pop("_dt_utc", None)
        item.pop("_local_date", None)
    return formatted


def _pairs_context(
    *,
    pair_view: str = "open",
    pair_filter: str = "all",
    pair_max_hours: str = "",
    pair_sport: str = "",
    pair_sort: str = "ev",
    pair_min_volume: str = "",
    pair_max_spread: str = "",
) -> dict[str, Any]:
    active_pair_view = pair_view if pair_view in VALID_PAIR_VIEWS else "open"
    active_filter = pair_filter if pair_filter in VALID_PAIR_FILTERS else "all"
    max_hours_str, max_hours_int = _parse_pair_max_hours(pair_max_hours)
    min_vol_str, min_vol_float = _parse_pair_min_volume(pair_min_volume)
    max_spread_str, max_spread_float = _parse_pair_max_spread(pair_max_spread)
    active_sport = _normalize_pair_sport(pair_sport)
    active_sort = pair_sort if pair_sort in VALID_PAIR_SORTS else "ev"

    raw_rows = db.get_open_pairs(status=active_pair_view)
    formatted = _format_pairs(
        raw_rows,
        pair_filter=active_filter,
        pair_max_hours=max_hours_int,
        pair_sport=active_sport,
        pair_sort=active_sort,
        pair_min_volume=min_vol_float,
        pair_max_spread=max_spread_float,
    )
    return {
        "pairs": formatted,
        "pair_view": active_pair_view,
        "pair_filter": active_filter,
        "pair_max_hours": max_hours_str,
        "pair_min_volume": min_vol_str,
        "pair_max_spread": max_spread_str,
        "pair_sport": active_sport,
        "pair_sort": active_sort,
        "pair_sport_options": [label for _, label in ALL_SPORTS],
        "pairs_total_count": len(raw_rows),
        "pairs_shown_count": len(formatted),
        "pairs_dismissed_count": db.count_active_dismissed_pairs(),
        "pairs_open_count": (
            len(raw_rows)
            if active_pair_view == "open"
            else len(db.get_open_pairs(status="open"))
        ),
        "pair_filters_active": bool(
            active_filter != "all"
            or max_hours_str
            or active_sport
            or min_vol_str
            or max_spread_str
        ),
    }


def _sport_scan_hints_context() -> dict[str, dict[str, Any]]:
    return schedule_manager.get_cached_sport_hints()


def _schedule_context(
    *,
    sched_sport: str = "",
    sched_kalshi_only: str = "",
    sched_day: str = "",
    force_refresh: bool = False,
    force_enabled: bool = False,
) -> dict[str, Any]:
    active_sport = _normalize_pair_sport(sched_sport)
    kalshi_only = str(sched_kalshi_only or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    lead_mins = max(30, alert_manager.get_tipoff_lead_mins() or 90)
    raw_sched = schedule_manager.get_weekly_schedule(
        days=7,
        lead_minutes=lead_mins,
        force_refresh=force_refresh,
        force_enabled=force_enabled,
    )
    valid_dates = {d["date_iso"] for d in raw_sched["days"]}
    active_day = sched_day.strip() if sched_day and sched_day.strip() in valid_dates else ""

    filtered_days: list[dict[str, Any]] = []
    for day in raw_sched["days"]:
        if active_day and day["date_iso"] != active_day:
            continue

        if not active_sport and not kalshi_only:
            filtered_days.append(day)
            continue

        filtered_waves: list[dict[str, Any]] = []
        filtered_games: list[dict[str, Any]] = []
        for wave in day.get("waves", []):
            w_games = [
                g
                for g in wave.get("games", [])
                if (not active_sport or g.get("sport") == active_sport)
                and (not kalshi_only or g.get("kalshi_listed"))
            ]
            if not w_games:
                continue
            filtered_games.extend(w_games)
            raw_counts: dict[str, int] = {}
            raw_kalshi_counts: dict[str, int] = {}
            w_mtypes: set[str] = set()
            for g in w_games:
                sp = str(g.get("sport") or "")
                if sp:
                    raw_counts[sp] = raw_counts.get(sp, 0) + 1
                    if g.get("kalshi_listed"):
                        raw_kalshi_counts[sp] = raw_kalshi_counts.get(sp, 0) + 1
                for mt in g.get("kalshi_markets") or []:
                    w_mtypes.add(str(mt))
            w_sports = [s for s in wave.get("sports", []) if s in raw_counts]
            w_sport_keys = [
                schedule.SPORT_LABEL_TO_KEY[s]
                for s in w_sports
                if s in schedule.SPORT_LABEL_TO_KEY
            ]
            w_kalshi_keys = [
                schedule.SPORT_LABEL_TO_KEY[s]
                for s in w_sports
                if s in schedule.SPORT_LABEL_TO_KEY and raw_kalshi_counts.get(s, 0) > 0
            ]
            target_keys = w_kalshi_keys or w_sport_keys
            readiness_map = {
                r["sport_key"]: r["open_market_types"]
                for r in raw_sched.get("sport_readiness", [])
            }
            w_credits = sum(
                max(1, len(readiness_map.get(sk, []))) for sk in target_keys
            )
            filtered_waves.append(
                {
                    **wave,
                    "sports": w_sports,
                    "sport_keys": w_sport_keys,
                    "kalshi_sport_keys": w_kalshi_keys,
                    "sport_counts": {s: raw_counts[s] for s in w_sports},
                    "kalshi_sport_counts": {
                        s: raw_kalshi_counts[s]
                        for s in w_sports
                        if raw_kalshi_counts.get(s, 0) > 0
                    },
                    "game_count": len(w_games),
                    "kalshi_listed_count": sum(
                        1 for g in w_games if g.get("kalshi_listed")
                    ),
                    "est_credits": w_credits,
                    "recommended_market_types": [
                        mt for mt in ALL_MARKETS if mt in w_mtypes
                    ]
                    or list(ALL_MARKETS),
                    "games": w_games,
                }
            )

        if not filtered_games and not active_day:
            continue

        day_counts: dict[str, int] = {}
        day_k_counts: dict[str, int] = {}
        for g in filtered_games:
            sp = str(g.get("sport") or "")
            if sp:
                day_counts[sp] = day_counts.get(sp, 0) + 1
                if g.get("kalshi_listed"):
                    day_k_counts[sp] = day_k_counts.get(sp, 0) + 1
        d_sports = [s for s in day.get("sport_counts", {}) if s in day_counts]
        d_sport_keys = [
            schedule.SPORT_LABEL_TO_KEY[s]
            for s in d_sports
            if s in schedule.SPORT_LABEL_TO_KEY
        ]
        d_kalshi_keys = [
            schedule.SPORT_LABEL_TO_KEY[s]
            for s in d_sports
            if s in schedule.SPORT_LABEL_TO_KEY and day_k_counts.get(s, 0) > 0
        ]
        readiness_map = {
            r["sport_key"]: r["open_market_types"]
            for r in raw_sched.get("sport_readiness", [])
        }
        d_credits = sum(
            max(1, len(readiness_map.get(sk, [])))
            for sk in (d_kalshi_keys or d_sport_keys)
        )
        filtered_days.append(
            {
                **day,
                "total_games": len(filtered_games),
                "kalshi_listed_games": sum(
                    1 for g in filtered_games if g.get("kalshi_listed")
                ),
                "sport_counts": {s: day_counts[s] for s in d_sports},
                "kalshi_sport_counts": {
                    s: day_k_counts[s] for s in d_sports if day_k_counts.get(s, 0) > 0
                },
                "active_sport_keys": d_sport_keys,
                "kalshi_sport_keys": d_kalshi_keys,
                "est_credits": d_credits,
                "waves": filtered_waves,
                "games": filtered_games,
            }
        )

    alert_prefs = db.get_alert_preferences()
    return {
        "schedule": raw_sched,
        "filtered_days": filtered_days,
        "sched_sport": active_sport,
        "sched_kalshi_only": kalshi_only,
        "sched_day": active_day,
        "sched_filters_active": bool(active_sport or kalshi_only or active_day),
        "sched_sport_options": [label for _, label in ALL_SPORTS],
        "watcher_gate": watcher_controller.get_window_gate_config(),
        "watcher_enabled": watcher_controller.enabled,
        "schedule_alert_prefs": {
            "alerts_enabled": alert_manager.enabled,
            "category_enabled": alert_manager.category_enabled(
                "schedule", prefs=alert_prefs
            ),
            "daily_summary_time": alert_manager.get_daily_summary_time(
                prefs=alert_prefs
            ),
            "tipoff_lead_mins": alert_manager.get_tipoff_lead_mins(prefs=alert_prefs),
            "tipoff_kalshi_only": alert_manager.get_tipoff_kalshi_only(
                prefs=alert_prefs
            ),
        },
        "oob_scan_hints": _sport_scan_hints_context(),
    }


def _format_local_ts(raw: str | None, tz_name: str | None = None) -> str:
    return time_utils.format_display_short_ts(raw, tz_name=tz_name)


def _strategy_display_label(strategy_key: str, order_style: str) -> str:
    if strategy_key == "maker_1c_2pct":
        return "Maker (-1¢)"
    if strategy_key == "taker_3pct":
        return "Taker"
    if strategy_key == db.MM_STRATEGY_NAME:
        return "Two-Sided MM"
    if strategy_key in STRATEGIES:
        return STRATEGIES[strategy_key].label
    return order_style.capitalize() if order_style else strategy_key


def _history_context(
    *,
    sport: str = "",
    market_type: str = "",
    strategy: str = "",
    status: str = "",
    source: str = "",
    section: str = "overview",
    date_range: str = "all",
    history_mode: str = "",
    flash: str | None = None,
    flash_ok: bool = True,
) -> dict[str, Any]:
    active_trading_mode = kalshi_mod.TRADING_MODE
    eff_mode = (
        history_mode.strip().lower()
        if history_mode and history_mode.strip().lower() in VALID_HISTORY_MODES
        else active_trading_mode
    )
    eff_section = (
        section.strip().lower()
        if section and section.strip().lower() in VALID_HISTORY_SECTIONS
        else "overview"
    )
    eff_range = (
        date_range.strip().lower()
        if date_range and date_range.strip().lower() in VALID_DATE_RANGES
        else "all"
    )
    analytics_data = db.get_performance_analytics(eff_mode, date_range=eff_range)
    proof = analytics.get_proof_diagnostics(
        eff_mode,
        date_range=eff_range,
        kelly_fraction=float(kalshi_mod.KELLY_FRACTION),
    )
    equity_svg = analytics.render_equity_svg(
        proof["equity_series"] or analytics_data["equity_curve"]
    )
    drawdown_svg = analytics.render_drawdown_svg(proof["equity_series"])
    rolling_clv_svg = analytics.render_rolling_clv_svg(proof["rolling_clv_series"])
    calibration_svg = analytics.render_calibration_svg(proof["calibration_buckets"])
    monthly_bars_svg = analytics.render_monthly_bars_svg(proof["monthly_ledger"])
    trades = db.get_trade_history(
        eff_mode,
        sport=sport,
        market_type=market_type,
        strategy=strategy,
        status=status,
        source=source,
        date_range=eff_range,
    )
    tz_name = time_utils.get_display_timezone_name()
    for t in trades:
        t["kalshi_url"] = build_kalshi_market_url(t["ticker"])
        t["strategy_label"] = _strategy_display_label(t["strategy"], t["order_style"])
        t["placed_display"] = _format_local_ts(t.get("created_at"), tz_name=tz_name)
        t["commence_display"] = _format_local_ts(t.get("commence_time"), tz_name=tz_name)
        t["settled_display"] = _format_local_ts(t.get("settled_at"), tz_name=tz_name)

    source_options = ["sharp", "consensus"]
    for g in analytics_data.get("by_source", []):
        lbl = str(g.get("label") or "").strip()
        if lbl and lbl not in ("sharp", "consensus", "Unknown") and lbl not in source_options:
            source_options.append(lbl)

    strategy_history = options.group_history_into_strategies(trades)

    return {
        "mode": eff_mode.upper(),
        "history_mode": eff_mode,
        "active_trading_mode": active_trading_mode,
        "section": eff_section,
        "date_range": eff_range,
        "analytics": analytics_data,
        "proof": proof,
        "equity_svg": equity_svg,
        "drawdown_svg": drawdown_svg,
        "rolling_clv_svg": rolling_clv_svg,
        "calibration_svg": calibration_svg,
        "monthly_bars_svg": monthly_bars_svg,
        "trades": trades,
        "standalone_trades": strategy_history["standalone_trades"],
        "by_options_strategy": strategy_history["by_options_strategy"],
        "strategy_journal": strategy_history["strategy_journal"],
        "filters": {
            "sport": sport,
            "market_type": market_type,
            "strategy": strategy,
            "status": status,
            "source": source,
        },
        "sport_options": [label for _, label in ALL_SPORTS],
        "market_options": ALL_MARKETS,
        "strategy_options": [*list(STRATEGIES.keys()), db.MM_STRATEGY_NAME],
        "source_options": source_options,
        "flash": flash,
        "flash_ok": flash_ok,
    }


def _tab_context(
    tab: str,
    sort_by: str = "date_edge",
    edge_view: str = "open",
    lead_mode: str = "directional",
    pair_view: str = "open",
    pair_filter: str = "all",
    pair_max_hours: str = "",
    pair_sport: str = "",
    pair_sort: str = "ev",
    pair_min_volume: str = "",
    pair_max_spread: str = "",
    sched_sport: str = "",
    sched_kalshi_only: str = "",
    sched_day: str = "",
) -> dict[str, Any]:
    active_tab = tab if tab in VALID_TABS else "leads"
    active_sort = sort_by if sort_by in VALID_SORTS else "date_edge"
    active_edge_view = edge_view if edge_view in VALID_EDGE_VIEWS else "open"
    active_lead_mode = lead_mode if lead_mode in VALID_LEAD_MODES else "directional"
    active_pair_view = pair_view if pair_view in VALID_PAIR_VIEWS else "open"
    active_pair_filter = pair_filter if pair_filter in VALID_PAIR_FILTERS else "all"
    max_hours_str, _ = _parse_pair_max_hours(pair_max_hours)
    min_vol_str, _ = _parse_pair_min_volume(pair_min_volume)
    max_spread_str, _ = _parse_pair_max_spread(pair_max_spread)
    active_pair_sport = _normalize_pair_sport(pair_sport)
    active_pair_sort = pair_sort if pair_sort in VALID_PAIR_SORTS else "ev"
    ctx: dict[str, Any] = {
        "active_tab": active_tab,
        "sort_by": active_sort,
        "edge_view": active_edge_view,
        "lead_mode": active_lead_mode,
        "pair_view": active_pair_view,
        "pair_filter": active_pair_filter,
        "pair_max_hours": max_hours_str,
        "pair_min_volume": min_vol_str,
        "pair_max_spread": max_spread_str,
        "pair_sport": active_pair_sport,
        "pair_sort": active_pair_sort,
        "pair_sport_options": [label for _, label in ALL_SPORTS],
        "pair_filters_active": bool(
            active_pair_filter != "all"
            or max_hours_str
            or active_pair_sport
            or min_vol_str
            or max_spread_str
        ),
        "dismissed_count": db.count_active_dismissed_edges(),
        "pairs_dismissed_count": db.count_active_dismissed_pairs(),
        "pairs_open_count": len(db.get_open_pairs(status="open")),
        "pairs_total_count": 0,
        "pairs_shown_count": 0,
        "max_order": f"{kalshi_mod.MAX_ORDER_DOLLARS:.2f}",
        "strategies": STRATEGIES,
        "edges": [],
        "pairs": [],
        "positions": [],
        "strategy_positions": [],
        "orders": [],
        "strategy_orders": [],
    }
    if active_tab == "leads":
        if active_lead_mode == "pairs":
            ctx.update(
                _pairs_context(
                    pair_view=active_pair_view,
                    pair_filter=active_pair_filter,
                    pair_max_hours=max_hours_str,
                    pair_sport=active_pair_sport,
                    pair_sort=active_pair_sort,
                    pair_min_volume=min_vol_str,
                    pair_max_spread=max_spread_str,
                )
            )
        else:
            ctx["edges"] = _format_edges(
                db.get_open_edges(status=active_edge_view), sort_by=active_sort
            )
    elif active_tab == "schedule":
        ctx.update(
            _schedule_context(
                sched_sport=sched_sport,
                sched_kalshi_only=sched_kalshi_only,
                sched_day=sched_day,
            )
        )
    elif active_tab == "positions":
        ctx.update(_positions_context())
    elif active_tab == "orders":
        ctx.update(_orders_context())
    elif active_tab == "history":
        ctx.update(_history_context())
    return ctx


def _kpi_context() -> dict[str, Any]:
    spend, verified = kalshi_client.get_daily_spend_status()
    bal = kalshi_client.get_balance()
    daily_cap = kalshi_client.get_effective_daily_spend_cap(balance=bal)
    return {
        "balance": bal,
        "daily_spend": float(spend),
        "daily_spend_verified": verified,
        "max_daily_spend": float(daily_cap),
        "max_daily_spend_pct": float(kalshi_mod.MAX_DAILY_SPEND_PCT),
    }


@app.get("/healthz")
def healthz():
    return JSONResponse({"ok": True})


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = Query("")):
    safe_next = sanitize_next_path(next)
    settings = get_auth_settings()
    if settings.mode != "password":
        return RedirectResponse(safe_next or "/", status_code=303)
    session_data = verify_payload(
        request.cookies.get(SESSION_COOKIE_NAME, ""), settings.secret_key
    )
    if session_data and session_data.get("sub") == "owner":
        return RedirectResponse(safe_next or "/", status_code=303)
    return templates.TemplateResponse(
        request,
        "login.html",
        {
            "csrf_token": getattr(request.state, "csrf_token", ""),
            "next_url": safe_next,
            "error": None,
        },
    )


@app.post("/login", response_class=HTMLResponse)
def login_submit(
    request: Request,
    password: str = Form(""),
    csrf_token: str = Form(""),
    next: str = Form(""),
):
    safe_next = sanitize_next_path(next)
    settings = get_auth_settings()
    if settings.mode != "password":
        return RedirectResponse(safe_next or "/", status_code=303)

    expected_csrf = getattr(request.state, "csrf_token", "")
    has_valid_cookie = getattr(request.state, "has_valid_csrf_cookie", False)
    submitted_csrf = request.headers.get("X-CSRF-Token") or csrf_token
    if (
        not has_valid_cookie
        or not expected_csrf
        or not submitted_csrf
        or not hmac.compare_digest(submitted_csrf, expected_csrf)
    ):
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "csrf_token": expected_csrf,
                "next_url": safe_next,
                "error": "Invalid security token. Please refresh and try again.",
            },
            status_code=403,
        )

    client_ip = get_client_ip(request)
    display_ip = get_effective_client_ip(request)
    if login_rate_limiter.is_limited(client_ip):
        try:
            alert_manager.notify_security_event(
                "login_lockout",
                "Login Rate Limit Triggered",
                f"IP {display_ip} locked out after repeated failed logins.",
                priority="urgent",
                dedup_key=f"sec:lockout:{display_ip}",
                cooldown_minutes=15,
                metadata={"ip": display_ip},
            )
        except Exception:
            pass
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "csrf_token": expected_csrf,
                "next_url": safe_next,
                "error": "Too many failed login attempts. Try again later.",
            },
            status_code=429,
        )

    if not verify_password(password, settings.password_hash):
        login_rate_limiter.record_failure(client_ip)
        fails = login_rate_limiter.failure_count(client_ip)
        if fails >= alert_manager.get_login_failure_threshold():
            try:
                alert_manager.notify_security_event(
                    "login_failures",
                    f"Repeated Failed Logins ({fails}x)",
                    f"{fails} failed login attempts from {display_ip}.",
                    priority="high",
                    dedup_key=f"sec:failures:{display_ip}",
                    cooldown_minutes=15,
                    metadata={"ip": display_ip, "failures": fails},
                )
            except Exception:
                pass
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "csrf_token": expected_csrf,
                "next_url": safe_next,
                "error": "Invalid password.",
            },
            status_code=401,
        )

    login_rate_limiter.reset(client_ip)
    try:
        if db.record_known_login_ip(display_ip):
            alert_manager.notify_security_event(
                "new_ip_login",
                "New IP Login Detected",
                f"Admin login succeeded from unrecognized IP {display_ip}.",
                priority="high",
                dedup_key=f"sec:new_ip:{display_ip}",
                cooldown_minutes=60,
                metadata={"ip": display_ip},
            )
    except Exception:
        pass
    session_token = create_session_token(settings)
    resp = RedirectResponse(safe_next or "/", status_code=303)
    resp.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=session_token,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        max_age=settings.session_ttl,
    )
    resp.delete_cookie(CSRF_COOKIE_NAME)
    return resp


@app.post("/logout")
def logout(request: Request):
    if request.headers.get("HX-Request") == "true":
        resp: Response = Response(status_code=200, headers={"HX-Redirect": "/login"})
    else:
        resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(SESSION_COOKIE_NAME)
    resp.delete_cookie(CSRF_COOKIE_NAME)
    return resp


@app.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    tab: str = Query("leads"),
    sort: str = Query("date_edge"),
    edge_view: str = Query("open"),
    lead_mode: str = Query("directional"),
    pair_view: str = Query("open"),
    pair_filter: str = Query("all"),
    pair_max_hours: str = Query(""),
    pair_sport: str = Query(""),
    pair_sort: str = Query("ev"),
    pair_min_volume: str = Query(""),
    pair_max_spread: str = Query(""),
    sched_sport: str = Query(""),
    sched_kalshi_only: str = Query(""),
    sched_day: str = Query(""),
):
    active_tab = tab if tab in VALID_TABS else "leads"
    ctx = _tab_context(
        active_tab,
        sort_by=sort,
        edge_view=edge_view,
        lead_mode=lead_mode,
        pair_view=pair_view,
        pair_filter=pair_filter,
        pair_max_hours=pair_max_hours,
        pair_sport=pair_sport,
        pair_sort=pair_sort,
        pair_min_volume=pair_min_volume,
        pair_max_spread=pair_max_spread,
        sched_sport=sched_sport,
        sched_kalshi_only=sched_kalshi_only,
        sched_day=sched_day,
    )
    ctx.update(
        {
            "mode": kalshi_mod.TRADING_MODE.upper(),
            "quota": quota_manager.status(),
            "watcher": watcher_controller.status(),
            "auto_trade": auto_trader.status(),
            "alerts": alert_manager.status(),
            "all_sports": ALL_SPORTS,
            "all_markets": ALL_MARKETS,
            "selected_sports": set(DEFAULT_SPORTS),
            "selected_markets": set(ALL_MARKETS),
            "sport_scan_hints": _sport_scan_hints_context(),
            "csrf_token": getattr(request.state, "csrf_token", ""),
            "auth_mode": getattr(request.state, "auth_mode", ""),
            **_settings_badge_context(),
            **_kpi_context(),
        }
    )
    return templates.TemplateResponse(request, "index.html", ctx)


@app.get("/views/{tab}", response_class=HTMLResponse)
def view_tab(
    request: Request,
    tab: str,
    sort: str = Query("date_edge"),
    edge_view: str = Query("open"),
    lead_mode: str = Query("directional"),
    pair_view: str = Query("open"),
    pair_filter: str = Query("all"),
    pair_max_hours: str = Query(""),
    pair_sport: str = Query(""),
    pair_sort: str = Query("ev"),
    pair_min_volume: str = Query(""),
    pair_max_spread: str = Query(""),
    sched_sport: str = Query(""),
    sched_kalshi_only: str = Query(""),
    sched_day: str = Query(""),
):
    return templates.TemplateResponse(
        request,
        "partials/view_panel.html",
        _tab_context(
            tab,
            sort_by=sort,
            edge_view=edge_view,
            lead_mode=lead_mode,
            pair_view=pair_view,
            pair_filter=pair_filter,
            pair_max_hours=pair_max_hours,
            pair_sport=pair_sport,
            pair_sort=pair_sort,
            pair_min_volume=pair_min_volume,
            pair_max_spread=pair_max_spread,
            sched_sport=sched_sport,
            sched_kalshi_only=sched_kalshi_only,
            sched_day=sched_day,
        ),
    )


@app.get("/edges", response_class=HTMLResponse)
def edges_partial(
    request: Request,
    sort: str = Query("date_edge"),
    edge_view: str = Query("open"),
):
    active_sort = sort if sort in VALID_SORTS else "date_edge"
    active_edge_view = edge_view if edge_view in VALID_EDGE_VIEWS else "open"
    return templates.TemplateResponse(
        request,
        "partials/edges.html",
        {
            "edges": _format_edges(
                db.get_open_edges(status=active_edge_view), sort_by=active_sort
            ),
            "sort_by": active_sort,
            "edge_view": active_edge_view,
            "dismissed_count": db.count_active_dismissed_edges(),
            "max_order": f"{kalshi_mod.MAX_ORDER_DOLLARS:.2f}",
            "strategies": STRATEGIES,
        },
    )


@app.get("/edges/live")
def edges_live(edge_view: str = Query("open")):
    active_edge_view = edge_view if edge_view in VALID_EDGE_VIEWS else "open"
    edges = _format_edges(db.get_open_edges(status=active_edge_view))
    edge_map: dict[str, dict[str, Any]] = {}
    for e in edges:
        edge_map[str(e["card_dom_id"])] = _edge_live_payload(e)
    return JSONResponse(
        {
            "edge_view": active_edge_view,
            "dismissed_count": db.count_active_dismissed_edges(),
            "edges": edge_map,
        }
    )


@app.post("/scan", response_class=HTMLResponse)
def run_scan(
    request: Request,
    sports: list[str] = Form(default=DEFAULT_SPORTS),
    markets: list[str] = Form(default=ALL_MARKETS),
    min_edge_pct: float = Form(2.0),
    sort: str = Form("date_edge"),
    force: bool = Form(False),
):
    active_sort = sort if sort in VALID_SORTS else "date_edge"
    report = scan_edges_with_report(
        sports=sports,
        market_types=markets,
        min_edge=min_edge_pct / 100.0,
        force=force,
        respect_quota=True,
    )
    expired_count = db.upsert_edges(
        report.opportunities,
        scanned_sports=report.scanned_sports,
        scanned_market_types=markets,
    )

    summary_parts = [
        f"Scanned {len(report.scanned_sports)} sport(s) ({report.credits_used} cr), "
        f"+{len(report.opportunities)} edge(s)"
    ]
    if expired_count:
        summary_parts.append(f"{expired_count} expired")
    if report.skipped_sports:
        skipped_txt = ", ".join(
            f"{k.split('_')[-1].upper()}: {v}"
            for k, v in report.skipped_sports.items()
        )
        summary_parts.append(f"Skipped [{skipped_txt}]")

    return templates.TemplateResponse(
        request,
        "partials/view_panel.html",
        {
            "active_tab": "leads",
            "lead_mode": "directional",
            "pair_view": "open",
            "pair_filter": "all",
            "pair_max_hours": "",
            "pair_sport": "",
            "pair_sort": "ev",
            "pair_sport_options": [label for _, label in ALL_SPORTS],
            "pair_filters_active": False,
            "pairs_total_count": 0,
            "pairs_shown_count": 0,
            "edges": _format_edges(
                db.get_open_edges(status="open"), sort_by=active_sort
            ),
            "pairs": [],
            "sort_by": active_sort,
            "edge_view": "open",
            "dismissed_count": db.count_active_dismissed_edges(),
            "pairs_dismissed_count": db.count_active_dismissed_pairs(),
            "pairs_open_count": len(db.get_open_pairs(status="open")),
            "max_order": f"{kalshi_mod.MAX_ORDER_DOLLARS:.2f}",
            "strategies": STRATEGIES,
            "positions": [],
            "orders": [],
            "scan_summary": " · ".join(summary_parts),
            "oob_quota": quota_manager.status(),
            "oob_scan_hints": _sport_scan_hints_context(),
        },
    )


@app.get("/schedule", response_class=HTMLResponse)
def schedule_partial(
    request: Request,
    sched_sport: str = Query(""),
    sched_kalshi_only: str = Query(""),
    sched_day: str = Query(""),
):
    return templates.TemplateResponse(
        request,
        "partials/schedule.html",
        _schedule_context(
            sched_sport=sched_sport,
            sched_kalshi_only=sched_kalshi_only,
            sched_day=sched_day,
        ),
    )


@app.post("/schedule/refresh", response_class=HTMLResponse)
def schedule_refresh(
    request: Request,
    sched_sport: str = Form(""),
    sched_kalshi_only: str = Form(""),
    sched_day: str = Form(""),
):
    return templates.TemplateResponse(
        request,
        "partials/schedule.html",
        _schedule_context(
            sched_sport=sched_sport,
            sched_kalshi_only=sched_kalshi_only,
            sched_day=sched_day,
            force_refresh=True,
            force_enabled=True,
        ),
    )


@app.post("/watcher/toggle", response_class=HTMLResponse)
def toggle_watcher(request: Request):
    watcher_controller.toggle()
    return templates.TemplateResponse(
        request,
        "partials/watcher_toggle.html",
        {"watcher": watcher_controller.status()},
    )


@app.post("/auto-trade/toggle", response_class=HTMLResponse)
def toggle_auto_trade(request: Request):
    auto_trader.toggle()
    return templates.TemplateResponse(
        request,
        "partials/auto_trade_toggle.html",
        {"auto_trade": auto_trader.status(), "oob": False},
    )


@app.get("/auto-trade/decisions", response_class=HTMLResponse)
def get_auto_trade_decisions(request: Request):
    return templates.TemplateResponse(
        request,
        "partials/auto_trade_decisions.html",
        {"auto_trade_decisions": auto_trader.get_recent_decisions()},
    )


@app.post("/auto-trade/decisions/clear", response_class=HTMLResponse)
def clear_auto_trade_decisions(request: Request):
    auto_trader.clear_decisions()
    return templates.TemplateResponse(
        request,
        "partials/auto_trade_decisions.html",
        {"auto_trade_decisions": []},
    )


@app.post("/edges/{ticker}/dismiss", response_class=HTMLResponse)
def dismiss_edge(
    request: Request,
    ticker: str,
    side: str = Form("YES"),
    edge_view: str = Form("open"),
):
    db.set_edge_status(ticker, "dismissed", side=side)
    return templates.TemplateResponse(
        request,
        "partials/dismissed_toggle.html",
        {
            "dismissed_count": db.count_active_dismissed_edges(),
            "edge_view": edge_view,
            "oob": True,
        },
    )


@app.post("/edges/{ticker}/restore", response_class=HTMLResponse)
def restore_edge(
    request: Request,
    ticker: str,
    side: str = Form("YES"),
    edge_view: str = Form("dismissed"),
):
    db.set_edge_status(ticker, "open", side=side)
    return templates.TemplateResponse(
        request,
        "partials/dismissed_toggle.html",
        {
            "dismissed_count": db.count_active_dismissed_edges(),
            "edge_view": edge_view,
            "oob": True,
        },
    )


@app.post("/edges/{ticker}/bet", response_class=HTMLResponse)
def place_bet(
    request: Request,
    ticker: str,
    stake: float = Form(...),
    strategy_name: str = Form("maker_1c_2pct"),
    side: str = Form("YES"),
):
    try:
        res = kalshi_client.place_guarded_order(
            ticker=ticker,
            max_cost=Decimal(str(stake)),
            strategy_name=strategy_name,
            side=side,
        )
    except Exception:
        logger.exception("Unexpected error placing bet for %s (%s)", ticker, side)
        return templates.TemplateResponse(
            request,
            "partials/bet_result.html",
            {
                "status": "error",
                "error": "Internal error placing order; check server logs.",
            },
        )
    if not res["ok"]:
        return templates.TemplateResponse(
            request,
            "partials/bet_result.html",
            {
                "status": "blocked",
                "error": res["error"],
            },
        )
    return templates.TemplateResponse(
        request,
        "partials/bet_result.html",
        {
            "status": "ok",
            "mode": res["mode"],
            "side": res.get("side", side.upper()),
            "style": res["style"],
            "contracts": res["contracts"],
            "ticker": ticker,
            "price": res["price"],
            "cost": res["cost"],
            "order_id": res["order_id"],
        },
        headers={"HX-Trigger": "statsUpdated"},
    )


@app.get("/pairs", response_class=HTMLResponse)
def pairs_partial(
    request: Request,
    pair_view: str = Query("open"),
    pair_filter: str = Query("all"),
    pair_max_hours: str = Query(""),
    pair_sport: str = Query(""),
    pair_sort: str = Query("ev"),
    pair_min_volume: str = Query(""),
    pair_max_spread: str = Query(""),
):
    ctx = _pairs_context(
        pair_view=pair_view,
        pair_filter=pair_filter,
        pair_max_hours=pair_max_hours,
        pair_sport=pair_sport,
        pair_sort=pair_sort,
        pair_min_volume=pair_min_volume,
        pair_max_spread=pair_max_spread,
    )
    ctx.update(
        {
            "strategies": STRATEGIES,
            "oob_pairs_toggle": False,
            "oob_pairs_count": True,
        }
    )
    return templates.TemplateResponse(
        request,
        "partials/pairs.html",
        ctx,
    )


@app.post("/pairs/scan", response_class=HTMLResponse)
def run_pairs_scan(
    request: Request,
    sports: list[str] = Form(default=DEFAULT_SPORTS),
    min_ev_pct: float = Form(0.0),
    render_panel: bool = Form(False),
    pair_filter: str = Form("all"),
    pair_max_hours: str = Form(""),
    pair_sport: str = Form(""),
    pair_sort: str = Form("ev"),
    pair_min_volume: str = Form(""),
    pair_max_spread: str = Form(""),
):
    report = pairs.scan_kalshi_pairs(
        sports=sports,
        min_ev=min_ev_pct / 100.0,
    )
    expired_count = db.upsert_pair_opportunities(
        report.opportunities,
        scanned_sports=report.scanned_sports,
    )
    summary_parts = [
        f"Scanned {len(report.scanned_sports)} sport(s) "
        f"(0 Odds cr · {report.markets_inspected} Kalshi mkts), "
        f"+{len(report.opportunities)} pair(s)"
    ]
    if expired_count:
        summary_parts.append(f"{expired_count} expired")
    if report.skipped_sports:
        skipped_txt = ", ".join(
            f"{k.split('_')[-1].upper()}: {v}"
            for k, v in report.skipped_sports.items()
        )
        summary_parts.append(f"Skipped [{skipped_txt}]")
    pair_scan_summary = " · ".join(summary_parts)

    pair_ctx = _pairs_context(
        pair_view="open",
        pair_filter=pair_filter,
        pair_max_hours=pair_max_hours,
        pair_sport=pair_sport,
        pair_sort=pair_sort,
        pair_min_volume=pair_min_volume,
        pair_max_spread=pair_max_spread,
    )
    if render_panel:
        return templates.TemplateResponse(
            request,
            "partials/view_panel.html",
            {
                "active_tab": "leads",
                "lead_mode": "pairs",
                "sort_by": "date_edge",
                "edge_view": "open",
                "dismissed_count": db.count_active_dismissed_edges(),
                "max_order": f"{kalshi_mod.MAX_ORDER_DOLLARS:.2f}",
                "strategies": STRATEGIES,
                "edges": [],
                "positions": [],
                "orders": [],
                "pair_scan_summary": pair_scan_summary,
                **pair_ctx,
            },
        )
    return templates.TemplateResponse(
        request,
        "partials/pairs.html",
        {
            **pair_ctx,
            "strategies": STRATEGIES,
            "pair_scan_summary": pair_scan_summary,
            "oob_pairs_toggle": True,
            "oob_pairs_count": True,
        },
    )


@app.post("/pairs/{pair_key}/leg/{leg_num}/bet", response_class=HTMLResponse)
def place_pair_leg_bet(
    request: Request,
    pair_key: str,
    leg_num: int,
    contracts: float | None = Form(None),
    stake: float | None = Form(None),
    strategy_name: str = Form("maker_1c_2pct"),
):
    try:
        qty_dec = Decimal(str(contracts)) if contracts is not None else None
        stake_dec = Decimal(str(stake)) if stake is not None else None
        res = kalshi_client.place_pair_leg_order(
            pair_key=pair_key,
            leg_num=leg_num,
            max_cost=stake_dec,
            strategy_name=strategy_name,
            contracts=qty_dec,
        )
    except Exception:
        logger.exception("Unexpected error placing pair leg %s for %s", leg_num, pair_key)
        return templates.TemplateResponse(
            request,
            "partials/bet_result.html",
            {
                "status": "error",
                "error": "Internal error placing pair leg order; check server logs.",
            },
        )
    if not res["ok"]:
        return templates.TemplateResponse(
            request,
            "partials/bet_result.html",
            {
                "status": "blocked",
                "error": res["error"],
            },
        )
    extra_note = (
        f"Leg {leg_num} · Both legs placed"
        if res.get("both_legs_placed")
        else f"Leg {leg_num} · Match Leg {res.get('other_leg_num')} qty: {res.get('matched_contracts')}x"
    )
    return templates.TemplateResponse(
        request,
        "partials/bet_result.html",
        {
            "status": "ok",
            "mode": res["mode"],
            "side": res["side"],
            "style": res["style"],
            "contracts": res["contracts"],
            "ticker": res.get("ticker", ""),
            "price": res["price"],
            "cost": res["cost"],
            "order_id": res["order_id"],
            "extra_note": extra_note,
        },
        headers={"HX-Trigger": "statsUpdated"},
    )


@app.post("/pairs/{pair_key}/dismiss", response_class=HTMLResponse)
def dismiss_pair(
    request: Request,
    pair_key: str,
    pair_view: str = Form("open"),
):
    db.set_pair_status(pair_key, "dismissed")
    return templates.TemplateResponse(
        request,
        "partials/pairs_dismissed_toggle.html",
        {
            "pairs_dismissed_count": db.count_active_dismissed_pairs(),
            "pair_view": pair_view if pair_view in VALID_PAIR_VIEWS else "open",
            "oob": True,
        },
    )


@app.post("/pairs/{pair_key}/restore", response_class=HTMLResponse)
def restore_pair(
    request: Request,
    pair_key: str,
    pair_view: str = Form("dismissed"),
):
    db.set_pair_status(pair_key, "open")
    return templates.TemplateResponse(
        request,
        "partials/pairs_dismissed_toggle.html",
        {
            "pairs_dismissed_count": db.count_active_dismissed_pairs(),
            "pair_view": pair_view if pair_view in VALID_PAIR_VIEWS else "dismissed",
            "oob": True,
        },
    )


def _positions_context(
    *,
    flash: str | None = None,
    flash_ok: bool = True,
) -> dict[str, Any]:
    is_paper = kalshi_mod.TRADING_MODE == "paper"
    positions = kalshi_client.list_active_positions()
    live_score_manager.attach_live_scores(positions)
    try:
        resting = kalshi_client.list_resting_orders()
    except Exception:
        resting = []
    strategy_positions = options.group_positions_into_strategies(
        positions, resting_orders=resting
    )
    ctx: dict[str, Any] = {
        "positions": positions,
        "strategy_positions": strategy_positions,
        "is_paper": is_paper,
        "paper_stats": db.get_paper_stats() if is_paper else None,
        "auto_scalp_enabled": bool(kalshi_mod.AUTO_SCALP_ENABLED),
        "scalp_min_profit_cents": int(kalshi_mod.SCALP_MIN_PROFIT_CENTS),
        "scalp_cancel_before_start_mins": int(
            kalshi_mod.SCALP_CANCEL_BEFORE_START_MINS
        ),
    }
    if flash is not None:
        ctx["flash"] = flash
        ctx["flash_ok"] = flash_ok
    return ctx


@app.get("/positions", response_class=HTMLResponse)
def positions_partial(request: Request):
    return templates.TemplateResponse(
        request,
        "partials/positions.html",
        _positions_context(),
    )


@app.get("/positions/live")
def positions_live():
    positions = kalshi_client.list_active_positions()
    live_score_manager.attach_live_scores(positions)
    try:
        resting = kalshi_client.list_resting_orders()
    except Exception:
        resting = []
    strategy_positions = options.group_positions_into_strategies(
        positions, resting_orders=resting
    )
    pos_map: dict[str, dict[str, Any]] = {}
    for p in positions:
        key = f"{p['ticker']}:{p['side']}"
        pos_map[key] = {
            "contracts": str(p.get("contracts") or ""),
            "avg_price": str(p.get("avg_price") or ""),
            "value": str(p.get("value") or ""),
            "pnl": str(p.get("pnl") or ""),
            "pnl_positive": bool(p.get("pnl_positive", True)),
            "bid_cents": str(p.get("bid_cents") or "—"),
            "ask_cents": str(p.get("ask_cents") or "—"),
            "suggested_exit": str(p.get("suggested_exit") or ""),
            "scalp_price": str(p.get("scalp_price") or ""),
            "scalp_cents": int(p.get("scalp_cents") or 0),
            "scalp_profit_cents": int(p.get("scalp_profit_cents") or 0),
            "scalp_net_profit": str(p.get("scalp_net_profit") or "+0.00"),
            "scalp_net_positive": bool(p.get("scalp_net_positive", True)),
            "scalp_roi_pct": float(p.get("scalp_roi_pct") or 0.0),
            "scalp_total_fee": str(p.get("scalp_total_fee") or "0.00"),
            "scalp_eligible": bool(p.get("scalp_eligible", False)),
            "resting_exit_qty": str(p.get("resting_exit_qty") or ""),
            "resting_exit_price": str(p.get("resting_exit_price") or ""),
            "commence_display": str(p.get("commence_display") or ""),
            "live_score": p.get("live_score"),
        }
    strat_map: dict[str, dict[str, Any]] = {}
    for sp in strategy_positions:
        strat_map[str(sp["strategy_key"])] = {
            "matched_qty": str(sp["matched_qty"]),
            "value": str(sp["value"]),
            "pnl": str(sp["pnl"]),
            "pnl_positive": bool(sp["pnl_positive"]),
            "delta": float(sp["delta"]),
            "gamma": float(sp["gamma"]),
            "lockup_display": str(sp["lockup_display"]),
            "commence_display": str(sp.get("commence_display") or ""),
            "live_score": sp.get("live_score"),
        }
    return JSONResponse({"positions": pos_map, "strategies": strat_map})


@app.post("/paper/sync", response_class=HTMLResponse)
def sync_paper_positions(request: Request):
    if kalshi_mod.TRADING_MODE != "paper":
        return templates.TemplateResponse(
            request,
            "partials/positions.html",
            _positions_context(
                flash="Paper sync is only available in PAPER mode.",
                flash_ok=False,
            ),
        )
    res = paper.settle_paper_markets()
    msg = (
        f"Synced {res['checked']} market(s): {res['filled']} filled, "
        f"{res['settled']} settled, {res['canceled']} canceled"
    )
    return templates.TemplateResponse(
        request,
        "partials/positions.html",
        _positions_context(flash=msg, flash_ok=True),
        headers={"HX-Trigger": "statsUpdated"},
    )


@app.post("/positions/strategy/close", response_class=HTMLResponse)
def close_strategy_route(
    request: Request,
    tickers: list[str] = Form(...),
    sides: list[str] = Form(...),
    contracts: list[float] = Form(...),
    prices: list[float] = Form(...),
    post_only: bool = Form(False),
):
    if not (len(tickers) == len(sides) == len(contracts) == len(prices)) or not tickers:
        return templates.TemplateResponse(
            request,
            "partials/positions.html",
            _positions_context(
                flash="Strategy close failed: mismatched leg parameters.",
                flash_ok=False,
            ),
        )

    ok_msgs: list[str] = []
    err_msgs: list[str] = []
    for t, s, qty, prc in zip(tickers, sides, contracts, prices, strict=True):
        try:
            res = kalshi_client.close_position(t, s, qty, prc, post_only=post_only)
        except Exception:
            logger.exception("Unexpected error closing strategy leg %s", t)
            res = {"ok": False, "error": "Internal error closing leg"}
        if res.get("ok"):
            ok_msgs.append(f"{res['contracts']}x {s} {t} @ ${res['price']}")
        else:
            err_msgs.append(f"{t}: {res.get('error', 'failed')}")

    if ok_msgs and not err_msgs:
        msg = f"Closed strategy legs: {'; '.join(ok_msgs)}"
        flash_ok = True
    elif ok_msgs and err_msgs:
        msg = f"Partial strategy close — OK: {'; '.join(ok_msgs)} | Failed: {'; '.join(err_msgs)}"
        flash_ok = False
    else:
        msg = f"Strategy close failed: {'; '.join(err_msgs)}"
        flash_ok = False

    return templates.TemplateResponse(
        request,
        "partials/positions.html",
        _positions_context(flash=msg, flash_ok=flash_ok),
        headers={"HX-Trigger": "statsUpdated"},
    )


@app.post("/positions/{ticker}/close", response_class=HTMLResponse)
def close_position_route(
    request: Request,
    ticker: str,
    side: str = Form("YES"),
    contracts: float = Form(...),
    price: float = Form(...),
    post_only: bool = Form(False),
):
    try:
        res = kalshi_client.close_position(
            ticker,
            side,
            contracts,
            price,
            post_only=post_only,
        )
    except Exception:
        logger.exception("Unexpected error closing position for %s", ticker)
        res = {
            "ok": False,
            "error": "Internal error closing position; check server logs.",
        }

    if res["ok"]:
        if res.get("post_only"):
            msg = (
                f"Listed maker exit: SELL {res['contracts']}x {side} {ticker} "
                f"@ ${res['price']} (post-only, fee ${res.get('fee', '0.00')}) — ID: {res['order_id']}"
            )
        else:
            msg = (
                f"Posted exit: SELL {res['contracts']}x {side} {ticker} "
                f"@ ${res['price']} — ID: {res['order_id']}"
            )
    else:
        msg = f"Close failed: {res['error']}"

    return templates.TemplateResponse(
        request,
        "partials/positions.html",
        _positions_context(flash=msg, flash_ok=bool(res["ok"])),
        headers={"HX-Trigger": "statsUpdated"},
    )


def _orders_context(
    *,
    flash: str | None = None,
    flash_ok: bool = True,
) -> dict[str, Any]:
    orders = kalshi_client.list_resting_orders()
    live_score_manager.attach_live_scores(orders)
    strategy_orders = options.group_resting_orders_into_strategies(orders)
    ctx: dict[str, Any] = {
        "orders": orders,
        "strategy_orders": strategy_orders,
    }
    if flash is not None:
        ctx["flash"] = flash
        ctx["flash_ok"] = flash_ok
    return ctx


@app.get("/orders", response_class=HTMLResponse)
def orders_partial(request: Request):
    return templates.TemplateResponse(
        request,
        "partials/orders.html",
        _orders_context(),
    )


@app.post("/orders/strategy/cancel", response_class=HTMLResponse)
def cancel_strategy_orders_route(
    request: Request,
    order_ids: list[str] = Form(...),
    tickers: list[str] = Form(...),
):
    if not order_ids or len(order_ids) != len(tickers):
        return templates.TemplateResponse(
            request,
            "partials/orders.html",
            _orders_context(
                flash="Strategy cancel failed: mismatched order parameters.",
                flash_ok=False,
            ),
        )
    ok_ids: list[str] = []
    err_msgs: list[str] = []
    for oid, t in zip(order_ids, tickers, strict=True):
        res = kalshi_client.cancel_order(oid, t)
        if res.get("ok"):
            ok_ids.append(oid)
        else:
            err_msgs.append(f"{oid}: {res.get('error', 'failed')}")
    if ok_ids and not err_msgs:
        msg = f"Canceled strategy orders ({len(ok_ids)}): {', '.join(ok_ids)}"
        flash_ok = True
    elif ok_ids and err_msgs:
        msg = f"Partial cancel — OK: {', '.join(ok_ids)} | Failed: {'; '.join(err_msgs)}"
        flash_ok = False
    else:
        msg = f"Strategy cancel failed: {'; '.join(err_msgs)}"
        flash_ok = False
    return templates.TemplateResponse(
        request,
        "partials/orders.html",
        _orders_context(flash=msg, flash_ok=flash_ok),
        headers={"HX-Trigger": "statsUpdated"},
    )


@app.get("/orders/live")
def orders_live():
    orders = kalshi_client.list_resting_orders()
    live_score_manager.attach_live_scores(orders)
    strategy_orders = options.group_resting_orders_into_strategies(orders)
    order_map: dict[str, dict[str, Any]] = {}
    for o in orders:
        oid = str(o.get("id") or "")
        if not oid:
            continue
        order_map[oid] = {
            "price": str(o.get("price") or ""),
            "contracts": str(o.get("contracts") or ""),
            "cost": str(o.get("cost") or ""),
            "bid_cents": str(o.get("bid_cents") or "—"),
            "ask_cents": str(o.get("ask_cents") or "—"),
            "commence_display": str(o.get("commence_display") or ""),
            "live_score": o.get("live_score"),
        }
    strat_order_map: dict[str, dict[str, Any]] = {}
    for so in strategy_orders:
        strat_order_map[str(so["strategy_key"])] = {
            "commence_display": str(so.get("commence_display") or ""),
            "live_score": so.get("live_score"),
        }
    return JSONResponse({"orders": order_map, "strategies": strat_order_map})


@app.post("/orders/{order_id}/amend", response_class=HTMLResponse)
def amend_order_route(
    request: Request,
    order_id: str,
    ticker: str = Form(...),
    price: float = Form(...),
    contracts: float = Form(...),
    side: str = Form("bid"),
    client_order_id: str = Form(""),
    outcome_side: str = Form("YES"),
    action: str = Form("BUY"),
):
    res = kalshi_client.amend_order(
        order_id,
        ticker,
        price,
        contracts,
        side,
        client_order_id,
        outcome_side=outcome_side,
        action=action,
    )
    msg = (
        f"Amended {order_id} -> {res['contracts']}x @ ${res['price']}"
        if res["ok"]
        else f"Amend failed: {res['error']}"
    )
    return templates.TemplateResponse(
        request,
        "partials/orders.html",
        _orders_context(flash=msg, flash_ok=res["ok"]),
        headers={"HX-Trigger": "statsUpdated"},
    )


@app.post("/orders/{order_id}/cancel", response_class=HTMLResponse)
def cancel_order_route(
    request: Request,
    order_id: str,
    ticker: str = Form(...),
):
    res = kalshi_client.cancel_order(order_id, ticker)
    msg = f"Canceled {order_id}" if res["ok"] else f"Cancel failed: {res.get('error')}"
    return templates.TemplateResponse(
        request,
        "partials/orders.html",
        _orders_context(flash=msg, flash_ok=res["ok"]),
        headers={"HX-Trigger": "statsUpdated"},
    )


def _settings_badge_context(tz_name: str | None = None) -> dict[str, str]:
    active_tz = tz_name if tz_name is not None else time_utils.get_display_timezone_name()
    return {
        "display_timezone": active_tz,
        "display_timezone_abbr": time_utils.get_timezone_abbr(active_tz),
        "display_timezone_offset": time_utils.get_timezone_offset_label(active_tz),
    }


def _settings_modal_context(
    *,
    save_flash: str | None = None,
    save_ok: bool = True,
    oob_settings_badge: bool = False,
    oob_watcher_toggle: bool = False,
    oob_auto_trade_toggle: bool = False,
    submitted_tz: str | None = None,
    submitted_custom: str = "",
    submitted_gate_enabled: bool | None = None,
    submitted_max_hours: str | None = None,
    submitted_min_mins: str | None = None,
    submitted_auto_enabled: bool | None = None,
    submitted_auto_min_edge_pct: str | None = None,
    submitted_auto_style: str | None = None,
    submitted_auto_sizing: str | None = None,
    submitted_auto_fixed_stake: str | None = None,
    submitted_auto_max_lockup: str | None = None,
    submitted_auto_max_fair_age: str | None = None,
    submitted_auto_max_daily: str | None = None,
) -> dict[str, Any]:
    active_tz = time_utils.get_display_timezone_name()
    selected_tz = submitted_tz if submitted_tz is not None else active_tz
    now_utc = datetime.now(UTC)
    gate_cfg = watcher_controller.get_window_gate_config()
    auto_status = auto_trader.status(now=now_utc)
    return {
        **_settings_badge_context(active_tz),
        "selected_timezone": selected_tz,
        "custom_timezone": submitted_custom,
        "timezone_options": time_utils.timezone_options_for_select(selected_tz),
        "utc_now_display": now_utc.strftime("%Y-%m-%d %H:%M UTC"),
        "local_now_display": time_utils.format_display_short_ts(
            now_utc, tz_name=active_tz
        ),
        "live_scores_enabled": scores.is_live_scores_enabled(),
        "watcher_window_gate_enabled": (
            gate_cfg["enabled"]
            if submitted_gate_enabled is None
            else submitted_gate_enabled
        ),
        "watcher_pre_tip_max_hours": (
            f"{gate_cfg['pre_tip_max_hours']:g}"
            if submitted_max_hours is None
            else submitted_max_hours
        ),
        "watcher_pre_tip_min_mins": (
            str(gate_cfg["pre_tip_min_mins"])
            if submitted_min_mins is None
            else submitted_min_mins
        ),
        "watcher": watcher_controller.status(),
        "auto_trade": auto_status,
        "auto_trade_decisions": auto_trader.get_recent_decisions(tz_name=active_tz),
        "auto_trade_enabled": (
            auto_status["enabled"]
            if submitted_auto_enabled is None
            else submitted_auto_enabled
        ),
        "auto_trade_min_edge_pct": (
            f"{auto_status['min_edge_pct']:g}"
            if submitted_auto_min_edge_pct is None
            else submitted_auto_min_edge_pct
        ),
        "auto_trade_style": (
            auto_status["style"]
            if submitted_auto_style is None
            else submitted_auto_style
        ),
        "auto_trade_sizing": (
            auto_status["sizing"]
            if submitted_auto_sizing is None
            else submitted_auto_sizing
        ),
        "auto_trade_fixed_stake": (
            auto_status["fixed_stake_str"]
            if submitted_auto_fixed_stake is None
            else submitted_auto_fixed_stake
        ),
        "auto_trade_max_lockup_hours": (
            f"{auto_status['max_lockup_hours']:g}"
            if submitted_auto_max_lockup is None
            else submitted_auto_max_lockup
        ),
        "auto_trade_max_fair_age_mins": (
            str(auto_status["max_fair_age_mins"])
            if submitted_auto_max_fair_age is None
            else submitted_auto_max_fair_age
        ),
        "auto_trade_max_daily_trades": (
            str(auto_status["max_daily_trades"])
            if submitted_auto_max_daily is None
            else submitted_auto_max_daily
        ),
        "save_flash": save_flash,
        "save_ok": save_ok,
        "oob_settings_badge": oob_settings_badge,
        "oob_watcher_toggle": oob_watcher_toggle,
        "oob_auto_trade_toggle": oob_auto_trade_toggle,
    }


@app.get("/settings", response_class=HTMLResponse)
def get_settings_modal(request: Request):
    return templates.TemplateResponse(
        request,
        "partials/settings_modal.html",
        _settings_modal_context(),
    )


@app.post("/settings", response_class=HTMLResponse)
async def save_settings_modal(request: Request):
    form = await request.form()
    display_tz = str(form.get("display_timezone") or "").strip()
    custom_tz = str(form.get("custom_timezone") or "").strip()
    raw_tz = custom_tz or display_tz

    has_gate_fields = (
        ("watcher_gate_present" in form)
        or ("watcher_window_gate_enabled" in form)
        or ("watcher_pre_tip_max_hours" in form)
        or ("watcher_pre_tip_min_mins" in form)
    )
    gate_cfg = watcher_controller.get_window_gate_config()
    if "watcher_window_gate_enabled" in form:
        raw_gate_val = str(form.get("watcher_window_gate_enabled") or "").strip().lower()
        sub_gate_enabled: bool | None = raw_gate_val in ("1", "true", "yes", "on")
    elif "watcher_gate_present" in form:
        sub_gate_enabled = False
    else:
        sub_gate_enabled = None

    sub_max_hours = (
        str(form.get("watcher_pre_tip_max_hours") or "").strip()
        if "watcher_pre_tip_max_hours" in form
        else None
    )
    sub_min_mins = (
        str(form.get("watcher_pre_tip_min_mins") or "").strip()
        if "watcher_pre_tip_min_mins" in form
        else None
    )

    has_auto_fields = (
        ("auto_trade_present" in form)
        or ("auto_trade_enabled" in form)
        or ("auto_trade_min_edge_pct" in form)
        or ("auto_trade_style" in form)
        or ("auto_trade_sizing" in form)
        or ("auto_trade_fixed_stake" in form)
        or ("auto_trade_max_lockup_hours" in form)
        or ("auto_trade_max_fair_age_mins" in form)
        or ("auto_trade_max_daily_trades" in form)
    )
    auto_cfg = auto_trader.get_config()
    if "auto_trade_enabled" in form:
        raw_auto_val = str(form.get("auto_trade_enabled") or "").strip().lower()
        sub_auto_enabled: bool | None = raw_auto_val in ("1", "true", "yes", "on")
    elif "auto_trade_present" in form:
        sub_auto_enabled = False
    else:
        sub_auto_enabled = None

    sub_auto_min_edge_pct = (
        str(form.get("auto_trade_min_edge_pct") or "").strip()
        if "auto_trade_min_edge_pct" in form
        else None
    )
    sub_auto_style = (
        str(form.get("auto_trade_style") or "").strip().lower()
        if "auto_trade_style" in form
        else None
    )
    sub_auto_sizing = (
        str(form.get("auto_trade_sizing") or "").strip().lower()
        if "auto_trade_sizing" in form
        else None
    )
    sub_auto_fixed_stake = (
        str(form.get("auto_trade_fixed_stake") or "").strip()
        if "auto_trade_fixed_stake" in form
        else None
    )
    sub_auto_max_lockup = (
        str(form.get("auto_trade_max_lockup_hours") or "").strip()
        if "auto_trade_max_lockup_hours" in form
        else None
    )
    sub_auto_max_fair_age = (
        str(form.get("auto_trade_max_fair_age_mins") or "").strip()
        if "auto_trade_max_fair_age_mins" in form
        else None
    )
    sub_auto_max_daily = (
        str(form.get("auto_trade_max_daily_trades") or "").strip()
        if "auto_trade_max_daily_trades" in form
        else None
    )

    try:
        clean_tz = time_utils.validate_timezone(raw_tz)
        updates: dict[str, str] = {"display_timezone": clean_tz}
        if has_gate_fields:
            eff_gate = (
                bool(sub_gate_enabled)
                if sub_gate_enabled is not None
                else bool(gate_cfg["enabled"])
            )
            max_h_str = (
                sub_max_hours
                if sub_max_hours is not None
                else f"{gate_cfg['pre_tip_max_hours']:g}"
            )
            min_m_str = (
                sub_min_mins
                if sub_min_mins is not None
                else str(gate_cfg["pre_tip_min_mins"])
            )
            try:
                max_h = float(max_h_str)
            except ValueError as exc:
                raise ValueError(
                    "Watcher Open Window (hours) must be a valid number"
                ) from exc
            if not (0.5 <= max_h <= 168.0):
                raise ValueError(
                    "Watcher Open Window (hours) must be between 0.5 and 168"
                )
            try:
                min_m = int(float(min_m_str))
            except ValueError as exc:
                raise ValueError(
                    "Watcher Cutoff (mins before tip) must be an integer"
                ) from exc
            if not (0 <= min_m <= 180):
                raise ValueError(
                    "Watcher Cutoff (mins before tip) must be between 0 and 180"
                )
            if min_m >= int(round(max_h * 60.0)):
                raise ValueError(
                    "Watcher Cutoff (mins) must be less than Open Window (hours * 60)"
                )
            updates["watcher_window_gate_enabled"] = "true" if eff_gate else "false"
            updates["watcher_pre_tip_max_hours"] = f"{max_h:g}"
            updates["watcher_pre_tip_min_mins"] = str(min_m)

        if has_auto_fields:
            eff_auto_enabled = (
                bool(sub_auto_enabled)
                if sub_auto_enabled is not None
                else bool(auto_cfg["enabled"])
            )
            if eff_auto_enabled and kalshi_mod.TRADING_MODE != "paper":
                raise ValueError("Paper Auto-Trade can only be enabled in PAPER mode")

            edge_pct_str = (
                sub_auto_min_edge_pct
                if sub_auto_min_edge_pct is not None
                else f"{auto_cfg['min_edge_pct']:g}"
            )
            try:
                edge_pct = float(edge_pct_str)
            except ValueError as exc:
                raise ValueError("Auto-Trade Min Net Edge (%) must be a valid number") from exc
            if not (0.5 <= edge_pct <= 99.0):
                raise ValueError("Auto-Trade Min Net Edge (%) must be between 0.5 and 99")

            eff_style = sub_auto_style if sub_auto_style is not None else str(auto_cfg["style"])
            if eff_style not in VALID_AUTO_TRADE_STYLES:
                raise ValueError("Auto-Trade Style must be 'taker' or 'maker'")

            eff_sizing = (
                sub_auto_sizing if sub_auto_sizing is not None else str(auto_cfg["sizing"])
            )
            if eff_sizing not in VALID_AUTO_TRADE_SIZINGS:
                raise ValueError("Auto-Trade Sizing must be 'kelly' or 'fixed'")

            stake_str = (
                sub_auto_fixed_stake
                if sub_auto_fixed_stake is not None
                else str(auto_cfg["fixed_stake_str"])
            )
            try:
                fixed_stake_dec = Decimal(stake_str).quantize(Decimal("0.01"))
            except InvalidOperation as exc:
                raise ValueError("Auto-Trade Fixed Stake ($) must be a valid number") from exc
            if fixed_stake_dec < Decimal("0.50") or fixed_stake_dec > Decimal("1000.00"):
                raise ValueError("Auto-Trade Fixed Stake ($) must be between 0.50 and 1000.00")

            lockup_str = (
                sub_auto_max_lockup
                if sub_auto_max_lockup is not None
                else f"{auto_cfg['max_lockup_hours']:g}"
            )
            try:
                lockup_h = float(lockup_str)
            except ValueError as exc:
                raise ValueError("Auto-Trade Max Lockup (h) must be a valid number") from exc
            if not (0.0 <= lockup_h <= 720.0):
                raise ValueError("Auto-Trade Max Lockup (h) must be between 0 and 720")

            fair_age_str = (
                sub_auto_max_fair_age
                if sub_auto_max_fair_age is not None
                else str(auto_cfg["max_fair_age_mins"])
            )
            try:
                fair_age_m = int(float(fair_age_str))
            except ValueError as exc:
                raise ValueError("Auto-Trade WS Fair Age (m) must be an integer") from exc
            if not (1 <= fair_age_m <= 1440):
                raise ValueError("Auto-Trade WS Fair Age (m) must be between 1 and 1440")

            daily_str = (
                sub_auto_max_daily
                if sub_auto_max_daily is not None
                else str(auto_cfg["max_daily_trades"])
            )
            try:
                max_daily_n = int(float(daily_str))
            except ValueError as exc:
                raise ValueError("Max Auto-Trades / Day must be an integer") from exc
            if not (0 <= max_daily_n <= 500):
                raise ValueError("Max Auto-Trades / Day must be between 0 and 500")

            if kalshi_mod.TRADING_MODE == "paper":
                updates["auto_trade_enabled"] = "true" if eff_auto_enabled else "false"
            updates["auto_trade_min_edge"] = f"{edge_pct / 100.0:.4f}"
            updates["auto_trade_style"] = eff_style
            updates["auto_trade_sizing"] = eff_sizing
            updates["auto_trade_fixed_stake"] = f"{fixed_stake_dec:.2f}"
            updates["auto_trade_max_lockup_hours"] = f"{lockup_h:g}"
            updates["auto_trade_max_fair_age_mins"] = str(fair_age_m)
            updates["auto_trade_max_daily_trades"] = str(max_daily_n)
    except ValueError as exc:
        return templates.TemplateResponse(
            request,
            "partials/settings_modal.html",
            _settings_modal_context(
                save_flash=str(exc),
                save_ok=False,
                oob_settings_badge=False,
                oob_watcher_toggle=False,
                oob_auto_trade_toggle=False,
                submitted_tz=display_tz or None,
                submitted_custom=custom_tz,
                submitted_gate_enabled=sub_gate_enabled,
                submitted_max_hours=sub_max_hours,
                submitted_min_mins=sub_min_mins,
                submitted_auto_enabled=sub_auto_enabled,
                submitted_auto_min_edge_pct=sub_auto_min_edge_pct,
                submitted_auto_style=sub_auto_style,
                submitted_auto_sizing=sub_auto_sizing,
                submitted_auto_fixed_stake=sub_auto_fixed_stake,
                submitted_auto_max_lockup=sub_auto_max_lockup,
                submitted_auto_max_fair_age=sub_auto_max_fair_age,
                submitted_auto_max_daily=sub_auto_max_daily,
            ),
        )

    db.set_app_settings(updates)
    saved_parts = [f"Display timezone set to {clean_tz}"]
    if has_gate_fields:
        saved_parts.append("watcher gate updated")
    if has_auto_fields:
        saved_parts.append("paper auto-trade updated")
    flash_msg = "Saved! " + "; ".join(saved_parts) + "."
    return templates.TemplateResponse(
        request,
        "partials/settings_modal.html",
        _settings_modal_context(
            save_flash=flash_msg,
            save_ok=True,
            oob_settings_badge=True,
            oob_watcher_toggle=has_gate_fields,
            oob_auto_trade_toggle=has_auto_fields,
        ),
        headers={"HX-Trigger": "settingsUpdated"},
    )


@app.get("/kpis", response_class=HTMLResponse)
def get_kpis(request: Request):
    return templates.TemplateResponse(
        request,
        "partials/kpi_bar.html",
        _kpi_context(),
    )


@app.post("/alerts/toggle", response_class=HTMLResponse)
def toggle_alerts(request: Request):
    alert_manager.toggle()
    return templates.TemplateResponse(
        request,
        "partials/alerts_toggle.html",
        {"alerts": alert_manager.status(), "test_flash": None},
    )


@app.post("/alerts/test", response_class=HTMLResponse)
def test_alert_route(request: Request):
    res = alert_manager.send_test_alert()
    flash = "Sent!" if res.get("sent") else (res.get("reason") or "Failed")
    return templates.TemplateResponse(
        request,
        "partials/alerts_toggle.html",
        {"alerts": alert_manager.status(), "test_flash": flash, "test_ok": bool(res.get("sent"))},
    )


def _alerts_config_context(
    *,
    save_flash: str | None = None,
    save_ok: bool = True,
    oob_alerts_toggle: bool = False,
    submitted: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ctx = alert_manager.preferences_context()
    pw = pair_watcher_controller.status()
    sa = schedule_alert_controller.status()
    if submitted is not None:
        ctx["enabled"] = bool(submitted.get("enabled", ctx["enabled"]))
        pw["enabled"] = bool(submitted.get("pair_watcher_enabled", pw["enabled"]))
        for cat in ctx["categories"]:
            ck = f"cat_{cat['key']}"
            if ck in submitted:
                cat["enabled"] = bool(submitted[ck])
        for fld in (
            "public_url",
            "min_edge_pct",
            "cooldown_minutes",
            "edge_max_lockup_hours",
            "ws_max_fair_age_mins",
            "pair_min_ev_pct",
            "pair_min_volume",
            "pair_max_spread_cents",
            "pair_max_lockup_hours",
            "pair_cooldown_minutes",
            "quiet_hours",
            "daily_summary_time",
            "tipoff_lead_mins",
            "tipoff_kalshi_only",
        ):
            if fld in submitted and submitted[fld] is not None:
                ctx[fld] = submitted[fld]
    return {
        **ctx,
        "pair_watcher": pw,
        "schedule_alerts": sa,
        "alerts": ctx["status"],
        "save_flash": save_flash,
        "save_ok": save_ok,
        "oob_alerts_toggle": oob_alerts_toggle,
    }


@app.get("/alerts/config", response_class=HTMLResponse)
def get_alerts_config(request: Request):
    return templates.TemplateResponse(
        request,
        "partials/alerts_config.html",
        _alerts_config_context(),
    )


@app.post("/alerts/config", response_class=HTMLResponse)
async def save_alerts_config(request: Request):
    form = await request.form()
    payload: dict[str, Any] = {
        "enabled": "enabled" in form,
        "pair_watcher_enabled": "pair_watcher_enabled" in form,
    }
    for cat in ALERT_CATEGORIES:
        ckey = f"cat_{cat['key']}"
        payload[ckey] = ckey in form
    for fld in (
        "public_url",
        "min_edge_pct",
        "cooldown_minutes",
        "edge_max_lockup_hours",
        "ws_max_fair_age_mins",
        "pair_min_ev_pct",
        "pair_min_volume",
        "pair_max_spread_cents",
        "pair_max_lockup_hours",
        "pair_cooldown_minutes",
        "quiet_hours",
        "daily_summary_time",
        "tipoff_lead_mins",
    ):
        if fld in form:
            payload[fld] = str(form.get(fld) or "")
    if "tipoff_kalshi_only" in form or "schedule_prefs_present" in form:
        if "tipoff_kalshi_only" in form:
            raw_k = str(form.get("tipoff_kalshi_only") or "").strip().lower()
            payload["tipoff_kalshi_only"] = raw_k in ("1", "true", "yes", "on")
        else:
            payload["tipoff_kalshi_only"] = False

    try:
        alert_manager.update_preferences(payload)
    except ValueError as exc:
        return templates.TemplateResponse(
            request,
            "partials/alerts_config.html",
            _alerts_config_context(
                save_flash=str(exc),
                save_ok=False,
                oob_alerts_toggle=False,
                submitted=payload,
            ),
        )

    return templates.TemplateResponse(
        request,
        "partials/alerts_config.html",
        _alerts_config_context(
            save_flash="Saved!",
            save_ok=True,
            oob_alerts_toggle=True,
        ),
    )


@app.get("/edges/{ticker}/book", response_class=HTMLResponse)
def edge_orderbook_depth(
    request: Request,
    ticker: str,
    side: str = Query("YES"),
):
    norm_side = "NO" if side.strip().upper() == "NO" else "YES"
    try:
        depth = kalshi_client.get_orderbook_depth(ticker, levels=3)
        bids = depth["yes_bids"] if norm_side == "YES" else depth["no_bids"]
        asks = depth["yes_asks"] if norm_side == "YES" else depth["no_asks"]
        top_ask_qty = (
            depth["top_yes_ask_contracts"]
            if norm_side == "YES"
            else depth["top_no_ask_contracts"]
        )
        ask_depth_dollars = (
            depth["yes_ask_depth_dollars"]
            if norm_side == "YES"
            else depth["no_ask_depth_dollars"]
        )
        ctx: dict[str, Any] = {
            "ticker": ticker,
            "side": norm_side,
            "bids": bids,
            "asks": asks,
            "top_ask_contracts": top_ask_qty,
            "ask_depth_dollars": ask_depth_dollars,
            "error": None,
        }
    except Exception as exc:
        ctx = {
            "ticker": ticker,
            "side": norm_side,
            "bids": [],
            "asks": [],
            "top_ask_contracts": 0,
            "ask_depth_dollars": "0.00",
            "error": f"Orderbook unavailable: {exc}",
        }
    return templates.TemplateResponse(
        request,
        "partials/orderbook_depth.html",
        ctx,
    )


@app.get("/history", response_class=HTMLResponse)
def history_partial(
    request: Request,
    sport: str = Query(""),
    market_type: str = Query(""),
    strategy: str = Query(""),
    status: str = Query(""),
    source: str = Query(""),
    section: str = Query("overview"),
    date_range: str = Query("all"),
    history_mode: str = Query(""),
):
    return templates.TemplateResponse(
        request,
        "partials/history.html",
        _history_context(
            sport=sport,
            market_type=market_type,
            strategy=strategy,
            status=status,
            source=source,
            section=section,
            date_range=date_range,
            history_mode=history_mode,
        ),
    )


@app.post("/history/sync", response_class=HTMLResponse)
def sync_history_route(
    request: Request,
    section: str = Query("overview"),
    date_range: str = Query("all"),
    history_mode: str = Query(""),
):
    mode = kalshi_mod.TRADING_MODE
    if mode == "paper":
        res = paper.settle_paper_markets()
        msg = (
            f"Synced {res['checked']} market(s): {res['filled']} filled, "
            f"{res['settled']} settled, {res['canceled']} canceled"
        )
    else:
        clv_n = analytics.capture_pregame_closing_lines("prod")
        res = analytics.sync_prod_settlements()
        msg = (
            f"Synced prod history: {clv_n} pre-game CLV snapshot(s), "
            f"{res.get('filled', 0)} filled, {res['settled']} settled, "
            f"{res.get('canceled', 0)} canceled across {res['checked']} market(s)"
        )
    return templates.TemplateResponse(
        request,
        "partials/history.html",
        _history_context(
            section=section,
            date_range=date_range,
            history_mode=history_mode,
            flash=msg,
            flash_ok=True,
        ),
        headers={"HX-Trigger": "statsUpdated"},
    )


@app.get("/history/export.csv")
def export_history_csv(
    sport: str = Query(""),
    market_type: str = Query(""),
    strategy: str = Query(""),
    status: str = Query(""),
    source: str = Query(""),
    date_range: str = Query("all"),
    history_mode: str = Query(""),
):
    eff_mode = (
        history_mode.strip().lower()
        if history_mode and history_mode.strip().lower() in VALID_HISTORY_MODES
        else kalshi_mod.TRADING_MODE
    )
    eff_range = (
        date_range.strip().lower()
        if date_range and date_range.strip().lower() in VALID_DATE_RANGES
        else "all"
    )
    trades = db.get_trade_history(
        eff_mode,
        sport=sport,
        market_type=market_type,
        strategy=strategy,
        status=status,
        source=source,
        date_range=eff_range,
        limit=5000,
    )
    csv_body = analytics.format_history_csv(trades)
    return Response(
        content=csv_body,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="spread-history-{eff_mode}.csv"'
        },
    )
