import base64
import os
import time
import uuid
from decimal import ROUND_DOWN, Decimal
from typing import Any
from urllib.parse import urlparse

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding
from dotenv import load_dotenv

from spread import db

load_dotenv()

TRADING_MODE = os.getenv("TRADING_MODE", os.getenv("KALSHI_ENV", "paper")).lower()
KALSHI_ENV = "prod" if TRADING_MODE == "prod" else "demo"

BASE_URLS = {
    "demo": "https://external-api.demo.kalshi.co/trade-api/v2",
    "prod": "https://external-api.kalshi.com/trade-api/v2",
}
WEB_URLS = {
    "demo": "https://demo.kalshi.co",
    "prod": "https://kalshi.com",
}
BASE_URL = BASE_URLS[KALSHI_ENV]
WEB_URL = WEB_URLS[KALSHI_ENV]

MAX_ORDER_DOLLARS = Decimal(os.getenv("MAX_ORDER_DOLLARS", "5.00"))
MAX_DAILY_SPEND_DOLLARS = Decimal(os.getenv("MAX_DAILY_SPEND_DOLLARS", "15.00"))
MIN_CASH_RESERVE_DOLLARS = Decimal(os.getenv("MIN_CASH_RESERVE_DOLLARS", "10.00"))


SERIES_SLUGS: dict[str, str] = {
    "kxnflgame": "nfl-game",
    "kxnflspread": "nfl-spread",
    "kxnfltotal": "nfl-total",
    "kxnbagame": "nba-game",
    "kxnbaspread": "nba-spread",
    "kxnbatotal": "nba-total",
    "kxncaabgame": "ncaab-game",
    "kxncaabspread": "ncaab-spread",
    "kxncaabtotal": "ncaab-total",
    "kxnhlgame": "nhl-game",
    "kxnhlspread": "nhl-spread",
    "kxnhltotal": "nhl-total",
}


def build_kalshi_market_url(ticker: str) -> str:
    parts = ticker.strip().lower().split("-")
    series = parts[0] if parts else ""
    event = "-".join(parts[:-1]) if len(parts) > 2 else ticker.strip().lower()
    slug = SERIES_SLUGS.get(series)
    if slug:
        return f"{WEB_URL}/markets/{series}/{slug}/{event}"
    return f"{WEB_URL}/markets/{series}/{event}"


