import base64
import logging
import os
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Any
from urllib.parse import urlparse

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

from spread import db
from spread.config import resolve_trading_mode, settings
from spread.strategy import (
    KALSHI_SPORTS_MAKER_FEE_COEFF,
    KALSHI_TAKER_FEE_COEFF,
    STRATEGIES,
    compute_scalp_target,
    exact_kalshi_fee_dollars,
    format_contracts,
    format_fee_dollars,
    is_sharp_book_source,
)
from spread.time_utils import parse_utc_dt, utc_day_start

logger = logging.getLogger(__name__)


def _resolve_trading_mode(raw: str | None) -> str:
    return resolve_trading_mode(raw)


TRADING_MODE = settings.trading_mode

BASE_URL = settings.kalshi_trading_api_base
PUBLIC_API_BASE = settings.kalshi_public_api_base
WEB_URL = settings.kalshi_web_url

MAX_ORDER_DOLLARS = settings.max_order_dollars
MAX_DAILY_SPEND_DOLLARS = settings.max_daily_spend_dollars
MAX_DAILY_SPEND_PCT = settings.max_daily_spend_pct
MIN_CASH_RESERVE_DOLLARS = settings.min_cash_reserve_dollars
PREVENT_DUPLICATE_TICKER = settings.prevent_duplicate_ticker
BALANCE_CACHE_TTL_SECONDS = settings.kalshi_balance_cache_ttl
KELLY_FRACTION = settings.kelly_fraction
ENFORCE_TAKER_DEPTH = settings.enforce_taker_depth
ALLOW_FRACTIONAL_CONTRACTS = settings.allow_fractional_contracts
SUBCENT_FEES = settings.subcent_fees
AUTO_SCALP_ENABLED = settings.auto_scalp_enabled
SCALP_MIN_PROFIT_CENTS = settings.scalp_min_profit_cents
SCALP_CANCEL_BEFORE_START_MINS = settings.scalp_cancel_before_start_mins
MM_ENABLED = settings.mm_enabled
MM_MIN_WIDTH_CENTS = settings.mm_min_width_cents
MM_SAFETY_BUFFER_CENTS = settings.mm_safety_buffer_cents
MM_TARGET_MARGIN_CENTS = settings.mm_target_margin_cents
MM_MAX_MARKET_DOLLARS = settings.mm_max_market_dollars
MM_QUOTE_DOLLARS = settings.mm_quote_dollars
MM_MAX_CONCURRENT_MARKETS = settings.mm_max_concurrent_markets
MM_TOXIC_JUMP_CENTS = settings.mm_toxic_jump_cents
MM_CUTOFF_MINS = settings.mm_cutoff_mins
MM_MAX_DAILY_LOSS = settings.mm_max_daily_loss
MM_FAIR_MAX_AGE_MINS = settings.mm_fair_max_age_mins
MM_MIN_PAPER_ROUNDTRIPS = settings.mm_min_paper_roundtrips
MM_WHITELIST = settings.mm_whitelist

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


def _parse_amount_cents(
    entry: dict[str, Any],
    cents_key: str = "balance",
    dollars_key: str = "balance_dollars",
) -> int | None:
    """Parse an API balance/amount field cleanly without double-scaling cents."""
    if entry.get(dollars_key) is not None:
        return int((Decimal(str(entry[dollars_key])) * Decimal(100)).to_integral_value())
    if entry.get(cents_key) is not None:
        return int(Decimal(str(entry[cents_key])).to_integral_value())
    return None


def _parse_order_price_dollars(order: dict[str, Any]) -> Decimal:
    """Extract per-contract dollar price from a Kalshi order or fill payload."""
    outcome_side = (order.get("side") or order.get("outcome_side") or "yes").lower()
    if outcome_side == "no":
        if order.get("no_price_dollars") is not None:
            return Decimal(str(order["no_price_dollars"]))
        if order.get("no_price") is not None:
            return Decimal(str(order["no_price"])) / Decimal(100)
        if order.get("price_dollars") is not None:
            return Decimal(str(order["price_dollars"]))
        if order.get("yes_price_dollars") is not None:
            return Decimal("1.00") - Decimal(str(order["yes_price_dollars"]))
        if order.get("yes_price") is not None:
            return Decimal("1.00") - (Decimal(str(order["yes_price"])) / Decimal(100))
    if order.get("yes_price_dollars") is not None:
        return Decimal(str(order["yes_price_dollars"]))
    if order.get("price_dollars") is not None:
        return Decimal(str(order["price_dollars"]))
    if order.get("yes_price") is not None:
        return Decimal(str(order["yes_price"])) / Decimal(100)
    if order.get("price") is not None:
        raw = order["price"]
        if isinstance(raw, int) or (isinstance(raw, str) and "." not in raw):
            val = Decimal(str(raw))
            return val / Decimal(100) if val > Decimal(1) else val
        return Decimal(str(raw))
    return Decimal("0.00")


