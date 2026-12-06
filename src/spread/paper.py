import asyncio
import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from spread import analytics, db
from spread.alerts import alert_manager
from spread.config import settings
from spread.strategy import format_contracts

logger = logging.getLogger(__name__)


def _parse_market_price(m: dict[str, Any], dollars_key: str, cents_key: str) -> float | None:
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


def try_fill_resting_paper_orders_for_quote(
    ticker: str, yes_bid: float | None, yes_ask: float | None
) -> int:
    """Transition resting paper orders to filled when live market quotes cross limit price."""
    rows = [
        r for r in db.get_paper_orders(("resting",)) if r["kalshi_ticker"] == ticker
    ]
    if not rows:
        return 0

    filled = 0
    now = datetime.now(UTC).isoformat()
    for r in rows:
        side = (r["side"] or "yes").strip().upper()
        if side == "YES":
            side_ask = yes_ask
        else:
            side_ask = (
                round(1.0 - yes_bid, 4)
                if yes_bid is not None and 0.0 < yes_bid < 1.0
                else None
            )
        if side_ask is None or not (0.01 <= float(side_ask) <= 0.99):
            continue
        ask_dec = Decimal(f"{float(side_ask):.2f}")
        limit_dec = Decimal(r["price_dollars"]).quantize(Decimal("0.01"))
        if ask_dec <= limit_dec:
            db.mark_paper_order_filled(int(r["id"]), filled_at=now)
            alert_manager.notify_fill(
                "paper",
                f"PAPER-{r['id']}",
                ticker,
                side,
                r["price_dollars"],
                format_contracts(r["contracts"]),
            )
            filled += 1
    return filled


def compute_paper_portfolio_value() -> Decimal:
    """Compute mark-to-market liquidation value of all filled paper positions."""
    rows = db.get_paper_orders(("filled",))
    if not rows:
        return Decimal("0.00")

    quotes = db.get_kalshi_quotes([r["kalshi_ticker"] for r in rows])
    total = Decimal("0.00")
    for r in rows:
        side = (r["side"] or "yes").strip().upper()
        q = quotes.get(r["kalshi_ticker"], {})
        yes_bid = q.get("bid")
        yes_ask = q.get("ask")
        if side == "YES" and yes_bid is not None:
            mark = Decimal(f"{float(yes_bid):.2f}")
        elif side == "NO" and yes_ask is not None:
            mark = (Decimal("1.00") - Decimal(f"{float(yes_ask):.2f}")).quantize(
                Decimal("0.01")
            )
        else:
            mark = Decimal(r["price_dollars"])
        mark = max(Decimal("0.00"), min(Decimal("1.00"), mark))
        total += (mark * Decimal(str(r["contracts"]))).quantize(Decimal("0.01"))
    return total.quantize(Decimal("0.01"))


