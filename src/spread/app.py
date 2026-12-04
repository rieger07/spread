import hmac
import logging
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import spread.kalshi as kalshi_mod
from spread import analytics, db, paper
from spread.alerts import alert_manager
from spread.config import configure_logging, settings
from spread.kalshi import (
    build_kalshi_market_url,
    kalshi_client,
)
from spread.paper import paper_sim_controller
from spread.quota import quota_manager
from spread.scanner import kalshi_taker_fee, scan_edges_with_report
from spread.security import (
    CSRF_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    SecurityMiddleware,
    create_session_token,
    get_auth_settings,
    get_client_ip,
    login_rate_limiter,
    verify_password,
    verify_payload,
)
from spread.strategy import (
    STRATEGIES,
    compute_kelly_sizing,
    format_kelly_label,
    kalshi_fee_per_contract,
)
from spread.stream import stream_controller
from spread.watcher import watcher_controller

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    configure_logging()
    for warning in settings.validate_startup():
        logger.warning(warning)
    db.init_db()
    stream_controller.start()
    watcher_controller.start()
    paper_sim_controller.start()
    try:
        yield
    finally:
        await paper_sim_controller.stop()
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
VALID_TABS = {"leads", "positions", "orders", "history"}
VALID_SORTS = {"date_edge", "edge", "date"}
VALID_EDGE_VIEWS = {"open", "dismissed"}
LOCAL_TZ = ZoneInfo("America/New_York")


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

    remaining_daily = (
        max(Decimal("0.00"), kalshi_mod.MAX_DAILY_SPEND_DOLLARS - spend)
        if verified
        else kalshi_mod.MAX_DAILY_SPEND_DOLLARS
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
    raw_items = [dict(r) for r in rows]
    snaps = db.get_kalshi_snapshots([item["kalshi_ticker"] for item in raw_items])
    sizing = _sizing_context() if raw_items else None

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
            fee = kalshi_taker_fee(live_side_ask)
            item["est_fee"] = fee
            item["net_edge"] = float(item["fair_prob"]) - live_side_ask - fee

        item["side"] = side
        item["kalshi_bid"] = live_side_bid
        item["card_dom_id"] = re.sub(
            r"[^A-Za-z0-9_-]", "_", f"{item['kalshi_ticker']}-{side}"
        )
        dt_utc = datetime.fromisoformat(item["commence_time"].replace("Z", "+00:00"))
        dt_local = dt_utc.astimezone(LOCAL_TZ)
        delta = dt_utc - now
        days = max(0, delta.days)
        hours = max(0, delta.seconds // 3600)

        rel = f"in {days}d" if days >= 1 else f"in {hours}h"
        item["_dt_utc"] = dt_utc
        item["_local_date"] = dt_local.date()
        item["event_date_display"] = dt_local.strftime("%a, %b %-d · %-I:%M %p %Z")
        item["event_rel_display"] = rel
        item["is_long_lockup"] = delta > timedelta(days=7)
        item["kalshi_url"] = build_kalshi_market_url(item["kalshi_ticker"])

        ask_num = float(item["kalshi_ask"])
        raw_maker = round(ask_num - 0.01, 2)
        maker_price_dec = Decimal(f"{max(0.01, raw_maker):.2f}")
        taker_price_dec = Decimal(f"{max(0.01, min(0.99, ask_num)):.2f}")

        maker_strat = STRATEGIES["maker_1c_2pct"]
        taker_strat = STRATEGIES["taker_3pct"]
        maker_fee = kalshi_fee_per_contract(
            float(maker_price_dec),
            reference_stake=kalshi_mod.MAX_ORDER_DOLLARS,
            coeff=maker_strat.maker_fee_rate,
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
            )
            item["maker_kelly_stake"] = f"{m_kelly['stake_dollars']:.2f}"
            item["maker_kelly_label"] = format_kelly_label(m_kelly, maker_price_dec)
            item["maker_kelly_contracts"] = m_kelly["contracts"]
            item["maker_kelly_ev"] = f"{m_kelly['expected_ev_dollars']:+.2f}"
            item["maker_kelly_pct"] = m_kelly["kelly_pct"]
            item["taker_kelly_stake"] = f"{t_kelly['stake_dollars']:.2f}"
            item["taker_kelly_label"] = format_kelly_label(t_kelly, taker_price_dec)
            item["taker_kelly_contracts"] = t_kelly["contracts"]
            item["taker_kelly_ev"] = f"{t_kelly['expected_ev_dollars']:+.2f}"
            item["taker_kelly_pct"] = t_kelly["kelly_pct"]
            item["default_stake"] = (
                f"{m_kelly['stake_dollars']:.2f}"
                if m_kelly["contracts"] >= 1 and m_kelly["stake_dollars"] > Decimal("0.00")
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

    if sort_mode == "edge":
        formatted.sort(key=lambda x: (-float(x["net_edge"]), x["_dt_utc"]))
    elif sort_mode == "date":
        formatted.sort(key=lambda x: (x["_dt_utc"], -float(x["net_edge"])))
    else:
        formatted.sort(
            key=lambda x: (x["_local_date"], -float(x["net_edge"]), x["_dt_utc"])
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
        "event_rel": str(e.get("event_rel_display") or ""),
        "book_source": str(e.get("book_source") or ""),
    }


def _history_context(
    *,
    sport: str = "",
    market_type: str = "",
    strategy: str = "",
    status: str = "",
    flash: str | None = None,
    flash_ok: bool = True,
) -> dict[str, Any]:
    mode = kalshi_mod.TRADING_MODE
    analytics_data = db.get_performance_analytics(mode)
    equity_svg = analytics.render_equity_svg(analytics_data["equity_curve"])
    trades = db.get_trade_history(
        mode,
        sport=sport,
        market_type=market_type,
        strategy=strategy,
        status=status,
    )
    return {
        "mode": mode.upper(),
        "analytics": analytics_data,
        "equity_svg": equity_svg,
        "trades": trades,
        "filters": {
            "sport": sport,
            "market_type": market_type,
            "strategy": strategy,
            "status": status,
        },
        "sport_options": [label for _, label in ALL_SPORTS],
        "market_options": ALL_MARKETS,
        "strategy_options": list(STRATEGIES.keys()),
        "flash": flash,
        "flash_ok": flash_ok,
    }


def _tab_context(
    tab: str, sort_by: str = "date_edge", edge_view: str = "open"
) -> dict[str, Any]:
    active_tab = tab if tab in VALID_TABS else "leads"
    active_sort = sort_by if sort_by in VALID_SORTS else "date_edge"
    active_edge_view = edge_view if edge_view in VALID_EDGE_VIEWS else "open"
    ctx: dict[str, Any] = {
        "active_tab": active_tab,
        "sort_by": active_sort,
        "edge_view": active_edge_view,
        "dismissed_count": db.count_active_dismissed_edges(),
        "max_order": f"{kalshi_mod.MAX_ORDER_DOLLARS:.2f}",
        "strategies": STRATEGIES,
        "edges": [],
        "positions": [],
        "orders": [],
    }
    if active_tab == "leads":
        ctx["edges"] = _format_edges(
            db.get_open_edges(status=active_edge_view), sort_by=active_sort
        )
    elif active_tab == "positions":
        ctx["positions"] = kalshi_client.list_active_positions()
        ctx["is_paper"] = kalshi_mod.TRADING_MODE == "paper"
        ctx["paper_stats"] = (
            db.get_paper_stats() if kalshi_mod.TRADING_MODE == "paper" else None
        )
    elif active_tab == "orders":
        ctx["orders"] = kalshi_client.list_resting_orders()
    elif active_tab == "history":
        ctx.update(_history_context())
    return ctx


def _kpi_context() -> dict[str, Any]:
    spend, verified = kalshi_client.get_daily_spend_status()
    return {
        "balance": kalshi_client.get_balance(),
        "daily_spend": float(spend),
        "daily_spend_verified": verified,
        "max_daily_spend": float(kalshi_mod.MAX_DAILY_SPEND_DOLLARS),
    }


@app.get("/healthz")
def healthz():
    return JSONResponse({"ok": True})


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    settings = get_auth_settings()
    if settings.mode != "password":
        return RedirectResponse("/", status_code=303)
    session_data = verify_payload(
        request.cookies.get(SESSION_COOKIE_NAME, ""), settings.secret_key
    )
    if session_data and session_data.get("sub") == "owner":
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(
        request,
        "login.html",
        {
            "csrf_token": getattr(request.state, "csrf_token", ""),
            "error": None,
        },
    )


@app.post("/login", response_class=HTMLResponse)
def login_submit(
    request: Request,
    password: str = Form(""),
    csrf_token: str = Form(""),
):
    settings = get_auth_settings()
    if settings.mode != "password":
        return RedirectResponse("/", status_code=303)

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
                "error": "Invalid security token. Please refresh and try again.",
            },
            status_code=403,
        )

    client_ip = get_client_ip(request)
    if login_rate_limiter.is_limited(client_ip):
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "csrf_token": expected_csrf,
                "error": "Too many failed login attempts. Try again later.",
            },
            status_code=429,
        )

    if not verify_password(password, settings.password_hash):
        login_rate_limiter.record_failure(client_ip)
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "csrf_token": expected_csrf,
                "error": "Invalid password.",
            },
            status_code=401,
        )

    login_rate_limiter.reset(client_ip)
    session_token = create_session_token(settings)
    resp = RedirectResponse("/", status_code=303)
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
):
    active_tab = tab if tab in VALID_TABS else "leads"
    ctx = _tab_context(active_tab, sort_by=sort, edge_view=edge_view)
    ctx.update(
        {
            "mode": kalshi_mod.TRADING_MODE.upper(),
            "quota": quota_manager.status(),
            "watcher": watcher_controller.status(),
            "alerts": alert_manager.status(),
            "all_sports": ALL_SPORTS,
            "all_markets": ALL_MARKETS,
            "selected_sports": set(DEFAULT_SPORTS),
            "selected_markets": set(ALL_MARKETS),
            "csrf_token": getattr(request.state, "csrf_token", ""),
            "auth_mode": getattr(request.state, "auth_mode", ""),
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
):
    return templates.TemplateResponse(
        request,
        "partials/view_panel.html",
        _tab_context(tab, sort_by=sort, edge_view=edge_view),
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
    min_edge_pct: float = Form(2.5),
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
            "edges": _format_edges(
                db.get_open_edges(status="open"), sort_by=active_sort
            ),
            "sort_by": active_sort,
            "edge_view": "open",
            "dismissed_count": db.count_active_dismissed_edges(),
            "max_order": f"{kalshi_mod.MAX_ORDER_DOLLARS:.2f}",
            "strategies": STRATEGIES,
            "positions": [],
            "orders": [],
            "scan_summary": " · ".join(summary_parts),
            "oob_quota": quota_manager.status(),
        },
    )


