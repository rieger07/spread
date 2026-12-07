"""Pre-game CLV capture, live prod settlement sync, SVG equity curves, and CSV export."""

from __future__ import annotations

import csv
import html
import io
import math
import statistics
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from spread import db
from spread.alerts import alert_manager
from spread.strategy import format_contracts, format_fee_dollars

TEXT_CSV_COLUMNS = (
    "ticker",
    "team",
    "sport",
    "market_type",
    "matchup",
    "book_source",
    "strategy",
    "order_style",
    "side",
    "status",
    "settlement_result",
)


def _parse_market_price(
    m: dict[str, Any], dollars_key: str, cents_key: str
) -> float | None:
    if m.get(dollars_key) is not None:
        try:
            return float(m[dollars_key])
        except (TypeError, ValueError):
            return None
    if m.get(cents_key) is not None:
        try:
            return float(m[cents_key]) / 100.0
        except (TypeError, ValueError):
            return None
    return None


def _side_closing_price(m: dict[str, Any], order_side: str) -> float | None:
    """Compute side-adjusted mid/ask/last market price in (0, 1) from Kalshi market data."""
    yes_bid = _parse_market_price(m, "yes_bid_dollars", "yes_bid")
    yes_ask = _parse_market_price(m, "yes_ask_dollars", "yes_ask")
    last_price = _parse_market_price(m, "last_price_dollars", "last_price")

    raw_yes: float | None = None
    if (
        yes_bid is not None
        and yes_ask is not None
        and 0.0 < yes_bid <= yes_ask < 1.0
    ):
        raw_yes = (yes_bid + yes_ask) / 2.0
    elif yes_ask is not None and 0.0 < yes_ask < 1.0:
        raw_yes = yes_ask
    elif yes_bid is not None and 0.0 < yes_bid < 1.0:
        raw_yes = yes_bid
    elif last_price is not None and 0.0 < last_price < 1.0:
        raw_yes = last_price

    if raw_yes is None:
        return None
    norm = raw_yes if order_side == "yes" else (1.0 - raw_yes)
    if not (0.01 <= norm <= 0.99):
        return None
    return round(norm, 4)


def capture_pregame_closing_lines(
    mode: str,
    *,
    batch_fetcher: Callable[[list[str]], dict[str, dict[str, Any]]] | None = None,
    now: datetime | None = None,
    window_before_minutes: int = 15,
    window_after_minutes: int = 5,
) -> int:
    """Snapshot live pre-game closing lines within commence_time window before game start."""
    ref_now = now or datetime.now(UTC)
    start_iso = (ref_now - timedelta(minutes=window_after_minutes)).isoformat()
    end_iso = (ref_now + timedelta(minutes=window_before_minutes)).isoformat()

    candidates = db.get_orders_needing_closing_line(mode, start_iso, end_iso)
    if not candidates:
        return 0

    tickers = sorted({str(r["kalshi_ticker"]) for r in candidates if r["kalshi_ticker"]})
    if batch_fetcher is not None:
        markets_by_ticker = batch_fetcher(tickers)
    else:
        from spread.kalshi import kalshi_client

        markets_by_ticker = kalshi_client.fetch_markets_batch(tickers)

    captured = 0
    captured_at = ref_now.isoformat()
    for row in candidates:
        ticker = str(row["kalshi_ticker"])
        m = markets_by_ticker.get(ticker)
        if not m:
            continue
        m_status = str(m.get("status") or "").strip().lower()
        if m_status in ("finalized", "settled"):
            continue
        side = str(row["side"] or "yes").strip().lower()
        closing = _side_closing_price(m, side)
        if closing is None:
            continue
        db.record_closing_line(mode, int(row["id"]), closing, captured_at=captured_at)
        captured += 1
    return captured


def sync_prod_settlements(
    batch_fetcher: Callable[[list[str]], dict[str, dict[str, Any]]] | None = None,
    order_fetcher: Callable[[str], dict[str, Any] | None] | None = None,
) -> dict[str, int]:
    """Verify prod order fill state and settle against finalized Kalshi market outcomes."""
    open_sells = db.get_prod_orders(("open",), order_action="sell")
    active_buys = db.get_prod_orders(("open", "filled"), order_action="buy")
    if not open_sells and not active_buys:
        return {"checked": 0, "settled": 0, "filled": 0, "canceled": 0}

    tickers = sorted(
        {
            str(r["kalshi_ticker"])
            for r in [*open_sells, *active_buys]
            if r["kalshi_ticker"]
        }
    )
    eff_order_fetcher = order_fetcher
    if batch_fetcher is not None:
        markets_by_ticker = batch_fetcher(tickers)
    else:
        from spread.kalshi import kalshi_client

        markets_by_ticker = kalshi_client.fetch_markets_batch(tickers)
        if eff_order_fetcher is None and kalshi_client.configured:
            eff_order_fetcher = kalshi_client.get_order_status

    now = datetime.now(UTC).isoformat()
    settled_count = 0
    filled_count = 0
    canceled_count = 0

    for srow in open_sells:
        s_ticker = str(srow["kalshi_ticker"])
        s_order_id = str(srow["kalshi_order_id"] or "")
        s_handled = False
        if s_order_id and eff_order_fetcher is not None:
            s_info = eff_order_fetcher(s_order_id)
            if s_info is not None:
                s_status = str(s_info.get("status") or "").strip().lower()
                s_fill = Decimal(str(s_info.get("fill_count") or "0")).quantize(
                    Decimal("0.01")
                )
                s_fee_raw = s_info.get("fee_dollars")
                s_orig = Decimal(str(srow["contracts"] or "0")).quantize(
                    Decimal("0.01")
                )
                if s_fill == Decimal("0.00") and s_status in (
                    "canceled",
                    "cancelled",
                    "expired",
                ):
                    db.mark_order_canceled(s_order_id)
                    alert_manager.notify_external_cancel(
                        "prod",
                        s_order_id,
                        s_ticker,
                        str(srow["side"] or "yes").upper(),
                        "SELL",
                        s_status,
                    )
                    canceled_count += 1
                    s_handled = True
                elif s_fill > Decimal("0.00") and (
                    s_status == "executed" or s_fill >= s_orig
                ):
                    sell_price = Decimal(str(srow["price_dollars"])).quantize(
                        Decimal("0.01")
                    )
                    sell_side = str(srow["side"] or "yes").strip().upper()
                    exit_fee = (
                        Decimal(str(s_fee_raw))
                        if s_fee_raw is not None
                        else Decimal(str(srow["fee_dollars"] or "0.00"))
                    )
                    pnl = db.close_prod_position(
                        s_ticker,
                        sell_price,
                        contracts=s_fill,
                        exit_fee=exit_fee,
                        side=sell_side,
                        closed_at=now,
                    )
                    db.mark_order_executed(
                        s_order_id,
                        pnl_dollars=f"{pnl:.2f}" if pnl is not None else None,
                        executed_at=now,
                        fee_dollars=format_fee_dollars(exit_fee),
                    )
                    alert_manager.notify_fill(
                        "prod",
                        s_order_id,
                        s_ticker,
                        f"SELL {sell_side}",
                        f"{sell_price:.2f}",
                        format_contracts(s_fill),
                    )
                    filled_count += 1
                    s_handled = True
        if not s_handled and s_order_id:
            sm = markets_by_ticker.get(s_ticker)
            if sm and str(sm.get("status") or "").strip().lower() in (
                "finalized",
                "settled",
            ):
                db.mark_order_canceled(s_order_id)
                canceled_count += 1

    active = db.get_prod_orders(("open", "filled"), order_action="buy")
    for row in active:
        ticker = str(row["kalshi_ticker"])
        row_status = str(row["status"] or "open").strip().lower()
        order_id = str(row["kalshi_order_id"] or "")
        orig_contracts = Decimal(str(row["contracts"])).quantize(Decimal("0.01"))
        contracts = orig_contracts
        cost = Decimal(row["cost_dollars"])
        fee = Decimal(row["fee_dollars"] or "0.00")

        if row_status == "open" and order_id and eff_order_fetcher is not None:
            ord_info = eff_order_fetcher(order_id)
            if ord_info is not None:
                ord_status = str(ord_info.get("status") or "").strip().lower()
                fill_count = Decimal(str(ord_info.get("fill_count") or "0")).quantize(
                    Decimal("0.01")
                )
                actual_fee_raw = ord_info.get("fee_dollars")
                if fill_count == Decimal("0.00") and ord_status in (
                    "canceled",
                    "cancelled",
                    "expired",
                ):
                    db.mark_order_canceled(order_id)
                    alert_manager.notify_external_cancel(
                        "prod",
                        order_id,
                        ticker,
                        str(row["side"] or "yes").upper(),
                        "BUY",
                        ord_status,
                    )
                    canceled_count += 1
                    continue
                if fill_count > Decimal("0.00"):
                    db.mark_order_filled(order_id)
                    filled_count += 1
                    row_status = "filled"
                    partial = fill_count < orig_contracts and orig_contracts > Decimal("0.00")
                    if partial:
                        contracts = fill_count
                        cost = (
                            fill_count * Decimal(row["price_dollars"])
                        ).quantize(Decimal("0.01"))
                    if actual_fee_raw is not None:
                        fee = Decimal(str(actual_fee_raw))
                    elif partial:
                        fee_quant = (
                            Decimal("0.0001")
                            if fee != fee.quantize(Decimal("0.01"))
                            else Decimal("0.01")
                        )
                        fee = (fee * fill_count / orig_contracts).quantize(fee_quant)
                    if partial or actual_fee_raw is not None:
                        db.update_order_amended(
                            order_id,
                            str(row["price_dollars"]),
                            contracts,
                            f"{cost:.2f}",
                            fee_dollars=format_fee_dollars(fee),
                        )
                    alert_manager.notify_fill(
                        "prod",
                        order_id,
                        ticker,
                        str(row["side"] or "yes").upper(),
                        str(row["price_dollars"]),
                        format_contracts(fill_count),
                    )
                elif ord_status == "resting":
                    continue

        m = markets_by_ticker.get(ticker)
        if not m:
            continue
        m_status = str(m.get("status") or "").strip().lower()
        m_result = str(m.get("result") or "").strip().lower()
        if m_status not in ("finalized", "settled") or m_result not in (
            "yes",
            "no",
            "void",
        ):
            continue

        order_side = str(row["side"] or "yes").strip().lower()
        if m_result == "void":
            pnl = Decimal("0.00")
        elif m_result == order_side:
            pnl = (contracts - cost - fee).quantize(Decimal("0.01"))
        else:
            pnl = -(cost + fee).quantize(Decimal("0.01"))

        closing_price = (
            _side_closing_price(m, order_side) if m_result != "void" else None
        )
        db.settle_prod_order(
            int(row["id"]),
            pnl_dollars=f"{pnl:.2f}",
            result=m_result,
            closing_price=closing_price,
            settled_at=now,
            fee_dollars=format_fee_dollars(fee),
        )
        order_ref = row["kalshi_order_id"] or f"PROD-{row['id']}"
        alert_manager.notify_settlement(
            "prod",
            str(order_ref),
            ticker,
            order_side.upper(),
            m_result,
            f"{pnl:+.2f}",
        )
        settled_count += 1

    return {
        "checked": len(tickers),
        "settled": settled_count,
        "filled": filled_count,
        "canceled": canceled_count,
    }


