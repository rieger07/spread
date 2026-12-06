import asyncio
import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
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
    """Transition resting paper buy/sell orders when live market quotes cross limit price."""
    from spread.kalshi import kalshi_client

    rows = [
        r for r in db.get_paper_orders(("resting",)) if r["kalshi_ticker"] == ticker
    ]
    if not rows:
        return 0

    snap = db.get_kalshi_quote(ticker)
    no_bid = (
        round(1.0 - float(yes_ask), 4)
        if yes_ask is not None and 0.0 < float(yes_ask) < 1.0
        else None
    )
    no_ask = (
        round(1.0 - float(yes_bid), 4)
        if yes_bid is not None and 0.0 < float(yes_bid) < 1.0
        else None
    )
    quote_override: dict[str, Any] = {
        "bid": yes_bid,
        "ask": yes_ask,
        "no_bid": no_bid,
        "no_ask": no_ask,
        "fractional_enabled": bool(snap.get("fractional_enabled")),
    }

    filled = 0
    now = datetime.now(UTC).isoformat()
    for r in rows:
        row_keys = set(r.keys())
        side = (r["side"] or "yes").strip().upper()
        action = str(
            (r["order_action"] if "order_action" in row_keys else "buy") or "buy"
        ).strip().lower()
        limit_dec = Decimal(r["price_dollars"]).quantize(Decimal("0.01"))

        if action == "sell":
            side_bid = yes_bid if side == "YES" else no_bid
            if side_bid is None or not (0.01 <= float(side_bid) <= 0.99):
                continue
            bid_dec = Decimal(f"{float(side_bid):.2f}")
            if bid_dec >= limit_dec:
                exit_fee = Decimal(r["fee_dollars"] or "0.00")
                qty = Decimal(str(r["contracts"])).quantize(Decimal("0.01"))
                try:
                    pnl = db.close_paper_position(
                        ticker,
                        limit_dec,
                        contracts=qty,
                        exit_fee=exit_fee,
                        side=side,
                        closed_at=now,
                    )
                except ValueError:
                    db.cancel_paper_order(int(r["id"]))
                    continue
                db.mark_paper_order_executed(
                    int(r["id"]), pnl_dollars=f"{pnl:.2f}", executed_at=now
                )
                alert_manager.notify_fill(
                    "paper",
                    f"PAPER-{r['id']}",
                    ticker,
                    f"SELL {side}",
                    r["price_dollars"],
                    format_contracts(r["contracts"]),
                )
                filled += 1
            continue

        side_ask = yes_ask if side == "YES" else no_ask
        if side_ask is None or not (0.01 <= float(side_ask) <= 0.99):
            continue
        ask_dec = Decimal(f"{float(side_ask):.2f}")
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
            kalshi_client.maybe_submit_auto_scalp(
                "paper",
                paper_order_id=int(r["id"]),
                live_quote_override=quote_override,
            )
    return filled


def cancel_prestart_resting_exits(
    mode: str | None = None,
    *,
    now: datetime | None = None,
    cancel_before_mins: int | None = None,
    force: bool = False,
) -> int:
    """Cancel unfilled post-only resting exits inside the pre-start cutoff window."""
    from spread import kalshi as kalshi_mod
    from spread.kalshi import kalshi_client

    eff_mode = (mode or kalshi_mod.TRADING_MODE).strip().lower()
    if not force and not kalshi_mod.AUTO_SCALP_ENABLED:
        return 0
    mins = (
        kalshi_mod.SCALP_CANCEL_BEFORE_START_MINS
        if cancel_before_mins is None
        else int(cancel_before_mins)
    )
    if mins <= 0:
        return 0

    ref_now = now or datetime.now(UTC)
    cutoff = ref_now + timedelta(minutes=mins)
    rows = (
        db.get_paper_orders(("resting",), order_action="sell")
        if eff_mode == "paper"
        else db.get_prod_orders(("open",), order_action="sell")
    )

    canceled = 0
    for r in rows:
        row_keys = set(r.keys())
        is_post_only = bool(r["post_only"]) if "post_only" in row_keys else False
        if not is_post_only:
            continue

        ticker = str(r["kalshi_ticker"] or "")
        side = str(r["side"] or "YES").strip().upper()
        commence_raw = r["commence_time"]
        if not commence_raw and eff_mode == "paper":
            parent_id = r["parent_order_id"] if "parent_order_id" in row_keys else None
            if parent_id is not None:
                p_row = db.get_paper_order(int(parent_id))
                if p_row is not None:
                    commence_raw = p_row["commence_time"]
        if not commence_raw:
            edge_row = db.get_edge(ticker, side=side)
            if edge_row is not None:
                commence_raw = edge_row["commence_time"]
        if not commence_raw:
            continue

        try:
            commence_dt = datetime.fromisoformat(
                str(commence_raw).replace("Z", "+00:00")
            )
            if commence_dt.tzinfo is None:
                commence_dt = commence_dt.replace(tzinfo=UTC)
        except ValueError:
            continue

        if commence_dt <= cutoff:
            oid = (
                str(r["id"])
                if eff_mode == "paper"
                else str(r["kalshi_order_id"] or "")
            )
            if not oid:
                continue
            res = kalshi_client.cancel_order(oid, ticker)
            if res.get("ok"):
                canceled += 1
    return canceled


def compute_paper_portfolio_value() -> Decimal:
    """Compute mark-to-market liquidation value of all filled paper positions."""
    rows = db.get_paper_orders(("filled",), order_action="buy")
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
    from spread import kalshi as kalshi_mod
    from spread.quoter import mm_engine

    canceled_count = cancel_prestart_resting_exits("paper")
    if kalshi_mod.MM_ENABLED:
        canceled_count += mm_engine.cancel_prestart_mm_quotes("paper")
    active = db.get_paper_orders(("resting",)) + db.get_paper_orders(
        ("filled",), order_action="buy"
    )
    if not active:
        return {
            "checked": 0,
            "filled": 0,
            "settled": 0,
            "canceled": canceled_count,
        }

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

        # Settle all filled paper BUY positions on settled markets
        filled_rows = [
            r
            for r in db.get_paper_orders(("filled",), order_action="buy")
            if r["kalshi_ticker"] == ticker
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
        self.consecutive_errors: int = 0
        self._task: asyncio.Task | None = None

    def record_loop_error(self, exc: Exception) -> bool:
        self.consecutive_errors += 1
        try:
            return alert_manager.notify_loop_error(
                "paper_sim", "Lifecycle Sync", self.consecutive_errors, str(exc)
            )
        except Exception:
            return False

    async def _loop(self) -> None:
        from spread import kalshi as kalshi_mod

        while True:
            try:
                if kalshi_mod.TRADING_MODE == "paper":
                    await asyncio.to_thread(settle_paper_markets)
                else:
                    await asyncio.to_thread(cancel_prestart_resting_exits, "prod")
                    await asyncio.to_thread(
                        analytics.capture_pregame_closing_lines, "prod"
                    )
                    await asyncio.to_thread(analytics.sync_prod_settlements)
                self.consecutive_errors = 0
                await asyncio.sleep(self.poll_seconds)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Lifecycle sync cycle failed: %s", exc)
                await asyncio.to_thread(self.record_loop_error, exc)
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