@app.post("/watcher/toggle", response_class=HTMLResponse)
def toggle_watcher(request: Request):
    watcher_controller.toggle()
    return templates.TemplateResponse(
        request,
        "partials/watcher_toggle.html",
        {"watcher": watcher_controller.status()},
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


@app.get("/positions", response_class=HTMLResponse)
def positions_partial(request: Request):
    is_paper = kalshi_mod.TRADING_MODE == "paper"
    return templates.TemplateResponse(
        request,
        "partials/positions.html",
        {
            "positions": kalshi_client.list_active_positions(),
            "is_paper": is_paper,
            "paper_stats": db.get_paper_stats() if is_paper else None,
        },
    )


@app.get("/positions/live")
def positions_live():
    positions = kalshi_client.list_active_positions()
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
        }
    return JSONResponse({"positions": pos_map})


@app.post("/paper/sync", response_class=HTMLResponse)
def sync_paper_positions(request: Request):
    if kalshi_mod.TRADING_MODE != "paper":
        return templates.TemplateResponse(
            request,
            "partials/positions.html",
            {
                "positions": kalshi_client.list_active_positions(),
                "is_paper": False,
                "paper_stats": None,
                "flash": "Paper sync is only available in PAPER mode.",
                "flash_ok": False,
            },
        )
    res = paper.settle_paper_markets()
    msg = (
        f"Synced {res['checked']} market(s): {res['filled']} filled, "
        f"{res['settled']} settled, {res['canceled']} canceled"
    )
    return templates.TemplateResponse(
        request,
        "partials/positions.html",
        {
            "positions": kalshi_client.list_active_positions(),
            "is_paper": True,
            "paper_stats": db.get_paper_stats(),
            "flash": msg,
            "flash_ok": True,
        },
        headers={"HX-Trigger": "statsUpdated"},
    )


