import traceback
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from spread import db
from spread.kalshi import (
    KALSHI_ENV,
    MAX_DAILY_SPEND_DOLLARS,
    MAX_ORDER_DOLLARS,
    TRADING_MODE,
    build_kalshi_market_url,
    kalshi_client,
)
from spread.quota import quota_manager
from spread.scanner import scan_edges
from spread.strategy import STRATEGIES
from spread.stream import _parse_dollars, start_background_stream

db.init_db()


@asynccontextmanager
async def lifespan(_: FastAPI):
    start_background_stream()
    yield


app = FastAPI(title="Spread", lifespan=lifespan)
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

DEFAULT_SPORTS = [
    "basketball_nba",
    "americanfootball_nfl",
    "basketball_ncaab",
    "icehockey_nhl",
]
VALID_TABS = {"leads", "positions", "orders"}
VALID_SORTS = {"date_edge", "edge", "date"}
VALID_EDGE_VIEWS = {"open", "dismissed"}
LOCAL_TZ = ZoneInfo("America/New_York")


def _format_edges(rows: list, sort_by: str = "date_edge") -> list[dict[str, Any]]:
    sort_mode = sort_by if sort_by in VALID_SORTS else "date_edge"
    now = datetime.now(UTC)
    formatted: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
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
        "max_order": f"{MAX_ORDER_DOLLARS:.2f}",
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
    elif active_tab == "orders":
        ctx["orders"] = kalshi_client.list_resting_orders()
    return ctx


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
            "mode": TRADING_MODE.upper(),
            "env": KALSHI_ENV.upper(),
            "balance": kalshi_client.get_balance(),
            "daily_spend": f"{db.get_daily_spend(TRADING_MODE):.2f}",
            "max_daily": f"{MAX_DAILY_SPEND_DOLLARS:.2f}",
            "quota": quota_manager.status(),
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
            "max_order": f"{MAX_ORDER_DOLLARS:.2f}",
            "strategies": STRATEGIES,
        },
    )


@app.post("/webhooks/kalshi")
async def kalshi_webhook(request: Request):
    payload: dict[str, Any] = await request.json()
    msg = payload.get("msg", payload)
    ticker = msg.get("market_ticker") or msg.get("ticker")
    if ticker:
        bid = _parse_dollars(msg.get("yes_bid_dollars"))
        if bid is None and msg.get("yes_bid") is not None:
            bid = float(msg["yes_bid"]) / 100.0
        ask = _parse_dollars(msg.get("yes_ask_dollars"))
        if ask is None and msg.get("yes_ask") is not None:
            ask = float(msg["yes_ask"]) / 100.0
        db.upsert_kalshi_snapshot(
            ticker=ticker,
            ask=ask,
            bid=bid,
            updated_at=datetime.now(UTC).isoformat(),
        )
    return JSONResponse({"ok": True})


@app.post("/scan", response_class=HTMLResponse)
def run_scan(
    request: Request, min_edge_pct: float = Form(2.5), sort: str = Form("date_edge")
):
    active_sort = sort if sort in VALID_SORTS else "date_edge"
    opps = scan_edges(sports=DEFAULT_SPORTS, min_edge=min_edge_pct / 100.0)
    db.upsert_edges(opps)
    return templates.TemplateResponse(
        request,
        "partials/edges.html",
        {
            "edges": _format_edges(
                db.get_open_edges(status="open"), sort_by=active_sort
            ),
            "sort_by": active_sort,
            "edge_view": "open",
            "dismissed_count": db.count_active_dismissed_edges(),
            "max_order": f"{MAX_ORDER_DOLLARS:.2f}",
            "strategies": STRATEGIES,
        },
    )


@app.post("/edges/{ticker}/dismiss", response_class=HTMLResponse)
def dismiss_edge(ticker: str):
    db.set_edge_status(ticker, "dismissed")
    return HTMLResponse("")


@app.post("/edges/{ticker}/restore", response_class=HTMLResponse)
def restore_edge(ticker: str):
    db.set_edge_status(ticker, "open")
    return HTMLResponse("")


@app.post("/edges/{ticker}/bet", response_class=HTMLResponse)
def place_bet(
    request: Request,
    ticker: str,
    price: float = Form(...),
    stake: float = Form(...),
    fair_prob: float = Form(...),
    strategy_name: str = Form("maker_1c_2pct"),
):
    try:
        strat = STRATEGIES.get(strategy_name, STRATEGIES["taker_3pct"])
        res = kalshi_client.place_guarded_yes_order(
            ticker=ticker,
            ask_dollars=price,
            max_cost=Decimal(str(stake)),
            fair_prob=fair_prob,
            prefer_maker=strat.prefer_maker,
            maker_offset=strat.maker_price_offset,
            strategy=strat.name,
        )
    except Exception as exc:
        traceback.print_exc()
        return HTMLResponse(
            f'<div class="p-3 rounded-lg bg-red-950/60 border border-red-700 text-red-200 text-sm font-mono">'
            f"Error: {exc}</div>"
        )
    if not res["ok"]:
        return HTMLResponse(
            f'<div class="p-3 rounded-lg bg-red-950/60 border border-red-700 text-red-200 text-sm">'
            f"Blocked: {res['error']}</div>"
        )
    return HTMLResponse(
        f'<div class="p-3 rounded-lg bg-emerald-950/60 border border-emerald-700 text-emerald-200 text-sm">'
        f"[{res['mode'].upper()} / {res['style']}] Placed {res['contracts']}x {ticker} @ ${res['price']} (${res['cost']}) — ID: {res['order_id']}</div>"
    )


@app.get("/positions", response_class=HTMLResponse)
def positions_partial(request: Request):
    return templates.TemplateResponse(
        request,
        "partials/positions.html",
        {"positions": kalshi_client.list_active_positions()},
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
    except Exception as exc:
        traceback.print_exc()
        res = {"ok": False, "error": str(exc)}

    msg = (
        f"Posted exit: SELL {res['contracts']}x {side} {ticker} @ ${res['price']} — ID: {res['order_id']}"
        if res["ok"]
        else f"Close failed: {res['error']}"
    )
    return templates.TemplateResponse(
        request,
        "partials/positions.html",
        {
            "positions": kalshi_client.list_active_positions(),
            "flash": msg,
            "flash_ok": res["ok"],
        },
    )


@app.get("/orders", response_class=HTMLResponse)
def orders_partial(request: Request):
    return templates.TemplateResponse(
        request,
        "partials/orders.html",
        {"orders": kalshi_client.list_resting_orders()},
    )


@app.post("/orders/{order_id}/amend", response_class=HTMLResponse)
def amend_order_route(
    request: Request,
    order_id: str,
    ticker: str = Form(...),
    price: float = Form(...),
    contracts: float = Form(...),
    side: str = Form("bid"),
    client_order_id: str = Form(""),
):
    res = kalshi_client.amend_order(
        order_id, ticker, price, contracts, side, client_order_id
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
    )
