"""Pre-game CLV capture, live prod settlement sync, SVG equity curves, and CSV export."""

from __future__ import annotations

import csv
import io
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from spread import db
from spread.alerts import alert_manager

TEXT_CSV_COLUMNS = (
    "ticker",
    "sport",
    "market_type",
    "matchup",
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
) -> dict[str, int]:
    """Settle local prod order rows against finalized Kalshi market outcomes."""
    active = db.get_prod_orders(("open", "filled"))
    if not active:
        return {"checked": 0, "settled": 0}

    tickers = sorted({str(r["kalshi_ticker"]) for r in active if r["kalshi_ticker"]})
    if batch_fetcher is not None:
        markets_by_ticker = batch_fetcher(tickers)
    else:
        from spread.kalshi import kalshi_client

        markets_by_ticker = kalshi_client.fetch_markets_batch(tickers)

    now = datetime.now(UTC).isoformat()
    settled_count = 0

    for row in active:
        ticker = str(row["kalshi_ticker"])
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
        contracts = int(row["contracts"])
        cost = Decimal(row["cost_dollars"])
        fee = Decimal(row["fee_dollars"] or "0.00")

        if m_result == "void":
            pnl = Decimal("0.00")
        elif m_result == order_side:
            pnl = (Decimal(contracts) - cost - fee).quantize(Decimal("0.01"))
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

    return {"checked": len(tickers), "settled": settled_count}


def render_equity_svg(
    points: list[dict[str, Any]], width: int = 600, height: int = 120
) -> str:
    """Render a lightweight inline SVG equity curve (zero external scripts)."""
    if not points:
        return (
            f'<svg viewBox="0 0 {width} {height}" class="w-full" role="img" aria-label="Equity Curve Empty">'
            f'<line x1="8" y1="{height // 2}" x2="{width - 8}" y2="{height // 2}" '
            f'stroke="#27272a" stroke-width="1" stroke-dasharray="4 4" />'
            f'<text x="{width // 2}" y="{height // 2 - 6}" text-anchor="middle" '
            f'fill="#71717a" font-size="11" font-family="monospace">No settled trades yet</text>'
            f"</svg>"
        )

    vals = [0.0] + [float(p["cumulative_pnl"]) for p in points]
    min_v = min(vals)
    max_v = max(vals)
    span = max(max_v - min_v, 0.01)

    pad_x = 12.0
    pad_y = 14.0
    plot_w = width - 2 * pad_x
    plot_h = height - 2 * pad_y

    def _y(v: float) -> float:
        return pad_y + plot_h - ((v - min_v) / span) * plot_h

    coords: list[str] = []
    n = len(vals)
    for idx, val in enumerate(vals):
        x = pad_x + (idx / max(1, n - 1)) * plot_w
        y = _y(val)
        coords.append(f"{x:.1f},{y:.1f}")

    zero_y = _y(0.0)
    final_val = vals[-1]
    stroke = "#34d399" if final_val >= 0.0 else "#fb7185"
    last_x, last_y = coords[-1].split(",")
    points_attr = " ".join(coords)

    return (
        f'<svg viewBox="0 0 {width} {height}" class="w-full" role="img" aria-label="Cumulative Realized PnL">'
        f'<line x1="{pad_x:.1f}" y1="{zero_y:.1f}" x2="{width - pad_x:.1f}" y2="{zero_y:.1f}" '
        f'stroke="#3f3f46" stroke-width="1" stroke-dasharray="3 3" />'
        f'<polyline fill="none" stroke="{stroke}" stroke-width="2" '
        f'stroke-linecap="round" stroke-linejoin="round" points="{points_attr}" />'
        f'<circle cx="{last_x}" cy="{last_y}" r="3" fill="{stroke}" />'
        f'<text x="{pad_x:.1f}" y="11" fill="#71717a" font-size="10" font-family="monospace">'
        f"Range ${min_v:+.2f} .. ${max_v:+.2f}</text>"
        f'<text x="{width - pad_x:.1f}" y="11" text-anchor="end" fill="{stroke}" '
        f'font-size="10" font-family="monospace">Net ${final_val:+.2f}</text>'
        f"</svg>"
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
            ]
        )
    return buf.getvalue()
