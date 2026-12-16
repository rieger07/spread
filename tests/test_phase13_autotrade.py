import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from spread import autotrade, config, db, kalshi, security
from spread.app import app


class Phase13AutoTradeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_db_path = db.DB_PATH
        self._orig_paper_cash = db.PAPER_STARTING_CASH
        self._orig_mode = kalshi.TRADING_MODE
        self._orig_max_order = kalshi.MAX_ORDER_DOLLARS
        self._orig_max_daily = kalshi.MAX_DAILY_SPEND_DOLLARS
        self._orig_max_daily_pct = kalshi.MAX_DAILY_SPEND_PCT
        self._orig_min_reserve = kalshi.MIN_CASH_RESERVE_DOLLARS
        self._orig_enforce_depth = kalshi.ENFORCE_TAKER_DEPTH
        self._orig_allow_frac = kalshi.ALLOW_FRACTIONAL_CONTRACTS
        self._orig_disable_stream = os.environ.get("SPREAD_DISABLE_STREAM")

        os.environ["SPREAD_DISABLE_STREAM"] = "true"
        db.DB_PATH = Path(self._tmpdir.name) / "test_autotrade.db"
        db.PAPER_STARTING_CASH = Decimal("100.00")
        db.init_db()

        kalshi.TRADING_MODE = "paper"
        kalshi.MAX_ORDER_DOLLARS = Decimal("5.00")
        kalshi.MAX_DAILY_SPEND_DOLLARS = Decimal("50.00")
        kalshi.MAX_DAILY_SPEND_PCT = 0.0
        kalshi.MIN_CASH_RESERVE_DOLLARS = Decimal("10.00")
        kalshi.ENFORCE_TAKER_DEPTH = False
        kalshi.ALLOW_FRACTIONAL_CONTRACTS = False

        autotrade.auto_trader.last_trade_at = None
        autotrade.auto_trader.last_summary = ""
        autotrade.auto_trader.clear_decisions()

    def tearDown(self) -> None:
        db.DB_PATH = self._orig_db_path
        db.PAPER_STARTING_CASH = self._orig_paper_cash
        kalshi.TRADING_MODE = self._orig_mode
        kalshi.MAX_ORDER_DOLLARS = self._orig_max_order
        kalshi.MAX_DAILY_SPEND_DOLLARS = self._orig_max_daily
        kalshi.MAX_DAILY_SPEND_PCT = self._orig_max_daily_pct
        kalshi.MIN_CASH_RESERVE_DOLLARS = self._orig_min_reserve
        kalshi.ENFORCE_TAKER_DEPTH = self._orig_enforce_depth
        kalshi.ALLOW_FRACTIONAL_CONTRACTS = self._orig_allow_frac
        if self._orig_disable_stream is None:
            os.environ.pop("SPREAD_DISABLE_STREAM", None)
        else:
            os.environ["SPREAD_DISABLE_STREAM"] = self._orig_disable_stream
        self._tmpdir.cleanup()

    def _seed_edge(
        self,
        *,
        ticker: str,
        side: str = "YES",
        fair_prob: float = 0.62,
        kalshi_ask: float = 0.50,
        commence_dt: datetime | None = None,
        updated_dt: datetime | None = None,
    ) -> SimpleNamespace:
        now = datetime.now(UTC)
        commence_iso = (commence_dt or (now + timedelta(hours=3))).isoformat()
        updated_iso = (updated_dt or now).isoformat()
        opp = SimpleNamespace(
            kalshi_ticker=ticker,
            sport="basketball_nba",
            market_type="ML",
            matchup="BOS @ NYK",
            team="Boston Celtics",
            side=side,
            commence_time=commence_iso,
            fair_prob=fair_prob,
            kalshi_ask=kalshi_ask,
            kalshi_bid=max(0.01, round(kalshi_ask - 0.02, 2)),
            raw_edge=round(fair_prob - kalshi_ask, 4),
            est_fee=0.0175,
            net_edge=round(fair_prob - kalshi_ask - 0.0175, 4),
            book_source="pinnacle",
            volume=500.0,
            kalshi_title="BOS vs NYK",
            kalshi_subtitle="Boston",
            kalshi_url=f"https://kalshi.com/markets/{ticker}",
            kelly_stake_dollars=2.5,
        )
        db.upsert_edges([opp], scanned_sports=["basketball_nba"])
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE edges SET updated_at = ? WHERE kalshi_ticker = ? AND side = ?",
                (updated_iso, ticker, side),
            )
        return opp

    def test_paper_only_blocks_prod_mode(self) -> None:
        kalshi.TRADING_MODE = "prod"
        db.set_app_setting("auto_trade_enabled", "true")

        self.assertFalse(autotrade.auto_trader.is_effectively_enabled())
        toggle_res = autotrade.auto_trader.toggle()
        self.assertFalse(toggle_res["ok"])
        self.assertFalse(toggle_res["effective_enabled"])

        opp = self._seed_edge(ticker="KXNBAGAME-PROD1")
        with patch.object(kalshi.kalshi_client, "place_guarded_order") as mock_place:
            res_w = autotrade.auto_trader.evaluate_watcher_edges([opp])
            res_ws = autotrade.auto_trader.evaluate_ws_quote("KXNBAGAME-PROD1", 0.48, 0.50)
            self.assertEqual(res_w["placed"], [])
            self.assertEqual(res_ws["placed"], [])
            mock_place.assert_not_called()

    def test_watcher_auto_trade_places_taker_and_respects_filters(self) -> None:
        db.set_app_settings(
            {
                "auto_trade_enabled": "true",
                "auto_trade_min_edge": "0.04",
                "auto_trade_style": "taker",
                "auto_trade_sizing": "kelly",
                "auto_trade_max_lockup_hours": "24",
                "auto_trade_max_daily_trades": "1",
            }
        )
        now = datetime.now(UTC)
        # 1) Too far out (lockup > 24h) -> skipped
        opp_far = self._seed_edge(
            ticker="KXNBAGAME-FAR",
            fair_prob=0.65,
            kalshi_ask=0.50,
            commence_dt=now + timedelta(hours=36),
        )
        # 2) Valid, higher EV -> should be placed first and hit daily cap of 1
        opp_best = self._seed_edge(
            ticker="KXNBAGAME-BEST",
            fair_prob=0.66,
            kalshi_ask=0.50,
            commence_dt=now + timedelta(hours=2),
        )
        # 3) Valid, lower EV -> skipped because daily cap of 1 is reached
        opp_second = self._seed_edge(
            ticker="KXNBAGAME-SECOND",
            fair_prob=0.60,
            kalshi_ask=0.50,
            commence_dt=now + timedelta(hours=2),
        )
        # 4) Below min edge -> skipped
        opp_low = self._seed_edge(
            ticker="KXNBAGAME-LOW",
            fair_prob=0.52,
            kalshi_ask=0.50,
            commence_dt=now + timedelta(hours=2),
        )

        fake_quote = {
            "bid": 0.48,
            "ask": 0.50,
            "no_bid": 0.50,
            "no_ask": 0.52,
            "fractional_enabled": False,
        }
        with patch.object(
            kalshi.kalshi_client, "get_live_market_quote", return_value=fake_quote
        ):
            res = autotrade.auto_trader.evaluate_watcher_edges(
                [opp_low, opp_second, opp_far, opp_best], now=now
            )

        self.assertEqual(len(res["placed"]), 1)
        placed = res["placed"][0]
        self.assertEqual(placed["mode"], "paper")
        self.assertEqual(placed["style"], "taker")
        self.assertEqual(db.count_daily_paper_auto_trades(now.strftime("%Y-%m-%d")), 1)

        orders = db.get_paper_orders(("filled", "resting"))
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0]["kalshi_ticker"], "KXNBAGAME-BEST")
        self.assertEqual(orders[0]["strategy_group_id"], "auto_trade:watcher")

    def test_watcher_auto_trade_maker_and_fixed_stake(self) -> None:
        db.set_app_settings(
            {
                "auto_trade_enabled": "true",
                "auto_trade_min_edge": "0.04",
                "auto_trade_style": "maker",
                "auto_trade_sizing": "fixed",
                "auto_trade_fixed_stake": "3.00",
                "auto_trade_max_lockup_hours": "48",
                "auto_trade_max_daily_trades": "5",
            }
        )
        now = datetime.now(UTC)
        opp = self._seed_edge(
            ticker="KXNBAGAME-MAKER",
            fair_prob=0.60,
            kalshi_ask=0.50,
            commence_dt=now + timedelta(hours=4),
        )
        fake_quote = {
            "bid": 0.47,
            "ask": 0.50,
            "no_bid": 0.50,
            "no_ask": 0.53,
            "fractional_enabled": False,
        }
        with patch.object(
            kalshi.kalshi_client, "get_live_market_quote", return_value=fake_quote
        ):
            res = autotrade.auto_trader.evaluate_watcher_edges([opp], now=now)

        self.assertEqual(len(res["placed"]), 1)
        self.assertEqual(res["placed"][0]["style"], "maker")
        self.assertEqual(res["placed"][0]["price"], "0.49")
        # Fixed $3.00 at $0.49 -> 6 whole contracts ($2.94)
        self.assertEqual(res["placed"][0]["contracts"], 6)
        orders = db.get_paper_orders(("resting",))
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0]["kalshi_ticker"], "KXNBAGAME-MAKER")

    def test_ws_quote_auto_trade_fresh_vs_stale_and_no_side(self) -> None:
        db.set_app_settings(
            {
                "auto_trade_enabled": "true",
                "auto_trade_min_edge": "0.04",
                "auto_trade_style": "taker",
                "auto_trade_sizing": "fixed",
                "auto_trade_fixed_stake": "2.00",
                "auto_trade_max_lockup_hours": "48",
                "auto_trade_max_fair_age_mins": "30",
                "auto_trade_max_daily_trades": "5",
            }
        )
        now = datetime.now(UTC)
        # Stale edge (45 mins old) -> skipped
        self._seed_edge(
            ticker="KXNBAGAME-STALE",
            side="YES",
            fair_prob=0.65,
            kalshi_ask=0.50,
            commence_dt=now + timedelta(hours=2),
            updated_dt=now - timedelta(minutes=45),
        )
        stale_res = autotrade.auto_trader.evaluate_ws_quote(
            "KXNBAGAME-STALE", 0.48, 0.50, now=now
        )
        self.assertEqual(stale_res["placed"], [])

        # Fresh NO edge: yes_bid=0.50 -> no_ask=0.50, fair_prob=0.62 -> triggers
        self._seed_edge(
            ticker="KXNBAGAME-FRESHNO",
            side="NO",
            fair_prob=0.62,
            kalshi_ask=0.50,
            commence_dt=now + timedelta(hours=2),
            updated_dt=now - timedelta(minutes=5),
        )
        fake_quote = {
            "bid": 0.50,
            "ask": 0.52,
            "no_bid": 0.48,
            "no_ask": 0.50,
            "fractional_enabled": False,
        }
        with patch.object(
            kalshi.kalshi_client, "get_live_market_quote", return_value=fake_quote
        ):
            fresh_res = autotrade.auto_trader.evaluate_ws_quote(
                "KXNBAGAME-FRESHNO", 0.50, 0.52, now=now
            )
        self.assertEqual(len(fresh_res["placed"]), 1)
        self.assertEqual(fresh_res["placed"][0]["side"], "NO")
        orders = db.get_paper_orders(("filled",))
        self.assertEqual(orders[0]["strategy_group_id"], "auto_trade:ws")

    def test_routes_toggle_and_settings_modal(self) -> None:
        secret = "test-auto-trade-pass-123"
        env = {
            "SPREAD_AUTH_MODE": "password",
            "SPREAD_ADMIN_PASSWORD_HASH": security.hash_password(secret),
            "SPREAD_SECRET_KEY": "s" * 48,
            "SPREAD_COOKIE_SECURE": "false",
            "SPREAD_DISABLE_STREAM": "true",
        }
        security.login_rate_limiter._attempts.clear()
        with patch.dict(os.environ, env, clear=False), TestClient(app) as client:
            login_page = client.get("/login")
            csrf_login = login_page.text.split('name="csrf_token" value="')[1].split('"')[0]
            login_res = client.post(
                "/login",
                data={"password": secret, "csrf_token": csrf_login},
                follow_redirects=False,
            )
            self.assertEqual(login_res.status_code, 303)

            idx = client.get("/")
            self.assertEqual(idx.status_code, 200)
            self.assertIn("auto-trade-toggle-btn", idx.text)
            self.assertIn("Auto: OFF", idx.text)
            csrf = idx.text.split('"X-CSRF-Token": "')[1].split('"')[0]
            hdr = {"X-CSRF-Token": csrf}

            t1 = client.post("/auto-trade/toggle", headers=hdr)
            self.assertEqual(t1.status_code, 200)
            self.assertIn("Auto: ON", t1.text)
            self.assertTrue(autotrade.auto_trader.is_effectively_enabled())

            # Save settings modal with custom params
            save = client.post(
                "/settings",
                headers=hdr,
                data={
                    "display_timezone": "UTC",
                    "watcher_gate_present": "1",
                    "watcher_window_gate_enabled": "true",
                    "watcher_pre_tip_max_hours": "4",
                    "watcher_pre_tip_min_mins": "15",
                    "auto_trade_present": "1",
                    "auto_trade_enabled": "true",
                    "auto_trade_min_edge_pct": "5.5",
                    "auto_trade_style": "maker",
                    "auto_trade_sizing": "fixed",
                    "auto_trade_fixed_stake": "3.50",
                    "auto_trade_max_lockup_hours": "12",
                    "auto_trade_max_fair_age_mins": "20",
                    "auto_trade_max_daily_trades": "7",
                },
            )
            self.assertEqual(save.status_code, 200)
            self.assertIn("paper auto-trade updated", save.text)
            cfg = autotrade.auto_trader.get_config()
            self.assertAlmostEqual(cfg["min_edge"], 0.055, places=4)
            self.assertEqual(cfg["style"], "maker")
            self.assertEqual(cfg["sizing"], "fixed")
            self.assertEqual(cfg["fixed_stake_str"], "3.50")
            self.assertEqual(cfg["max_lockup_hours"], 12.0)
            self.assertEqual(cfg["max_fair_age_mins"], 20)
            self.assertEqual(cfg["max_daily_trades"], 7)

            # In prod mode, toggle stays locked and settings rejects enabling
            kalshi.TRADING_MODE = "prod"
            t_prod = client.post("/auto-trade/toggle", headers=hdr)
            self.assertEqual(t_prod.status_code, 200)
            self.assertIn("Auto: Paper Only", t_prod.text)

            save_prod = client.post(
                "/settings",
                headers=hdr,
                data={
                    "display_timezone": "UTC",
                    "auto_trade_present": "1",
                    "auto_trade_enabled": "true",
                },
            )
            self.assertEqual(save_prod.status_code, 200)
            self.assertIn("PAPER mode", save_prod.text)

    def test_max_daily_spend_pct_enforces_stricter_cap(self) -> None:
        cfg_default = config.load_settings(env={})
        self.assertEqual(cfg_default.max_daily_spend_pct, 0.0)
        cfg_custom = config.load_settings(env={"MAX_DAILY_SPEND_PCT": "15"})
        self.assertEqual(cfg_custom.max_daily_spend_pct, 15.0)
        with self.assertRaises(ValueError):
            config.load_settings(env={"MAX_DAILY_SPEND_PCT": "120"})

        # Bankroll = $100.00, dollar cap = $50.00
        # 1) Pct = 3% -> pct_cap = $3.00 < $50.00 -> effective cap = $3.00
        kalshi.MAX_DAILY_SPEND_DOLLARS = Decimal("50.00")
        kalshi.MAX_DAILY_SPEND_PCT = 3.0
        self.assertEqual(
            kalshi.kalshi_client.get_effective_daily_spend_cap(), Decimal("3.00")
        )

        # 2) Pct = 80% -> pct_cap = $80.00 > $50.00 -> effective cap = $50.00
        kalshi.MAX_DAILY_SPEND_PCT = 80.0
        self.assertEqual(
            kalshi.kalshi_client.get_effective_daily_spend_cap(), Decimal("50.00")
        )

        # 3) Order exceeding pct cap ($3.00) is blocked by place_guarded_order
        kalshi.MAX_DAILY_SPEND_PCT = 3.0
        self._seed_edge(ticker="KXNBAGAME-PCTCAP", fair_prob=0.65, kalshi_ask=0.50)
        fake_quote = {
            "bid": 0.48,
            "ask": 0.50,
            "no_bid": 0.50,
            "no_ask": 0.52,
            "fractional_enabled": False,
        }
        with patch.object(
            kalshi.kalshi_client, "get_live_market_quote", return_value=fake_quote
        ):
            blocked = kalshi.kalshi_client.place_guarded_order(
                ticker="KXNBAGAME-PCTCAP",
                max_cost=Decimal("4.00"),
                strategy_name="taker_3pct",
                side="YES",
            )
            self.assertFalse(blocked["ok"])
            self.assertIn("$3.00 cap", blocked["error"])

            allowed = kalshi.kalshi_client.place_guarded_order(
                ticker="KXNBAGAME-PCTCAP",
                max_cost=Decimal("2.50"),
                strategy_name="taker_3pct",
                side="YES",
            )
            self.assertTrue(allowed["ok"])

    def test_recent_decision_log_dedup_and_routes(self) -> None:
        db.set_app_settings(
            {
                "auto_trade_enabled": "true",
                "auto_trade_min_edge": "0.05",
                "auto_trade_style": "taker",
                "auto_trade_sizing": "fixed",
                "auto_trade_fixed_stake": "2.00",
                "auto_trade_max_lockup_hours": "24",
                "auto_trade_max_fair_age_mins": "30",
                "auto_trade_max_daily_trades": "5",
            }
        )
        now = datetime.now(UTC)
        self._seed_edge(
            ticker="KXNBAGAME-LOGLOW",
            side="YES",
            fair_prob=0.52,
            kalshi_ask=0.50,
            commence_dt=now + timedelta(hours=2),
            updated_dt=now,
        )
        # Two identical WS skips within 60s should collapse into count=2
        autotrade.auto_trader.evaluate_ws_quote("KXNBAGAME-LOGLOW", 0.48, 0.50, now=now)
        autotrade.auto_trader.evaluate_ws_quote(
            "KXNBAGAME-LOGLOW", 0.48, 0.50, now=now + timedelta(seconds=15)
        )
        decisions = autotrade.auto_trader.get_recent_decisions()
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0]["action"], "skipped")
        self.assertEqual(decisions[0]["count"], 2)
        self.assertIn("Net edge", decisions[0]["detail"])

        secret = "test-decisions-pass-123"
        env = {
            "SPREAD_AUTH_MODE": "password",
            "SPREAD_ADMIN_PASSWORD_HASH": security.hash_password(secret),
            "SPREAD_SECRET_KEY": "s" * 48,
            "SPREAD_COOKIE_SECURE": "false",
            "SPREAD_DISABLE_STREAM": "true",
        }
        security.login_rate_limiter._attempts.clear()
        with patch.dict(os.environ, env, clear=False), TestClient(app) as client:
            login_page = client.get("/login")
            csrf_login = login_page.text.split('name="csrf_token" value="')[1].split('"')[0]
            client.post(
                "/login",
                data={"password": secret, "csrf_token": csrf_login},
                follow_redirects=False,
            )
            dash = client.get("/")
            csrf = dash.text.split('"X-CSRF-Token": "')[1].split('"')[0]
            hdr = {"X-CSRF-Token": csrf}

            r_get = client.get("/auto-trade/decisions")
            self.assertEqual(r_get.status_code, 200)
            self.assertIn("KXNBAGAME-LOGLOW", r_get.text)
            self.assertIn("×2", r_get.text)

            r_clr = client.post("/auto-trade/decisions/clear", headers=hdr)
            self.assertEqual(r_clr.status_code, 200)
            self.assertIn("No auto-trade evaluations recorded yet", r_clr.text)
            self.assertEqual(autotrade.auto_trader.get_recent_decisions(), [])

    def test_daily_spend_pct_does_not_shrink_when_spending(self) -> None:
        kalshi.MAX_DAILY_SPEND_DOLLARS = Decimal("500.00")
        kalshi.MAX_DAILY_SPEND_PCT = 10.0
        day1 = datetime(2026, 12, 16, 14, 0, tzinfo=UTC)

        # Record a $20.00 resting paper buy before cap check (cash drops to $80.00, portfolio $0.00)
        db.record_paper_order(
            ticker="KXNBAGAME-REST1",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="yes",
            price="0.50",
            contracts=Decimal("40"),
            cost="20.00",
            fair_prob=0.60,
            status="resting",
            fee_dollars="0.18",
        )
        self.assertEqual(db.get_paper_cash(), Decimal("79.82"))

        # Resting escrow ($20.18) is included -> bankroll = $100.00 -> 10% cap = $10.00
        cap1 = kalshi.kalshi_client.get_effective_daily_spend_cap(now=day1)
        self.assertEqual(cap1, Decimal("10.00"))

        # Record another filled order with fee -> cap remains anchored at $10.00 all day
        db.record_paper_order(
            ticker="KXNBAGAME-FILL1",
            strategy="taker_3pct",
            order_style="taker",
            side="yes",
            price="0.50",
            contracts=Decimal("10"),
            cost="5.00",
            fair_prob=0.60,
            status="filled",
            fee_dollars="0.18",
        )
        cap2 = kalshi.kalshi_client.get_effective_daily_spend_cap(now=day1)
        self.assertEqual(cap2, Decimal("10.00"))


if __name__ == "__main__":
    unittest.main()