@app.post("/positions/{ticker}/close", response_class=HTMLResponse)
def close_position_route(
    request: Request,
    ticker: str,
    side: str = Form("YES"),
    contracts: float = Form(...),
    price: float = Form(...),
):
    try:
        res = kalshi_client.close_position(ticker, side, contracts, price)
    except Exception:
        logger.exception("Unexpected error closing position for %s", ticker)
        res = {
            "ok": False,
            "error": "Internal error closing position; check server logs.",
        }

    msg = (
        f"Posted exit: SELL {res['contracts']}x {side} {ticker} @ ${res['price']} — ID: {res['order_id']}"
        if res["ok"]
        else f"Close failed: {res['error']}"
    )
    is_paper = kalshi_mod.TRADING_MODE == "paper"
    return templates.TemplateResponse(
        request,
        "partials/positions.html",
        {
            "positions": kalshi_client.list_active_positions(),
            "is_paper": is_paper,
            "paper_stats": db.get_paper_stats() if is_paper else None,
            "flash": msg,
            "flash_ok": res["ok"],
        },
        headers={"HX-Trigger": "statsUpdated"},
    )


@app.get("/orders", response_class=HTMLResponse)
def orders_partial(request: Request):
    return templates.TemplateResponse(
        request,
        "partials/orders.html",
        {"orders": kalshi_client.list_resting_orders()},
    )


