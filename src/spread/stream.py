import asyncio
import json
import threading
import time
from datetime import UTC, datetime
from typing import Any

import websockets

from spread import db
from spread.kalshi import KALSHI_ENV, kalshi_client

WS_URLS = {
    "demo": "wss://demo-api.kalshi.co/trade-api/ws/v2",
    "prod": "wss://api.elections.kalshi.com/trade-api/ws/v2",
}


def _parse_dollars(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def hydrate_quote(ticker: str) -> dict[str, float | str | None]:
    quote = db.get_kalshi_quote(ticker)
    has_prices = quote["bid"] is not None or quote["ask"] is not None
    has_meta = bool(quote.get("title") or quote.get("subtitle"))
    if has_prices and has_meta:
        return quote

    if not kalshi_client.configured:
        return quote

    try:
        data = kalshi_client.request("GET", f"/markets/{ticker}")
        m = data.get("market", {})
        bid = _parse_dollars(m.get("yes_bid_dollars"))
        if bid is None and m.get("yes_bid") is not None:
            bid = float(m["yes_bid"]) / 100.0
        ask = _parse_dollars(m.get("yes_ask_dollars"))
        if ask is None and m.get("yes_ask") is not None:
            ask = float(m["yes_ask"]) / 100.0
        title = (m.get("title") or "").strip()
        subtitle = (m.get("yes_sub_title") or m.get("subtitle") or "").strip()
        now = datetime.now(UTC).isoformat()
        db.upsert_kalshi_snapshot(
            ticker=ticker,
            ask=ask,
            updated_at=now,
            bid=bid,
            title=title,
            subtitle=subtitle,
        )
        return {
            "bid": bid if bid is not None else quote["bid"],
            "ask": ask if ask is not None else quote["ask"],
            "title": title or quote["title"],
            "subtitle": subtitle or quote["subtitle"],
            "updated_at": now,
        }
    except Exception:
        return quote


def _watched_tickers() -> list[str]:
    tickers: set[str] = set()
    for o in kalshi_client.list_resting_orders():
        if o.get("ticker"):
            tickers.add(o["ticker"])
    for p in kalshi_client.list_active_positions():
        if p.get("ticker"):
            tickers.add(p["ticker"])
    for e in db.get_open_edges():
        tickers.add(e["kalshi_ticker"])
    return sorted(tickers)


async def _ws_loop() -> None:
    ws_url = WS_URLS.get(KALSHI_ENV, WS_URLS["demo"])
    while True:
        if not kalshi_client.configured:
            await asyncio.sleep(10)
            continue

        headers = kalshi_client._headers("GET", "/trade-api/ws/v2")
        try:
            async with websockets.connect(
                ws_url, additional_headers=headers, ping_interval=20
            ) as ws:
                subscribed: set[str] = set()
                msg_id = 1
                while True:
                    desired = set(_watched_tickers())
                    new_tickers = sorted(desired - subscribed)
                    if new_tickers:
                        await ws.send(
                            json.dumps(
                                {
                                    "id": msg_id,
                                    "cmd": "subscribe",
                                    "params": {
                                        "channels": ["ticker"],
                                        "market_tickers": new_tickers,
                                    },
                                }
                            )
                        )
                        msg_id += 1
                        subscribed.update(new_tickers)

                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                    except TimeoutError:
                        continue

                    payload = json.loads(raw)
                    if payload.get("type") == "ticker":
                        msg = payload.get("msg", {})
                        ticker = msg.get("market_ticker")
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
        except Exception:
            await asyncio.sleep(5)


def start_background_stream() -> None:
    def _runner() -> None:
        time.sleep(1)
        asyncio.run(_ws_loop())

    t = threading.Thread(target=_runner, name="kalshi-ws-stream", daemon=True)
    t.start()