def _empty_svg(width: int, height: int, aria_label: str, message: str) -> str:
    return (
        f'<svg viewBox="0 0 {width} {height}" class="w-full" role="img" aria-label="{html.escape(aria_label)}">'
        f'<line x1="8" y1="{height // 2}" x2="{width - 8}" y2="{height // 2}" '
        f'stroke="#27272a" stroke-width="1" stroke-dasharray="4 4" />'
        f'<text x="{width // 2}" y="{height // 2 - 6}" text-anchor="middle" '
        f'fill="#71717a" font-size="11" font-family="monospace">{html.escape(message)}</text>'
        f"</svg>"
    )


def render_equity_svg(
    points: list[dict[str, Any]], width: int = 600, height: int = 145
) -> str:
    """Render Realized P&L vs Expected EV curve with +-1/2 sigma variance bands."""
    if not points:
        return _empty_svg(width, height, "Equity Curve Empty", "No settled trades yet")

    pnl_vals = [0.0] + [float(p["cumulative_pnl"]) for p in points]
    has_bands = "cumulative_ev" in points[0] and "upper_2s" in points[0]
    ev_vals = (
        [0.0] + [float(p["cumulative_ev"]) for p in points]
        if has_bands
        else []
    )
    u1_vals = [0.0] + [float(p.get("upper_1s", 0.0)) for p in points] if has_bands else []
    l1_vals = [0.0] + [float(p.get("lower_1s", 0.0)) for p in points] if has_bands else []
    u2_vals = [0.0] + [float(p.get("upper_2s", 0.0)) for p in points] if has_bands else []
    l2_vals = [0.0] + [float(p.get("lower_2s", 0.0)) for p in points] if has_bands else []

    all_vals = [*pnl_vals, *ev_vals, *u2_vals, *l2_vals]
    min_v = min(all_vals)
    max_v = max(all_vals)
    span = max(max_v - min_v, 0.01)

    pad_x = 12.0
    pad_top = 20.0
    pad_bot = 14.0
    plot_w = width - 2 * pad_x
    plot_h = height - pad_top - pad_bot
    n = len(pnl_vals)

    def _x(idx: int) -> float:
        return pad_x + (idx / max(1, n - 1)) * plot_w

    def _y(v: float) -> float:
        return pad_top + plot_h - ((v - min_v) / span) * plot_h

    def _band_poly(top_seq: list[float], bot_seq: list[float], fill: str) -> str:
        top_pts = [f"{_x(i):.1f},{_y(v):.1f}" for i, v in enumerate(top_seq)]
        bot_pts = [
            f"{_x(i):.1f},{_y(v):.1f}"
            for i, v in reversed(list(enumerate(bot_seq)))
        ]
        return f'<polygon fill="{fill}" points="{" ".join([*top_pts, *bot_pts])}" />'

    zero_y = _y(0.0)
    final_val = pnl_vals[-1]
    stroke = "#34d399" if final_val >= 0.0 else "#fb7185"
    pnl_coords = [f"{_x(i):.1f},{_y(v):.1f}" for i, v in enumerate(pnl_vals)]
    last_x, last_y = pnl_coords[-1].split(",")

    bands_svg = ""
    ev_svg = ""
    ev_legend = ""
    if has_bands:
        bands_svg = (
            _band_poly(u2_vals, l2_vals, "rgba(99, 102, 241, 0.10)")
            + _band_poly(u1_vals, l1_vals, "rgba(99, 102, 241, 0.18)")
        )
        ev_coords = [f"{_x(i):.1f},{_y(v):.1f}" for i, v in enumerate(ev_vals)]
        ev_svg = (
            f'<polyline fill="none" stroke="#818cf8" stroke-width="1.5" '
            f'stroke-dasharray="4 3" points="{" ".join(ev_coords)}" />'
        )
        ev_legend = f" · Exp ${ev_vals[-1]:+.2f} (±1σ/2σ)"

    return (
        f'<svg viewBox="0 0 {width} {height}" class="w-full" role="img" aria-label="Cumulative Realized PnL">'
        f"{bands_svg}"
        f'<line x1="{pad_x:.1f}" y1="{zero_y:.1f}" x2="{width - pad_x:.1f}" y2="{zero_y:.1f}" '
        f'stroke="#3f3f46" stroke-width="1" stroke-dasharray="3 3" />'
        f"{ev_svg}"
        f'<polyline fill="none" stroke="{stroke}" stroke-width="2" '
        f'stroke-linecap="round" stroke-linejoin="round" points="{" ".join(pnl_coords)}" />'
        f'<circle cx="{last_x}" cy="{last_y}" r="3" fill="{stroke}" />'
        f'<text x="{pad_x:.1f}" y="11" fill="#71717a" font-size="10" font-family="monospace">'
        f"Range ${min_v:+.2f} .. ${max_v:+.2f}</text>"
        f'<text x="{width - pad_x:.1f}" y="11" text-anchor="end" fill="{stroke}" '
        f'font-size="10" font-family="monospace">Net ${final_val:+.2f}{ev_legend}</text>'
        f"</svg>"
    )