def settle_paper_markets(
    batch_fetcher: Callable[[list[str]], dict[str, dict[str, Any]]] | None = None,
) -> dict[str, int]:
    """Check Kalshi market statuses for active paper orders, fill crosses, and settle outcomes."""
    active = db.get_paper_orders(("resting", "filled"))
    if not active:
        return {"checked": 0, "filled": 0, "settled": 0, "canceled": 0}

    tickers = sorted({r["kalshi_ticker"] for r in active if r["kalshi_ticker"]})
    if batch_fetcher is not None:
        markets_by_ticker = batch_fetcher(tickers)
    else:
        from spread.kalshi import kalshi_client

        markets_by_ticker = kalshi_client.fetch_markets_batch(tickers)

    analytics.capture_pregame_closing_lines(
        "paper", batch_fetcher=lambda _t: markets_by_ticker
    )
    now = datetime.now(UTC).isoformat()
    filled_count = 0
    settled_count = 0
    canceled_count = 0

    for ticker, m in markets_by_ticker.items():
        yes_bid = _parse_market_price(m, "yes_bid_dollars", "yes_bid")
        yes_ask = _parse_market_price(m, "yes_ask_dollars", "yes_ask")
        last_price = _parse_market_price(m, "last_price_dollars", "last_price")
        title = (m.get("title") or "").strip()
        subtitle = (m.get("yes_sub_title") or m.get("subtitle") or "").strip()

        db.upsert_kalshi_snapshot(
            ticker=ticker,
            ask=yes_ask,
            bid=yes_bid,
            title=title,
            subtitle=subtitle,
            meta_hydrated_at=now,
            updated_at=now,
        )

        filled_count += try_fill_resting_paper_orders_for_quote(
            ticker, yes_bid, yes_ask
        )

        m_status = str(m.get("status") or "").strip().lower()
        m_result = str(m.get("result") or "").strip().lower()
        if m_status not in ("finalized", "settled") or m_result not in (
            "yes",
            "no",
            "void",
        ):
            continue

        # Cancel any still-resting paper orders on settled markets
        resting_rows = [
            r for r in db.get_paper_orders(("resting",)) if r["kalshi_ticker"] == ticker
        ]
        for r in resting_rows:
            db.cancel_paper_order(int(r["id"]))
            canceled_count += 1

        # Settle all filled paper positions on settled markets
        filled_rows = [
            r for r in db.get_paper_orders(("filled",)) if r["kalshi_ticker"] == ticker
        ]
        for r in filled_rows:
            order_side = (r["side"] or "yes").strip().lower()
            contracts = Decimal(str(r["contracts"])).quantize(Decimal("0.01"))
            cost = Decimal(r["cost_dollars"])
            fee = Decimal(r["fee_dollars"] or "0.00")

            if m_result == "void":
                pnl = Decimal("0.00")
            elif m_result == order_side:
                pnl = (contracts - cost - fee).quantize(Decimal("0.01"))
            else:
                pnl = -(cost + fee).quantize(Decimal("0.01"))

            closing_price: float | None = None
            if m_result != "void":
                if last_price is not None and 0.0 < last_price < 1.0:
                    closing_price = (
                        last_price if order_side == "yes" else round(1.0 - last_price, 4)
                    )
                elif (
                    yes_bid is not None
                    and yes_ask is not None
                    and 0.0 < yes_bid <= yes_ask < 1.0
                ):
                    mid = (yes_bid + yes_ask) / 2.0
                    closing_price = mid if order_side == "yes" else round(1.0 - mid, 4)

            db.settle_paper_order(
                int(r["id"]),
                pnl_dollars=f"{pnl:.2f}",
                result=m_result,
                closing_price=closing_price,
                settled_at=now,
            )
            alert_manager.notify_settlement(
                "paper",
                f"PAPER-{r['id']}",
                ticker,
                order_side.upper(),
                m_result,
                f"{pnl:+.2f}",
            )
            settled_count += 1

    return {
        "checked": len(tickers),
        "filled": filled_count,
        "settled": settled_count,
        "canceled": canceled_count,
    }


class PaperSimController:
    def __init__(self) -> None:
        self.poll_seconds = settings.paper_poll_seconds
        self._task: asyncio.Task | None = None

    async def _loop(self) -> None:
        from spread import kalshi as kalshi_mod

        while True:
            try:
                if kalshi_mod.TRADING_MODE == "paper":
                    await asyncio.to_thread(settle_paper_markets)
                else:
                    await asyncio.to_thread(
                        analytics.capture_pregame_closing_lines, "prod"
                    )
                    await asyncio.to_thread(analytics.sync_prod_settlements)
                await asyncio.sleep(self.poll_seconds)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Lifecycle sync cycle failed: %s", exc)
                await asyncio.sleep(30)

    def start(self) -> None:
        disable_stream = os.getenv(
            "SPREAD_DISABLE_STREAM",
            "true" if settings.disable_stream else "false",
        ).lower() in ("1", "true", "yes")
        if disable_stream:
            return
        if os.getenv("SPREAD_DISABLE_PAPER_SIM", "false").lower() in (
            "1",
            "true",
            "yes",
        ):
            return
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="spread-paper-sim")

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass


paper_sim_controller = PaperSimController()