@app.get("/orders/live")
def orders_live():
    orders = kalshi_client.list_resting_orders()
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
        }
    return JSONResponse({"orders": order_map})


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
        {
            "orders": kalshi_client.list_resting_orders(),
            "flash": msg,
            "flash_ok": res["ok"],
        },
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
        {
            "orders": kalshi_client.list_resting_orders(),
            "flash": msg,
            "flash_ok": res["ok"],
        },
        headers={"HX-Trigger": "statsUpdated"},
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
):
    return templates.TemplateResponse(
        request,
        "partials/history.html",
        _history_context(
            sport=sport,
            market_type=market_type,
            strategy=strategy,
            status=status,
        ),
    )


@app.post("/history/sync", response_class=HTMLResponse)
def sync_history_route(request: Request):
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
            f"{res['settled']} settled across {res['checked']} market(s)"
        )
    return templates.TemplateResponse(
        request,
        "partials/history.html",
        _history_context(flash=msg, flash_ok=True),
        headers={"HX-Trigger": "statsUpdated"},
    )


@app.get("/history/export.csv")
def export_history_csv(
    sport: str = Query(""),
    market_type: str = Query(""),
    strategy: str = Query(""),
    status: str = Query(""),
):
    mode = kalshi_mod.TRADING_MODE
    trades = db.get_trade_history(
        mode,
        sport=sport,
        market_type=market_type,
        strategy=strategy,
        status=status,
        limit=5000,
    )
    csv_body = analytics.format_history_csv(trades)
    return Response(
        content=csv_body,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="spread-history-{mode}.csv"'
        },
    )