def render_drawdown_svg(
    points: list[dict[str, Any]], width: int = 600, height: int = 100
) -> str:
    """Render underwater peak-to-trough drawdown curve (USD)."""
    if not points:
        return _empty_svg(width, height, "Drawdown Curve Empty", "No settled trades yet")

    dd_vals = [0.0] + [min(0.0, float(p.get("drawdown", 0.0))) for p in points]
    min_dd = min(dd_vals)
    span = max(0.0 - min_dd, 0.01)

    pad_x = 12.0
    pad_top = 18.0
    pad_bot = 10.0
    plot_w = width - 2 * pad_x
    plot_h = height - pad_top - pad_bot
    n = len(dd_vals)

    def _x(idx: int) -> float:
        return pad_x + (idx / max(1, n - 1)) * plot_w

    def _y(v: float) -> float:
        return pad_top + plot_h - ((v - min_dd) / span) * plot_h

    top_y = _y(0.0)
    coords = [f"{_x(i):.1f},{_y(v):.1f}" for i, v in enumerate(dd_vals)]
    area_pts = [f"{pad_x:.1f},{top_y:.1f}", *coords, f"{_x(n - 1):.1f},{top_y:.1f}"]
    cur_dd = dd_vals[-1]

    return (
        f'<svg viewBox="0 0 {width} {height}" class="w-full" role="img" aria-label="Drawdown Curve">'
        f'<line x1="{pad_x:.1f}" y1="{top_y:.1f}" x2="{width - pad_x:.1f}" y2="{top_y:.1f}" '
        f'stroke="#3f3f46" stroke-width="1" stroke-dasharray="3 3" />'
        f'<polygon fill="rgba(251, 113, 133, 0.16)" points="{" ".join(area_pts)}" />'
        f'<polyline fill="none" stroke="#fb7185" stroke-width="1.8" '
        f'stroke-linecap="round" stroke-linejoin="round" points="{" ".join(coords)}" />'
        f'<text x="{pad_x:.1f}" y="11" fill="#71717a" font-size="10" font-family="monospace">'
        f"Max DD ${min_dd:.2f}</text>"
        f'<text x="{width - pad_x:.1f}" y="11" text-anchor="end" fill="#fda4af" '
        f'font-size="10" font-family="monospace">Current ${cur_dd:.2f}</text>'
        f"</svg>"
    )


def render_rolling_clv_svg(
    points: list[dict[str, Any]], width: int = 600, height: int = 125
) -> str:
    """Render rolling Closing Line Value vs claimed Entry Net Edge trend."""
    if len(points) < 2:
        return _empty_svg(
            width, height, "Rolling CLV Empty", "Need >= 2 CLV samples to chart rolling trend"
        )

    clv_vals = [float(p["rolling_clv"]) for p in points]
    edge_vals = [
        float(p["rolling_edge"])
        for p in points
        if p.get("rolling_edge") is not None
    ]
    all_vals = [*clv_vals, *edge_vals, 0.0]
    min_v = min(all_vals)
    max_v = max(all_vals)
    span = max(max_v - min_v, 0.5)

    pad_x = 12.0
    pad_top = 20.0
    pad_bot = 12.0
    plot_w = width - 2 * pad_x
    plot_h = height - pad_top - pad_bot
    n = len(points)

    def _x(idx: int) -> float:
        return pad_x + (idx / max(1, n - 1)) * plot_w

    def _y(v: float) -> float:
        return pad_top + plot_h - ((v - min_v) / span) * plot_h

    zero_y = _y(0.0)
    clv_coords = [f"{_x(i):.1f},{_y(float(p['rolling_clv'])):.1f}" for i, p in enumerate(points)]
    latest_clv = clv_vals[-1]
    clv_stroke = "#34d399" if latest_clv >= 0.0 else "#fb7185"

    edge_coords = [
        f"{_x(i):.1f},{_y(float(p['rolling_edge'])):.1f}"
        for i, p in enumerate(points)
        if p.get("rolling_edge") is not None
    ]
    edge_poly = (
        f'<polyline fill="none" stroke="#818cf8" stroke-width="1.5" '
        f'stroke-dasharray="4 3" points="{" ".join(edge_coords)}" />'
        if len(edge_coords) >= 2
        else ""
    )

    return (
        f'<svg viewBox="0 0 {width} {height}" class="w-full" role="img" aria-label="Rolling CLV vs Entry Edge">'
        f'<line x1="{pad_x:.1f}" y1="{zero_y:.1f}" x2="{width - pad_x:.1f}" y2="{zero_y:.1f}" '
        f'stroke="#3f3f46" stroke-width="1" stroke-dasharray="3 3" />'
        f"{edge_poly}"
        f'<polyline fill="none" stroke="{clv_stroke}" stroke-width="2" '
        f'stroke-linecap="round" stroke-linejoin="round" points="{" ".join(clv_coords)}" />'
        f'<text x="{pad_x:.1f}" y="11" fill="#818cf8" font-size="10" font-family="monospace">'
        f"Dashed: Entry Edge · Window {int(points[-1].get('window', len(points)))}</text>"
        f'<text x="{width - pad_x:.1f}" y="11" text-anchor="end" fill="{clv_stroke}" '
        f'font-size="10" font-family="monospace">Latest CLV {latest_clv:+.2f}%</text>'
        f"</svg>"
    )


def render_calibration_svg(
    buckets: list[dict[str, Any]], width: int = 600, height: int = 140
) -> str:
    """Render probability calibration plot (Predicted Fair Prob vs Actual Win Rate)."""
    active = [b for b in buckets if int(b.get("n") or 0) > 0]
    if not active:
        return _empty_svg(
            width, height, "Calibration Empty", "No binary settled trades yet"
        )

    pad_l = 32.0
    pad_r = 16.0
    pad_top = 20.0
    pad_bot = 20.0
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_top - pad_bot

    def _x(pct: float) -> float:
        return pad_l + (max(0.0, min(100.0, pct)) / 100.0) * plot_w

    def _y(pct: float) -> float:
        return pad_top + plot_h - (max(0.0, min(100.0, pct)) / 100.0) * plot_h

    diag = (
        f'<line x1="{_x(0):.1f}" y1="{_y(0):.1f}" x2="{_x(100):.1f}" y2="{_y(100):.1f}" '
        f'stroke="#3f3f46" stroke-width="1" stroke-dasharray="4 4" />'
    )
    mid_grid = (
        f'<line x1="{_x(0):.1f}" y1="{_y(50):.1f}" x2="{_x(100):.1f}" y2="{_y(50):.1f}" '
        f'stroke="#27272a" stroke-width="1" />'
        f'<line x1="{_x(50):.1f}" y1="{_y(0):.1f}" x2="{_x(50):.1f}" y2="{_y(100):.1f}" '
        f'stroke="#27272a" stroke-width="1" />'
    )

    kalshi_dots: list[str] = []
    model_pts: list[str] = []
    model_dots: list[str] = []
    for b in active:
        mx = _x(float(b["avg_pred_pct"]))
        my = _y(float(b["actual_win_pct"]))
        model_pts.append(f"{mx:.1f},{my:.1f}")
        model_dots.append(f'<circle cx="{mx:.1f}" cy="{my:.1f}" r="3.5" fill="#34d399" />')
        if b.get("avg_kalshi_pct") is not None:
            kx = _x(float(b["avg_kalshi_pct"]))
            kalshi_dots.append(
                f'<circle cx="{kx:.1f}" cy="{my:.1f}" r="2.8" fill="#71717a" />'
            )

    model_line = (
        f'<polyline fill="none" stroke="#34d399" stroke-width="1.8" points="{" ".join(model_pts)}" />'
        if len(model_pts) >= 2
        else ""
    )

    ticks = (
        f'<text x="4" y="{_y(100) + 3:.1f}" fill="#71717a" font-size="9" font-family="monospace">100%</text>'
        f'<text x="10" y="{_y(50) + 3:.1f}" fill="#71717a" font-size="9" font-family="monospace">50%</text>'
        f'<text x="16" y="{_y(0) + 3:.1f}" fill="#71717a" font-size="9" font-family="monospace">0%</text>'
        f'<text x="{_x(50):.1f}" y="{height - 4}" text-anchor="middle" fill="#71717a" font-size="9" font-family="monospace">'
        f"50% Predicted Win Prob</text>"
    )

    return (
        f'<svg viewBox="0 0 {width} {height}" class="w-full" role="img" aria-label="Probability Calibration">'
        f"{mid_grid}{diag}{model_line}"
        f'{"".join(kalshi_dots)}{"".join(model_dots)}{ticks}'
        f'<text x="{pad_l:.1f}" y="11" fill="#34d399" font-size="10" font-family="monospace">'
        f"Green: Model Fair Prob · Gray: Kalshi Entry · Dashed: Ideal y=x</text>"
        f"</svg>"
    )


