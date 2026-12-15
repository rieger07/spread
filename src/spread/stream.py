import asyncio
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import websockets

from spread import db, paper
from spread import kalshi as kalshi_mod
from spread.alerts import alert_manager
from spread.autotrade import auto_trader
from spread.config import settings
from spread.kalshi import _parse_order_price_dollars, kalshi_client
from spread.quoter import mm_engine
from spread.strategy import format_contracts, format_fee_dollars

logger = logging.getLogger("spread.stream")

WS_URL = settings.kalshi_ws_url
METADATA_CACHE_TTL_SECONDS = settings.kalshi_meta_cache_ttl


def _parse_dollars(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _empty_quote() -> dict[str, float | str | bool | None]:
    return {
        "bid": None,
        "ask": None,
        "title": "",
        "subtitle": "",
        "fractional_enabled": None,
        "volume": None,
        "volume_24h": None,
        "open_interest": None,
        "commence_time": None,
        "meta_hydrated_at": None,
        "updated_at": None,
    }


def hydrate_quotes_batch(
    tickers: list[str], force: bool = False
) -> dict[str, dict[str, float | str | bool | None]]:
    """Return cached quotes and batch-hydrate any missing/stale entries in one REST pass."""
    unique = sorted({t for t in tickers if t})
    if not unique:
        return {}

    quotes = db.get_kalshi_quotes(unique)
    now_dt = datetime.now(UTC)
    stale: list[str] = []

    for t in unique:
        q = quotes.get(t)
        if force or q is None:
            stale.append(t)
            continue
        has_prices = (q.get("bid") is not None) or (q.get("ask") is not None)
        meta_fresh = False
        meta_ts = q.get("meta_hydrated_at")
        if isinstance(meta_ts, str) and meta_ts:
            try:
                parsed = datetime.fromisoformat(meta_ts.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=UTC)
                meta_fresh = (now_dt - parsed) < timedelta(
                    seconds=METADATA_CACHE_TTL_SECONDS
                )
            except ValueError:
                meta_fresh = False
        if not (has_prices and meta_fresh):
            stale.append(t)

    if stale:
        try:
            fetched = kalshi_client.fetch_markets_batch(stale)
        except Exception as exc:
            logger.warning("Batch quote hydration failed for %d tickers: %s", len(stale), exc)
            fetched = {}

        now_iso = now_dt.isoformat()
        for t in stale:
            prev = quotes.get(t) or _empty_quote()
            m = fetched.get(t)
            if m is None:
                quotes.setdefault(t, prev)
                continue

            bid = _parse_dollars(m.get("yes_bid_dollars"))
            if bid is None and m.get("yes_bid") is not None:
                bid = float(m["yes_bid"]) / 100.0
            ask = _parse_dollars(m.get("yes_ask_dollars"))
            if ask is None and m.get("yes_ask") is not None:
                ask = float(m["yes_ask"]) / 100.0
            title = (m.get("title") or "").strip()
            subtitle = (m.get("yes_sub_title") or m.get("subtitle") or "").strip()
            frac_raw = m.get("fractional_trading_enabled")
            frac_prev = prev.get("fractional_enabled")
            frac_val: bool | None = (
                bool(frac_raw)
                if frac_raw is not None
                else (bool(frac_prev) if isinstance(frac_prev, bool) else None)
            )

            final_bid = bid if bid is not None else prev["bid"]
            final_ask = ask if ask is not None else prev["ask"]
            final_title = title or str(prev["title"] or "")
            final_subtitle = subtitle or str(prev["subtitle"] or "")
            vol = _parse_dollars(m.get("volume_fp") if m.get("volume_fp") is not None else m.get("volume"))
            vol24 = _parse_dollars(
                m.get("volume_24h_fp") if m.get("volume_24h_fp") is not None else m.get("volume_24h")
            )
            oi = _parse_dollars(
                m.get("open_interest_fp")
                if m.get("open_interest_fp") is not None
                else m.get("open_interest")
            )
            commence = (
                m.get("game_start_time")
                or m.get("expected_expiration_time")
                or m.get("close_time")
                or m.get("expiration_time")
                or prev.get("commence_time")
            )
            final_vol = vol if vol is not None else prev.get("volume")
            final_vol24 = vol24 if vol24 is not None else prev.get("volume_24h")
            final_oi = oi if oi is not None else prev.get("open_interest")
            final_commence = str(commence) if commence else None

            db.upsert_kalshi_snapshot(
                ticker=t,
                ask=final_ask,  # type: ignore[arg-type]
                bid=final_bid,  # type: ignore[arg-type]
                title=final_title,
                subtitle=final_subtitle,
                meta_hydrated_at=now_iso,
                updated_at=now_iso,
                fractional_enabled=frac_val,
                volume=final_vol,  # type: ignore[arg-type]
                volume_24h=final_vol24,  # type: ignore[arg-type]
                open_interest=final_oi,  # type: ignore[arg-type]
                commence_time=final_commence,
            )
            quotes[t] = {
                "bid": final_bid,
                "ask": final_ask,
                "title": final_title,
                "subtitle": final_subtitle,
                "fractional_enabled": frac_val,
                "volume": final_vol,
                "volume_24h": final_vol24,
                "open_interest": final_oi,
                "commence_time": final_commence,
                "meta_hydrated_at": now_iso,
                "updated_at": now_iso,
            }

    return {t: quotes.get(t, _empty_quote()) for t in unique}


def hydrate_quote(ticker: str) -> dict[str, float | str | None]:
    return hydrate_quotes_batch([ticker]).get(ticker, _empty_quote())


def _watched_tickers() -> list[str]:
    tickers: set[str] = set()
    now = datetime.now(UTC).isoformat()

    with db.get_conn() as conn:
        edge_rows = conn.execute(
            "SELECT kalshi_ticker FROM edges WHERE status = 'open' AND commence_time > ?",
            (now,),
        ).fetchall()
        tickers.update(r["kalshi_ticker"] for r in edge_rows if r["kalshi_ticker"])

        if kalshi_mod.TRADING_MODE == "paper":
            order_rows = conn.execute(
                """
                SELECT kalshi_ticker FROM paper_orders
                WHERE status = 'resting'
                   OR (status = 'filled' AND COALESCE(order_action, 'buy') = 'buy')
                """
            ).fetchall()
        else:
            order_rows = conn.execute(
                "SELECT kalshi_ticker FROM orders WHERE env = 'prod' AND status = 'open'"
            ).fetchall()
        tickers.update(r["kalshi_ticker"] for r in order_rows if r["kalshi_ticker"])

    if kalshi_mod.TRADING_MODE == "prod":
        tickers.update(kalshi_client.get_cached_prod_position_tickers())

    if kalshi_mod.MM_ENABLED:
        tickers.update(mm_engine.get_eligible_mm_tickers(kalshi_mod.TRADING_MODE))

    return sorted(tickers)


async def _sync_ws_subscriptions(
    ws: Any,
    subscribed: set[str],
    desired: set[str],
    ticker_sid: int | None,
    msg_id: int,
) -> int:
    new_tickers = sorted(desired - subscribed)
    if new_tickers:
        await asyncio.to_thread(hydrate_quotes_batch, new_tickers)
        if ticker_sid is not None:
            cmd = {
                "id": msg_id,
                "cmd": "update_subscription",
                "params": {
                    "sids": [ticker_sid],
                    "market_tickers": new_tickers,
                    "action": "add_markets",
                },
            }
        else:
            cmd = {
                "id": msg_id,
                "cmd": "subscribe",
                "params": {"channels": ["ticker"], "market_tickers": new_tickers},
            }
        await ws.send(json.dumps(cmd))
        logger.info("Subscribed WS tickers: %s", new_tickers)
        subscribed.update(new_tickers)
        msg_id += 1

    stale_tickers = sorted(subscribed - desired)
    if stale_tickers:
        if ticker_sid is not None:
            cmd = {
                "id": msg_id,
                "cmd": "update_subscription",
                "params": {
                    "sids": [ticker_sid],
                    "market_tickers": stale_tickers,
                    "action": "remove_markets",
                },
            }
        else:
            cmd = {
                "id": msg_id,
                "cmd": "unsubscribe",
                "params": {"channels": ["ticker"], "market_tickers": stale_tickers},
            }
        await ws.send(json.dumps(cmd))
        logger.info("Unsubscribed stale WS tickers: %s", stale_tickers)
        subscribed.difference_update(stale_tickers)
        msg_id += 1

    return msg_id


async def _process_ws_payload(
    payload: dict[str, Any], ticker_sid: int | None
) -> int | None:
    msg_type = payload.get("type")
    if msg_type == "error":
        logger.warning("Kalshi WS error frame: %s", payload)
        return ticker_sid

    if msg_type == "subscribed":
        msg = payload.get("msg", {})
        if msg.get("channel") == "ticker" and msg.get("sid") is not None:
            return int(msg["sid"])
        return ticker_sid

    if msg_type == "ticker":
        msg = payload.get("msg", {})
        ticker = msg.get("market_ticker")
        if ticker:
            prev = await asyncio.to_thread(db.get_kalshi_quote, ticker)
            bid = _parse_dollars(msg.get("yes_bid_dollars"))
            if bid is None and msg.get("yes_bid") is not None:
                bid = float(msg["yes_bid"]) / 100.0
            ask = _parse_dollars(msg.get("yes_ask_dollars"))
            if ask is None and msg.get("yes_ask") is not None:
                ask = float(msg["yes_ask"]) / 100.0
            final_bid = bid if bid is not None else _parse_dollars(prev["bid"])
            final_ask = ask if ask is not None else _parse_dollars(prev["ask"])
            await asyncio.to_thread(
                db.upsert_kalshi_snapshot,
                ticker=ticker,
                ask=final_ask,
                bid=final_bid,
                updated_at=datetime.now(UTC).isoformat(),
            )
            try:
                await asyncio.to_thread(
                    alert_manager.notify_ws_edge_spike,
                    ticker,
                    final_bid,
                    final_ask,
                )
            except Exception as exc:
                logger.warning("WS edge spike alert failed for %s: %s", ticker, exc)
            if kalshi_mod.TRADING_MODE == "paper":
                try:
                    await asyncio.to_thread(
                        auto_trader.evaluate_ws_quote,
                        ticker,
                        final_bid,
                        final_ask,
                    )
                except Exception as exc:
                    logger.warning("WS auto-trade evaluation failed for %s: %s", ticker, exc)
                await asyncio.to_thread(
                    paper.try_fill_resting_paper_orders_for_quote,
                    ticker,
                    final_bid,
                    final_ask,
                )
            if kalshi_mod.AUTO_SCALP_ENABLED and kalshi_mod.SCALP_CANCEL_BEFORE_START_MINS > 0:
                await asyncio.to_thread(
                    paper.cancel_prestart_resting_exits, kalshi_mod.TRADING_MODE
                )
            if kalshi_mod.MM_ENABLED:
                await asyncio.to_thread(
                    mm_engine.on_ticker_update,
                    ticker,
                    final_bid,
                    final_ask,
                )
        return ticker_sid

    if msg_type == "fill" and kalshi_mod.TRADING_MODE == "prod":
        kalshi_client.invalidate_balance_cache()
        msg = payload.get("msg", {})
        order_id = msg.get("order_id")
        rem_raw = (
            msg.get("remaining_count_fp")
            if msg.get("remaining_count_fp") is not None
            else msg.get("remaining_count")
        )
        is_complete = bool(msg.get("is_filled"))
        if rem_raw is not None:
            try:
                is_complete = is_complete or (float(rem_raw) <= 0.0)
            except (TypeError, ValueError):
                pass
        if order_id and is_complete:
            local_row = await asyncio.to_thread(db.get_order_by_kalshi_id, str(order_id))
            local_keys = set(local_row.keys()) if local_row is not None else set()
            local_action = (
                str(
                    (
                        local_row["order_action"]
                        if "order_action" in local_keys
                        else "buy"
                    )
                    or "buy"
                )
                .strip()
                .lower()
                if local_row is not None
                else "buy"
            )
            if local_row is not None and local_action == "sell":
                eff_ticker = str(
                    msg.get("market_ticker")
                    or msg.get("ticker")
                    or local_row["kalshi_ticker"]
                    or ""
                )
                outcome_side = str(
                    local_row["side"] or msg.get("side") or "yes"
                ).strip().upper()
                parsed_px = _parse_order_price_dollars(
                    {**msg, "side": outcome_side.lower()}
                )
                exit_price_dec = (
                    parsed_px
                    if Decimal("0.01") <= parsed_px <= Decimal("0.99")
                    else Decimal(str(local_row["price_dollars"]))
                ).quantize(Decimal("0.01"))
                qty_raw = (
                    msg.get("count_fp")
                    or msg.get("count")
                    or msg.get("filled_count")
                    or local_row["contracts"]
                )
                qty_dec = Decimal(str(qty_raw)).quantize(Decimal("0.01"))
                fee_raw = (
                    msg.get("fee_cost")
                    or msg.get("maker_fees_dollars")
                    or msg.get("taker_fees_dollars")
                    or local_row["fee_dollars"]
                    or "0.00"
                )
                exit_fee_dec = Decimal(str(fee_raw))
                pnl = await asyncio.to_thread(
                    db.close_prod_position,
                    eff_ticker,
                    exit_price_dec,
                    contracts=qty_dec,
                    exit_fee=exit_fee_dec,
                    side=outcome_side,
                )
                await asyncio.to_thread(
                    db.mark_order_executed,
                    str(order_id),
                    pnl_dollars=f"{pnl:.2f}" if pnl is not None else None,
                    fee_dollars=format_fee_dollars(exit_fee_dec),
                )
                await asyncio.to_thread(
                    alert_manager.notify_fill,
                    "prod",
                    str(order_id),
                    eff_ticker,
                    f"SELL {outcome_side}",
                    f"{exit_price_dec:.2f}",
                    format_contracts(qty_dec),
                )
                return ticker_sid

            await asyncio.to_thread(db.mark_order_filled, str(order_id))
            fill_ticker = str(msg.get("market_ticker") or msg.get("ticker") or "")
            fill_side = str(msg.get("side") or "yes").upper()
            fill_qty = (
                msg.get("count_fp")
                or msg.get("count")
                or msg.get("filled_count")
                or "?"
            )
            fill_price = (
                msg.get("yes_price_dollars")
                or msg.get("price_dollars")
                or (
                    f"{float(msg['yes_price']) / 100.0:.2f}"
                    if msg.get("yes_price") is not None
                    else "?"
                )
            )
            await asyncio.to_thread(
                alert_manager.notify_fill,
                "prod",
                str(order_id),
                fill_ticker,
                fill_side,
                str(fill_price),
                str(fill_qty),
            )
            await asyncio.to_thread(
                kalshi_client.maybe_submit_auto_scalp,
                "prod",
                prod_order_id=str(order_id),
            )
            if (
                kalshi_mod.MM_ENABLED
                and local_row is not None
                and str(local_row["strategy"] or "").strip() == db.MM_STRATEGY_NAME
                and fill_ticker
            ):
                snap = await asyncio.to_thread(db.get_kalshi_quote, fill_ticker)
                await asyncio.to_thread(
                    mm_engine.on_ticker_update,
                    fill_ticker,
                    _parse_dollars(snap.get("bid")),
                    _parse_dollars(snap.get("ask")),
                )

    return ticker_sid


class StreamController:
    """Manage the Kalshi WebSocket stream as an async task inside FastAPI lifespan."""

    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._disconnected_since: datetime | None = None
        self._outage_alerted: bool = False
        self._disconnect_count: int = 0

    def record_connected(self, now: datetime | None = None) -> bool:
        ref_now = now or datetime.now(UTC)
        was_outage = self._outage_alerted
        disconnected_since = self._disconnected_since
        disconnect_count = self._disconnect_count
        self._disconnected_since = None
        self._outage_alerted = False
        self._disconnect_count = 0
        if not was_outage:
            return False
        down_secs = (
            max(0, int((ref_now - disconnected_since).total_seconds()))
            if disconnected_since is not None
            else 0
        )
        try:
            return alert_manager.notify_system_event(
                "ws_recovery",
                "Kalshi WS Reconnected",
                f"Kalshi WebSocket stream recovered after {down_secs}s ({disconnect_count} disconnect(s)).",
                priority="low",
                dedup_key=None,
                metadata={
                    "down_seconds": down_secs,
                    "disconnect_count": disconnect_count,
                },
            )
        except Exception:
            return False

    def record_disconnect(self, reason: str, now: datetime | None = None) -> bool:
        ref_now = now or datetime.now(UTC)
        if self._disconnected_since is None:
            self._disconnected_since = ref_now
        self._disconnect_count += 1
        down_secs = (ref_now - self._disconnected_since).total_seconds()
        if (
            not self._outage_alerted
            and down_secs >= float(alert_manager.get_ws_outage_seconds())
        ):
            self._outage_alerted = True
            try:
                return alert_manager.notify_system_event(
                    "ws_outage",
                    "Kalshi WS Outage",
                    f"Kalshi WebSocket stream disconnected for {int(down_secs)}s ({self._disconnect_count} attempt(s)): {reason}",
                    priority="high",
                    dedup_key="sys:ws_outage",
                    cooldown_minutes=30,
                    metadata={"down_seconds": int(down_secs), "reason": reason},
                )
            except Exception:
                return False
        return False

    async def _ws_loop(self) -> None:
        while True:
            if not kalshi_client.configured:
                await asyncio.sleep(10)
                continue

            headers = kalshi_client._headers("GET", "/trade-api/ws/v2")
            try:
                async with websockets.connect(
                    WS_URL, additional_headers=headers, ping_interval=20
                ) as ws:
                    logger.info(
                        "Connected to Kalshi WS (prod feed, mode=%s)",
                        kalshi_mod.TRADING_MODE,
                    )
                    await asyncio.to_thread(self.record_connected)
                    subscribed: set[str] = set()
                    ticker_sid: int | None = None
                    msg_id = 1

                    if kalshi_mod.TRADING_MODE == "prod":
                        await ws.send(
                            json.dumps(
                                {
                                    "id": msg_id,
                                    "cmd": "subscribe",
                                    "params": {"channels": ["fill"]},
                                }
                            )
                        )
                        msg_id += 1

                    while True:
                        desired = set(await asyncio.to_thread(_watched_tickers))
                        msg_id = await _sync_ws_subscriptions(
                            ws, subscribed, desired, ticker_sid, msg_id
                        )

                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                        except TimeoutError:
                            if kalshi_mod.MM_ENABLED:
                                await asyncio.to_thread(
                                    mm_engine.cancel_prestart_mm_quotes,
                                    kalshi_mod.TRADING_MODE,
                                )
                                await asyncio.to_thread(
                                    mm_engine.check_daily_loss_kill_switch,
                                    kalshi_mod.TRADING_MODE,
                                )
                            continue

                        payload = json.loads(raw)
                        ticker_sid = await _process_ws_payload(payload, ticker_sid)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Kalshi WS disconnected (%s); reconnecting in 5s", exc)
                await asyncio.to_thread(self.record_disconnect, str(exc))
                if kalshi_mod.MM_ENABLED:
                    await asyncio.to_thread(
                        mm_engine.on_ws_disconnect, kalshi_mod.TRADING_MODE
                    )
                await asyncio.sleep(5)

    def start(self) -> None:
        disable_stream = os.getenv(
            "SPREAD_DISABLE_STREAM",
            "true" if settings.disable_stream else "false",
        ).lower() in ("1", "true", "yes")
        if disable_stream:
            return
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._ws_loop(), name="kalshi-ws-stream")

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass


stream_controller = StreamController()


def start_background_stream() -> None:
    stream_controller.start()