class KalshiClient:
    def __init__(self) -> None:
        self.key_id = os.getenv("KALSHI_API_KEY_ID", settings.kalshi_api_key_id)
        self.key_path = os.getenv(
            "KALSHI_PRIVATE_KEY_PATH", settings.kalshi_private_key_path
        )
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
        self._order_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._shard_cache: dict[str, int] = {}
        self._balance_raw_cache: tuple[float, dict[str, Any]] | None = None
        self._position_tickers_cache: tuple[float, list[str]] | None = None
        self._orderbook_cache: dict[str, tuple[float, dict[str, Any]]] = {}

    def _sign(self, message: bytes) -> str:
        if isinstance(self.private_key, ed25519.Ed25519PrivateKey):
            sig = self.private_key.sign(message)
        elif isinstance(self.private_key, rsa.RSAPrivateKey):
            sig = self.private_key.sign(
                message,
                padding.PSS(
                    mgf=padding.MGF1(hashes.SHA256()),
                    salt_length=padding.PSS.DIGEST_LENGTH,
                ),
                hashes.SHA256(),
            )
        else:
            raise RuntimeError("Kalshi private key is not configured or unsupported")
        return base64.b64encode(sig).decode("utf-8")

    def _headers(self, method: str, path: str) -> dict[str, str]:
        ts = str(int(time.time() * 1000))
        if path.startswith("/trade-api/"):
            sign_path = path.split("?", 1)[0]
        else:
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
        max_429_retries: int = 2,
    ) -> dict[str, Any]:
        upper_method = method.upper()
        if upper_method != "GET" and TRADING_MODE != "prod":
            raise RuntimeError(
                f"Blocked mutating Kalshi {upper_method} {path} while TRADING_MODE={TRADING_MODE!r}"
            )
        if not self.configured:
            raise RuntimeError("Kalshi API credentials not configured in .env")

        attempt = 0
        while True:
            resp = self.http.request(
                method=upper_method,
                url=f"{BASE_URL}{path}",
                headers=self._headers(upper_method, path),
                params=params or {},
                json=json_body,
            )
            if resp.status_code == 429 and attempt < max_429_retries:
                attempt += 1
                retry_after = resp.headers.get("Retry-After")
                try:
                    sleep_s = (
                        min(5.0, max(0.5, float(retry_after)))
                        if retry_after
                        else (0.8 * attempt)
                    )
                except ValueError:
                    sleep_s = 0.8 * attempt
                time.sleep(sleep_s)
                continue
            if resp.status_code >= 400:
                raise RuntimeError(
                    f"Kalshi {resp.status_code} on {upper_method} {path}: {resp.text}"
                )
            return resp.json() if resp.content else {}

    def _get_raw_balance(self, force_refresh: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        with self._cache_lock:
            if not force_refresh and self._balance_raw_cache is not None:
                ts, cached = self._balance_raw_cache
                if (now - ts) < BALANCE_CACHE_TTL_SECONDS:
                    return cached
        try:
            data = self.request("GET", "/portfolio/balance", max_429_retries=1)
        except RuntimeError:
            with self._cache_lock:
                if self._balance_raw_cache is not None:
                    return self._balance_raw_cache[1]
            raise
        with self._cache_lock:
            self._balance_raw_cache = (now, data)
        return data

    def invalidate_balance_cache(self) -> None:
        with self._cache_lock:
            self._balance_raw_cache = None

    def get_market_exchange_index(self, ticker: str) -> int:
        with self._cache_lock:
            if ticker in self._shard_cache:
                return self._shard_cache[ticker]
        data = self.request("GET", f"/markets/{ticker}", max_429_retries=1)
        m = data.get("market", data)
        idx = int(m.get("exchange_index") or 0)
        with self._cache_lock:
            self._shard_cache[ticker] = idx
        return idx

    def _get_shard_cash_cents(self, shard_index: int) -> int | None:
        data = self._get_raw_balance()
        for key in (
            "balance_breakdown",
            "exchange_balances",
            "shard_balances",
            "balances",
        ):
            entries = data.get(key)
            if isinstance(entries, list):
                for entry in entries:
                    idx = entry.get("exchange_index")
                    if idx is None:
                        idx = entry.get("exchange_shard")
                    if idx is not None and int(idx) == shard_index:
                        cents = _parse_amount_cents(entry)
                        if cents is not None:
                            return cents
        if shard_index == 0:
            return _parse_amount_cents(data)
        return None

    def transfer_to_shard(
        self, destination_shard: int, amount_dollars: Decimal, source_shard: int = 0
    ) -> None:
        if destination_shard == source_shard or amount_dollars <= Decimal("0.00"):
            return
        centicents = int((amount_dollars * Decimal(10000)).to_integral_value())
        if centicents <= 0:
            return
        body = {
            "source": "event_contract",
            "destination": "event_contract",
            "source_exchange_shard": source_shard,
            "destination_exchange_shard": destination_shard,
            "source_subaccount": 0,
            "destination_subaccount": 0,
            "amount": centicents,
            "client_transfer_id": str(uuid.uuid4()),
        }
        self.request(
            "POST",
            "/portfolio/intra_exchange_instance_transfer",
            json_body=body,
            max_429_retries=1,
        )
        self.invalidate_balance_cache()

    def _ensure_shard_funded(
        self, ticker: str, required_dollars: Decimal, force_full_transfer: bool = False
    ) -> None:
        shard_idx = self.get_market_exchange_index(ticker)
        if shard_idx <= 0:
            return
        if force_full_transfer:
            self.transfer_to_shard(shard_idx, required_dollars)
            return
        current_cents = self._get_shard_cash_cents(shard_idx)
        if current_cents is None:
            self.transfer_to_shard(shard_idx, required_dollars)
            return
        current_dollars = (Decimal(current_cents) / Decimal(100)).quantize(
            Decimal("0.01")
        )
        raw_shortfall = required_dollars - current_dollars
        if raw_shortfall > Decimal("0"):
            shortfall = raw_shortfall.quantize(Decimal("0.0001"), rounding=ROUND_UP)
            self.transfer_to_shard(shard_idx, shortfall)

    def _post_order_with_shard_retry(
        self, ticker: str, payload: dict[str, Any], required_dollars: Decimal
    ) -> dict[str, Any]:
        if required_dollars > Decimal("0.00"):
            self._ensure_shard_funded(ticker, required_dollars)
        try:
            res = self.request(
                "POST", "/portfolio/events/orders", json_body=payload, max_429_retries=1
            )
            self.invalidate_balance_cache()
            return res
        except RuntimeError as exc:
            if "insufficient_shard_balance" not in str(exc):
                raise
            with self._cache_lock:
                self._shard_cache.pop(ticker, None)
            self._ensure_shard_funded(
                ticker, max(required_dollars, Decimal("0.01")), force_full_transfer=True
            )
            payload["client_order_id"] = str(uuid.uuid4())
            res = self.request(
                "POST", "/portfolio/events/orders", json_body=payload, max_429_retries=1
            )
            self.invalidate_balance_cache()
            return res

    def get_balance(self) -> dict[str, str]:
        if TRADING_MODE == "paper":
            from spread import paper

            cash = db.get_paper_cash()
            portfolio = paper.compute_paper_portfolio_value()
            return {
                "cash": f"{cash:.2f}",
                "portfolio": f"{portfolio:.2f}",
                "configured": "paper",
            }
        if not self.configured:
            return {"cash": "—", "portfolio": "—", "configured": "false"}
        try:
            data = self._get_raw_balance()
        except RuntimeError:
            return {"cash": "—", "portfolio": "—", "configured": "true"}
        cash = (Decimal(str(data.get("balance", 0))) / Decimal(100)).quantize(
            Decimal("0.01")
        )
        port = (Decimal(str(data.get("portfolio_value", 0))) / Decimal(100)).quantize(
            Decimal("0.01")
        )
        return {"cash": f"{cash:.2f}", "portfolio": f"{port:.2f}", "configured": "true"}

    def fetch_markets_batch(self, tickers: list[str]) -> dict[str, dict[str, Any]]:
        """Batch-fetch market dicts from Kalshi in chunks of 50 to avoid N+1 REST calls."""
        unique = sorted({t for t in tickers if t})
        if not unique:
            return {}

        result: dict[str, dict[str, Any]] = {}
        for i in range(0, len(unique), 50):
            chunk = unique[i : i + 50]
            params: dict[str, Any] = {
                "tickers": ",".join(chunk),
                "limit": max(100, len(chunk)),
            }
            if self.configured:
                data = self.request("GET", "/markets", params=params, max_429_retries=1)
            else:
                resp = self.http.get(f"{PUBLIC_API_BASE}/markets", params=params)
                if resp.status_code >= 400:
                    raise RuntimeError(
                        f"Kalshi {resp.status_code} on GET /markets: {resp.text}"
                    )
                data = resp.json() if resp.content else {}
            for m in data.get("markets", []):
                t = m.get("ticker")
                if t:
                    result[t] = m
        return result

    def get_cached_prod_position_tickers(self, ttl_seconds: float = 60.0) -> list[str]:
        """Return cached active prod position tickers for background WS watching."""
        if TRADING_MODE != "prod" or not self.configured:
            return []
        now = time.monotonic()
        with self._cache_lock:
            if self._position_tickers_cache is not None:
                ts, cached = self._position_tickers_cache
                if (now - ts) < ttl_seconds:
                    return list(cached)

        tickers: list[str] = []
        cursor: str | None = None
        try:
            while True:
                params: dict[str, Any] = {"count_filter": "position", "limit": 200}
                if cursor:
                    params["cursor"] = cursor
                data = self.request(
                    "GET", "/portfolio/positions", params=params, max_429_retries=1
                )
                batch = data.get("market_positions", [])
                for mp in batch:
                    raw_pos = Decimal(
                        str(mp.get("position_fp") or mp.get("position") or "0")
                    )
                    if raw_pos != Decimal(0) and mp.get("ticker"):
                        tickers.append(str(mp["ticker"]))
                cursor = data.get("cursor")
                if not cursor or not batch:
                    break
        except Exception:
            with self._cache_lock:
                if self._position_tickers_cache is not None:
                    return list(self._position_tickers_cache[1])
            return []

        deduped = sorted(set(tickers))
        with self._cache_lock:
            self._position_tickers_cache = (now, deduped)
        return deduped

    def get_live_market_quote(self, ticker: str) -> dict[str, Any]:
        """Fetch a fresh live quote from Kalshi prod APIs and update kalshi_snapshots."""
        if self.configured:
            data = self.request("GET", f"/markets/{ticker}", max_429_retries=1)
        else:
            resp = self.http.get(f"{PUBLIC_API_BASE}/markets/{ticker}")
            if resp.status_code >= 400:
                raise RuntimeError(
                    f"Kalshi {resp.status_code} on GET /markets/{ticker}: {resp.text}"
                )
            data = resp.json() if resp.content else {}

        m = data.get("market", data)
        bid: float | None = None
        if m.get("yes_bid_dollars") is not None:
            bid = float(m["yes_bid_dollars"])
        elif m.get("yes_bid") is not None:
            bid = float(m["yes_bid"]) / 100.0

        ask: float | None = None
        if m.get("yes_ask_dollars") is not None:
            ask = float(m["yes_ask_dollars"])
        elif m.get("yes_ask") is not None:
            ask = float(m["yes_ask"]) / 100.0

        no_ask: float | None = None
        if m.get("no_ask_dollars") is not None:
            no_ask = float(m["no_ask_dollars"])
        elif m.get("no_ask") is not None:
            no_ask = float(m["no_ask"]) / 100.0
        elif bid is not None and 0.0 < bid < 1.0:
            no_ask = round(1.0 - bid, 4)

        no_bid: float | None = None
        if m.get("no_bid_dollars") is not None:
            no_bid = float(m["no_bid_dollars"])
        elif m.get("no_bid") is not None:
            no_bid = float(m["no_bid"]) / 100.0
        elif ask is not None and 0.0 < ask < 1.0:
            no_bid = round(1.0 - ask, 4)

        title = (m.get("title") or "").strip()
        subtitle = (m.get("yes_sub_title") or m.get("subtitle") or "").strip()
        frac_raw = m.get("fractional_trading_enabled")
        frac_val: bool | None = bool(frac_raw) if frac_raw is not None else None
        db.upsert_kalshi_snapshot(
            ticker=ticker,
            ask=ask,
            bid=bid,
            title=title,
            subtitle=subtitle,
            updated_at=datetime.now(UTC).isoformat(),
            fractional_enabled=frac_val,
        )
        return {
            "bid": bid,
            "ask": ask,
            "no_bid": no_bid,
            "no_ask": no_ask,
            "title": title,
            "subtitle": subtitle,
            "fractional_enabled": bool(frac_raw),
        }

    @staticmethod
    def _parse_book_levels(raw_levels: list[Any] | None) -> list[tuple[Decimal, Decimal]]:
        parsed: list[tuple[Decimal, Decimal]] = []
        for entry in raw_levels or []:
            if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                continue
            try:
                raw_p = Decimal(str(entry[0]))
                qty = Decimal(str(entry[1]))
            except Exception:
                continue
            price = raw_p / Decimal(100) if raw_p >= Decimal("1") else raw_p
            price = price.quantize(Decimal("0.01"))
            if Decimal("0.01") <= price <= Decimal("0.99") and qty > Decimal("0"):
                parsed.append((price, qty))
        return parsed

    @staticmethod
    def _format_depth_levels(pairs: list[tuple[Decimal, Decimal]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for price, qty in pairs:
            qty_val: int | float = (
                int(qty) if qty == qty.to_integral_value() else float(qty)
            )
            dollars = (price * qty).quantize(Decimal("0.01"))
            out.append(
                {
                    "price": f"{price:.2f}",
                    "price_cents": int((price * Decimal(100)).to_integral_value()),
                    "contracts": qty_val,
                    "dollars": f"{dollars:.2f}",
                }
            )
        return out

    def get_orderbook_depth(
        self, ticker: str, levels: int = 3, ttl_seconds: float = 10.0
    ) -> dict[str, Any]:
        """Fetch and normalize Kalshi orderbook bids & mirror asks for YES/NO sides."""
        now = time.monotonic()
        if ttl_seconds > 0:
            with self._cache_lock:
                cached = self._orderbook_cache.get(ticker)
                if cached is not None and (now - cached[0]) < ttl_seconds:
                    return cached[1]

        if self.configured:
            data = self.request("GET", f"/markets/{ticker}/orderbook", max_429_retries=1)
        else:
            resp = self.http.get(f"{PUBLIC_API_BASE}/markets/{ticker}/orderbook")
            if resp.status_code >= 400:
                raise RuntimeError(
                    f"Kalshi {resp.status_code} on GET /markets/{ticker}/orderbook: {resp.text}"
                )
            data = resp.json() if resp.content else {}

        book = data.get("orderbook_fp") or data.get("orderbook") or data
        yes_raw = book.get("yes_dollars") if book.get("yes_dollars") is not None else book.get("yes")
        no_raw = book.get("no_dollars") if book.get("no_dollars") is not None else book.get("no")

        yes_bids_all = sorted(
            self._parse_book_levels(yes_raw), key=lambda x: x[0], reverse=True
        )
        no_bids_all = sorted(
            self._parse_book_levels(no_raw), key=lambda x: x[0], reverse=True
        )
        yes_asks_all = [
            ((Decimal("1.00") - p).quantize(Decimal("0.01")), qty)
            for p, qty in no_bids_all
        ]
        no_asks_all = [
            ((Decimal("1.00") - p).quantize(Decimal("0.01")), qty)
            for p, qty in yes_bids_all
        ]

        lim = max(1, levels)
        yes_asks = yes_asks_all[:lim]
        no_asks = no_asks_all[:lim]

        def _num_contracts(q: Decimal) -> int | float:
            return int(q) if q == q.to_integral_value() else float(q)

        top_yes_ask_qty = _num_contracts(yes_asks_all[0][1]) if yes_asks_all else 0
        top_no_ask_qty = _num_contracts(no_asks_all[0][1]) if no_asks_all else 0
        yes_ask_depth = sum((p * q for p, q in yes_asks), Decimal("0.00")).quantize(
            Decimal("0.01")
        )
        no_ask_depth = sum((p * q for p, q in no_asks), Decimal("0.00")).quantize(
            Decimal("0.01")
        )

        result = {
            "ticker": ticker,
            "yes_bids": self._format_depth_levels(yes_bids_all[:lim]),
            "yes_asks": self._format_depth_levels(yes_asks),
            "no_bids": self._format_depth_levels(no_bids_all[:lim]),
            "no_asks": self._format_depth_levels(no_asks),
            "yes_asks_all": yes_asks_all,
            "no_asks_all": no_asks_all,
            "top_yes_ask_contracts": top_yes_ask_qty,
            "top_no_ask_contracts": top_no_ask_qty,
            "yes_ask_depth_dollars": f"{yes_ask_depth:.2f}",
            "no_ask_depth_dollars": f"{no_ask_depth:.2f}",
            "fetched_at": datetime.now(UTC).isoformat(),
        }
        with self._cache_lock:
            self._orderbook_cache[ticker] = (now, result)
        return result

    def get_resting_buy_exposure_dollars(self) -> Decimal:
        """Sum remaining dollar commitment of today's (UTC) resting buy orders on Kalshi."""
        if not self.configured:
            return Decimal("0.00")

        start_of_utc_day = utc_day_start()

        total = Decimal("0.00")
        cursor: str | None = None

        while True:
            params: dict[str, Any] = {"status": "resting", "limit": 200}
            if cursor:
                params["cursor"] = cursor
            data = self.request(
                "GET", "/portfolio/orders", params=params, max_429_retries=1
            )
            orders = data.get("orders") or []
            for o in orders:
                action = (o.get("action") or o.get("book_side") or "buy").lower()
                if action not in ("buy", "bid"):
                    continue

                created_raw = o.get("created_time") or o.get("created_at")
                if created_raw:
                    created_dt = parse_utc_dt(created_raw)
                    if created_dt is not None and created_dt < start_of_utc_day:
                        continue

                rem = Decimal(
                    str(
                        o.get("remaining_count_fp")
                        or o.get("remaining_count")
                        or o.get("count_fp")
                        or o.get("count")
                        or "0"
                    )
                )
                if rem <= Decimal(0):
                    continue

                price = _parse_order_price_dollars(o)
                total += (rem * price).quantize(Decimal("0.01"))

            cursor = data.get("cursor")
            if not cursor or not orders:
                break

        return total.quantize(Decimal("0.01"))

    def get_daily_spend_dollars(self, fail_closed: bool = True) -> Decimal:
        """Return today's committed buy spend (fills + resting buys) for the active mode."""
        if TRADING_MODE == "paper":
            return db.get_local_daily_spend("paper")

        local_spend = db.get_local_daily_spend("prod")
        try:
            api_fills = self.get_today_buy_spend_dollars()
            api_resting = self.get_resting_buy_exposure_dollars()
            return max(local_spend, (api_fills + api_resting).quantize(Decimal("0.01")))
        except Exception as exc:
            if fail_closed:
                raise RuntimeError(
                    f"Failed to verify daily spend with Kalshi (fail-closed): {exc}"
                ) from exc
            logger.warning("Daily spend API check failed (using local fallback): %s", exc)
            return local_spend

    def get_daily_spend_status(self) -> tuple[Decimal, bool]:
        """Return (spend_dollars, verified_with_exchange) for non-blocking KPI UI display."""
        if TRADING_MODE == "paper":
            return db.get_local_daily_spend("paper"), True
        if not self.configured:
            return db.get_local_daily_spend("prod"), False
        try:
            return self.get_daily_spend_dollars(fail_closed=True), True
        except Exception:
            return db.get_local_daily_spend("prod"), False

    def get_effective_daily_spend_cap(
        self,
        *,
        balance: dict[str, Any] | None = None,
        fail_closed: bool = False,
        now: datetime | None = None,
    ) -> Decimal:
        """Return effective daily spend cap: min(MAX_DAILY_SPEND_DOLLARS, % of start-of-day bankroll)."""
        dollar_cap = MAX_DAILY_SPEND_DOLLARS
        pct = float(MAX_DAILY_SPEND_PCT)
        if pct <= 0.0:
            return dollar_cap

        ref_now = parse_utc_dt(now) or datetime.now(UTC)
        base_key = f"daily_spend_base:{TRADING_MODE}:{ref_now.strftime('%Y-%m-%d')}"
        bankroll: Decimal | None = None

        saved_base = db.get_app_setting(base_key)
        if saved_base is not None and str(saved_base).strip():
            try:
                parsed_base = Decimal(str(saved_base)).quantize(Decimal("0.01"))
                if parsed_base >= Decimal("0.00"):
                    bankroll = parsed_base
            except Exception:
                bankroll = None

        if bankroll is None:
            bal = balance if balance is not None else self.get_balance()
            if bal.get("cash") in (None, "—"):
                if fail_closed:
                    raise RuntimeError(
                        "Balance unavailable to evaluate MAX_DAILY_SPEND_PCT (fail-closed)"
                    )
                return dollar_cap

            try:
                cash = Decimal(str(bal["cash"]))
                portfolio = (
                    Decimal(str(bal["portfolio"]))
                    if bal.get("portfolio") not in (None, "—")
                    else Decimal("0.00")
                )
            except Exception as exc:
                if fail_closed:
                    raise RuntimeError(
                        f"Invalid balance payload for MAX_DAILY_SPEND_PCT (fail-closed): {exc}"
                    ) from exc
                return dollar_cap

            if TRADING_MODE == "paper":
                resting_locked = db.get_paper_resting_buy_locked()
            else:
                try:
                    resting_locked = self.get_resting_buy_exposure_dollars()
                except Exception:
                    resting_locked = Decimal("0.00")

            bankroll = max(
                Decimal("0.00"), cash + portfolio + resting_locked
            ).quantize(Decimal("0.01"))
            try:
                db.set_app_setting(base_key, f"{bankroll:.2f}")
            except Exception:
                pass

        pct_cap = (bankroll * Decimal(str(pct)) / Decimal("100")).quantize(
            Decimal("0.01"), rounding=ROUND_DOWN
        )
        return min(dollar_cap, pct_cap)

    def _check_duplicate_ticker(self, ticker: str) -> str | None:
        if not PREVENT_DUPLICATE_TICKER:
            return None
        if TRADING_MODE == "paper":
            if db.has_active_paper_exposure(ticker):
                return f"Duplicate ticker blocked: active paper order or position already exists on {ticker}"
            return None

        orders_data = self.request(
            "GET",
            "/portfolio/orders",
            params={"ticker": ticker, "status": "resting", "limit": 50},
            max_429_retries=1,
        )
        for o in orders_data.get("orders", []):
            rem = Decimal(
                str(
                    o.get("remaining_count_fp")
                    or o.get("remaining_count")
                    or o.get("count_fp")
                    or o.get("count")
                    or "0"
                )
            )
            if rem > Decimal(0):
                return f"Duplicate ticker blocked: resting order already exists on {ticker}"

        pos_data = self.request(
            "GET",
            "/portfolio/positions",
            params={"ticker": ticker, "count_filter": "position"},
            max_429_retries=1,
        )
        for mp in pos_data.get("market_positions", []):
            raw_pos = Decimal(str(mp.get("position_fp") or mp.get("position") or "0"))
            if raw_pos != Decimal(0):
                return f"Duplicate ticker blocked: active position already exists on {ticker}"
        return None

    def _attach_quote(
        self,
        item: dict[str, Any],
        preloaded_quotes: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if preloaded_quotes is not None and item["ticker"] in preloaded_quotes:
            q = preloaded_quotes[item["ticker"]]
        else:
            from spread.stream import hydrate_quote

            q = hydrate_quote(item["ticker"])
        bid_cents = f"{round(q['bid'] * 100)}¢" if q["bid"] is not None else "—"
        ask_cents = f"{round(q['ask'] * 100)}¢" if q["ask"] is not None else "—"
        item["bid_cents"] = bid_cents
        item["ask_cents"] = ask_cents
        item["bid_dollars"] = q["bid"]
        item["ask_dollars"] = q["ask"]
        item["volume"] = q.get("volume")
        item["volume_24h"] = q.get("volume_24h")
        item["open_interest"] = q.get("open_interest")
        item["kalshi_url"] = build_kalshi_market_url(item["ticker"])

        edge_meta = db.get_edge_meta(item["ticker"])
        if edge_meta:
            item["market_label"] = edge_meta["team"]
            item["matchup"] = edge_meta["matchup"]
            item["commence_time"] = edge_meta.get("commence_time") or q.get("commence_time")
            if not item.get("sport") and edge_meta.get("sport"):
                item["sport"] = edge_meta["sport"]
        else:
            item["market_label"] = str(q.get("subtitle") or "")
            item["matchup"] = str(q.get("title") or "")
            item["commence_time"] = q.get("commence_time")
        return item

    def _attach_scalp_metrics(
        self,
        item: dict[str, Any],
        *,
        fair_prob: float | None,
        entry_price: Decimal,
        qty_dec: Decimal,
        entry_fee_override: Decimal | None,
        entry_fee_coeff: float,
        is_fractional: bool,
        resting_sell_qty: Decimal,
        resting_sell_price: str,
        parent_order_id: int | None = None,
    ) -> dict[str, Any]:
        side = str(item.get("side") or "YES").strip().upper()
        yes_bid = item.get("bid_dollars")
        yes_ask = item.get("ask_dollars")
        if side == "NO":
            side_bid = (
                round(1.0 - float(yes_ask), 4)
                if yes_ask is not None and 0.0 < float(yes_ask) < 1.0
                else None
            )
            side_ask = (
                round(1.0 - float(yes_bid), 4)
                if yes_bid is not None and 0.0 < float(yes_bid) < 1.0
                else None
            )
        else:
            side_bid = float(yes_bid) if yes_bid is not None else None
            side_ask = float(yes_ask) if yes_ask is not None else None

        use_subcent = bool(SUBCENT_FEES)
        scalp = compute_scalp_target(
            entry_price,
            qty_dec,
            fair_prob,
            side_bid,
            side_ask,
            min_profit_cents=SCALP_MIN_PROFIT_CENTS,
            fee_coeff=KALSHI_SPORTS_MAKER_FEE_COEFF,
            entry_fee_coeff=entry_fee_coeff,
            entry_fee_override=entry_fee_override,
            subcent=use_subcent,
        )
        available_exit = max(
            Decimal("0.00"), (qty_dec - resting_sell_qty).quantize(Decimal("0.01"))
        )
        item["parent_order_id"] = parent_order_id
        item["fair_prob_pct"] = (
            round(float(fair_prob) * 100.0, 1)
            if fair_prob is not None and 0.0 < float(fair_prob) < 1.0
            else None
        )
        item["scalp_price"] = scalp["target_price_str"]
        item["scalp_cents"] = scalp["target_cents"]
        item["scalp_profit_cents"] = scalp["profit_cents"]
        item["scalp_net_profit"] = scalp["net_profit_str"]
        item["scalp_net_positive"] = scalp["net_profit"] >= Decimal("0.00")
        item["scalp_roi_pct"] = scalp["roi_pct"]
        item["scalp_total_fee"] = scalp["total_fee_str"]
        item["scalp_exit_fee"] = scalp["exit_fee_str"]
        item["scalp_eligible"] = bool(
            scalp["eligible"] and available_exit > Decimal("0.00")
        )
        item["scalp_reason"] = (
            "Full position already listed for exit"
            if scalp["eligible"] and available_exit <= Decimal("0.00")
            else scalp["reason"]
        )
        item["resting_exit_qty"] = (
            format_contracts(resting_sell_qty)
            if resting_sell_qty > Decimal("0.00")
            else ""
        )
        item["resting_exit_price"] = (
            resting_sell_price if resting_sell_qty > Decimal("0.00") else ""
        )
        item["available_exit_contracts"] = format_contracts(available_exit)
        return item

    def list_active_positions(self) -> list[dict[str, Any]]:
        from spread.stream import hydrate_quotes_batch

        if TRADING_MODE == "paper":
            rows = db.get_paper_orders(("filled",), order_action="buy")
            resting_sells = db.get_paper_orders(("resting",), order_action="sell")
            resting_map: dict[tuple[str, str], dict[str, Any]] = {}
            for sr in resting_sells:
                key = (str(sr["kalshi_ticker"]), (sr["side"] or "yes").strip().upper())
                qty_s = Decimal(str(sr["contracts"] or 0)).quantize(Decimal("0.01"))
                entry = resting_map.setdefault(
                    key, {"qty": Decimal("0.00"), "price": str(sr["price_dollars"])}
                )
                entry["qty"] += qty_s

            hydrate_quotes_batch([r["kalshi_ticker"] for r in rows])
            positions = []
            for r in rows:
                outcome_side = (r["side"] or "yes").upper()
                qty_dec = Decimal(str(r["contracts"])).quantize(Decimal("0.01"))
                entry_price_dec = Decimal(str(r["price_dollars"])).quantize(Decimal("0.01"))
                fee_dec = Decimal(r["fee_dollars"] or "0.00")
                p = self._attach_quote(
                    {
                        "ticker": r["kalshi_ticker"],
                        "side": outcome_side,
                        "contracts": format_contracts(r["contracts"]),
                        "cost": r["cost_dollars"],
                        "avg_price": r["price_dollars"],
                        "sport": r["sport"] or "",
                        "strategy_group_id": (
                            r["strategy_group_id"]
                            if "strategy_group_id" in r.keys()
                            else None
                        ),
                    }
                )
                if not p.get("commence_time") and r["commence_time"]:
                    p["commence_time"] = r["commence_time"]
                if outcome_side == "YES" and p["bid_dollars"] is not None:
                    mark = Decimal(str(p["bid_dollars"]))
                elif outcome_side == "NO" and p["ask_dollars"] is not None:
                    mark = Decimal("1.00") - Decimal(str(p["ask_dollars"]))
                else:
                    mark = entry_price_dec
                val = (mark * qty_dec).quantize(Decimal("0.01"))
                pnl = (val - Decimal(r["cost_dollars"]) - fee_dec).quantize(
                    Decimal("0.01")
                )
                p["value"] = f"{val:.2f}"
                p["pnl"] = f"{pnl:+.2f}"
                p["pnl_positive"] = pnl >= Decimal("0.00")
                p["suggested_exit"] = f"{max(Decimal('0.01'), min(Decimal('0.99'), mark)):.2f}"

                sell_info = resting_map.get((str(r["kalshi_ticker"]), outcome_side), {})
                snap_frac = bool(db.get_kalshi_quote(r["kalshi_ticker"]).get("fractional_enabled"))
                is_maker_entry = str(r["order_style"] or "maker").lower() == "maker"
                entry_coeff = (
                    KALSHI_SPORTS_MAKER_FEE_COEFF
                    if is_maker_entry
                    else KALSHI_TAKER_FEE_COEFF
                )
                self._attach_scalp_metrics(
                    p,
                    fair_prob=float(r["fair_prob_at_bet"])
                    if r["fair_prob_at_bet"] is not None
                    else None,
                    entry_price=entry_price_dec,
                    qty_dec=qty_dec,
                    entry_fee_override=fee_dec,
                    entry_fee_coeff=entry_coeff,
                    is_fractional=snap_frac,
                    resting_sell_qty=sell_info.get("qty", Decimal("0.00")),
                    resting_sell_price=str(sell_info.get("price") or ""),
                    parent_order_id=int(r["id"]),
                )
                positions.append(p)
            return positions

        if not self.configured:
            return []

        raw_positions: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {"count_filter": "position", "limit": 200}
            if cursor:
                params["cursor"] = cursor
            data = self.request(
                "GET",
                "/portfolio/positions",
                params=params,
                max_429_retries=1,
            )
            batch = data.get("market_positions", [])
            raw_positions.extend(batch)
            cursor = data.get("cursor")
            if not cursor or not batch:
                break

        hydrate_quotes_batch(
            [str(mp.get("ticker", "")) for mp in raw_positions if mp.get("ticker")]
        )
        resting_prod_sells = db.get_prod_orders(("open",), order_action="sell")
        resting_prod_map: dict[tuple[str, str], dict[str, Any]] = {}
        for sr in resting_prod_sells:
            key = (str(sr["kalshi_ticker"]), (sr["side"] or "yes").strip().upper())
            qty_s = Decimal(str(sr["contracts"] or 0)).quantize(Decimal("0.01"))
            entry = resting_prod_map.setdefault(
                key, {"qty": Decimal("0.00"), "price": str(sr["price_dollars"])}
            )
            entry["qty"] += qty_s

        positions = []
        for mp in raw_positions:
            raw_pos = Decimal(str(mp.get("position_fp") or mp.get("position") or "0"))
            if raw_pos == Decimal(0):
                continue

            ticker = str(mp.get("ticker", ""))
            side = "YES" if raw_pos > 0 else "NO"
            qty = abs(raw_pos).quantize(Decimal("0.01"))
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
                    "ticker": ticker,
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

            buy_row = db.get_active_buy_order_for_ticker("prod", ticker, side)
            edge_row = db.get_edge(ticker, side=side) if buy_row is None else None
            fair_prob: float | None = None
            entry_fee_override: Decimal | None = None
            entry_coeff = KALSHI_SPORTS_MAKER_FEE_COEFF
            parent_id: int | None = None
            if buy_row is not None:
                parent_id = int(buy_row["id"])
                fair_prob = float(buy_row["fair_prob_at_bet"])
                if "strategy_group_id" in buy_row.keys() and buy_row["strategy_group_id"]:
                    p["strategy_group_id"] = buy_row["strategy_group_id"]
                if not p.get("commence_time") and buy_row["commence_time"]:
                    p["commence_time"] = buy_row["commence_time"]
                if buy_row["sport"]:
                    p["sport"] = buy_row["sport"]
                entry_coeff = (
                    KALSHI_SPORTS_MAKER_FEE_COEFF
                    if str(buy_row["order_style"] or "maker").lower() == "maker"
                    else KALSHI_TAKER_FEE_COEFF
                )
                row_qty = Decimal(str(buy_row["contracts"] or 0)).quantize(Decimal("0.01"))
                if row_qty == qty and buy_row["fee_dollars"] is not None:
                    entry_fee_override = Decimal(str(buy_row["fee_dollars"]))
            elif edge_row is not None:
                fair_prob = float(edge_row["fair_prob"])

            sell_info = resting_prod_map.get((ticker, side), {})
            snap_frac = bool(db.get_kalshi_quote(ticker).get("fractional_enabled"))
            self._attach_scalp_metrics(
                p,
                fair_prob=fair_prob,
                entry_price=avg_price,
                qty_dec=qty,
                entry_fee_override=entry_fee_override,
                entry_fee_coeff=entry_coeff,
                is_fractional=snap_frac,
                resting_sell_qty=sell_info.get("qty", Decimal("0.00")),
                resting_sell_price=str(sell_info.get("price") or ""),
                parent_order_id=parent_id,
            )
            positions.append(p)

        return positions

    def close_position(
        self,
        ticker: str,
        side: str,
        contracts: float,
        exit_price_dollars: float,
        *,
        post_only: bool = False,
        parent_order_id: int | None = None,
        strategy_name: str = "",
        live_quote_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        norm_side = side.strip().upper()
        if norm_side not in ("YES", "NO"):
            return {"ok": False, "error": f"Unsupported contract side: {side!r}"}

        exit_price = Decimal(f"{exit_price_dollars:.2f}")
        qty_dec = Decimal(str(contracts))
        if exit_price <= Decimal("0.00") or exit_price >= Decimal("1.00"):
            return {"ok": False, "error": "Exit price must be between $0.01 and $0.99"}
        if qty_dec <= Decimal(0):
            return {"ok": False, "error": "Contracts must be greater than 0"}

        qty_quant = qty_dec.quantize(Decimal("0.01"))
        if qty_quant < Decimal("0.01") or qty_dec != qty_quant:
            return {
                "ok": False,
                "error": "Contracts must be at least 0.01 (max 2 decimals)",
            }

        if post_only:
            try:
                live_quote = (
                    live_quote_override
                    if live_quote_override is not None
                    else self.get_live_market_quote(ticker)
                )
            except Exception as exc:
                return {
                    "ok": False,
                    "error": f"Live quote unavailable for {ticker} (fail-closed): {exc}",
                }

            if norm_side == "YES":
                side_bid_raw = live_quote.get("bid")
            else:
                side_bid_raw = live_quote.get("no_bid")
                if side_bid_raw is None and live_quote.get("ask") is not None:
                    yes_ask_val = float(live_quote["ask"])
                    if 0.0 < yes_ask_val < 1.0:
                        side_bid_raw = round(1.0 - yes_ask_val, 4)

            if side_bid_raw is not None and 0.01 <= float(side_bid_raw) <= 0.99:
                live_bid = Decimal(f"{float(side_bid_raw):.2f}")
                if exit_price <= live_bid:
                    return {
                        "ok": False,
                        "error": (
                            f"Post-only {norm_side} exit ${exit_price} would cross live "
                            f"{norm_side} bid ${live_bid}; raise exit price above ${live_bid}"
                        ),
                    }

        use_subcent = bool(SUBCENT_FEES)
        fee_coeff = (
            KALSHI_SPORTS_MAKER_FEE_COEFF if post_only else KALSHI_TAKER_FEE_COEFF
        )
        exit_fee = exact_kalshi_fee_dollars(
            exit_price, qty_quant, coeff=fee_coeff, subcent=use_subcent
        )
        exit_fee_str = format_fee_dollars(exit_fee)

        if TRADING_MODE == "paper":
            with self._order_lock:
                total_filled = db.get_filled_buy_contracts("paper", ticker, norm_side)
                resting_sells = db.get_resting_sell_contracts("paper", ticker, norm_side)
                available = (total_filled - resting_sells).quantize(Decimal("0.01"))
                if total_filled <= Decimal("0.00"):
                    return {
                        "ok": False,
                        "error": f"No filled paper {norm_side} position found for {ticker}",
                    }
                if qty_quant > available:
                    return {
                        "ok": False,
                        "error": (
                            f"Requested close qty {format_contracts(qty_quant)} exceeds "
                            f"available unencumbered {norm_side} position ({format_contracts(available)})"
                        ),
                    }

                if post_only:
                    parent_row = db.get_active_buy_order_for_ticker(
                        "paper", ticker, norm_side
                    )
                    eff_parent_id = (
                        parent_order_id
                        if parent_order_id is not None
                        else (int(parent_row["id"]) if parent_row is not None else None)
                    )
                    proceeds = (exit_price * qty_quant).quantize(Decimal("0.01"))
                    fair_val = (
                        float(parent_row["fair_prob_at_bet"])
                        if parent_row is not None
                        else float(exit_price)
                    )
                    sell_id = db.record_paper_order(
                        ticker=ticker,
                        strategy=strategy_name or "maker_scalp",
                        order_style="maker",
                        side=norm_side.lower(),
                        price=f"{exit_price:.2f}",
                        contracts=qty_quant,
                        cost=f"{proceeds:.2f}",
                        fair_prob=fair_val,
                        status="resting",
                        fee_dollars=exit_fee_str,
                        sport=str(parent_row["sport"]) if parent_row is not None else "",
                        market_type=(
                            str(parent_row["market_type"])
                            if parent_row is not None
                            else ""
                        ),
                        matchup=str(parent_row["matchup"]) if parent_row is not None else "",
                        commence_time=(
                            parent_row["commence_time"]
                            if parent_row is not None
                            else None
                        ),
                        team=str(parent_row["team"]) if parent_row is not None else "",
                        book_source=(
                            str(parent_row["book_source"])
                            if parent_row is not None
                            else ""
                        ),
                        expected_ev_dollars="0.00",
                        net_edge=0.0,
                        order_action="sell",
                        parent_order_id=eff_parent_id,
                        post_only=True,
                    )
                    return {
                        "ok": True,
                        "mode": "paper",
                        "ticker": ticker,
                        "side": norm_side,
                        "contracts": format_contracts(qty_quant),
                        "price": f"{exit_price:.2f}",
                        "fee": exit_fee_str,
                        "post_only": True,
                        "status": "resting",
                        "order_id": f"PAPER-EXIT-{sell_id}",
                        "paper_order_id": sell_id,
                    }

                try:
                    pnl = db.close_paper_position(
                        ticker,
                        exit_price,
                        contracts=qty_quant,
                        exit_fee=exit_fee,
                        side=norm_side,
                    )
                except ValueError as exc:
                    return {"ok": False, "error": str(exc)}
                return {
                    "ok": True,
                    "mode": "paper",
                    "ticker": ticker,
                    "side": norm_side,
                    "contracts": format_contracts(qty_quant),
                    "price": f"{exit_price:.2f}",
                    "fee": exit_fee_str,
                    "post_only": False,
                    "status": "closed",
                    "order_id": f"PAPER-CLOSE ({pnl:+.2f})",
                }

        if norm_side == "NO":
            book_side = "bid"
            book_price = (Decimal("1.00") - exit_price).quantize(Decimal("0.01"))
            required_dollars = (book_price * qty_quant).quantize(Decimal("0.01"))
        else:
            book_side = "ask"
            book_price = exit_price
            required_dollars = Decimal("0.00")

        payload: dict[str, Any] = {
            "ticker": ticker,
            "side": book_side,
            "count": f"{qty_quant:.2f}",
            "price": f"{book_price:.4f}",
            "time_in_force": "good_till_canceled",
            "self_trade_prevention_type": "taker_at_cross",
            "client_order_id": str(uuid.uuid4()),
        }
        if post_only:
            payload["post_only"] = True

        try:
            res = self._post_order_with_shard_retry(ticker, payload, required_dollars)
        except RuntimeError as exc:
            return {"ok": False, "error": str(exc)}
        order_id = res.get("order_id") or res.get("order", {}).get("order_id")

        parent_row = db.get_active_buy_order_for_ticker("prod", ticker, norm_side)
        eff_parent_id = (
            parent_order_id
            if parent_order_id is not None
            else (int(parent_row["id"]) if parent_row is not None else None)
        )
        proceeds = (exit_price * qty_quant).quantize(Decimal("0.01"))
        fair_val = (
            float(parent_row["fair_prob_at_bet"])
            if parent_row is not None
            else float(exit_price)
        )
        db.record_order(
            ticker=ticker,
            env="prod",
            side=norm_side.lower(),
            price=f"{exit_price:.2f}",
            contracts=qty_quant,
            cost=f"{proceeds:.2f}",
            fair_prob=fair_val,
            order_id=order_id,
            strategy=strategy_name or ("maker_scalp" if post_only else "manual_exit"),
            order_style="maker" if post_only else "taker",
            fee_dollars=exit_fee_str,
            sport=str(parent_row["sport"]) if parent_row is not None else "",
            market_type=str(parent_row["market_type"]) if parent_row is not None else "",
            matchup=str(parent_row["matchup"]) if parent_row is not None else "",
            commence_time=parent_row["commence_time"] if parent_row is not None else None,
            team=str(parent_row["team"]) if parent_row is not None else "",
            book_source=str(parent_row["book_source"]) if parent_row is not None else "",
            net_edge=0.0,
            expected_ev_dollars="0.00",
            order_action="sell",
            parent_order_id=eff_parent_id,
            post_only=post_only,
        )
        return {
            "ok": True,
            "mode": "prod",
            "ticker": ticker,
            "side": norm_side,
            "contracts": f"{qty_quant:g}",
            "price": f"{exit_price:.2f}",
            "fee": exit_fee_str,
            "post_only": post_only,
            "order_id": order_id,
        }

    def list_resting_orders(self) -> list[dict[str, Any]]:
        from spread.stream import hydrate_quotes_batch

        if TRADING_MODE == "paper":
            rows = db.get_paper_orders(("resting",))
            hydrate_quotes_batch([r["kalshi_ticker"] for r in rows])
            results = []
            for r in rows:
                row_keys = set(r.keys())
                outcome_side = (r["side"] or "yes").upper()
                norm_action = (
                    str((r["order_action"] if "order_action" in row_keys else "buy") or "buy")
                    .strip()
                    .upper()
                )
                book_side = (
                    "bid"
                    if (norm_action == "BUY" and outcome_side == "YES")
                    or (norm_action == "SELL" and outcome_side == "NO")
                    else "ask"
                )
                results.append(
                    self._attach_quote(
                        {
                            "id": str(r["id"]),
                            "ticker": r["kalshi_ticker"],
                            "action": norm_action,
                            "outcome_side": outcome_side,
                            "book_side": book_side,
                            "price": r["price_dollars"],
                            "contracts": format_contracts(r["contracts"]),
                            "cost": r["cost_dollars"],
                            "status": r["status"],
                            "strategy": r["strategy"],
                            "post_only": bool(r["post_only"])
                            if "post_only" in row_keys
                            else False,
                            "client_order_id": "",
                        }
                    )
                )
            return results
        if not self.configured:
            return []

        raw_orders: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {"status": "resting", "limit": 200}
            if cursor:
                params["cursor"] = cursor
            data = self.request(
                "GET", "/portfolio/orders", params=params, max_429_retries=1
            )
            batch = data.get("orders", [])
            raw_orders.extend(batch)
            cursor = data.get("cursor")
            if not cursor or not batch:
                break

        hydrate_quotes_batch(
            [str(o.get("ticker", "")) for o in raw_orders if o.get("ticker")]
        )
        orders = []
        for o in raw_orders:
            price_dec = _parse_order_price_dollars(o).quantize(Decimal("0.01"))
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
            outcome_side = (o.get("side") or "yes").upper()
            book_side = (
                "bid"
                if (action == "BUY" and outcome_side == "YES")
                or (action == "SELL" and outcome_side == "NO")
                else "ask"
            )
            contracts_str = f"{rem_dec:f}".rstrip("0").rstrip(".") or "0"
            orders.append(
                self._attach_quote(
                    {
                        "id": o.get("order_id", ""),
                        "ticker": o.get("ticker", ""),
                        "action": action,
                        "outcome_side": outcome_side,
                        "book_side": book_side,
                        "price": f"{price_dec:.2f}",
                        "contracts": contracts_str,
                        "cost": f"{cost_dec:.2f}",
                        "status": o.get("status", "resting"),
                        "post_only": bool(o.get("post_only", False)),
                        "client_order_id": o.get("client_order_id", ""),
                    }
                )
            )
        return orders

    def _get_existing_order_cost(self, order_id: str) -> Decimal:
        """Determine remaining dollar cost of an existing prod order before amend."""
        try:
            data = self.request(
                "GET", f"/portfolio/orders/{order_id}", max_429_retries=1
            )
            o = data.get("order", data)
            rem = Decimal(
                str(
                    o.get("remaining_count_fp")
                    or o.get("remaining_count")
                    or o.get("count_fp")
                    or o.get("count")
                    or "0"
                )
            )
            if rem > Decimal(0):
                price = _parse_order_price_dollars(o)
                return (rem * price).quantize(Decimal("0.01"))
        except Exception:
            pass

        local_row = db.get_order_by_kalshi_id(order_id)
        if local_row is not None and local_row["cost_dollars"] is not None:
            return Decimal(local_row["cost_dollars"]).quantize(Decimal("0.01"))
        return Decimal("0.00")

    def get_order_status(self, order_id: str) -> dict[str, Any] | None:
        """Fetch current status, fill counts, and fees for a Kalshi order, or None on error."""
        if not self.configured or not order_id:
            return None
        try:
            data = self.request(
                "GET", f"/portfolio/orders/{order_id}", max_429_retries=1
            )
            o = data.get("order", data)
            status = str(o.get("status") or "").strip().lower()
            remaining_count = Decimal(
                str(o.get("remaining_count_fp") or o.get("remaining_count") or "0")
            ).quantize(Decimal("0.01"))
            total_count = Decimal(
                str(
                    o.get("initial_count_fp")
                    or o.get("count_fp")
                    or o.get("count")
                    or "0"
                )
            ).quantize(Decimal("0.01"))
            fill_raw = o.get("fill_count_fp")
            if fill_raw is None:
                fill_raw = o.get("fill_count")
            if fill_raw is not None:
                fill_count = Decimal(str(fill_raw)).quantize(Decimal("0.01"))
            elif status == "executed":
                fill_count = max(Decimal("0.00"), total_count - remaining_count)
            else:
                fill_count = Decimal("0.00")

            fee_total_dec = Decimal("0.00")
            has_fee = False
            for d_key, c_key in (
                ("taker_fees_dollars", "taker_fees"),
                ("maker_fees_dollars", "maker_fees"),
            ):
                if o.get(d_key) is not None:
                    fee_total_dec += Decimal(str(o[d_key]))
                    has_fee = True
                elif o.get(c_key) is not None:
                    fee_total_dec += Decimal(str(o[c_key])) / Decimal(100)
                    has_fee = True
            actual_fee_str = format_fee_dollars(fee_total_dec) if has_fee else None

            return {
                "status": status,
                "fill_count": (
                    int(fill_count)
                    if fill_count == fill_count.to_integral_value()
                    else float(fill_count)
                ),
                "remaining_count": (
                    int(remaining_count)
                    if remaining_count == remaining_count.to_integral_value()
                    else float(remaining_count)
                ),
                "fee_dollars": actual_fee_str,
            }
        except Exception as exc:
            logger.warning("Failed to fetch Kalshi order status for %s: %s", order_id, exc)
            return None

    @staticmethod
    def _amended_entry_metrics(
        fair_prob: float,
        strategy_name: str,
        order_style: str,
        price: Decimal,
        contracts: Decimal,
        *,
        subcent: bool = False,
    ) -> tuple[str, float | None, str]:
        strat = STRATEGIES.get(strategy_name, STRATEGIES["taker_3pct"])
        is_maker = order_style == "maker" or (not order_style and strat.prefer_maker)
        fee_coeff = strat.maker_fee_rate if is_maker else strat.taker_fee_coeff
        fee_total = exact_kalshi_fee_dollars(
            price, contracts, coeff=fee_coeff, subcent=subcent
        )
        eff_fee = (float(fee_total) / float(contracts)) if contracts > 0 else 0.0
        net_edge = (
            round(float(fair_prob) - float(price) - eff_fee, 6)
            if contracts > 0
            else None
        )
        expected_ev = (
            contracts * (Decimal(str(fair_prob)) - price) - fee_total
        ).quantize(Decimal("0.01"))
        return format_fee_dollars(fee_total), net_edge, f"{expected_ev:.2f}"

    def amend_order(
        self,
        order_id: str,
        ticker: str,
        new_price_dollars: float,
        new_contracts: float,
        side: str = "bid",
        client_order_id: str = "",
        outcome_side: str = "YES",
        action: str = "BUY",
    ) -> dict[str, Any]:
        price = Decimal(f"{new_price_dollars:.2f}")
        contracts_dec = Decimal(str(new_contracts))
        if price <= Decimal("0.00") or price >= Decimal("1.00"):
            return {"ok": False, "error": "Price must be between $0.01 and $0.99"}
        contracts_quant = contracts_dec.quantize(Decimal("0.01"))
        if contracts_quant < Decimal("0.01") or contracts_dec != contracts_quant:
            return {
                "ok": False,
                "error": "Contracts must be at least 0.01 (max 2 decimals)",
            }

        norm_outcome = outcome_side.strip().upper() or "YES"
        norm_action = action.strip().upper()
        if not norm_action:
            norm_action = "SELL" if (side == "ask" and norm_outcome == "YES") else "BUY"
        is_buy = norm_action == "BUY"

        cost = (price * contracts_quant).quantize(Decimal("0.01"))
        if is_buy and cost > MAX_ORDER_DOLLARS:
            return {
                "ok": False,
                "error": f"Amended buy order ${cost} exceeds ${MAX_ORDER_DOLLARS} cap",
            }

        is_frac_qty = contracts_quant != contracts_quant.to_integral_value()
        use_subcent = bool(SUBCENT_FEES)
        contracts_out: int | float = (
            int(contracts_quant) if not is_frac_qty else float(contracts_quant)
        )

        with self._order_lock:
            if TRADING_MODE == "paper":
                try:
                    paper_order_id = int(order_id)
                except ValueError:
                    return {"ok": False, "error": "Invalid paper order ID"}

                existing = db.get_paper_order(paper_order_id)
                if not existing:
                    return {"ok": False, "error": "Paper order not found"}
                existing_keys = set(existing.keys())
                is_sell_paper = (
                    str(
                        (existing["order_action"] if "order_action" in existing_keys else "buy")
                        or "buy"
                    )
                    .strip()
                    .lower()
                    == "sell"
                )
                if is_sell_paper:
                    sell_side = str(existing["side"] or "yes").strip().upper()
                    filled_qty = db.get_filled_buy_contracts("paper", ticker, sell_side)
                    other_sells = db.get_resting_sell_contracts(
                        "paper", ticker, sell_side, exclude_order_id=paper_order_id
                    )
                    available = (filled_qty - other_sells).quantize(Decimal("0.01"))
                    if contracts_quant > available:
                        return {
                            "ok": False,
                            "error": (
                                f"Amended sell qty {format_contracts(contracts_quant)} exceeds "
                                f"available {sell_side} position ({format_contracts(available)})"
                            ),
                        }
                    is_post_only_sell = (
                        bool(existing["post_only"])
                        if "post_only" in existing_keys
                        else True
                    )
                    sell_coeff = (
                        KALSHI_SPORTS_MAKER_FEE_COEFF
                        if is_post_only_sell
                        else KALSHI_TAKER_FEE_COEFF
                    )
                    new_fee = format_fee_dollars(
                        exact_kalshi_fee_dollars(
                            price, contracts_quant, coeff=sell_coeff, subcent=use_subcent
                        )
                    )
                    db.amend_paper_order(
                        paper_order_id,
                        f"{price:.2f}",
                        contracts_quant,
                        f"{cost:.2f}",
                        fee_dollars=new_fee,
                        net_edge=0.0,
                        expected_ev_dollars="0.00",
                    )
                else:
                    old_cost = Decimal(existing["cost_dollars"])
                    extra_cost = max(Decimal("0.00"), cost - old_cost)
                    spent = db.get_local_daily_spend("paper")
                    daily_cap = self.get_effective_daily_spend_cap(fail_closed=True)
                    if spent + extra_cost > daily_cap:
                        return {
                            "ok": False,
                            "error": f"Daily spend exceeds ${daily_cap} cap",
                        }
                    cash = db.get_paper_cash()
                    if cash - extra_cost < MIN_CASH_RESERVE_DOLLARS:
                        return {
                            "ok": False,
                            "error": f"Cash would drop below ${MIN_CASH_RESERVE_DOLLARS} reserve",
                        }

                    new_fee, new_net_edge, new_ev = self._amended_entry_metrics(
                        float(existing["fair_prob_at_bet"]),
                        str(existing["strategy"] or "maker_1c_2pct"),
                        str(existing["order_style"] or "maker"),
                        price,
                        contracts_quant,
                        subcent=use_subcent,
                    )
                    db.amend_paper_order(
                        paper_order_id,
                        f"{price:.2f}",
                        contracts_quant,
                        f"{cost:.2f}",
                        fee_dollars=new_fee,
                        net_edge=new_net_edge,
                        expected_ev_dollars=new_ev,
                    )
                return {
                    "ok": True,
                    "order_id": order_id,
                    "price": f"{price:.2f}",
                    "contracts": contracts_out,
                }

            if is_buy:
                old_cost = self._get_existing_order_cost(order_id)
                extra_cost = max(Decimal("0.00"), cost - old_cost)
                if extra_cost > Decimal("0.00"):
                    try:
                        spent = self.get_daily_spend_dollars(fail_closed=True)
                    except RuntimeError as exc:
                        return {"ok": False, "error": str(exc)}
                    if spent + extra_cost > MAX_DAILY_SPEND_DOLLARS:
                        return {
                            "ok": False,
                            "error": f"Daily spend ${spent + extra_cost} exceeds ${MAX_DAILY_SPEND_DOLLARS} cap",
                        }
                    self.invalidate_balance_cache()
                    bal = self.get_balance()
                    if bal["configured"] == "false":
                        return {
                            "ok": False,
                            "error": "Kalshi API keys not set in .env",
                        }
                    if bal["cash"] == "—":
                        return {
                            "ok": False,
                            "error": "Balance unavailable from Kalshi (fail-closed); retry shortly",
                        }
                    if MAX_DAILY_SPEND_PCT > 0.0:
                        try:
                            daily_cap = self.get_effective_daily_spend_cap(
                                balance=bal, fail_closed=True
                            )
                        except RuntimeError as exc:
                            return {"ok": False, "error": str(exc)}
                        if spent + extra_cost > daily_cap:
                            return {
                                "ok": False,
                                "error": f"Daily spend ${spent + extra_cost} exceeds ${daily_cap} cap",
                            }
                    cash = Decimal(bal["cash"])
                    if cash - extra_cost < MIN_CASH_RESERVE_DOLLARS:
                        return {
                            "ok": False,
                            "error": f"Cash ${cash} (after +${extra_cost}) would drop below ${MIN_CASH_RESERVE_DOLLARS} reserve",
                        }
                    try:
                        self._ensure_shard_funded(ticker, extra_cost)
                    except RuntimeError as exc:
                        return {"ok": False, "error": str(exc)}

            if norm_outcome == "NO":
                book_side = "ask" if is_buy else "bid"
                book_price = (Decimal("1.00") - price).quantize(Decimal("0.01"))
            else:
                book_side = side
                book_price = price

            body: dict[str, Any] = {
                "ticker": ticker,
                "side": book_side,
                "price": f"{book_price:.4f}",
                "count": f"{contracts_quant:.2f}",
            }
            if client_order_id:
                body["client_order_id"] = client_order_id
                body["updated_client_order_id"] = str(uuid.uuid4())

            try:
                self.request(
                    "POST",
                    f"/portfolio/events/orders/{order_id}/amend",
                    json_body=body,
                    max_429_retries=1,
                )
                self.invalidate_balance_cache()
            except RuntimeError as exc:
                if "insufficient_shard_balance" not in str(exc):
                    return {"ok": False, "error": str(exc)}
                self._shard_cache.pop(ticker, None)
                try:
                    self._ensure_shard_funded(ticker, cost, force_full_transfer=True)
                    if client_order_id:
                        body["updated_client_order_id"] = str(uuid.uuid4())
                    self.request(
                        "POST",
                        f"/portfolio/events/orders/{order_id}/amend",
                        json_body=body,
                        max_429_retries=1,
                    )
                except RuntimeError as retry_exc:
                    return {"ok": False, "error": str(retry_exc)}
                self.invalidate_balance_cache()

            prod_fee: str | None = None
            prod_net_edge: float | None = None
            prod_ev: str | None = None
            local_row = db.get_order_by_kalshi_id(order_id)
            if local_row is not None:
                local_keys = set(local_row.keys())
                local_action = (
                    str((local_row["order_action"] if "order_action" in local_keys else "buy") or "buy")
                    .strip()
                    .lower()
                )
                if local_action == "sell":
                    is_post_only_sell = (
                        bool(local_row["post_only"])
                        if "post_only" in local_keys
                        else True
                    )
                    sell_coeff = (
                        KALSHI_SPORTS_MAKER_FEE_COEFF
                        if is_post_only_sell
                        else KALSHI_TAKER_FEE_COEFF
                    )
                    prod_fee = format_fee_dollars(
                        exact_kalshi_fee_dollars(
                            price, contracts_quant, coeff=sell_coeff, subcent=use_subcent
                        )
                    )
                elif local_row["fair_prob_at_bet"] is not None:
                    prod_fee, prod_net_edge, prod_ev = self._amended_entry_metrics(
                        float(local_row["fair_prob_at_bet"]),
                        str(local_row["strategy"] or "taker_3pct"),
                        str(local_row["order_style"] or "taker"),
                        price,
                        contracts_quant,
                        subcent=use_subcent,
                    )

            db.update_order_amended(
                order_id,
                f"{price:.2f}",
                contracts_quant,
                f"{cost:.2f}",
                fee_dollars=prod_fee,
                net_edge=prod_net_edge,
                expected_ev_dollars=prod_ev,
            )
            return {
                "ok": True,
                "order_id": order_id,
                "price": f"{price:.2f}",
                "contracts": format_contracts(contracts_quant),
            }

    def cancel_order(self, order_id: str, ticker: str) -> dict[str, Any]:
        if TRADING_MODE == "paper":
            try:
                paper_order_id = int(order_id)
            except ValueError:
                return {"ok": False, "error": "Invalid paper order ID"}
            existing = db.get_paper_order(paper_order_id)
            db.cancel_paper_order(paper_order_id)
            existing_action = (
                str((existing["order_action"] if "order_action" in existing.keys() else "buy") or "buy")
                .strip()
                .lower()
                if existing is not None
                else "buy"
            )
            if existing_action != "sell":
                db.set_edge_status(ticker, "open")
            return {"ok": True, "order_id": order_id}

        existing = db.get_order_by_kalshi_id(order_id)
        try:
            self.request(
                "DELETE",
                f"/portfolio/events/orders/{order_id}",
                params={"market_ticker": ticker},
                max_429_retries=1,
            )
        except RuntimeError as exc:
            return {"ok": False, "error": str(exc)}
        self.invalidate_balance_cache()
        db.mark_order_canceled(order_id)
        existing_action = (
            str((existing["order_action"] if "order_action" in existing.keys() else "buy") or "buy")
            .strip()
            .lower()
            if existing is not None
            else "buy"
        )
        if existing_action != "sell":
            db.set_edge_status(ticker, "open")
        return {"ok": True, "order_id": order_id}

    def maybe_submit_auto_scalp(
        self,
        mode: str,
        *,
        paper_order_id: int | None = None,
        prod_order_id: str | None = None,
        live_quote_override: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Submit a post-only take-profit sell when a sharp-anchored buy fills and AUTO_SCALP_ENABLED."""
        if not AUTO_SCALP_ENABLED:
            return None

        if mode == "paper":
            if paper_order_id is None:
                return None
            row = db.get_paper_order(paper_order_id)
        else:
            if not prod_order_id:
                return None
            row = db.get_order_by_kalshi_id(prod_order_id)
        if row is None:
            return None

        row_keys = set(row.keys())
        order_action = str(
            (row["order_action"] if "order_action" in row_keys else "buy") or "buy"
        ).strip().lower()
        if order_action != "buy":
            return None
        if str(row["strategy"] or "").strip() == db.MM_STRATEGY_NAME:
            return None

        book_source = str((row["book_source"] if "book_source" in row_keys else "") or "")
        if not is_sharp_book_source(book_source):
            return None

        fair_prob = float(row["fair_prob_at_bet"])
        if not (0.0 < fair_prob < 1.0):
            return None
        entry_price = Decimal(str(row["price_dollars"])).quantize(Decimal("0.01"))
        qty = Decimal(str(row["contracts"])).quantize(Decimal("0.01"))
        if qty < Decimal("0.01") or Decimal(f"{fair_prob:.4f}") <= entry_price:
            return None

        ticker = str(row["kalshi_ticker"])
        side = str(row["side"] or "yes").strip().upper()
        ref_now = now or datetime.now(UTC)
        if SCALP_CANCEL_BEFORE_START_MINS > 0:
            commence_raw = row["commence_time"]
            if not commence_raw:
                edge_row = db.get_edge(ticker, side=side)
                commence_raw = edge_row["commence_time"] if edge_row is not None else None
            if commence_raw:
                try:
                    commence_dt = datetime.fromisoformat(
                        str(commence_raw).replace("Z", "+00:00")
                    )
                    if commence_dt.tzinfo is None:
                        commence_dt = commence_dt.replace(tzinfo=UTC)
                    if commence_dt <= ref_now + timedelta(
                        minutes=SCALP_CANCEL_BEFORE_START_MINS
                    ):
                        return None
                except ValueError:
                    pass

        if db.get_resting_sell_contracts(mode, ticker, side) > Decimal("0.00"):
            return None

        quote = live_quote_override
        if quote is None:
            try:
                quote = self.get_live_market_quote(ticker)
            except Exception as exc:
                logger.warning(
                    "Auto-scalp skipped for %s (%s): live quote unavailable (%s)",
                    ticker,
                    side,
                    exc,
                )
                return None

        if side == "YES":
            side_bid = quote.get("bid")
            side_ask = quote.get("ask")
        else:
            side_bid = quote.get("no_bid")
            if side_bid is None and quote.get("ask") is not None:
                ask_val = float(quote["ask"])
                if 0.0 < ask_val < 1.0:
                    side_bid = round(1.0 - ask_val, 4)
            side_ask = quote.get("no_ask")
            if side_ask is None and quote.get("bid") is not None:
                bid_val = float(quote["bid"])
                if 0.0 < bid_val < 1.0:
                    side_ask = round(1.0 - bid_val, 4)

        use_subcent = bool(SUBCENT_FEES)
        entry_fee_override = Decimal(str(row["fee_dollars"] or "0.00"))
        is_maker_entry = str(row["order_style"] or "maker").lower() == "maker"
        entry_coeff = (
            KALSHI_SPORTS_MAKER_FEE_COEFF
            if is_maker_entry
            else KALSHI_TAKER_FEE_COEFF
        )

        scalp = compute_scalp_target(
            entry_price,
            qty,
            fair_prob,
            side_bid,
            side_ask,
            min_profit_cents=SCALP_MIN_PROFIT_CENTS,
            fee_coeff=KALSHI_SPORTS_MAKER_FEE_COEFF,
            entry_fee_coeff=entry_coeff,
            entry_fee_override=entry_fee_override,
            subcent=use_subcent,
        )
        if not scalp["eligible"]:
            return None

        res = self.close_position(
            ticker,
            side,
            float(qty),
            float(scalp["target_price"]),
            post_only=True,
            parent_order_id=int(row["id"]),
            strategy_name="auto_scalp",
            live_quote_override=quote,
        )
        if not res.get("ok"):
            try:
                from spread.alerts import alert_manager

                err_msg = str(res.get("error", "unknown error"))
                alert_manager.notify_safety_event(
                    "auto_scalp_error",
                    f"[{mode.upper()}] Auto-Scalp Failed: {side} {ticker}",
                    f"Failed to submit post-only take-profit sell on {ticker}: {err_msg}",
                    priority="high",
                    dedup_key=f"safety:auto_scalp_err:{mode.lower()}:{ticker}:{side}",
                    cooldown_minutes=15,
                    metadata={
                        "mode": mode.lower(),
                        "ticker": ticker,
                        "side": side,
                        "error": err_msg,
                    },
                )
            except Exception:
                pass
            return None
        return res

    def place_guarded_order(
        self,
        ticker: str,
        max_cost: Decimal,
        strategy_name: str = "maker_1c_2pct",
        side: str = "YES",
        fair_prob: float | None = None,
        min_net_edge: float | None = None,
        prefer_maker: bool | None = None,
        maker_offset: Decimal | None = None,
        *,
        contracts: Decimal | None = None,
        skip_edge_lookup: bool = False,
        edge_meta: dict[str, Any] | None = None,
        strategy_group_id: str | None = None,
    ) -> dict[str, Any]:
        norm_side = side.strip().upper()
        if norm_side not in ("YES", "NO"):
            return {"ok": False, "error": f"Unsupported contract side: {side!r}"}

        strat = STRATEGIES.get(strategy_name, STRATEGIES["taker_3pct"])
        eff_prefer_maker = strat.prefer_maker if prefer_maker is None else prefer_maker
        eff_maker_offset = (
            strat.maker_price_offset if maker_offset is None else maker_offset
        )
        eff_min_net_edge = strat.min_net_edge if min_net_edge is None else min_net_edge
        eff_fee_coeff = strat.maker_fee_rate if eff_prefer_maker else strat.taker_fee_coeff

        paper_result: dict[str, Any] | None = None
        paper_auto_scalp: tuple[int, dict[str, Any]] | None = None
        with self._order_lock:
            max_cost_dec = Decimal(str(max_cost)).quantize(Decimal("0.01"))
            if max_cost_dec <= Decimal("0.00"):
                return {"ok": False, "error": "Stake must be greater than $0.00"}
            if max_cost_dec > MAX_ORDER_DOLLARS:
                return {
                    "ok": False,
                    "error": f"Stake ${max_cost_dec} exceeds ${MAX_ORDER_DOLLARS} cap",
                }

            contracts_req: Decimal | None = None
            if contracts is not None:
                raw_req = Decimal(str(contracts))
                contracts_req = raw_req.quantize(Decimal("0.01"))
                if contracts_req < Decimal("0.01") or raw_req != contracts_req:
                    return {
                        "ok": False,
                        "error": "Contracts must be at least 0.01 (max 2 decimals)",
                    }

            edge_row = None if skip_edge_lookup else db.get_edge(ticker, side=norm_side)
            if fair_prob is None:
                if edge_row is None:
                    err_msg = (
                        f"Explicit fair_prob required for {ticker} ({norm_side})"
                        if skip_edge_lookup
                        else f"No scanned edge found for {ticker} ({norm_side})"
                    )
                    return {"ok": False, "error": err_msg}
                fair_prob = float(edge_row["fair_prob"])

            meta_dict = edge_meta or {}
            commence_raw = meta_dict.get("commence_time") or (
                edge_row["commence_time"] if edge_row is not None else None
            )
            if commence_raw:
                try:
                    commence_dt = datetime.fromisoformat(
                        str(commence_raw).replace("Z", "+00:00")
                    )
                    if commence_dt <= datetime.now(UTC):
                        return {
                            "ok": False,
                            "error": f"Event for {ticker} has already started",
                        }
                except ValueError:
                    pass

            try:
                dup_error = self._check_duplicate_ticker(ticker)
            except RuntimeError as exc:
                return {
                    "ok": False,
                    "error": f"Duplicate ticker check failed (fail-closed): {exc}",
                }
            if dup_error:
                return {"ok": False, "error": dup_error}

            try:
                live_quote = self.get_live_market_quote(ticker)
            except Exception as exc:
                return {
                    "ok": False,
                    "error": f"Live quote unavailable for {ticker} (fail-closed): {exc}",
                }

            side_ask_raw = (
                live_quote.get("ask")
                if norm_side == "YES"
                else live_quote.get("no_ask")
            )
            if side_ask_raw is None or not (0.01 <= float(side_ask_raw) <= 0.99):
                return {
                    "ok": False,
                    "error": f"No valid live {norm_side} ask quote for {ticker}",
                }
            side_ask = Decimal(f"{float(side_ask_raw):.2f}")

            if eff_prefer_maker:
                price = max(Decimal("0.01"), side_ask - eff_maker_offset)
                if price >= side_ask:
                    return {
                        "ok": False,
                        "error": (
                            f"Maker price ${price} would cross live {norm_side} ask "
                            f"${side_ask}; skipped post-only order"
                        ),
                    }
                order_style = "maker"
            else:
                price = side_ask
                order_style = "taker"

            is_fractional = bool(ALLOW_FRACTIONAL_CONTRACTS) and bool(
                live_quote.get("fractional_enabled")
            )
            use_subcent = bool(SUBCENT_FEES)

            if contracts_req is not None:
                if (
                    not is_fractional
                    and contracts_req != contracts_req.to_integral_value()
                ):
                    return {
                        "ok": False,
                        "error": f"Fractional contracts not enabled on {ticker}; use whole contracts",
                    }
                contracts_dec = contracts_req
            elif is_fractional:
                contracts_dec = (max_cost_dec / price).quantize(
                    Decimal("0.01"), rounding=ROUND_DOWN
                )
                if contracts_dec < Decimal("0.01"):
                    return {
                        "ok": False,
                        "error": f"${max_cost_dec} can't buy 0.01 {norm_side} contract at ${price}",
                    }
            else:
                contracts_dec = (max_cost_dec / price).to_integral_value(
                    rounding=ROUND_DOWN
                )
                if contracts_dec < Decimal("1"):
                    return {
                        "ok": False,
                        "error": f"${max_cost_dec} can't buy 1 {norm_side} contract at ${price}",
                    }

            cost = (contracts_dec * price).quantize(Decimal("0.01"))
            if cost < Decimal("0.01"):
                return {"ok": False, "error": "Order cost must be at least $0.01"}
            if cost > MAX_ORDER_DOLLARS:
                return {
                    "ok": False,
                    "error": f"Order ${cost} exceeds ${MAX_ORDER_DOLLARS} cap",
                }
            if cost > max_cost_dec:
                return {
                    "ok": False,
                    "error": f"Order ${cost} exceeds ${max_cost_dec} stake limit",
                }

            fee_total = exact_kalshi_fee_dollars(
                price, contracts_dec, eff_fee_coeff, subcent=use_subcent
            )
            fee_str = format_fee_dollars(fee_total)
            eff_fee_per_contract = float(fee_total) / float(contracts_dec)
            net_edge = float(fair_prob) - float(price) - eff_fee_per_contract
            if net_edge < eff_min_net_edge:
                return {
                    "ok": False,
                    "error": (
                        f"Live {norm_side} net edge {net_edge * 100:+.2f}% at ${price} "
                        f"(ask ${side_ask}) is below {strat.label} minimum ({eff_min_net_edge * 100:.1f}%)"
                    ),
                }

            try:
                spent = self.get_daily_spend_dollars(fail_closed=True)
            except RuntimeError as exc:
                return {"ok": False, "error": str(exc)}

            if spent + cost + fee_total > MAX_DAILY_SPEND_DOLLARS:
                return {
                    "ok": False,
                    "error": f"Daily spend ${spent + cost + fee_total} exceeds ${MAX_DAILY_SPEND_DOLLARS} cap",
                }

            if TRADING_MODE != "paper" and self.configured:
                self.invalidate_balance_cache()

            bal = self.get_balance()
            if bal["configured"] == "false":
                return {"ok": False, "error": "Kalshi API keys not set in .env"}
            if bal["cash"] == "—":
                return {
                    "ok": False,
                    "error": "Balance temporarily unavailable or rate-limited by Kalshi (fail-closed); retry shortly",
                }

            if MAX_DAILY_SPEND_PCT > 0.0:
                try:
                    daily_cap = self.get_effective_daily_spend_cap(
                        balance=bal, fail_closed=True
                    )
                except RuntimeError as exc:
                    return {"ok": False, "error": str(exc)}
                if spent + cost + fee_total > daily_cap:
                    return {
                        "ok": False,
                        "error": f"Daily spend ${spent + cost + fee_total} exceeds ${daily_cap} cap",
                    }

            cash = Decimal(bal["cash"])
            if cash - (cost + fee_total) < MIN_CASH_RESERVE_DOLLARS:
                return {
                    "ok": False,
                    "error": (
                        f"Cash ${cash} (after ${cost} + ${fee_total} fee) "
                        f"would drop below ${MIN_CASH_RESERVE_DOLLARS} reserve"
                    ),
                }

            if order_style == "taker" and ENFORCE_TAKER_DEPTH:
                try:
                    depth = self.get_orderbook_depth(ticker, levels=3, ttl_seconds=0.0)
                except Exception as exc:
                    return {
                        "ok": False,
                        "error": f"Orderbook depth unavailable for {ticker} (fail-closed): {exc}",
                    }
                asks_all = (
                    depth.get("yes_asks_all", [])
                    if norm_side == "YES"
                    else depth.get("no_asks_all", [])
                )
                avail_qty = sum(
                    (qty for ask_p, qty in asks_all if ask_p <= price),
                    Decimal("0"),
                )
                if avail_qty < contracts_dec:
                    return {
                        "ok": False,
                        "error": (
                            f"Insufficient {norm_side} ask depth at <= ${price} on {ticker}: "
                            f"{avail_qty:g} available vs {format_contracts(contracts_dec)} requested"
                        ),
                    }

            edge_sport = str(
                meta_dict.get("sport")
                or (edge_row["sport"] if edge_row is not None else "")
                or ""
            )
            edge_market_type = str(
                meta_dict.get("market_type")
                or (edge_row["market_type"] if edge_row is not None else "")
                or ""
            )
            edge_matchup = str(
                meta_dict.get("matchup")
                or (edge_row["matchup"] if edge_row is not None else "")
                or ""
            )
            edge_commence_time = meta_dict.get("commence_time") or (
                edge_row["commence_time"] if edge_row is not None else None
            )
            edge_team = str(
                meta_dict.get("team")
                or (edge_row["team"] if edge_row is not None else "")
                or ""
            )
            edge_source = str(
                meta_dict.get("book_source")
                or (edge_row["book_source"] if edge_row is not None else "")
                or ""
            )
            expected_ev = (
                contracts_dec * (Decimal(str(fair_prob)) - price) - fee_total
            ).quantize(Decimal("0.01"))
            contracts_out: int | float = (
                int(contracts_dec)
                if contracts_dec == contracts_dec.to_integral_value()
                else float(contracts_dec)
            )

            if TRADING_MODE == "paper":
                is_taker = not eff_prefer_maker
                paper_status = "filled" if is_taker else "resting"
                paper_id = db.record_paper_order(
                    ticker=ticker,
                    strategy=strat.name,
                    order_style=order_style,
                    side=norm_side.lower(),
                    price=f"{price:.2f}",
                    contracts=contracts_dec,
                    cost=f"{cost:.2f}",
                    fair_prob=fair_prob,
                    status=paper_status,
                    fee_dollars=fee_str,
                    sport=edge_sport,
                    market_type=edge_market_type,
                    matchup=edge_matchup,
                    commence_time=edge_commence_time,
                    team=edge_team,
                    book_source=edge_source,
                    kalshi_ask=float(side_ask),
                    net_edge=round(net_edge, 6),
                    expected_ev_dollars=f"{expected_ev:.2f}",
                    strategy_group_id=strategy_group_id,
                )
                if not skip_edge_lookup:
                    db.set_edge_status(ticker, "placed", side=norm_side)
                if paper_status == "filled":
                    paper_auto_scalp = (paper_id, live_quote)
                paper_result = {
                    "ok": True,
                    "mode": "paper",
                    "side": norm_side,
                    "style": order_style,
                    "status": paper_status,
                    "fee": fee_str,
                    "price": f"{price:.2f}",
                    "contracts": contracts_out,
                    "cost": f"{cost:.2f}",
                    "order_id": f"PAPER-{paper_id}",
                }
            else:
                if norm_side == "YES":
                    book_side = "bid"
                    book_price = price
                else:
                    book_side = "ask"
                    book_price = (Decimal("1.00") - price).quantize(Decimal("0.01"))

                payload: dict[str, Any] = {
                    "ticker": ticker,
                    "side": book_side,
                    "count": f"{contracts_dec:.2f}",
                    "price": f"{book_price:.4f}",
                    "time_in_force": "good_till_canceled",
                    "self_trade_prevention_type": "taker_at_cross",
                    "client_order_id": str(uuid.uuid4()),
                }
                if eff_prefer_maker:
                    payload["post_only"] = True

                try:
                    res = self._post_order_with_shard_retry(
                        ticker, payload, cost + fee_total
                    )
                except RuntimeError as exc:
                    return {"ok": False, "error": str(exc)}

                order_id = res.get("order_id") or res.get("order", {}).get("order_id")
                db.record_order(
                    ticker=ticker,
                    env="prod",
                    side=norm_side.lower(),
                    price=f"{price:.2f}",
                    contracts=contracts_dec,
                    cost=f"{cost:.2f}",
                    fair_prob=fair_prob,
                    order_id=order_id,
                    strategy=strat.name,
                    order_style=order_style,
                    fee_dollars=fee_str,
                    sport=edge_sport,
                    market_type=edge_market_type,
                    matchup=edge_matchup,
                    commence_time=edge_commence_time,
                    team=edge_team,
                    book_source=edge_source,
                    kalshi_ask=float(side_ask),
                    net_edge=round(net_edge, 6),
                    expected_ev_dollars=f"{expected_ev:.2f}",
                    strategy_group_id=strategy_group_id,
                )
                if not skip_edge_lookup:
                    db.set_edge_status(ticker, "placed", side=norm_side)
                return {
                    "ok": True,
                    "mode": "prod",
                    "side": norm_side,
                    "style": order_style,
                    "price": f"{price:.2f}",
                    "contracts": contracts_out,
                    "cost": f"{cost:.2f}",
                    "order_id": order_id,
                }

        if paper_result is not None:
            if paper_auto_scalp is not None and AUTO_SCALP_ENABLED:
                self.maybe_submit_auto_scalp(
                    "paper",
                    paper_order_id=paper_auto_scalp[0],
                    live_quote_override=paper_auto_scalp[1],
                )
            return paper_result
        return {"ok": False, "error": "Unexpected order state"}

    def place_pair_leg_order(
        self,
        pair_key: str,
        leg_num: int,
        max_cost: Decimal | None = None,
        strategy_name: str = "maker_1c_2pct",
        *,
        contracts: Decimal | None = None,
        min_pair_ev: float = 0.0,
    ) -> dict[str, Any]:
        """Place one leg of a cross-market pair with full live quote & portfolio guardrails."""
        if leg_num not in (1, 2):
            return {"ok": False, "error": f"Invalid pair leg number: {leg_num}"}

        pair = db.get_pair(pair_key)
        if pair is None:
            return {"ok": False, "error": f"Pair opportunity not found: {pair_key}"}

        leg1_ticker = str(pair["leg1_ticker"])
        leg2_ticker = str(pair["leg2_ticker"])
        if leg1_ticker == leg2_ticker:
            return {"ok": False, "error": "Pair legs must use two distinct tickers"}

        if leg_num == 1:
            ticker = leg1_ticker
            side = str(pair["leg1_side"]).upper()
            label = str(pair["leg1_label"])
            other_ask = float(pair["leg2_ask"])
            other_maker_price = float(pair["leg2_maker_price"])
        else:
            ticker = leg2_ticker
            side = str(pair["leg2_side"]).upper()
            label = str(pair["leg2_label"])
            other_ask = float(pair["leg1_ask"])
            other_maker_price = float(pair["leg1_maker_price"])

        if max_cost is None and contracts is None:
            return {
                "ok": False,
                "error": "Specify contracts or max_cost for pair leg order",
            }
        eff_max_cost = (
            Decimal(str(max_cost)).quantize(Decimal("0.01"))
            if max_cost is not None
            else MAX_ORDER_DOLLARS
        )

        strat = STRATEGIES.get(strategy_name, STRATEGIES["maker_1c_2pct"])
        is_maker = strat.prefer_maker
        other_price = Decimal(f"{float(other_maker_price if is_maker else other_ask):.2f}")
        other_subcent = bool(SUBCENT_FEES)
        fee_coeff = strat.maker_fee_rate if is_maker else strat.taker_fee_coeff
        ref_qty = (
            Decimal(str(contracts))
            if (contracts is not None and Decimal(str(contracts)) > Decimal("0"))
            else Decimal("1")
        )
        other_fee_per_ct = float(
            exact_kalshi_fee_dollars(
                other_price, ref_qty, coeff=fee_coeff, subcent=other_subcent
            )
        ) / float(ref_qty)
        pair_fair_prob = (
            1.0
            + float(pair["middle_prior_prob"] or 0.0)
            - float(other_price)
            - other_fee_per_ct
        )
        clamped_fair = round(min(0.999, max(0.0001, pair_fair_prob)), 6)

        mtype = "SPREAD" if "SPREAD" in ticker.upper() else "ML"
        res = self.place_guarded_order(
            ticker=ticker,
            max_cost=eff_max_cost,
            strategy_name=strategy_name,
            side=side,
            fair_prob=clamped_fair,
            min_net_edge=min_pair_ev,
            contracts=contracts,
            skip_edge_lookup=True,
            edge_meta={
                "sport": str(pair["sport"]),
                "market_type": mtype,
                "matchup": str(pair["matchup"]),
                "commence_time": str(pair["commence_time"]),
                "team": label,
                "book_source": f"pair:{pair['pair_type']}",
            },
            strategy_group_id=pair_key,
        )
        if not res["ok"]:
            return res

        active = db.get_active_ticker_contracts(
            TRADING_MODE, [leg1_ticker, leg2_ticker]
        )
        both_placed = (leg1_ticker in active) and (leg2_ticker in active)
        if both_placed:
            db.set_pair_status(pair_key, "placed")

        res["ticker"] = ticker
        res["pair_key"] = pair_key
        res["leg_num"] = leg_num
        res["other_leg_num"] = 2 if leg_num == 1 else 1
        res["matched_contracts"] = format_contracts(res["contracts"])
        res["both_legs_placed"] = both_placed
        return res

    def place_mm_quote_order(
        self,
        *,
        ticker: str,
        side: str,
        limit_price: Decimal | float | str,
        contracts: Decimal | int | float | str,
        fair_prob: float,
        edge_meta: dict[str, Any] | None = None,
        live_quote_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Place one post-only two-sided MM quote leg with scoped duplicate-ticker rules."""
        norm_side = side.strip().upper()
        if norm_side not in ("YES", "NO"):
            return {"ok": False, "error": f"Invalid MM quote side: {side}"}

        try:
            price = Decimal(str(limit_price)).quantize(Decimal("0.01"))
            qty_raw = Decimal(str(contracts)).quantize(Decimal("0.01"))
        except Exception:
            return {"ok": False, "error": "Invalid MM quote price or contracts"}

        if not (Decimal("0.01") <= price <= Decimal("0.98")):
            return {"ok": False, "error": f"MM quote price {price} out of [0.01, 0.98]"}
        if qty_raw < Decimal("0.01"):
            return {"ok": False, "error": "MM quote contracts must be >= 0.01"}

        if TRADING_MODE == "prod":
            from spread.analytics import get_mm_paper_go_live_status

            gate = get_mm_paper_go_live_status(min_roundtrips=MM_MIN_PAPER_ROUNDTRIPS)
            if not gate["passed"]:
                return {
                    "ok": False,
                    "error": (
                        f"Prod MM go-live gate blocked: {gate['completed_roundtrips']}/"
                        f"{gate['required_roundtrips']} paper round-trips "
                        f"(net ${gate['total_pnl']}, paired ${gate['paired_pnl']})"
                    ),
                }
            if not self.configured:
                return {
                    "ok": False,
                    "error": "Kalshi API credentials missing for prod MM quote",
                }

        with self._order_lock:
            # 1. Scoped duplicate-ticker guardrail:
            #    - Never collide with directional/pair orders when PREVENT_DUPLICATE_TICKER=true.
            #    - Allow at most 1 active resting YES quote and 1 active resting NO quote per ticker.
            if PREVENT_DUPLICATE_TICKER and db.has_non_mm_active_exposure(
                TRADING_MODE, ticker
            ):
                return {
                    "ok": False,
                    "error": f"MM quote blocked: non-MM active exposure already exists on {ticker}",
                }

            inv = db.get_mm_inventory(TRADING_MODE, ticker)
            existing_side_resting = (
                inv["resting_yes_orders"]
                if norm_side == "YES"
                else inv["resting_no_orders"]
            )
            if existing_side_resting:
                return {
                    "ok": False,
                    "error": f"MM duplicate side blocked: active resting {norm_side} quote already exists on {ticker}",
                }

            # 2. Concurrent markets cap
            active_mm_tickers = db.get_active_mm_tickers(TRADING_MODE)
            if (
                ticker not in active_mm_tickers
                and len(active_mm_tickers) >= MM_MAX_CONCURRENT_MARKETS
            ):
                return {
                    "ok": False,
                    "error": (
                        f"MM concurrent market cap reached "
                        f"({len(active_mm_tickers)}/{MM_MAX_CONCURRENT_MARKETS})"
                    ),
                }

            # 3. Live quote validation & post-only cross check
            live_quote = (
                live_quote_override
                if live_quote_override is not None
                else self.get_live_market_quote(ticker)
            )
            raw_side_ask = (
                live_quote.get("ask")
                if norm_side == "YES"
                else live_quote.get("no_ask")
            )
            if raw_side_ask is None:
                return {
                    "ok": False,
                    "error": f"Live {norm_side} ask unavailable for {ticker}",
                }
            side_ask = Decimal(f"{float(raw_side_ask):.2f}")
            if price >= side_ask:
                return {
                    "ok": False,
                    "error": (
                        f"MM post-only {norm_side} bid {price:.2f} would cross "
                        f"live ask {side_ask:.2f}"
                    ),
                }

            market_frac = bool(live_quote.get("fractional_enabled"))
            eff_allow_frac = bool(ALLOW_FRACTIONAL_CONTRACTS) and market_frac
            if eff_allow_frac:
                contracts_dec = qty_raw.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
                if contracts_dec < Decimal("0.01"):
                    return {"ok": False, "error": "Fractional contracts < 0.01"}
            else:
                contracts_dec = qty_raw.to_integral_value(rounding=ROUND_DOWN)
                if contracts_dec < Decimal("1"):
                    return {
                        "ok": False,
                        "error": "Whole contracts < 1 on non-fractional market",
                    }

            cost = (contracts_dec * price).quantize(Decimal("0.01"))
            if cost < Decimal("0.01"):
                return {"ok": False, "error": "MM quote cost < $0.01"}

            use_subcent = bool(SUBCENT_FEES)
            fee_total = exact_kalshi_fee_dollars(
                price,
                contracts_dec,
                coeff=KALSHI_SPORTS_MAKER_FEE_COEFF,
                subcent=use_subcent,
            )
            fee_str = format_fee_dollars(fee_total)

            # 4. Hard per-market exposure cap & standard portfolio guardrails
            current_mkt_exp = Decimal(str(inv["total_exposure_dollars"]))
            if current_mkt_exp + cost > MM_MAX_MARKET_DOLLARS:
                return {
                    "ok": False,
                    "error": (
                        f"MM per-market cap exceeded: ${current_mkt_exp:.2f} + ${cost:.2f} "
                        f"> ${MM_MAX_MARKET_DOLLARS:.2f}"
                    ),
                }

            if cost > MAX_ORDER_DOLLARS:
                return {
                    "ok": False,
                    "error": f"Order ${cost:.2f} exceeds MAX_ORDER_DOLLARS (${MAX_ORDER_DOLLARS:.2f})",
                }

            daily_spend = self.get_daily_spend_dollars(fail_closed=True)
            daily_cap = self.get_effective_daily_spend_cap(fail_closed=True)
            if daily_spend + cost > daily_cap:
                return {
                    "ok": False,
                    "error": (
                        f"Daily spend cap exceeded: ${daily_spend:.2f} + ${cost:.2f} "
                        f"> ${daily_cap:.2f}"
                    ),
                }

            if TRADING_MODE == "paper":
                avail_cash = db.get_paper_cash()
            else:
                bal = self.get_balance()
                avail_cash = Decimal(bal["cash"]) - self.get_resting_buy_exposure_dollars()
            if avail_cash - (cost + fee_total) < MIN_CASH_RESERVE_DOLLARS:
                return {
                    "ok": False,
                    "error": (
                        f"Cash reserve breached: available ${avail_cash:.2f} - "
                        f"${(cost + fee_total):.2f} < ${MIN_CASH_RESERVE_DOLLARS:.2f}"
                    ),
                }

            meta = edge_meta or {}
            edge_sport = str(meta.get("sport") or "")
            edge_market_type = str(meta.get("market_type") or "")
            edge_matchup = str(meta.get("matchup") or "")
            edge_commence_time = str(meta.get("commence_time") or "")
            edge_team = str(meta.get("team") or "")
            edge_source = str(meta.get("book_source") or "")

            eff_fee_per_ct = float(fee_total) / float(contracts_dec)
            net_edge = float(fair_prob) - float(price) - eff_fee_per_ct
            expected_ev = (
                contracts_dec * (Decimal(str(fair_prob)) - price) - fee_total
            ).quantize(Decimal("0.01"))
            contracts_out: int | float = (
                int(contracts_dec)
                if contracts_dec == contracts_dec.to_integral_value()
                else float(contracts_dec)
            )

            if TRADING_MODE == "paper":
                paper_id = db.record_paper_order(
                    ticker=ticker,
                    strategy=db.MM_STRATEGY_NAME,
                    order_style="maker",
                    side=norm_side.lower(),
                    price=f"{price:.2f}",
                    contracts=contracts_dec,
                    cost=f"{cost:.2f}",
                    fair_prob=float(fair_prob),
                    status="resting",
                    fee_dollars=fee_str,
                    sport=edge_sport,
                    market_type=edge_market_type,
                    matchup=edge_matchup,
                    commence_time=edge_commence_time,
                    team=edge_team,
                    book_source=edge_source,
                    kalshi_ask=float(side_ask),
                    net_edge=round(net_edge, 6),
                    expected_ev_dollars=f"{expected_ev:.2f}",
                    post_only=True,
                )
                return {
                    "ok": True,
                    "mode": "paper",
                    "side": norm_side,
                    "style": "maker",
                    "strategy": db.MM_STRATEGY_NAME,
                    "status": "resting",
                    "fee": fee_str,
                    "price": f"{price:.2f}",
                    "contracts": contracts_out,
                    "cost": f"{cost:.2f}",
                    "order_id": f"PAPER-{paper_id}",
                }

            if norm_side == "YES":
                book_side = "bid"
                book_price = price
            else:
                book_side = "ask"
                book_price = (Decimal("1.00") - price).quantize(Decimal("0.01"))

            payload: dict[str, Any] = {
                "ticker": ticker,
                "side": book_side,
                "count": f"{contracts_dec:.2f}",
                "price": f"{book_price:.4f}",
                "time_in_force": "good_till_canceled",
                "self_trade_prevention_type": "taker_at_cross",
                "post_only": True,
                "client_order_id": str(uuid.uuid4()),
            }
            try:
                res = self._post_order_with_shard_retry(
                    ticker, payload, cost + fee_total
                )
            except RuntimeError as exc:
                return {"ok": False, "error": str(exc)}

            order_id = res.get("order_id") or res.get("order", {}).get("order_id")
            db.record_order(
                ticker=ticker,
                env="prod",
                side=norm_side.lower(),
                price=f"{price:.2f}",
                contracts=contracts_dec,
                cost=f"{cost:.2f}",
                fair_prob=float(fair_prob),
                order_id=order_id,
                strategy=db.MM_STRATEGY_NAME,
                order_style="maker",
                fee_dollars=fee_str,
                sport=edge_sport,
                market_type=edge_market_type,
                matchup=edge_matchup,
                commence_time=edge_commence_time,
                team=edge_team,
                book_source=edge_source,
                kalshi_ask=float(side_ask),
                net_edge=round(net_edge, 6),
                expected_ev_dollars=f"{expected_ev:.2f}",
                post_only=True,
            )
            return {
                "ok": True,
                "mode": "prod",
                "side": norm_side,
                "style": "maker",
                "strategy": db.MM_STRATEGY_NAME,
                "status": "open",
                "fee": fee_str,
                "price": f"{price:.2f}",
                "contracts": contracts_out,
                "cost": f"{cost:.2f}",
                "order_id": order_id,
            }

    def place_guarded_yes_order(
        self,
        ticker: str,
        max_cost: Decimal,
        strategy_name: str = "maker_1c_2pct",
        fair_prob: float | None = None,
        min_net_edge: float | None = None,
        prefer_maker: bool | None = None,
        maker_offset: Decimal | None = None,
    ) -> dict[str, Any]:
        return self.place_guarded_order(
            ticker=ticker,
            max_cost=max_cost,
            strategy_name=strategy_name,
            side="YES",
            fair_prob=fair_prob,
            min_net_edge=min_net_edge,
            prefer_maker=prefer_maker,
            maker_offset=maker_offset,
        )

    def get_today_buy_spend_dollars(self) -> Decimal:
        if not self.configured:
            return Decimal("0.00")

        start_of_utc_day = utc_day_start()
        min_ts_sec = int(start_of_utc_day.timestamp())

        total = Decimal("0.00")
        cursor: str | None = None

        while True:
            params: dict[str, Any] = {"min_ts": min_ts_sec, "limit": 200}
            if cursor:
                params["cursor"] = cursor

            data = self.request(
                "GET", "/portfolio/fills", params=params, max_429_retries=1
            )
            fills = data.get("fills") or []
            for f in fills:
                action = (f.get("action") or f.get("book_side") or "").lower()
                if action not in ("buy", "bid"):
                    continue

                count = Decimal(str(f.get("count_fp") or f.get("count") or "0"))
                if count <= Decimal(0):
                    continue

                price = _parse_order_price_dollars(f)
                fees = Decimal(str(f.get("fee_cost") or "0"))
                total += (count * price + fees).quantize(Decimal("0.01"))

            cursor = data.get("cursor")
            if not cursor or not fills:
                break

        return total.quantize(Decimal("0.01"))


kalshi_client = KalshiClient()