def render_monthly_bars_svg(
    monthly_rows: list[dict[str, Any]], width: int = 600, height: int = 135
) -> str:
    """Render grouped monthly Realized P&L vs Expected EV bar chart."""
    if not monthly_rows:
        return _empty_svg(
            width, height, "Monthly PnL Empty", "No settled trades yet"
        )

    vals = [0.0]
    for r in monthly_rows:
        vals.append(float(r["pnl_float"]))
        vals.append(float(r["expected_ev_float"]))
    min_v = min(vals)
    max_v = max(vals)
    span = max(max_v - min_v, 0.01)

    pad_x = 14.0
    pad_top = 20.0
    pad_bot = 20.0
    plot_w = width - 2 * pad_x
    plot_h = height - pad_top - pad_bot

    def _y(v: float) -> float:
        return pad_top + plot_h - ((v - min_v) / span) * plot_h

    zero_y = _y(0.0)
    m_count = len(monthly_rows)
    slot_w = plot_w / max(1, m_count)
    bar_w = min(22.0, max(5.0, slot_w * 0.30))
    gap = min(4.0, bar_w * 0.25)

    bars: list[str] = []
    labels: list[str] = []
    for idx, r in enumerate(monthly_rows):
        cx = pad_x + (idx + 0.5) * slot_w
        ev_v = float(r["expected_ev_float"])
        pnl_v = float(r["pnl_float"])

        ev_y = _y(max(0.0, ev_v))
        ev_h = max(1.5, abs(_y(ev_v) - zero_y))
        bars.append(
            f'<rect x="{cx - bar_w - gap / 2:.1f}" y="{ev_y:.1f}" '
            f'width="{bar_w:.1f}" height="{ev_h:.1f}" rx="2" fill="#818cf8" opacity="0.85" />'
        )

        pnl_y = _y(max(0.0, pnl_v))
        pnl_h = max(1.5, abs(_y(pnl_v) - zero_y))
        pnl_fill = "#34d399" if pnl_v >= 0.0 else "#fb7185"
        bars.append(
            f'<rect x="{cx + gap / 2:.1f}" y="{pnl_y:.1f}" '
            f'width="{bar_w:.1f}" height="{pnl_h:.1f}" rx="2" fill="{pnl_fill}" />'
        )

        label = html.escape(str(r["month"])[2:])
        labels.append(
            f'<text x="{cx:.1f}" y="{height - 5}" text-anchor="middle" '
            f'fill="#71717a" font-size="9" font-family="monospace">{label}</text>'
        )

    return (
        f'<svg viewBox="0 0 {width} {height}" class="w-full" role="img" aria-label="Monthly PnL vs Expected EV">'
        f'<line x1="{pad_x:.1f}" y1="{zero_y:.1f}" x2="{width - pad_x:.1f}" y2="{zero_y:.1f}" '
        f'stroke="#3f3f46" stroke-width="1" />'
        f'{"".join(bars)}{"".join(labels)}'
        f'<text x="{pad_x:.1f}" y="11" fill="#818cf8" font-size="10" font-family="monospace">'
        f"Indigo: Exp EV</text>"
        f'<text x="{width - pad_x:.1f}" y="11" text-anchor="end" fill="#34d399" '
        f'font-size="10" font-family="monospace">Green/Rose: Realized P&amp;L</text>'
        f"</svg>"
    )