class KalshiClient:
    def __init__(self) -> None:
        self.key_id = os.getenv("KALSHI_API_KEY_ID", "")
        self.key_path = os.getenv("KALSHI_PRIVATE_KEY_PATH", "")
        self.configured = bool(
            self.key_id and self.key_path and os.path.exists(self.key_path)
        )
        self.private_key = None
        if self.configured:
            with open(self.key_path, "rb") as f:
                self.private_key = serialization.load_pem_private_key(
                    f.read(), password=None
                )
        self.http = httpx.Client(timeout=15.0)

    def _sign(self, message: bytes) -> str:
        if isinstance(self.private_key, ed25519.Ed25519PrivateKey):
            sig = self.private_key.sign(message)
        else:
            sig = self.private_key.sign(
                message,
                padding.PSS(
                    mgf=padding.MGF1(hashes.SHA256()),
                    salt_length=padding.PSS.DIGEST_LENGTH,
                ),
                hashes.SHA256(),
            )
        return base64.b64encode(sig).decode("utf-8")

    def _headers(self, method: str, path: str) -> dict[str, str]:
        ts = str(int(time.time() * 1000))
        sign_path = urlparse(f"{BASE_URL}{path}").path
        msg = f"{ts}{method.upper()}{sign_path}".encode()
        return {
            "Content-Type": "application/json",
            "KALSHI-ACCESS-KEY": self.key_id,
            "KALSHI-ACCESS-TIMESTAMP": ts,
            "KALSHI-ACCESS-SIGNATURE": self._sign(msg),
        }

    def request(
        self,
        method: str,
        path: str,
        params: dict | None = None,
        json_body: dict | None = None,
    ) -> dict[str, Any]:
        if not self.configured:
            raise RuntimeError("Kalshi API credentials not configured in .env")
        resp = self.http.request(
            method=method.upper(),
            url=f"{BASE_URL}{path}",
            headers=self._headers(method, path),
            params=params or {},
            json=json_body,
        )
        if resp.status_code >= 400:
            raise RuntimeError(
                f"Kalshi {resp.status_code} on {method} {path}: {resp.text}"
            )
        return resp.json() if resp.content else {}

    def get_balance(self) -> dict[str, str]:
        if TRADING_MODE == "paper":
            cash = db.get_paper_cash()
            return {"cash": f"{cash:.2f}", "portfolio": "0.00", "configured": "paper"}
        if not self.configured:
            return {"cash": "—", "portfolio": "—", "configured": "false"}
        data = self.request("GET", "/portfolio/balance")
        cash = (Decimal(str(data.get("balance", 0))) / Decimal(100)).quantize(
            Decimal("0.01")
        )
        port = (Decimal(str(data.get("portfolio_value", 0))) / Decimal(100)).quantize(
            Decimal("0.01")
        )
        return {"cash": f"{cash:.2f}", "portfolio": f"{port:.2f}", "configured": "true"}

    def _attach_quote(self, item: dict[str, Any]) -> dict[str, Any]:
        from spread.stream import hydrate_quote

        q = hydrate_quote(item["ticker"])
        bid_cents = f"{round(q['bid'] * 100)}¢" if q["bid"] is not None else "—"
        ask_cents = f"{round(q['ask'] * 100)}¢" if q["ask"] is not None else "—"
        item["bid_cents"] = bid_cents
        item["ask_cents"] = ask_cents
        item["bid_dollars"] = q["bid"]
        item["ask_dollars"] = q["ask"]
        item["kalshi_url"] = build_kalshi_market_url(item["ticker"])

        edge_meta = db.get_edge_meta(item["ticker"])
        if edge_meta:
            item["market_label"] = edge_meta["team"]
            item["matchup"] = edge_meta["matchup"]
        else:
            item["market_label"] = str(q.get("subtitle") or "")
            item["matchup"] = str(q.get("title") or "")
        return item

    def list_active_positions(self) -> list[dict[str, Any]]:
        if TRADING_MODE == "paper":
            rows = db.get_paper_orders(("filled",))
            positions = []
            for r in rows:
                p = self._attach_quote(
                    {
                        "ticker": r["kalshi_ticker"],
                        "side": "YES",
                        "contracts": f"{r['contracts']}",
                        "cost": r["cost_dollars"],
                        "avg_price": r["price_dollars"],
                    }
                )
                mark = (
                    Decimal(str(p["bid_dollars"]))
                    if p["bid_dollars"] is not None
                    else Decimal(r["price_dollars"])
                )
                val = (mark * Decimal(str(r["contracts"]))).quantize(Decimal("0.01"))
                pnl = (val - Decimal(r["cost_dollars"])).quantize(Decimal("0.01"))
                p["value"] = f"{val:.2f}"
                p["pnl"] = f"{pnl:+.2f}"
                p["pnl_positive"] = pnl >= Decimal("0.00")
                p["suggested_exit"] = f"{mark:.2f}"
                positions.append(p)
            return positions

        if not self.configured:
            return []

        data = self.request(
            "GET", "/portfolio/positions", params={"count_filter": "position"}
        )
        positions = []
        for mp in data.get("market_positions", []):
            raw_pos = Decimal(str(mp.get("position_fp") or mp.get("position") or "0"))
            if raw_pos == Decimal(0):
                continue

            side = "YES" if raw_pos > 0 else "NO"
            qty = abs(raw_pos)
            qty_str = f"{qty:f}".rstrip("0").rstrip(".") or "0"

            exposure_raw = mp.get("market_exposure_dollars")
            if exposure_raw is not None:
                cost_dec = Decimal(str(exposure_raw)).quantize(Decimal("0.01"))
            else:
                cost_dec = (
                    Decimal(str(mp.get("market_exposure", 0))) / Decimal(100)
                ).quantize(Decimal("0.01"))

            avg_price = (
                (cost_dec / qty).quantize(Decimal("0.01"))
                if qty > 0
                else Decimal("0.00")
            )

            p = self._attach_quote(
                {
                    "ticker": mp.get("ticker", ""),
                    "side": side,
                    "contracts": qty_str,
                    "cost": f"{cost_dec:.2f}",
                    "avg_price": f"{avg_price:.2f}",
                }
            )

            if side == "YES" and p["bid_dollars"] is not None:
                mark_dec = Decimal(str(p["bid_dollars"])).quantize(Decimal("0.01"))
            elif side == "NO" and p["ask_dollars"] is not None:
                mark_dec = (Decimal("1.00") - Decimal(str(p["ask_dollars"]))).quantize(
                    Decimal("0.01")
                )
            else:
                mark_dec = avg_price

            val_dec = (mark_dec * qty).quantize(Decimal("0.01"))
            pnl_dec = (val_dec - cost_dec).quantize(Decimal("0.01"))
            p["value"] = f"{val_dec:.2f}"
            p["pnl"] = f"{pnl_dec:+.2f}"
            p["pnl_positive"] = pnl_dec >= Decimal("0.00")
            p["suggested_exit"] = (
                f"{max(Decimal('0.01'), min(Decimal('0.99'), mark_dec)):.2f}"
            )
            positions.append(p)

        return positions

    def close_position(
        self,
        ticker: str,
        side: str,
        contracts: float,
        exit_price_dollars: float,
    ) -> dict[str, Any]:
        exit_price = Decimal(f"{exit_price_dollars:.2f}")
        qty_dec = Decimal(str(contracts))
        if exit_price <= Decimal("0.00") or exit_price >= Decimal("1.00"):
            return {"ok": False, "error": "Exit price must be between $0.01 and $0.99"}
        if qty_dec <= Decimal(0):
            return {"ok": False, "error": "Contracts must be greater than 0"}

        if TRADING_MODE == "paper":
            pnl = db.close_paper_position(ticker, exit_price)
            return {
                "ok": True,
                "mode": "paper",
                "ticker": ticker,
                "contracts": f"{qty_dec:g}",
                "price": f"{exit_price:.2f}",
                "order_id": f"PAPER-CLOSE ({pnl:+.2f})",
            }

        # Kalshi V2 single book is quoted in YES dollars:
        # Selling YES @ exit_price -> side="ask", price=exit_price
        # Selling NO  @ exit_price -> side="bid", price=(1.00 - exit_price)
        if side.upper() == "NO":
            book_side = "bid"
            book_price = (Decimal("1.00") - exit_price).quantize(Decimal("0.01"))
        else:
            book_side = "ask"
            book_price = exit_price

        payload: dict[str, Any] = {
            "ticker": ticker,
            "side": book_side,
            "count": f"{qty_dec:.2f}",
            "price": f"{book_price:.4f}",
            "time_in_force": "good_till_canceled",
            "self_trade_prevention_type": "taker_at_cross",
            "client_order_id": str(uuid.uuid4()),
        }
        res = self.request("POST", "/portfolio/events/orders", json_body=payload)
        order_id = res.get("order_id") or res.get("order", {}).get("order_id")
        return {
            "ok": True,
            "mode": KALSHI_ENV,
            "ticker": ticker,
            "contracts": f"{qty_dec:g}",
            "price": f"{exit_price:.2f}",
            "order_id": order_id,
        }

    def list_resting_orders(self) -> list[dict[str, Any]]:
        if TRADING_MODE == "paper":
            rows = db.get_paper_orders(("resting",))
            return [
                self._attach_quote(
                    {
                        "id": str(r["id"]),
                        "ticker": r["kalshi_ticker"],
                        "action": "BUY",
                        "book_side": "bid",
                        "price": r["price_dollars"],
                        "contracts": f"{r['contracts']}",
                        "cost": r["cost_dollars"],
                        "status": r["status"],
                        "strategy": r["strategy"],
                        "client_order_id": "",
                    }
                )
                for r in rows
            ]
        if not self.configured:
            return []
        data = self.request("GET", "/portfolio/orders", params={"status": "resting"})
        orders = []
        for o in data.get("orders", []):
            raw_price = o.get("yes_price_dollars") or o.get("price") or "0.00"
            price_dec = Decimal(str(raw_price)).quantize(Decimal("0.01"))
            rem_dec = Decimal(
                str(
                    o.get("remaining_count_fp")
                    or o.get("remaining_count")
                    or o.get("count")
                    or "0"
                )
            )
            cost_dec = (price_dec * rem_dec).quantize(Decimal("0.01"))
            action = (o.get("action") or "buy").upper()
            book_side = "ask" if action == "SELL" else "bid"
            contracts_str = f"{rem_dec:f}".rstrip("0").rstrip(".") or "0"
            orders.append(
                self._attach_quote(
                    {
                        "id": o.get("order_id", ""),
                        "ticker": o.get("ticker", ""),
                        "action": action,
                        "book_side": book_side,
                        "price": f"{price_dec:.2f}",
                        "contracts": contracts_str,
                        "cost": f"{cost_dec:.2f}",
                        "status": o.get("status", "resting"),
                        "client_order_id": o.get("client_order_id", ""),
                    }
                )
            )
        return orders

    def amend_order(
        self,
        order_id: str,
        ticker: str,
        new_price_dollars: float,
        new_contracts: float,
        side: str = "bid",
        client_order_id: str = "",
    ) -> dict[str, Any]:
        price = Decimal(f"{new_price_dollars:.2f}")
        contracts_dec = Decimal(str(new_contracts))
        if price <= Decimal("0.00") or price >= Decimal("1.00"):
            return {"ok": False, "error": "Price must be between $0.01 and $0.99"}
        if contracts_dec <= Decimal(0):
            return {"ok": False, "error": "Contracts must be greater than 0"}

        cost = (price * contracts_dec).quantize(Decimal("0.01"))
        if side == "bid" and cost > MAX_ORDER_DOLLARS:
            return {
                "ok": False,
                "error": f"Amended buy order ${cost} exceeds ${MAX_ORDER_DOLLARS} cap",
            }

        if TRADING_MODE == "paper":
            existing = db.get_paper_order(int(order_id))
            if not existing:
                return {"ok": False, "error": "Paper order not found"}
            old_cost = Decimal(existing["cost_dollars"])
            extra_cost = max(Decimal("0.00"), cost - old_cost)
            spent = db.get_daily_spend("paper")
            if spent + extra_cost > MAX_DAILY_SPEND_DOLLARS:
                return {
                    "ok": False,
                    "error": f"Daily spend exceeds ${MAX_DAILY_SPEND_DOLLARS} cap",
                }
            cash = db.get_paper_cash()
            if cash - extra_cost < MIN_CASH_RESERVE_DOLLARS:
                return {
                    "ok": False,
                    "error": f"Cash would drop below ${MIN_CASH_RESERVE_DOLLARS} reserve",
                }

            db.amend_paper_order(
                int(order_id), f"{price:.2f}", int(contracts_dec), f"{cost:.2f}"
            )
            return {
                "ok": True,
                "order_id": order_id,
                "price": f"{price:.2f}",
                "contracts": int(contracts_dec),
            }

        body: dict[str, Any] = {
            "ticker": ticker,
            "side": side,
            "price": f"{price:.4f}",
            "count": f"{contracts_dec:.2f}",
        }
        if client_order_id:
            body["client_order_id"] = client_order_id
            body["updated_client_order_id"] = str(uuid.uuid4())

        self.request(
            "POST", f"/portfolio/events/orders/{order_id}/amend", json_body=body
        )
        return {
            "ok": True,
            "order_id": order_id,
            "price": f"{price:.2f}",
            "contracts": f"{contracts_dec:g}",
        }

    def cancel_order(self, order_id: str, ticker: str) -> dict[str, Any]:
        if TRADING_MODE == "paper":
            db.cancel_paper_order(int(order_id))
            db.set_edge_status(ticker, "open")
            return {"ok": True, "order_id": order_id}

        self.request(
            "DELETE",
            f"/portfolio/events/orders/{order_id}",
            params={"market_ticker": ticker},
        )
        db.mark_order_canceled(order_id)
        db.set_edge_status(ticker, "open")
        return {"ok": True, "order_id": order_id}

    def place_guarded_yes_order(
        self,
        ticker: str,
        ask_dollars: float,
        max_cost: Decimal,
        fair_prob: float,
        prefer_maker: bool = False,
        maker_offset: Decimal = Decimal("0.01"),
        strategy: str = "taker_3pct",
    ) -> dict[str, Any]:
        ask = Decimal(f"{ask_dollars:.2f}")
        if prefer_maker:
            price = max(Decimal("0.01"), ask - maker_offset)
            order_style = "maker"
        else:
            price = ask
            order_style = "taker"

        contracts = int((max_cost / price).to_integral_value(rounding=ROUND_DOWN))
        if contracts < 1:
            return {
                "ok": False,
                "error": f"${max_cost} can't buy 1 contract at ${price}",
            }

        cost = (Decimal(contracts) * price).quantize(Decimal("0.01"))

        if cost > MAX_ORDER_DOLLARS:
            return {
                "ok": False,
                "error": f"Order ${cost} exceeds ${MAX_ORDER_DOLLARS} cap",
            }

        spent = db.get_daily_spend(TRADING_MODE)
        if spent + cost > MAX_DAILY_SPEND_DOLLARS:
            return {
                "ok": False,
                "error": f"Daily spend ${spent + cost} exceeds ${MAX_DAILY_SPEND_DOLLARS} cap",
            }

        bal = self.get_balance()
        if bal["configured"] == "false":
            return {"ok": False, "error": "Kalshi API keys not set in .env"}

        cash = Decimal(bal["cash"])
        if cash - cost < MIN_CASH_RESERVE_DOLLARS:
            return {
                "ok": False,
                "error": f"Cash ${cash} would drop below ${MIN_CASH_RESERVE_DOLLARS} reserve",
            }

        if TRADING_MODE == "paper":
            paper_id = db.record_paper_order(
                ticker=ticker,
                strategy=strategy,
                order_style=order_style,
                side="yes",
                price=f"{price:.2f}",
                contracts=contracts,
                cost=f"{cost:.2f}",
                fair_prob=fair_prob,
            )
            db.set_edge_status(ticker, "placed")
            return {
                "ok": True,
                "mode": "paper",
                "style": order_style,
                "price": f"{price:.2f}",
                "contracts": contracts,
                "cost": f"{cost:.2f}",
                "order_id": f"PAPER-{paper_id}",
            }

        payload: dict[str, Any] = {
            "ticker": ticker,
            "side": "bid",
            "count": f"{contracts:.2f}",
            "price": f"{price:.4f}",
            "time_in_force": "good_till_canceled",
            "self_trade_prevention_type": "taker_at_cross",
            "client_order_id": str(uuid.uuid4()),
        }
        if prefer_maker:
            payload["post_only"] = True

        res = self.request("POST", "/portfolio/events/orders", json_body=payload)
        order_id = res.get("order_id") or res.get("order", {}).get("order_id")
        db.record_order(
            ticker=ticker,
            env=KALSHI_ENV,
            side="yes",
            price=f"{price:.2f}",
            contracts=contracts,
            cost=f"{cost:.2f}",
            fair_prob=fair_prob,
            order_id=order_id,
            strategy=strategy,
            order_style=order_style,
        )
        db.set_edge_status(ticker, "placed")
        return {
            "ok": True,
            "mode": KALSHI_ENV,
            "style": order_style,
            "price": f"{price:.2f}",
            "contracts": contracts,
            "cost": f"{cost:.2f}",
            "order_id": order_id,
        }


kalshi_client = KalshiClient()
