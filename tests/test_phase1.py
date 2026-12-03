import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from spread import db, kalshi, quota, security, stream
from spread.app import app

REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_DB = REPO_ROOT / "spread.db"


class Phase1Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_spread.db"
        self._orig_db_path = db.DB_PATH
        self._orig_paper_cash = db.PAPER_STARTING_CASH
        self._orig_mode = kalshi.TRADING_MODE
        self._orig_max_order = kalshi.MAX_ORDER_DOLLARS
        self._orig_max_daily = kalshi.MAX_DAILY_SPEND_DOLLARS
        self._orig_min_reserve = kalshi.MIN_CASH_RESERVE_DOLLARS
        self._orig_prevent_dup = kalshi.PREVENT_DUPLICATE_TICKER
        self._orig_configured = kalshi.kalshi_client.configured

        db.DB_PATH = self.db_path
        db.PAPER_STARTING_CASH = Decimal("30.00")
        db.init_db()
        kalshi.kalshi_client.invalidate_balance_cache()
        kalshi.kalshi_client._shard_cache.clear()
        security.login_rate_limiter._attempts.clear()

    def tearDown(self) -> None:
        db.DB_PATH = self._orig_db_path
        db.PAPER_STARTING_CASH = self._orig_paper_cash
        kalshi.TRADING_MODE = self._orig_mode
        kalshi.MAX_ORDER_DOLLARS = self._orig_max_order
        kalshi.MAX_DAILY_SPEND_DOLLARS = self._orig_max_daily
        kalshi.MIN_CASH_RESERVE_DOLLARS = self._orig_min_reserve
        kalshi.PREVENT_DUPLICATE_TICKER = self._orig_prevent_dup
        kalshi.kalshi_client.configured = self._orig_configured
        security.login_rate_limiter._attempts.clear()
        self.tmpdir.cleanup()

    def _seed_open_edge(
        self,
        ticker: str = "KXNBAGAME-26DEC02BOSLAL-BOS",
        fair_prob: float = 0.62,
        hours_ahead: int = 4,
    ) -> None:
        commence = (datetime.now(UTC) + timedelta(hours=hours_ahead)).isoformat()
        now = datetime.now(UTC).isoformat()
        with db.get_conn() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO edges (
                    kalshi_ticker, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, status, updated_at
                ) VALUES (?, 'NBA', 'ML', 'LAL @ BOS', ?, 'Boston Celtics', 0.50, ?, 0.02, 0.10, 'sharp (2 books)', 1000, 'open', ?)
                """,
                (ticker, commence, fair_prob, now),
            )

    def test_db_migration_from_legacy_schema_and_wal_and_quota(self) -> None:
        legacy_copy = Path(self.tmpdir.name) / "legacy_spread.db"
        if REPO_DB.exists():
            shutil.copy2(REPO_DB, legacy_copy)
        else:
            with sqlite3.connect(legacy_copy) as c:
                c.executescript(
                    """
                    CREATE TABLE edges (
                        kalshi_ticker TEXT PRIMARY KEY, sport TEXT NOT NULL, matchup TEXT NOT NULL,
                        commence_time TEXT NOT NULL, team TEXT NOT NULL, kalshi_ask REAL NOT NULL,
                        fair_prob REAL NOT NULL, est_fee REAL NOT NULL, net_edge REAL NOT NULL,
                        book_source TEXT NOT NULL, volume REAL NOT NULL, status TEXT NOT NULL DEFAULT 'open',
                        updated_at TEXT NOT NULL
                    );
                    CREATE TABLE orders (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, kalshi_ticker TEXT NOT NULL,
                        env TEXT NOT NULL, side TEXT NOT NULL, price_dollars TEXT NOT NULL,
                        contracts INTEGER NOT NULL, cost_dollars TEXT NOT NULL,
                        fair_prob_at_bet REAL NOT NULL, kalshi_order_id TEXT, created_at TEXT NOT NULL
                    );
                    CREATE TABLE paper_orders (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, kalshi_ticker TEXT NOT NULL,
                        strategy TEXT NOT NULL, order_style TEXT NOT NULL, side TEXT NOT NULL,
                        price_dollars TEXT NOT NULL, contracts INTEGER NOT NULL,
                        cost_dollars TEXT NOT NULL, fair_prob_at_bet REAL NOT NULL,
                        status TEXT NOT NULL DEFAULT 'resting', settled_pnl_dollars TEXT,
                        created_at TEXT NOT NULL
                    );
                    CREATE TABLE kalshi_snapshots (
                        ticker TEXT PRIMARY KEY, sport_key TEXT NOT NULL,
                        last_ask REAL NOT NULL, updated_at TEXT NOT NULL
                    );
                    CREATE TABLE sport_scans (sport_key TEXT PRIMARY KEY, last_scanned_at TEXT NOT NULL);
                    """
                )

        with sqlite3.connect(legacy_copy) as c:
            before_counts = {
                t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("edges", "orders", "paper_orders", "kalshi_snapshots")
            }

        db.DB_PATH = legacy_copy
        db.init_db()

        with db.get_conn() as conn:
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(journal_mode.lower(), "wal")

            snap_cols = {
                r["name"]: r for r in conn.execute("PRAGMA table_info(kalshi_snapshots)").fetchall()
            }
            self.assertEqual(int(snap_cols["last_ask"]["notnull"]), 0)

            indexes = {
                r["name"]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                ).fetchall()
            }
            self.assertTrue(
                {
                    "idx_edges_status_commence",
                    "idx_orders_env_status_created",
                    "idx_orders_kalshi_order_id",
                    "idx_paper_orders_status_created",
                    "idx_paper_orders_ticker_status",
                }.issubset(indexes)
            )

            after_counts = {
                t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("edges", "orders", "paper_orders", "kalshi_snapshots")
            }
            self.assertEqual(after_counts, before_counts)

        # Should not raise IntegrityError when ask is None
        db.upsert_kalshi_snapshot(
            ticker="TEST-BID-ONLY",
            ask=None,
            bid=0.44,
            updated_at=datetime.now(UTC).isoformat(),
        )
        quote = db.get_kalshi_quote("TEST-BID-ONLY")
        self.assertIsNone(quote["ask"])
        self.assertEqual(quote["bid"], 0.44)

        # quota_manager uses db.DB_PATH dynamically
        quota.quota_manager.record_headers(
            {"x-requests-remaining": "412", "x-requests-used": "88"}
        )
        q_status = quota.quota_manager.status()
        self.assertEqual(q_status["remaining"], 412)
        self.assertEqual(q_status["used"], 88)

    def test_paper_cash_preserves_principal_and_partial_close(self) -> None:
        self.assertEqual(db.get_paper_cash(), Decimal("30.00"))
        order_id = db.record_paper_order(
            ticker="KXNBAGAME-TEST-BOS",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="yes",
            price="0.50",
            contracts=10,
            cost="5.00",
            fair_prob=0.60,
        )
        self.assertEqual(db.get_paper_cash(), Decimal("25.00"))

        with db.get_conn() as conn:
            conn.execute(
                "UPDATE paper_orders SET status = 'filled' WHERE id = ?", (order_id,)
            )
        self.assertEqual(db.get_paper_cash(), Decimal("25.00"))

        # Partial close 5 of 10 contracts at $0.60 -> proceeds $3.00 - cost $2.50 = +$0.50
        pnl1 = db.close_paper_position(
            "KXNBAGAME-TEST-BOS", Decimal("0.60"), contracts=5
        )
        self.assertEqual(pnl1, Decimal("0.50"))
        # Cash = $30.00 - $2.50 (remaining 5 contracts) + $0.50 (realized) = $28.00
        self.assertEqual(db.get_paper_cash(), Decimal("28.00"))

        # Close remaining 5 contracts at $0.60 -> +$0.50 more
        pnl2 = db.close_paper_position(
            "KXNBAGAME-TEST-BOS", Decimal("0.60"), contracts=5
        )
        self.assertEqual(pnl2, Decimal("0.50"))
        # Principal returned + $1.00 profit = $31.00
        self.assertEqual(db.get_paper_cash(), Decimal("31.00"))

        with self.assertRaises(ValueError):
            db.close_paper_position("KXNBAGAME-TEST-BOS", Decimal("0.60"), contracts=1)

    def test_mode_resolution_and_paper_write_guard(self) -> None:
        self.assertEqual(kalshi._resolve_trading_mode("demo"), "paper")
        self.assertEqual(kalshi._resolve_trading_mode("paper"), "paper")
        self.assertEqual(kalshi._resolve_trading_mode("prod"), "prod")
        with self.assertRaises(ValueError):
            kalshi._resolve_trading_mode("sandbox")

        kalshi.TRADING_MODE = "paper"
        kalshi.kalshi_client.configured = True
        with self.assertRaises(RuntimeError) as ctx:
            kalshi.kalshi_client.request(
                "POST", "/portfolio/events/orders", json_body={"ticker": "X"}
            )
        self.assertIn("Blocked mutating Kalshi POST", str(ctx.exception))
        self.assertEqual(
            stream.WS_URL, "wss://api.elections.kalshi.com/trade-api/ws/v2"
        )

    def test_shard_balance_cents_vs_dollars_parsing(self) -> None:
        client = kalshi.kalshi_client
        with patch.object(
            client,
            "_get_raw_balance",
            return_value={
                "balance": 2500,
                "balance_breakdown": [
                    {"exchange_index": 2, "balance": 2500},
                    {"exchange_index": 3, "balance_dollars": "25.00"},
                ],
            },
        ):
            self.assertEqual(client._get_shard_cash_cents(0), 2500)
            self.assertEqual(client._get_shard_cash_cents(2), 2500)
            self.assertEqual(client._get_shard_cash_cents(3), 2500)

        with patch.object(
            client,
            "_get_raw_balance",
            return_value={"balance_dollars": "25.00"},
        ):
            self.assertEqual(client._get_shard_cash_cents(0), 2500)

    def test_exact_fee_and_server_side_min_net_edge_and_started_event(self) -> None:
        # 10 contracts @ $0.50 * 0.07 * 0.5 * 0.5 = $0.175 -> ceil to $0.18
        self.assertEqual(
            kalshi.exact_kalshi_fee_dollars(Decimal("0.50"), 10, 0.07),
            Decimal("0.18"),
        )
        self.assertEqual(
            kalshi.exact_kalshi_fee_dollars(Decimal("0.50"), 10, 0.0),
            Decimal("0.00"),
        )

        kalshi.TRADING_MODE = "paper"
        client = kalshi.kalshi_client

        # Started event blocked
        self._seed_open_edge("STARTED-TICKER", fair_prob=0.70, hours_ahead=-1)
        res = client.place_guarded_yes_order("STARTED-TICKER", Decimal("5.00"))
        self.assertFalse(res["ok"])
        self.assertIn("already started", res["error"])

        # Missing edge blocked when fair_prob not passed
        res = client.place_guarded_yes_order("UNKNOWN-TICKER", Decimal("5.00"))
        self.assertFalse(res["ok"])
        self.assertIn("No scanned edge found", res["error"])

        # Live ask moved against us -> net edge < strategy minimum (taker_3pct requires 3%)
        self._seed_open_edge("MOVED-TICKER", fair_prob=0.52, hours_ahead=3)
        with patch.object(
            client,
            "get_live_market_quote",
            return_value={"bid": 0.49, "ask": 0.50, "title": "X", "subtitle": "Y"},
        ):
            res = client.place_guarded_yes_order(
                "MOVED-TICKER", Decimal("5.00"), strategy_name="taker_3pct"
            )
            self.assertFalse(res["ok"])
            self.assertIn("below", res["error"])

    def test_prevent_duplicate_ticker_and_daily_spend_fail_closed_in_prod(self) -> None:
        kalshi.TRADING_MODE = "prod"
        kalshi.PREVENT_DUPLICATE_TICKER = True
        kalshi.MAX_DAILY_SPEND_DOLLARS = Decimal("15.00")
        kalshi.MIN_CASH_RESERVE_DOLLARS = Decimal("10.00")
        client = kalshi.kalshi_client
        client.configured = True
        self._seed_open_edge("DUP-TICKER", fair_prob=0.65, hours_ahead=4)

        # Duplicate resting order blocks
        with patch.object(
            client,
            "request",
            side_effect=[
                {"orders": [{"remaining_count_fp": "5.00"}]},  # /portfolio/orders
            ],
        ):
            res = client.place_guarded_yes_order("DUP-TICKER", Decimal("5.00"))
            self.assertFalse(res["ok"])
            self.assertIn("resting order already exists", res["error"])

        # Duplicate active position blocks
        with patch.object(
            client,
            "request",
            side_effect=[
                {"orders": []},
                {"market_positions": [{"ticker": "DUP-TICKER", "position_fp": "4.00"}]},
            ],
        ):
            res = client.place_guarded_yes_order("DUP-TICKER", Decimal("5.00"))
            self.assertFalse(res["ok"])
            self.assertIn("active position already exists", res["error"])

        # Daily spend sums fills + resting buy exposure and fails closed if API errors
        with (
            patch.object(
                client, "get_today_buy_spend_dollars", return_value=Decimal("6.00")
            ),
            patch.object(
                client, "get_resting_buy_exposure_dollars", return_value=Decimal("5.00")
            ),
        ):
            self.assertEqual(
                client.get_daily_spend_dollars(fail_closed=True), Decimal("11.00")
            )

        with patch.object(
            client,
            "get_today_buy_spend_dollars",
            side_effect=RuntimeError("network timeout"),
        ):
            with self.assertRaises(RuntimeError):
                client.get_daily_spend_dollars(fail_closed=True)

    def test_order_execution_mutex_prevents_concurrent_daily_cap_bypass(self) -> None:
        kalshi.TRADING_MODE = "paper"
        kalshi.PREVENT_DUPLICATE_TICKER = False
        kalshi.MAX_DAILY_SPEND_DOLLARS = Decimal("6.00")
        kalshi.MIN_CASH_RESERVE_DOLLARS = Decimal("10.00")
        client = kalshi.kalshi_client

        self._seed_open_edge("MUTEX-1", fair_prob=0.65, hours_ahead=4)
        self._seed_open_edge("MUTEX-2", fair_prob=0.65, hours_ahead=4)

        def slow_quote(ticker: str):
            time.sleep(0.05)
            return {"bid": 0.49, "ask": 0.51, "title": "M", "subtitle": "T"}

        results: list[dict] = []
        with patch.object(client, "get_live_market_quote", side_effect=slow_quote):
            t1 = threading.Thread(
                target=lambda: results.append(
                    client.place_guarded_yes_order("MUTEX-1", Decimal("5.00"))
                )
            )
            t2 = threading.Thread(
                target=lambda: results.append(
                    client.place_guarded_yes_order("MUTEX-2", Decimal("5.00"))
                )
            )
            t1.start()
            t2.start()
            t1.join()
            t2.join()

        ok_count = sum(1 for r in results if r["ok"])
        blocked_count = sum(1 for r in results if not r["ok"])
        self.assertEqual(ok_count, 1)
        self.assertEqual(blocked_count, 1)

    def test_amend_order_and_close_no_position_guardrails(self) -> None:
        kalshi.TRADING_MODE = "prod"
        kalshi.MAX_ORDER_DOLLARS = Decimal("10.00")
        kalshi.MAX_DAILY_SPEND_DOLLARS = Decimal("15.00")
        kalshi.MIN_CASH_RESERVE_DOLLARS = Decimal("10.00")
        client = kalshi.kalshi_client
        client.configured = True

        db.record_order(
            ticker="AMEND-TICKER",
            env="prod",
            side="yes",
            price="0.40",
            contracts=5,
            cost="2.00",
            fair_prob=0.60,
            order_id="ORD-123",
        )

        # Daily spend $14.00 + extra_cost ($3.00 = $5.00 - $2.00) exceeds $15.00 -> blocked
        with (
            patch.object(
                client,
                "_get_existing_order_cost",
                return_value=Decimal("2.00"),
            ),
            patch.object(
                client, "get_daily_spend_dollars", return_value=Decimal("14.00")
            ),
        ):
            res = client.amend_order(
                "ORD-123", "AMEND-TICKER", 0.50, 10, side="bid"
            )
            self.assertFalse(res["ok"])
            self.assertIn("Daily spend", res["error"])

        # Successful amend updates local orders table
        with (
            patch.object(
                client, "_get_existing_order_cost", return_value=Decimal("2.00")
            ),
            patch.object(
                client, "get_daily_spend_dollars", return_value=Decimal("5.00")
            ),
            patch.object(
                client,
                "get_balance",
                return_value={"cash": "50.00", "portfolio": "0.00", "configured": "true"},
            ),
            patch.object(client, "_ensure_shard_funded") as mock_shard,
            patch.object(client, "request", return_value={"ok": True}),
        ):
            res = client.amend_order(
                "ORD-123", "AMEND-TICKER", 0.50, 10, side="bid"
            )
            self.assertTrue(res["ok"])
            mock_shard.assert_called_once_with("AMEND-TICKER", Decimal("3.00"))
            row = db.get_order_by_kalshi_id("ORD-123")
            self.assertEqual(row["price_dollars"], "0.50")
            self.assertEqual(row["contracts"], 10)
            self.assertEqual(row["cost_dollars"], "5.00")

        # Closing NO position funds shard with book_price * qty
        with patch.object(
            client, "_post_order_with_shard_retry", return_value={"order_id": "EXIT-1"}
        ) as mock_post:
            res = client.close_position("NO-TICKER", "NO", 4, 0.70)
            self.assertTrue(res["ok"])
            _, _, req_dollars = mock_post.call_args[0]
            self.assertEqual(req_dollars, Decimal("1.20"))

    def test_security_auth_csrf_xss_and_webhook_removal(self) -> None:
        secret = "a" * 48
        pw_hash = security.hash_password("CorrectHorseBatteryStaple!")

        with patch.dict(
            os.environ,
            {
                "SPREAD_DISABLE_STREAM": "true",
                "SPREAD_AUTH_MODE": "password",
                "SPREAD_SECRET_KEY": "",
                "SPREAD_ADMIN_PASSWORD_HASH": "",
            },
        ):
            with TestClient(app, base_url="https://testserver") as client:
                self.assertEqual(client.get("/healthz").status_code, 200)
                self.assertEqual(client.get("/").status_code, 503)
                self.assertEqual(client.post("/scan").status_code, 503)

        with patch.dict(
            os.environ,
            {
                "SPREAD_DISABLE_STREAM": "true",
                "SPREAD_AUTH_MODE": "password",
                "SPREAD_SECRET_KEY": secret,
                "SPREAD_ADMIN_PASSWORD_HASH": pw_hash,
                "SPREAD_COOKIE_SECURE": "true",
            },
        ):
            with TestClient(
                app, base_url="https://testserver", follow_redirects=False
            ) as client:
                r = client.get("/")
                self.assertEqual(r.status_code, 303)
                self.assertEqual(r.headers["location"], "/login")
                self.assertEqual(r.headers["x-content-type-options"], "nosniff")
                self.assertEqual(r.headers["x-frame-options"], "DENY")

                r_hx = client.get("/edges", headers={"HX-Request": "true"})
                self.assertEqual(r_hx.status_code, 401)
                self.assertEqual(r_hx.headers["hx-redirect"], "/login")

                login_get = client.get("/login")
                self.assertEqual(login_get.status_code, 200)
                csrf_val = login_get.text.split('name="csrf_token" value="')[1].split('"')[0]

                # Bad password -> 401, then rate limit -> 429
                bad = client.post(
                    "/login", data={"password": "wrong", "csrf_token": csrf_val}
                )
                self.assertEqual(bad.status_code, 401)
                for _ in range(9):
                    client.post(
                        "/login", data={"password": "wrong", "csrf_token": csrf_val}
                    )
                limited = client.post(
                    "/login", data={"password": "wrong", "csrf_token": csrf_val}
                )
                self.assertEqual(limited.status_code, 429)

                # Reset rate limit for valid login test
                security.login_rate_limiter._attempts.clear()
                ok_login = client.post(
                    "/login",
                    data={
                        "password": "CorrectHorseBatteryStaple!",
                        "csrf_token": csrf_val,
                    },
                )
                self.assertEqual(ok_login.status_code, 303)
                self.assertIn(security.SESSION_COOKIE_NAME, ok_login.cookies)

                dash = client.get("/")
                self.assertEqual(dash.status_code, 200)
                page_csrf = dash.text.split('"X-CSRF-Token": "')[1].split('"')[0]

                # Webhook route removed
                self.assertEqual(
                    client.post(
                        "/webhooks/kalshi",
                        json={"ticker": "X"},
                        headers={"X-CSRF-Token": page_csrf},
                    ).status_code,
                    404,
                )

                # Missing CSRF rejected
                self.assertEqual(
                    client.post(
                        "/edges/FAKE/bet", data={"stake": "5.00"}
                    ).status_code,
                    403,
                )

                # Bad Origin rejected
                self.assertEqual(
                    client.post(
                        "/edges/FAKE/bet",
                        data={"stake": "5.00"},
                        headers={
                            "X-CSRF-Token": page_csrf,
                            "Origin": "https://evil.example",
                        },
                    ).status_code,
                    403,
                )

                # XSS payload in ticker is HTML-escaped in response (and client price/fair_prob ignored)
                xss_res = client.post(
                    "/edges/<script>alert(1)<script>/bet",
                    data={
                        "stake": "5.00",
                        "strategy_name": "maker_1c_2pct",
                        "price": "0.01",
                        "fair_prob": "0.99",
                    },
                    headers={"X-CSRF-Token": page_csrf},
                )
                self.assertEqual(xss_res.status_code, 200)
                self.assertNotIn("<script>alert(1)", xss_res.text)
                self.assertIn("&lt;script&gt;alert(1)", xss_res.text)

                # Logout clears session
                out = client.post(
                    "/logout",
                    headers={"X-CSRF-Token": page_csrf, "HX-Request": "true"},
                )
                self.assertEqual(out.status_code, 200)
                self.assertEqual(out.headers["hx-redirect"], "/login")
                self.assertEqual(client.get("/").status_code, 303)

    def test_proxy_auth_mode(self) -> None:
        with patch.dict(
            os.environ,
            {
                "SPREAD_DISABLE_STREAM": "true",
                "SPREAD_AUTH_MODE": "proxy",
                "SPREAD_SECRET_KEY": "b" * 48,
                "SPREAD_PROXY_AUTH_HEADER": "Cf-Access-Authenticated-User-Email",
                "SPREAD_PROXY_ALLOWED_USER": "Owner@Example.com",
                "SPREAD_COOKIE_SECURE": "true",
            },
        ):
            with TestClient(app, base_url="https://testserver") as client:
                self.assertEqual(client.get("/").status_code, 403)
                self.assertEqual(
                    client.get(
                        "/",
                        headers={
                            "Cf-Access-Authenticated-User-Email": "other@example.com"
                        },
                    ).status_code,
                    403,
                )
                ok = client.get(
                    "/",
                    headers={"Cf-Access-Authenticated-User-Email": "owner@example.com"},
                )
                self.assertEqual(ok.status_code, 200)


if __name__ == "__main__":
    unittest.main()