def _parse_iso_dt(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt


def _one_sided_p_value(z: float) -> float:
    return max(0.0, min(1.0, 0.5 * math.erfc(z / math.sqrt(2.0))))


def _format_p_value(p: float | None) -> str:
    if p is None:
        return "—"
    if p < 0.001:
        return "< 0.001"
    return f"{p:.3f}"


def _summarize_bucket(label: str, items: list[dict[str, Any]]) -> dict[str, Any]:
    wins = sum(1 for x in items if (x["pnl_float"] or 0.0) > 0.0)
    losses = sum(1 for x in items if (x["pnl_float"] or 0.0) < 0.0)
    staked = sum((Decimal(x["cost"]) + Decimal(x["fee"]) for x in items), Decimal("0.00"))
    fees = sum(
        (Decimal(x["fee"]) + Decimal(x.get("exit_fee") or "0.00") for x in items),
        Decimal("0.00"),
    )
    pnl = sum((Decimal(x["pnl"]) for x in items if x["pnl"] is not None), Decimal("0.00"))
    exp_ev = sum((Decimal(x["expected_ev"]) for x in items), Decimal("0.00")).quantize(
        Decimal("0.01")
    )
    edge_vals = [x["entry_net_edge_pct"] for x in items if x["entry_net_edge_pct"] is not None]
    avg_edge = round(sum(edge_vals) / len(edge_vals), 2) if edge_vals else None
    pre_clv = [
        float(x["clv_pct"])
        for x in items
        if x["clv_is_pregame"] and x["clv_pct"] is not None
    ]
    clv_vals = pre_clv or [float(x["clv_pct"]) for x in items if x["clv_pct"] is not None]
    avg_clv = round(sum(clv_vals) / len(clv_vals), 2) if clv_vals else None
    roi_pct = round((float(pnl) / float(staked)) * 100.0, 1) if staked > Decimal("0.00") else None
    return {
        "label": label,
        "trades": len(items),
        "wins": wins,
        "losses": losses,
        "staked": f"{staked:.2f}",
        "fees": f"{fees:.2f}",
        "avg_entry_edge_pct": avg_edge,
        "avg_clv_pct": avg_clv,
        "expected_ev": f"{exp_ev:+.2f}",
        "expected_ev_float": float(exp_ev),
        "expected_ev_positive": exp_ev >= Decimal("0.00"),
        "pnl": f"{pnl:+.2f}",
        "pnl_float": float(pnl),
        "pnl_positive": pnl >= Decimal("0.00"),
        "roi_pct": roi_pct,
    }


def _build_execution_rows(all_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups = [
        ("Maker", [x for x in all_items if x.get("order_style") == "maker"]),
        ("Taker", [x for x in all_items if x.get("order_style") != "maker"]),
        ("All", all_items),
    ]
    rows: list[dict[str, Any]] = []
    for label, subset in groups:
        filled_rows = [
            x for x in subset if x["status"] in ("filled", "settled", "closed")
        ]
        open_resting = [x for x in subset if x["status"] in ("open", "resting")]
        canceled_rows = [x for x in subset if x["status"] == "canceled"]
        decided = len(filled_rows) + len(canceled_rows)
        fill_rate = (
            round((len(filled_rows) / decided) * 100.0, 1) if decided > 0 else None
        )

        staked_filled = sum((float(x["cost"]) for x in filled_rows), 0.0)
        fees_filled = sum((float(x["fee"]) for x in filled_rows), 0.0)
        avg_fee_pct = (
            round((fees_filled / staked_filled) * 100.0, 2)
            if staked_filled > 0.0
            else None
        )

        edge_vals = [
            float(x["entry_net_edge_pct"])
            for x in subset
            if x["status"] != "canceled" and x["entry_net_edge_pct"] is not None
        ]
        avg_edge = round(sum(edge_vals) / len(edge_vals), 2) if edge_vals else None

        filled_pre_clv = [
            float(x["clv_pct"])
            for x in filled_rows
            if x["clv_is_pregame"] and x["clv_pct"] is not None
        ]
        filled_clv_vals = filled_pre_clv or [
            float(x["clv_pct"]) for x in filled_rows if x["clv_pct"] is not None
        ]
        filled_clv = (
            round(sum(filled_clv_vals) / len(filled_clv_vals), 2)
            if filled_clv_vals
            else None
        )

        canceled_pre_clv = [
            float(x["clv_pct"])
            for x in canceled_rows
            if x["clv_is_pregame"] and x["clv_pct"] is not None
        ]
        canceled_clv_vals = canceled_pre_clv or [
            float(x["clv_pct"]) for x in canceled_rows if x["clv_pct"] is not None
        ]
        canceled_clv = (
            round(sum(canceled_clv_vals) / len(canceled_clv_vals), 2)
            if canceled_clv_vals
            else None
        )
        adv_gap = (
            round(filled_clv - canceled_clv, 2)
            if filled_clv is not None and canceled_clv is not None
            else None
        )

        fill_mins: list[float] = []
        for x in filled_rows:
            c_dt = _parse_iso_dt(x.get("created_at"))
            f_dt = _parse_iso_dt(x.get("filled_at"))
            if c_dt is not None and f_dt is not None and f_dt >= c_dt:
                fill_mins.append((f_dt - c_dt).total_seconds() / 60.0)
        avg_fill_minutes = (
            round(sum(fill_mins) / len(fill_mins), 1) if fill_mins else None
        )

        rows.append(
            {
                "label": label,
                "placed": len(subset),
                "filled": len(filled_rows),
                "open_resting": len(open_resting),
                "canceled": len(canceled_rows),
                "fill_rate_pct": fill_rate,
                "avg_fee_pct": avg_fee_pct,
                "avg_entry_edge_pct": avg_edge,
                "filled_clv_pct": filled_clv,
                "canceled_clv_pct": canceled_clv,
                "adverse_selection_gap_pct": adv_gap,
                "avg_fill_minutes": avg_fill_minutes,
            }
        )
    return rows


def _build_scalp_vs_hold_rows(settled: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups = [
        ("Scalped (Closed)", "closed", [x for x in settled if x["status"] == "closed"]),
        ("Held (Settled)", "settled", [x for x in settled if x["status"] == "settled"]),
        ("All Completed", "all", settled),
    ]
    rows: list[dict[str, Any]] = []
    for label, cohort_key, subset in groups:
        base = _summarize_bucket(label, subset)
        pnl_float = float(base["pnl_float"])
        ev_float = float(base["expected_ev_float"])
        pnl_vs_ev = round(pnl_float - ev_float, 2)
        ev_capture_pct = (
            round((pnl_float / ev_float) * 100.0, 1)
            if abs(ev_float) >= 0.01
            else None
        )

        lh_vals: list[float] = []
        for x in subset:
            s_dt = _parse_iso_dt(x.get("settled_at"))
            c_dt = _parse_iso_dt(x.get("created_at"))
            f_dt = _parse_iso_dt(x.get("filled_at"))
            start_dt = f_dt if (f_dt is not None and s_dt is not None and f_dt <= s_dt) else c_dt
            if start_dt is not None and s_dt is not None and s_dt >= start_dt:
                lh_vals.append((s_dt - start_dt).total_seconds() / 3600.0)

        avg_lockup_hours = round(sum(lh_vals) / len(lh_vals), 1) if lh_vals else None
        roi_pct = base["roi_pct"]
        if avg_lockup_hours is not None and avg_lockup_hours > 0.0:
            wt = round(168.0 / avg_lockup_hours, 2)
            at = round(8760.0 / avg_lockup_hours, 1)
            weekly_turnover: float | None = wt
            annualized_turnover: float | None = at
            weekly_roi_pct = (
                round(float(roi_pct) * wt, 1)
                if roi_pct is not None
                else None
            )
            annualized_roi_pct = (
                round(float(roi_pct) * at, 1)
                if roi_pct is not None
                else None
            )
        else:
            weekly_turnover = None
            annualized_turnover = None
            weekly_roi_pct = None
            annualized_roi_pct = None

        rows.append(
            {
                **base,
                "cohort_key": cohort_key,
                "pnl_vs_ev": f"{pnl_vs_ev:+.2f}",
                "pnl_vs_ev_float": pnl_vs_ev,
                "pnl_vs_ev_positive": pnl_vs_ev >= 0.0,
                "ev_capture_pct": ev_capture_pct,
                "avg_lockup_hours": avg_lockup_hours,
                "weekly_turnover": weekly_turnover,
                "annualized_turnover": annualized_turnover,
                "weekly_roi_pct": weekly_roi_pct,
                "annualized_roi_pct": annualized_roi_pct,
            }
        )
    return rows


def _build_mm_attribution(
    settled: list[dict[str, Any]],
    *,
    min_paper_roundtrips: int = 100,
) -> dict[str, Any]:
    """Decompose two-sided MM realized P&L into Paired Spread Capture vs Unpaired Inventory P&L."""
    mm_items = [
        x for x in settled if str(x.get("strategy") or "").strip() == db.MM_STRATEGY_NAME
    ]
    by_ticker: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in mm_items:
        by_ticker[str(item.get("ticker") or "")].append(item)

    paired_contracts_total = 0.0
    unpaired_contracts_total = 0.0
    paired_pnl_total = 0.0
    unpaired_pnl_total = 0.0
    paired_staked_total = 0.0
    unpaired_staked_total = 0.0
    paired_fees_total = 0.0
    unpaired_fees_total = 0.0
    round_trips = 0

    for _ticker, items in by_ticker.items():
        yes_legs = [x for x in items if str(x.get("side") or "").upper() == "YES"]
        no_legs = [x for x in items if str(x.get("side") or "").upper() == "NO"]

        yes_qty = sum(float(x.get("contracts") or 0.0) for x in yes_legs)
        no_qty = sum(float(x.get("contracts") or 0.0) for x in no_legs)
        yes_cost = sum(float(x.get("cost") or 0.0) for x in yes_legs)
        no_cost = sum(float(x.get("cost") or 0.0) for x in no_legs)
        yes_fee = sum(float(x.get("total_fee") or x.get("fee") or 0.0) for x in yes_legs)
        no_fee = sum(float(x.get("total_fee") or x.get("fee") or 0.0) for x in no_legs)
        market_pnl = sum(float(x.get("pnl_float") or 0.0) for x in items)

        is_void = any(
            str(x.get("settlement_result") or "").upper() == "VOID" for x in items
        )

        paired_qty = min(yes_qty, no_qty)
        unpaired_qty = abs(yes_qty - no_qty)

        if paired_qty > 1e-9:
            yes_unit_cost = yes_cost / yes_qty if yes_qty > 0.0 else 0.0
            no_unit_cost = no_cost / no_qty if no_qty > 0.0 else 0.0
            yes_unit_fee = yes_fee / yes_qty if yes_qty > 0.0 else 0.0
            no_unit_fee = no_fee / no_qty if no_qty > 0.0 else 0.0

            p_staked = paired_qty * (yes_unit_cost + no_unit_cost)
            p_fees = paired_qty * (yes_unit_fee + no_unit_fee)
            p_pnl = 0.0 if is_void else (paired_qty * 1.0 - p_staked - p_fees)

            u_pnl = market_pnl - p_pnl
            u_staked = max(0.0, (yes_cost + no_cost) - p_staked)
            u_fees = max(0.0, (yes_fee + no_fee) - p_fees)

            paired_contracts_total += paired_qty
            unpaired_contracts_total += unpaired_qty
            paired_pnl_total += p_pnl
            unpaired_pnl_total += u_pnl
            paired_staked_total += p_staked
            unpaired_staked_total += u_staked
            paired_fees_total += p_fees
            unpaired_fees_total += u_fees
            round_trips += min(len(yes_legs), len(no_legs))
        else:
            unpaired_contracts_total += unpaired_qty
            unpaired_pnl_total += market_pnl
            unpaired_staked_total += yes_cost + no_cost
            unpaired_fees_total += yes_fee + no_fee

    total_pnl = round(paired_pnl_total + unpaired_pnl_total, 2)
    paired_pnl_r = round(paired_pnl_total, 2)
    unpaired_pnl_r = round(unpaired_pnl_total, 2)
    total_staked = round(paired_staked_total + unpaired_staked_total, 2)
    total_fees = round(paired_fees_total + unpaired_fees_total, 2)

    paired_roi = (
        round((paired_pnl_total / paired_staked_total) * 100.0, 1)
        if paired_staked_total > 0.0
        else None
    )
    unpaired_roi = (
        round((unpaired_pnl_total / unpaired_staked_total) * 100.0, 1)
        if unpaired_staked_total > 0.0
        else None
    )
    total_roi = (
        round((total_pnl / total_staked) * 100.0, 1) if total_staked > 0.0 else None
    )

    req_rt = max(1, int(min_paper_roundtrips))
    gate_passed = (
        round_trips >= req_rt and total_pnl > 0.0 and paired_pnl_r > 0.0
    )

    rows = [
        {
            "key": "paired",
            "label": "Paired Spread Capture",
            "contracts": round(paired_contracts_total, 2),
            "round_trips": round_trips,
            "staked": f"{paired_staked_total:.2f}",
            "fees": f"{paired_fees_total:.2f}",
            "pnl": f"{paired_pnl_r:+.2f}",
            "pnl_float": paired_pnl_r,
            "pnl_positive": paired_pnl_r >= 0.0,
            "roi_pct": paired_roi,
        },
        {
            "key": "unpaired",
            "label": "Unpaired / Skewed Inventory",
            "contracts": round(unpaired_contracts_total, 2),
            "round_trips": 0,
            "staked": f"{unpaired_staked_total:.2f}",
            "fees": f"{unpaired_fees_total:.2f}",
            "pnl": f"{unpaired_pnl_r:+.2f}",
            "pnl_float": unpaired_pnl_r,
            "pnl_positive": unpaired_pnl_r >= 0.0,
            "roi_pct": unpaired_roi,
        },
        {
            "key": "total",
            "label": "Total Two-Sided MM",
            "contracts": round(paired_contracts_total + unpaired_contracts_total, 2),
            "round_trips": round_trips,
            "staked": f"{total_staked:.2f}",
            "fees": f"{total_fees:.2f}",
            "pnl": f"{total_pnl:+.2f}",
            "pnl_float": total_pnl,
            "pnl_positive": total_pnl >= 0.0,
            "roi_pct": total_roi,
        },
    ]

    return {
        "total_trades": len(mm_items),
        "markets_count": len(by_ticker),
        "round_trips": round_trips,
        "paired_contracts": round(paired_contracts_total, 2),
        "unpaired_contracts": round(unpaired_contracts_total, 2),
        "paired_pnl": f"{paired_pnl_r:+.2f}",
        "paired_pnl_float": paired_pnl_r,
        "paired_pnl_positive": paired_pnl_r >= 0.0,
        "unpaired_pnl": f"{unpaired_pnl_r:+.2f}",
        "unpaired_pnl_float": unpaired_pnl_r,
        "unpaired_pnl_positive": unpaired_pnl_r >= 0.0,
        "total_pnl": f"{total_pnl:+.2f}",
        "total_pnl_float": total_pnl,
        "total_pnl_positive": total_pnl >= 0.0,
        "total_staked": f"{total_staked:.2f}",
        "total_fees": f"{total_fees:.2f}",
        "roi_pct": total_roi,
        "go_live_gate": {
            "required_roundtrips": req_rt,
            "completed_roundtrips": round_trips,
            "net_positive": total_pnl > 0.0 and paired_pnl_r > 0.0,
            "passed": gate_passed,
            "total_pnl": f"{total_pnl:+.2f}",
            "paired_pnl": f"{paired_pnl_r:+.2f}",
        },
        "rows": rows,
    }


def get_mm_paper_go_live_status(
    *, min_roundtrips: int | None = None
) -> dict[str, Any]:
    """Evaluate mandatory paper go-live gate (>= 100 positive paper MM round-trips)."""
    from spread import kalshi as kalshi_mod

    req = (
        int(kalshi_mod.MM_MIN_PAPER_ROUNDTRIPS)
        if min_roundtrips is None
        else int(min_roundtrips)
    )
    paper_items = db.get_trade_history("paper", date_range="all", limit=50000)
    settled = [
        x
        for x in paper_items
        if x["status"] in ("closed", "settled") and x["pnl_float"] is not None
    ]
    attr = _build_mm_attribution(settled, min_paper_roundtrips=req)
    return dict(attr["go_live_gate"])


def _build_proof_report(
    all_items: list[dict[str, Any]],
    *,
    api_monthly_cost: float = 30.0,
    kelly_fraction: float = 0.25,
) -> dict[str, Any]:
    settled = sorted(
        [
            x
            for x in all_items
            if x["status"] in ("closed", "settled") and x["pnl_float"] is not None
        ],
        key=lambda x: ((x.get("settled_at") or x.get("created_at") or ""), int(x["id"])),
    )

    cum_pnl = 0.0
    cum_ev = 0.0
    cum_var_model = 0.0
    cum_var_null = 0.0
    peak = 0.0
    min_dd = 0.0
    cur_streak = 0
    max_loss_streak = 0
    gross_wins = 0.0
    gross_losses = 0.0
    total_fees = 0.0
    total_staked = 0.0
    lockup_hours: list[float] = []
    equity_series: list[dict[str, Any]] = []

    for x in settled:
        pnl = float(x["pnl_float"])
        q = max(0.0, float(x["contracts"]))
        p_entry = min(0.99, max(0.01, float(x["price"])))
        p_model = min(0.99, max(0.01, float(x["fair_prob"]) / 100.0))
        fee_v = float(x["fee"]) + float(x.get("exit_fee") or 0.0)
        cost_v = float(x["cost"])
        total_fees += fee_v
        total_staked += cost_v + fee_v

        if x.get("settlement_result") == "VOID":
            ev = 0.0
            var_model = 0.0
            var_null = 0.0
        else:
            ev = float(x["expected_ev_float"])
            var_model = (q**2) * p_model * (1.0 - p_model)
            var_null = (q**2) * p_entry * (1.0 - p_entry)

        if pnl > 0:
            gross_wins += pnl
            cur_streak = 0
        elif pnl < 0:
            gross_losses += abs(pnl)
            cur_streak += 1
            max_loss_streak = max(max_loss_streak, cur_streak)

        c_dt = _parse_iso_dt(x.get("created_at"))
        s_dt = _parse_iso_dt(x.get("settled_at"))
        if c_dt is not None and s_dt is not None and s_dt >= c_dt:
            lockup_hours.append((s_dt - c_dt).total_seconds() / 3600.0)

        cum_pnl += pnl
        cum_ev += ev
        cum_var_model += var_model
        cum_var_null += var_null
        peak = max(peak, cum_pnl)
        dd = cum_pnl - peak
        min_dd = min(min_dd, dd)
        sigma = math.sqrt(cum_var_model)

        equity_series.append(
            {
                "ts": x.get("settled_at") or x.get("created_at"),
                "ticker": x["ticker"],
                "cumulative_pnl": round(cum_pnl, 2),
                "cumulative_ev": round(cum_ev, 2),
                "upper_1s": round(cum_ev + sigma, 2),
                "lower_1s": round(cum_ev - sigma, 2),
                "upper_2s": round(cum_ev + 2.0 * sigma, 2),
                "lower_2s": round(cum_ev - 2.0 * sigma, 2),
                "drawdown": round(dd, 2),
            }
        )

    cur_dd = equity_series[-1]["drawdown"] if equity_series else 0.0
    pnl_z_vs_zero = (
        round(cum_pnl / math.sqrt(cum_var_null), 2) if cum_var_null > 0 else None
    )
    pnl_p_vs_zero = (
        _one_sided_p_value(pnl_z_vs_zero) if pnl_z_vs_zero is not None else None
    )
    pnl_z_vs_ev = (
        round((cum_pnl - cum_ev) / math.sqrt(cum_var_model), 2)
        if cum_var_model > 0
        else None
    )
    profit_factor = (
        round(gross_wins / gross_losses, 2) if gross_losses > 0.0 else None
    )
    gross_pre_fee = cum_pnl + total_fees
    fee_drag_pct = (
        round((total_fees / gross_pre_fee) * 100.0, 1)
        if gross_pre_fee > 0.0
        else None
    )
    fee_pct_of_staked = (
        round((total_fees / total_staked) * 100.0, 2)
        if total_staked > 0.0
        else None
    )
    avg_lockup_hours = (
        round(sum(lockup_hours) / len(lockup_hours), 1) if lockup_hours else None
    )

    # CLV significance & rolling trend
    non_canceled = [x for x in all_items if x["status"] != "canceled"]
    pregame_clv_rows = [
        x
        for x in non_canceled
        if x["clv_is_pregame"] and x["clv_pct"] is not None
    ]
    pregame_clv_n = len(pregame_clv_rows)
    clv_stats_is_pregame = pregame_clv_n > 0
    clv_source_rows = (
        pregame_clv_rows
        if pregame_clv_n > 0
        else [x for x in settled if x["clv_pct"] is not None]
    )
    clv_source_rows = sorted(
        clv_source_rows,
        key=lambda x: (
            (x.get("closing_captured_at") or x.get("settled_at") or x.get("created_at") or ""),
            int(x["id"]),
        ),
    )
    clv_vals = [float(x["clv_pct"]) for x in clv_source_rows]
    clv_n = len(clv_vals)
    clv_mean_pct = round(sum(clv_vals) / clv_n, 2) if clv_n > 0 else None
    clv_median_pct = round(statistics.median(clv_vals), 2) if clv_n > 0 else None
    beat_close_pct = (
        round((sum(1 for v in clv_vals if v > 0.0) / clv_n) * 100.0, 1)
        if clv_n > 0
        else None
    )
    clv_t_stat: float | None = None
    clv_p_value: float | None = None
    if clv_n >= 2:
        sd = statistics.stdev(clv_vals)
        se = sd / math.sqrt(clv_n)
        if se > 1e-9:
            clv_t_stat = round((sum(clv_vals) / clv_n) / se, 2)
            clv_p_value = _one_sided_p_value(clv_t_stat)

    src_edge_vals = [
        float(x["entry_net_edge_pct"])
        for x in clv_source_rows
        if x.get("entry_net_edge_pct") is not None
    ]
    src_avg_edge = (
        sum(src_edge_vals) / len(src_edge_vals) if src_edge_vals else None
    )
    clv_capture_ratio_pct = (
        round((clv_mean_pct / src_avg_edge) * 100.0, 1)
        if clv_mean_pct is not None and src_avg_edge is not None and src_avg_edge > 0.05
        else None
    )

    rolling_clv_series: list[dict[str, Any]] = []
    if clv_n >= 2:
        win = min(25, max(3, clv_n // 3))
        for idx in range(clv_n):
            chunk = clv_source_rows[max(0, idx - win + 1) : idx + 1]
            r_clv = round(sum(float(r["clv_pct"]) for r in chunk) / len(chunk), 2)
            e_chunk = [
                float(r["entry_net_edge_pct"])
                for r in chunk
                if r.get("entry_net_edge_pct") is not None
            ]
            r_edge = round(sum(e_chunk) / len(e_chunk), 2) if e_chunk else None
            rolling_clv_series.append(
                {
                    "idx": idx + 1,
                    "window": win,
                    "rolling_clv": r_clv,
                    "rolling_edge": r_edge,
                }
            )

    # Brier score & probability calibration
    binary = [
        x
        for x in settled
        if x["status"] == "settled" and x.get("settlement_result") in ("YES", "NO")
    ]
    brier_n = len(binary)
    brier_model: float | None = None
    brier_kalshi: float | None = None
    brier_close: float | None = None
    brier_skill_vs_kalshi_pct: float | None = None
    if brier_n > 0:
        brier_model = round(
            sum(
                (
                    (float(x["fair_prob"]) / 100.0)
                    - (1.0 if str(x["settlement_result"]).upper() == str(x["side"]).upper() else 0.0)
                )
                ** 2
                for x in binary
            )
            / brier_n,
            4,
        )
        brier_kalshi = round(
            sum(
                (
                    float(x["price"])
                    - (1.0 if str(x["settlement_result"]).upper() == str(x["side"]).upper() else 0.0)
                )
                ** 2
                for x in binary
            )
            / brier_n,
            4,
        )
        if brier_kalshi > 0.0:
            brier_skill_vs_kalshi_pct = round(
                (1.0 - (brier_model / brier_kalshi)) * 100.0, 2
            )
        close_bin = [
            x
            for x in binary
            if x.get("closing_price") is not None and x.get("clv_is_pregame")
        ]
        if close_bin:
            brier_close = round(
                sum(
                    (
                        float(x["closing_price"])
                        - (
                            1.0
                            if str(x["settlement_result"]).upper() == str(x["side"]).upper()
                            else 0.0
                        )
                    )
                    ** 2
                    for x in close_bin
                )
                / len(close_bin),
                4,
            )

    cal_ranges = [
        ("0–20%", 0.0, 20.0),
        ("20–40%", 20.0, 40.0),
        ("40–60%", 40.0, 60.0),
        ("60–80%", 60.0, 80.0),
        ("80–100%", 80.0, 100.01),
    ]
    calibration_buckets: list[dict[str, Any]] = []
    for lbl, lo, hi in cal_ranges:
        sub = [x for x in binary if lo <= float(x["fair_prob"]) < hi]
        if not sub:
            calibration_buckets.append(
                {
                    "label": lbl,
                    "n": 0,
                    "avg_pred_pct": None,
                    "avg_kalshi_pct": None,
                    "actual_win_pct": None,
                }
            )
        else:
            wins_b = sum(
                1
                for x in sub
                if str(x["settlement_result"]).upper() == str(x["side"]).upper()
            )
            calibration_buckets.append(
                {
                    "label": lbl,
                    "n": len(sub),
                    "avg_pred_pct": round(
                        sum(float(x["fair_prob"]) for x in sub) / len(sub), 1
                    ),
                    "avg_kalshi_pct": round(
                        sum(float(x["price"]) * 100.0 for x in sub) / len(sub), 1
                    ),
                    "actual_win_pct": round((wins_b / len(sub)) * 100.0, 1),
                }
            )

    # Monthly ledger (grouped strictly by UTC month)
    by_month: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for x in settled:
        raw_ts = x.get("settled_at") or x.get("created_at") or ""
        dt_utc = _parse_iso_dt(raw_ts)
        m_key = dt_utc.astimezone(UTC).strftime("%Y-%m") if dt_utc is not None else str(raw_ts)[:7]
        if len(m_key) == 7:
            by_month[m_key].append(x)
    monthly_ledger: list[dict[str, Any]] = []
    for m_key in sorted(by_month.keys()):
        row = _summarize_bucket(m_key, by_month[m_key])
        net_api = row["pnl_float"] - api_monthly_cost
        monthly_ledger.append(
            {
                **row,
                "month": m_key,
                "net_after_api": f"{net_api:+.2f}",
                "net_after_api_positive": net_api >= 0.0,
            }
        )
    if monthly_ledger:
        tot_row = _summarize_bucket("Total", settled)
        api_total = round(api_monthly_cost * len(monthly_ledger), 2)
        net_total = tot_row["pnl_float"] - api_total
        monthly_totals: dict[str, Any] = {
            **tot_row,
            "months_count": len(monthly_ledger),
            "api_cost_total": f"{api_total:.2f}",
            "net_after_api": f"{net_total:+.2f}",
            "net_after_api_positive": net_total >= 0.0,
        }
    else:
        monthly_totals = {
            "months_count": 0,
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "staked": "0.00",
            "fees": "0.00",
            "expected_ev": "+0.00",
            "pnl": "+0.00",
            "pnl_positive": True,
            "roi_pct": None,
            "api_cost_total": "0.00",
            "net_after_api": "+0.00",
            "net_after_api_positive": True,
        }

    # Diagnostic bucket tables
    edge_defs = [
        ("< 2%", lambda e: e < 2.0),
        ("2–3%", lambda e: 2.0 <= e < 3.0),
        ("3–5%", lambda e: 3.0 <= e < 5.0),
        ("5%+", lambda e: e >= 5.0),
    ]
    edge_buckets = [
        _summarize_bucket(
            lbl,
            [
                x
                for x in settled
                if x.get("entry_net_edge_pct") is not None
                and pred(float(x["entry_net_edge_pct"]))
            ],
        )
        for lbl, pred in edge_defs
    ]

    price_defs = [
        ("1–20¢", lambda c: c < 20.0),
        ("20–40¢", lambda c: 20.0 <= c < 40.0),
        ("40–60¢", lambda c: 40.0 <= c < 60.0),
        ("60–80¢", lambda c: 60.0 <= c < 80.0),
        ("80–99¢", lambda c: c >= 80.0),
    ]
    price_buckets = [
        _summarize_bucket(
            lbl,
            [x for x in settled if pred(float(x["price"]) * 100.0)],
        )
        for lbl, pred in price_defs
    ]

    def _lead_hours(item: dict[str, Any]) -> float | None:
        c_dt = _parse_iso_dt(item.get("created_at"))
        g_dt = _parse_iso_dt(item.get("commence_time"))
        if c_dt is None or g_dt is None:
            return None
        return (g_dt - c_dt).total_seconds() / 3600.0

    lead_defs = [
        ("< 1h", lambda h: h < 1.0),
        ("1–6h", lambda h: 1.0 <= h < 6.0),
        ("6–24h", lambda h: 6.0 <= h < 24.0),
        ("24h+", lambda h: h >= 24.0),
    ]
    lead_time_buckets = [
        _summarize_bucket(
            lbl,
            [
                x
                for x in settled
                if (lh := _lead_hours(x)) is not None and pred(lh)
            ],
        )
        for lbl, pred in lead_defs
    ]

    depth_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for x in settled:
        depth_groups[str(x.get("source_depth") or "Unknown")].append(x)
    source_depth_rows = sorted(
        (_summarize_bucket(k, v) for k, v in depth_groups.items()),
        key=lambda r: (-int(r["trades"]), str(r["label"])),
    )

    execution_rows = _build_execution_rows(all_items)
    scalp_vs_hold = _build_scalp_vs_hold_rows(settled)
    maker_exec = next((r for r in execution_rows if r["label"] == "Maker"), {})
    all_exec = next((r for r in execution_rows if r["label"] == "All"), {})

    # Automation Readiness Scorecard
    maker_fill_rate = maker_exec.get("fill_rate_pct")
    maker_filled_clv = maker_exec.get("filled_clv_pct")
    criteria = [
        {
            "name": "Sample Size",
            "passed": len(settled) >= 150,
            "detail": f"{len(settled)} / 150 settled trades",
        },
        {
            "name": "Pre-Game CLV Proof",
            "passed": (
                pregame_clv_n >= 100
                and clv_mean_pct is not None
                and clv_mean_pct >= 1.5
                and clv_p_value is not None
                and clv_p_value < 0.05
            ),
            "detail": (
                f"{pregame_clv_n} / 100 pre-game · "
                f"{f'{clv_mean_pct:+.2f}%' if clv_mean_pct is not None else '—'} · "
                f"p={_format_p_value(clv_p_value)}"
            ),
        },
        {
            "name": "Model Accuracy (Brier)",
            "passed": (
                brier_model is not None
                and brier_kalshi is not None
                and brier_model < brier_kalshi
            ),
            "detail": (
                f"Model {brier_model:.4f} vs Kalshi {brier_kalshi:.4f}"
                if brier_model is not None and brier_kalshi is not None
                else "Need settled YES/NO outcomes"
            ),
        },
        {
            "name": "Maker Fill Health",
            "passed": (
                maker_fill_rate is not None
                and maker_fill_rate >= 35.0
                and (maker_filled_clv is None or float(maker_filled_clv) > 0.0)
            ),
            "detail": (
                f"Fill {maker_fill_rate:.1f}% · "
                f"Filled CLV {f'{maker_filled_clv:+.2f}%' if maker_filled_clv is not None else '—'}"
                if maker_fill_rate is not None
                else "No decided maker orders yet"
            ),
        },
        {
            "name": "Tracking Expected EV",
            "passed": (
                len(settled) >= 30
                and pnl_z_vs_ev is not None
                and pnl_z_vs_ev > -2.0
            ),
            "detail": (
                f"z={pnl_z_vs_ev:+.2f} vs EV ({len(settled)}/30 settled)"
                if pnl_z_vs_ev is not None
                else "Need >= 30 settled trades"
            ),
        },
    ]
    passed_count = sum(1 for c in criteria if c["passed"])
    verdict = (
        "READY"
        if passed_count == len(criteria)
        else ("PROMISING" if passed_count >= 3 else "COLLECTING DATA")
    )

    # Bankroll scale projections vs $30/mo 20K Odds API
    active_non_canceled = [x for x in all_items if x["status"] != "canceled"]
    ts_list = [
        dt
        for x in active_non_canceled
        if (dt := _parse_iso_dt(x.get("created_at"))) is not None
    ]
    if len(active_non_canceled) >= 5 and len(ts_list) >= 2:
        span_days = max(7.0, (max(ts_list) - min(ts_list)).total_seconds() / 86400.0)
        bets_per_month = (len(active_non_canceled) / span_days) * 30.0
        volume_basis = f"{bets_per_month:.0f}/mo observed"
    else:
        bets_per_month = 60.0
        volume_basis = "est. 60/mo"

    settled_edges = [
        float(x["entry_net_edge_pct"])
        for x in active_non_canceled
        if x.get("entry_net_edge_pct") is not None
    ]
    avg_active_edge_pct = (
        sum(settled_edges) / len(settled_edges) if settled_edges else None
    )
    if pregame_clv_n >= 10 and clv_mean_pct is not None and clv_mean_pct > 0.0:
        eff_edge = clv_mean_pct / 100.0
        edge_basis = f"Observed CLV ({clv_mean_pct:+.2f}%)"
    elif avg_active_edge_pct is not None and avg_active_edge_pct > 0.0:
        eff_edge = avg_active_edge_pct / 100.0
        edge_basis = f"Entry Edge ({avg_active_edge_pct:+.2f}%)"
    else:
        eff_edge = 0.025
        edge_basis = "Baseline est. (+2.50%)"

    p_var_terms = [
        min(0.99, max(0.01, float(x["price"])))
        * (1.0 - min(0.99, max(0.01, float(x["price"]))))
        for x in active_non_canceled
    ]
    avg_p1mp = (sum(p_var_terms) / len(p_var_terms)) if p_var_terms else 0.24
    eff_kelly = max(0.01, float(kelly_fraction))

    scale_projections: list[dict[str, Any]] = []
    for bankroll_usd in (500, 1000, 2500, 5000):
        monthly_ev = (
            bets_per_month * eff_kelly * ((eff_edge**2) / avg_p1mp) * bankroll_usd
        )
        net_after_api = monthly_ev - api_monthly_cost
        api_pct = (
            round((api_monthly_cost / monthly_ev) * 100.0, 1)
            if monthly_ev > 0.0
            else None
        )
        scale_projections.append(
            {
                "bankroll": bankroll_usd,
                "monthly_ev": f"{monthly_ev:+.2f}",
                "api_cost": f"{api_monthly_cost:.2f}",
                "net_after_api": f"{net_after_api:+.2f}",
                "net_positive": net_after_api >= 0.0,
                "api_pct_of_ev": api_pct,
            }
        )

    return {
        "equity_series": equity_series,
        "rolling_clv_series": rolling_clv_series,
        "calibration_buckets": calibration_buckets,
        "monthly_ledger": monthly_ledger,
        "monthly_totals": monthly_totals,
        "edge_buckets": edge_buckets,
        "price_buckets": price_buckets,
        "lead_time_buckets": lead_time_buckets,
        "source_depth_rows": source_depth_rows,
        "execution_rows": execution_rows,
        "scalp_vs_hold": scalp_vs_hold,
        "mm_attribution": _build_mm_attribution(settled),
        "readiness": {
            "criteria": criteria,
            "passed_count": passed_count,
            "total_count": len(criteria),
            "verdict": verdict,
        },
        "scale_projections": scale_projections,
        "projection_meta": {
            "edge_basis": edge_basis,
            "volume_basis": volume_basis,
            "api_monthly_cost": f"{api_monthly_cost:.2f}",
            "kelly_fraction": eff_kelly,
        },
        "stats": {
            "clv_n": clv_n,
            "pregame_clv_n": pregame_clv_n,
            "clv_stats_is_pregame": clv_stats_is_pregame,
            "clv_mean_pct": clv_mean_pct,
            "clv_median_pct": clv_median_pct,
            "beat_close_pct": beat_close_pct,
            "clv_t_stat": clv_t_stat,
            "clv_p_value": clv_p_value,
            "clv_p_display": _format_p_value(clv_p_value),
            "clv_capture_ratio_pct": clv_capture_ratio_pct,
            "pnl_z_vs_zero": pnl_z_vs_zero,
            "pnl_p_vs_zero": pnl_p_vs_zero,
            "pnl_p_display": _format_p_value(pnl_p_vs_zero),
            "pnl_z_vs_ev": pnl_z_vs_ev,
            "brier_n": brier_n,
            "brier_model": brier_model,
            "brier_kalshi": brier_kalshi,
            "brier_close": brier_close,
            "brier_skill_vs_kalshi_pct": brier_skill_vs_kalshi_pct,
            "max_drawdown": f"{min_dd:.2f}",
            "current_drawdown": f"{cur_dd:.2f}",
            "longest_losing_streak": max_loss_streak,
            "profit_factor": profit_factor,
            "fee_drag_pct": fee_drag_pct,
            "fee_pct_of_staked": fee_pct_of_staked,
            "avg_lockup_hours": avg_lockup_hours,
            "avg_fill_minutes": all_exec.get("avg_fill_minutes"),
        },
    }


def get_proof_diagnostics(
    mode: str,
    *,
    date_range: str = "all",
    api_monthly_cost: float = 30.0,
    kelly_fraction: float = 0.25,
) -> dict[str, Any]:
    """Build statistical significance, calibration, and scale readiness metrics for History."""
    all_items = db.get_trade_history(mode, date_range=date_range, limit=10000)
    return _build_proof_report(
        all_items,
        api_monthly_cost=api_monthly_cost,
        kelly_fraction=kelly_fraction,
    )


def _safe_csv_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{text}"
    return text


def format_history_csv(rows: list[dict[str, Any]]) -> str:
    """Serialize normalized trade history rows into formula-safe CSV text."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "order_ref",
            "mode",
            "created_at",
            "settled_at",
            "sport",
            "market_type",
            "matchup",
            "ticker",
            "side",
            "strategy",
            "order_style",
            "contracts",
            "price",
            "cost",
            "fee",
            "fair_prob_pct",
            "closing_price",
            "closing_is_pregame",
            "clv_pct",
            "status",
            "settlement_result",
            "pnl",
            "team",
            "book_source",
            "kalshi_ask_at_bet",
            "entry_net_edge_pct",
            "expected_ev",
        ]
    )
    for row in rows:
        safe_map = {k: _safe_csv_cell(row.get(k)) for k in TEXT_CSV_COLUMNS}
        writer.writerow(
            [
                _safe_csv_cell(row.get("order_ref")),
                _safe_csv_cell(row.get("mode")),
                _safe_csv_cell(row.get("created_at")),
                _safe_csv_cell(row.get("settled_at") or ""),
                safe_map["sport"],
                safe_map["market_type"],
                safe_map["matchup"],
                safe_map["ticker"],
                safe_map["side"],
                safe_map["strategy"],
                safe_map["order_style"],
                row.get("contracts", 0),
                row.get("price", ""),
                row.get("cost", ""),
                row.get("fee", "0.00"),
                row.get("fair_prob", ""),
                row.get("closing_price") or "",
                "true" if row.get("clv_is_pregame") else "false",
                f"{row['clv_pct']:+.2f}" if row.get("clv_pct") is not None else "",
                safe_map["status"],
                safe_map["settlement_result"],
                row.get("pnl") or "",
                safe_map["team"],
                safe_map["book_source"],
                row.get("kalshi_ask") or "",
                (
                    f"{row['entry_net_edge_pct']:+.2f}"
                    if row.get("entry_net_edge_pct") is not None
                    else ""
                ),
                row.get("expected_ev") or "",
            ]
        )
    return buf.getvalue()
