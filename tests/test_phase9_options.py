from __future__ import annotations

import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

from fastapi.testclient import TestClient

from spread import db, kalshi, options, pairs, security
from spread.app import app


class Phase9OptionsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self._tmp.close()
        self._orig_db_path = db.DB_PATH
        db.DB_PATH = self._tmp.name
        db.init_db()
        self._orig_mode = kalshi.TRADING_MODE
        kalshi.TRADING_MODE = "paper"

    def tearDown(self) -> None:
        kalshi.TRADING_MODE = self._orig_mode
        db.DB_PATH = self._orig_db_path
        if os.path.exists(self._tmp.name):
            os.unlink(self._tmp.name)

    def test_parse_ticker_structure_spread_and_ml(self) -> None:
        # With human-readable label (matches screenshot)
        s1 = options.parse_ticker_structure(
            "KXNFLSPREAD-26DEC06JACCHI-CHI6",
            label="Chicago wins by over 5.5 points",
        )
        self.assertEqual(s1["sport"], "NFL")
        self.assertEqual(s1["market_type"], "SPREAD")
        self.assertEqual(s1["team_code"], "CHI")
        self.assertEqual(s1["team_display"], "Chicago")
        self.assertAlmostEqual(s1["strike"], -5.5)

        # Fallback ticker-only parsing (CHI7 -> -6.5)
        s2 = options.parse_ticker_structure("KXNFLSPREAD-26DEC06JACCHI-CHI7")
        self.assertEqual(s2["game_key"], s1["game_key"])
        self.assertEqual(s2["team_code"], "CHI")
        self.assertAlmostEqual(s2["strike"], -6.5)

        ml = options.parse_ticker_structure("KXNFLGAME-26DEC06JACCHI-CHI", label="Chicago ML")
        self.assertEqual(ml["market_type"], "ML")
        self.assertEqual(ml["game_key"], s1["game_key"])
        self.assertEqual(ml["team_code"], "CHI")

    def test_group_positions_long_pin_condor_box_and_residual(self) -> None:
        future = (datetime.now(UTC) + timedelta(hours=12)).isoformat()
        # Exact scenario from screenshot: 5x CHI >5.5 YES @ 0.39 + 5x CHI >6.5 NO @ 0.62
        positions = [
            {
                "ticker": "KXNFLSPREAD-26DEC06JACCHI-CHI7",
                "side": "NO",
                "contracts": "5",
                "cost": "3.10",
                "avg_price": "0.62",
                "value": "3.10",
                "pnl": "+0.00",
                "pnl_positive": True,
                "bid_dollars": 0.37,
                "ask_dollars": 0.38,
                "bid_cents": "37¢",
                "ask_cents": "38¢",
                "suggested_exit": "0.62",
                "market_label": "Chicago wins by over 6.5 points",
                "matchup": "Jacksonville at Chicago",
                "commence_time": future,
                "volume": 1200.0,
                "open_interest": 450.0,
            },
            {
                "ticker": "KXNFLSPREAD-26DEC06JACCHI-CHI6",
                "side": "YES",
                "contracts": "5",
                "cost": "1.95",
                "avg_price": "0.39",
                "value": "1.95",
                "pnl": "+0.00",
                "pnl_positive": True,
                "bid_dollars": 0.39,
                "ask_dollars": 0.40,
                "bid_cents": "39¢",
                "ask_cents": "40¢",
                "suggested_exit": "0.39",
                "market_label": "Chicago wins by over 5.5 points",
                "matchup": "Jacksonville at Chicago",
                "commence_time": future,
                "volume": 900.0,
                "open_interest": 320.0,
            },
        ]
        grouped = options.group_positions_into_strategies(positions)
        self.assertEqual(len(grouped), 1)
        sp = grouped[0]
        self.assertTrue(sp["is_multi_leg"])
        self.assertEqual(sp["strategy_type"], "long_pin")
        self.assertEqual(sp["strategy_badge"], "Long Pin / Butterfly")
        self.assertEqual(sp["target_label"], "Chicago wins by exactly 6")
        self.assertEqual(sp["matched_qty"], "5")
        self.assertAlmostEqual(sp["net_risk_cents_per_ct"], 1.0)
        self.assertEqual(sp["net_risk"], "0.05")
        self.assertEqual(sp["gross_cost"], "5.05")
        self.assertEqual(sp["floor_payout"], "5.00")
        self.assertEqual(sp["max_profit"], "+4.95")
        self.assertEqual(sp["rr_display"], "99.0:1")
        self.assertEqual(sp["min_volume"], 900.0)
        self.assertTrue(sp["is_delta_neutral"])

        # Partial fill -> 3x paired + 2x unhedged residual
        positions[1]["contracts"] = "3"
        positions[1]["cost"] = "1.17"
        positions[1]["value"] = "1.17"
        partial = options.group_positions_into_strategies(positions)
        self.assertEqual(len(partial), 2)
        self.assertEqual(partial[0]["matched_qty"], "3")
        self.assertTrue(partial[1]["is_unhedged_residual"])
        self.assertEqual(partial[1]["strategy_badge"], "Unhedged Residual")
        self.assertEqual(partial[1]["matched_qty"], "2")

    def test_pending_resting_leg_annotation(self) -> None:
        future = (datetime.now(UTC) + timedelta(hours=6)).isoformat()
        positions = [
            {
                "ticker": "KXNFLSPREAD-26DEC06JACCHI-CHI6",
                "side": "YES",
                "contracts": "5",
                "cost": "1.95",
                "avg_price": "0.39",
                "value": "1.95",
                "pnl": "+0.00",
                "pnl_positive": True,
                "bid_dollars": 0.39,
                "ask_dollars": 0.40,
                "suggested_exit": "0.39",
                "market_label": "Chicago wins by over 5.5 points",
                "commence_time": future,
            }
        ]
        resting = [
            {
                "ticker": "KXNFLSPREAD-26DEC06JACCHI-CHI7",
                "side": "NO",
                "order_action": "buy",
                "remaining": "5",
                "price": "0.61",
                "market_label": "Chicago wins by over 6.5 points",
            }
        ]
        grouped = options.group_positions_into_strategies(positions, resting_orders=resting)
        self.assertEqual(len(grouped), 1)
        self.assertIn("Resting leg:", grouped[0]["pending_leg_note"])
        self.assertIn("Long Pin / Butterfly", grouped[0]["pending_leg_note"])

    def test_detect_spread_condors_and_greeks_persistence(self) -> None:
        future = (datetime.now(UTC) + timedelta(hours=10)).isoformat()
        sp_markets = [
            {
                "ticker": "KXNFLSPREAD-26DEC06JACCHI-CHI6",
                "title": "Jacksonville at Chicago Spread",
                "yes_sub_title": "Chicago wins by over 5.5 points",
                "yes_bid": 43,
                "yes_ask": 44,
                "no_bid": 56,
                "no_ask": 57,
                "volume": 800,
                "open_interest": 300,
                "close_time": future,
                "status": "open",
            },
            {
                "ticker": "KXNFLSPREAD-26DEC06JACCHI-CHI7",
                "title": "Jacksonville at Chicago Spread",
                "yes_sub_title": "Chicago wins by over 6.5 points",
                "yes_bid": 39,
                "yes_ask": 40,
                "no_bid": 60,
                "no_ask": 61,
                "volume": 900,
                "open_interest": 350,
                "close_time": future,
                "status": "open",
            },
            {
                "ticker": "KXNFLSPREAD-26DEC06JACCHI-CHI8",
                "title": "Jacksonville at Chicago Spread",
                "yes_sub_title": "Chicago wins by over 7.5 points",
                "yes_bid": 34,
                "yes_ask": 35,
                "no_bid": 65,
                "no_ask": 66,
                "volume": 600,
                "open_interest": 220,
                "close_time": future,
                "status": "open",
            },
        ]
        condors = pairs.detect_spread_condors(
            sp_markets,
            sport_key="americanfootball_nfl",
            sport_label="NFL",
            allow_fractional=False,
            subcent_fees=False,
        )
        self.assertEqual(len(condors), 1)
        c = condors[0]
        self.assertEqual(c.pair_type, "spread_condor")
        self.assertIn("6–7", c.middle_label)
        self.assertEqual(c.min_volume, 600.0)
        self.assertAlmostEqual(c.max_spread_cents, 1.0)
        self.assertGreater(c.strategy_gamma, 0.0)
        self.assertIsNotNone(c.rr_ratio)

        # Persist to DB and verify liquidity & Greeks columns survive round-trip
        db.upsert_pair_opportunities(condors, scanned_sports=["americanfootball_nfl"])
        stored = db.get_open_pairs(status="open")
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["pair_type"], "spread_condor")
        self.assertEqual(float(stored[0]["min_volume"]), 600.0)
        self.assertAlmostEqual(float(stored[0]["max_spread_cents"]), 1.0)

    def test_group_history_into_strategies_and_kpis(self) -> None:
        future = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
        gid = "spread_ladder_middle:KXNFLSPREAD-26DEC06JACCHI-CHI6:YES:KXNFLSPREAD-26DEC06JACCHI-CHI7:NO"
        p1 = db.record_paper_order(
            ticker="KXNFLSPREAD-26DEC06JACCHI-CHI6",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="yes",
            price="0.39",
            contracts=Decimal("5"),
            cost="1.95",
            fee_dollars="0.0209",
            fair_prob=0.45,
            status="filled",
            sport="NFL",
            market_type="SPREAD",
            matchup="Jacksonville at Chicago",
            commence_time=future,
            team="Chicago wins by over 5.5 points",
            strategy_group_id=gid,
        )
        p2 = db.record_paper_order(
            ticker="KXNFLSPREAD-26DEC06JACCHI-CHI7",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="no",
            price="0.62",
            contracts=Decimal("5"),
            cost="3.10",
            fee_dollars="0.0207",
            fair_prob=0.65,
            status="filled",
            sport="NFL",
            market_type="SPREAD",
            matchup="Jacksonville at Chicago",
            commence_time=future,
            team="Chicago wins by over 6.5 points",
            strategy_group_id=gid,
        )
        # Chicago wins by exactly 6 -> BOTH legs win!
        db.settle_paper_order(p1, pnl_dollars="+3.05", result="yes")
        db.settle_paper_order(p2, pnl_dollars="+1.90", result="no")

        trades = db.get_trade_history("paper")
        hist = options.group_history_into_strategies(trades)
        self.assertEqual(len(hist["strategy_journal"]), 1)
        self.assertEqual(len(hist["standalone_trades"]), 0)
        sj = hist["strategy_journal"][0]
        self.assertEqual(sj["strategy_badge"], "Long Pin / Butterfly")
        self.assertEqual(sj["target_label"], "Chicago wins by exactly 6")
        self.assertEqual(sj["status_label"], "WIN")
        self.assertEqual(sj["pnl"], "+4.95")
        # Net risk includes fees: $5.05 + $0.0416 - $5.00 = $0.09
        self.assertEqual(sj["net_risk"], "0.09")
        self.assertEqual(sj["total_outlay"], "5.09")
        self.assertEqual(sj["max_profit"], "+4.91")

        by_os = {row["strategy_type"]: row for row in hist["by_options_strategy"]}
        self.assertIn("long_pin", by_os)
        self.assertEqual(by_os["long_pin"]["wins"], 1)
        self.assertEqual(by_os["long_pin"]["losses"], 0)
        self.assertEqual(by_os["long_pin"]["pnl"], "+4.95")

    def test_http_strategy_positions_live_close_pairs_filters_and_history(self) -> None:
        secret = "test-secret-key-with-plenty-of-entropy-123456"
        pw_hash = security.hash_password("owner-password")
        future = (datetime.now(UTC) + timedelta(hours=8)).isoformat()

        # Insert 2 filled paper legs forming a Long Pin / Butterfly
        db.upsert_kalshi_snapshot(
            ticker="KXNFLSPREAD-26DEC06JACCHI-CHI6",
            ask=0.40,
            bid=0.39,
            title="Jacksonville at Chicago",
            subtitle="Chicago wins by over 5.5 points",
            volume=900.0,
            open_interest=320.0,
            commence_time=future,
            meta_hydrated_at=datetime.now(UTC).isoformat(),
            updated_at=datetime.now(UTC).isoformat(),
        )
        db.upsert_kalshi_snapshot(
            ticker="KXNFLSPREAD-26DEC06JACCHI-CHI7",
            ask=0.38,
            bid=0.37,
            title="Jacksonville at Chicago",
            subtitle="Chicago wins by over 6.5 points",
            volume=1200.0,
            open_interest=450.0,
            commence_time=future,
            meta_hydrated_at=datetime.now(UTC).isoformat(),
            updated_at=datetime.now(UTC).isoformat(),
        )
        db.record_paper_order(
            ticker="KXNFLSPREAD-26DEC06JACCHI-CHI6",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="yes",
            price="0.39",
            contracts=Decimal("5"),
            cost="1.95",
            fair_prob=0.45,
            status="filled",
            sport="NFL",
            market_type="SPREAD",
            matchup="Jacksonville at Chicago",
            commence_time=future,
            team="Chicago wins by over 5.5 points",
        )
        db.record_paper_order(
            ticker="KXNFLSPREAD-26DEC06JACCHI-CHI7",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="no",
            price="0.62",
            contracts=Decimal("5"),
            cost="3.10",
            fair_prob=0.65,
            status="filled",
            sport="NFL",
            market_type="SPREAD",
            matchup="Jacksonville at Chicago",
            commence_time=future,
            team="Chicago wins by over 6.5 points",
        )

        # Insert a condor pair for filtering/sorting test
        condor_opp = pairs.PairOpportunity(
            pair_key="spread_condor:T1:YES:T2:NO",
            pair_type="spread_condor",
            sport="NFL",
            matchup="JAX at CHI",
            commence_time=future,
            leg1_ticker="T1",
            leg1_side="YES",
            leg1_label="CHI -5.5",
            leg1_ask=0.44,
            leg1_maker_price=0.43,
            leg1_fractional=False,
            leg2_ticker="T2",
            leg2_side="NO",
            leg2_label="CHI -7.5",
            leg2_ask=0.66,
            leg2_maker_price=0.65,
            leg2_fractional=False,
            middle_label="Chicago wins by 6–7 (NFL key # window)",
            middle_prior_prob=0.11,
            maker_total_cost=1.08,
            maker_total_fee=0.01,
            maker_floor_pnl=-0.09,
            maker_middle_ev=0.02,
            is_strict_maker_arb=False,
            taker_total_cost=1.10,
            taker_total_fee=0.03,
            taker_floor_pnl=-0.13,
            taker_middle_ev=-0.02,
            is_strict_taker_arb=False,
            leg1_volume=500.0,
            leg2_volume=400.0,
            leg1_open_interest=200.0,
            leg2_open_interest=180.0,
            min_volume=400.0,
            max_spread_cents=2.0,
            strategy_delta=0.2,
            strategy_gamma=5.5,
            lockup_hours=8.0,
            annualized_roc=120.0,
            rr_ratio=10.1,
        )
        db.upsert_pair_opportunities([condor_opp], scanned_sports=["americanfootball_nfl"])

        env = {
            "SPREAD_AUTH_MODE": "password",
            "SPREAD_SECRET_KEY": secret,
            "SPREAD_ADMIN_PASSWORD_HASH": pw_hash,
            "SPREAD_COOKIE_SECURE": "false",
            "SPREAD_DISABLE_STREAM": "true",
        }
        with patch.dict(os.environ, env, clear=False):
            with TestClient(app) as client:
                client.get("/login")
                csrf = security.verify_payload(
                    client.cookies[security.CSRF_COOKIE_NAME],
                    security.get_auth_settings().csrf_signing_secret(),
                )["csrf"]
                client.post(
                    "/login",
                    data={"password": "owner-password", "csrf_token": csrf},
                    follow_redirects=False,
                )
                sess_csrf = security.verify_payload(
                    client.cookies[security.SESSION_COOKIE_NAME], secret
                )["csrf"]
                hdr = {"X-CSRF-Token": sess_csrf}

                # Active Positions renders grouped strategy card
                pos_resp = client.get("/positions")
                self.assertEqual(pos_resp.status_code, 200)
                self.assertIn("Long Pin / Butterfly", pos_resp.text)
                self.assertIn("Chicago wins by exactly 6", pos_resp.text)
                self.assertIn("1.0¢/ct", pos_resp.text)
                self.assertIn("Legs (2)", pos_resp.text)
                self.assertIn("Close All Legs", pos_resp.text)

                # /positions/live returns both positions and strategies maps
                live_resp = client.get("/positions/live")
                self.assertEqual(live_resp.status_code, 200)
                live_data = live_resp.json()
                self.assertEqual(len(live_data["positions"]), 2)
                self.assertEqual(len(live_data["strategies"]), 1)

                # /pairs filters by condors, min_volume, max_spread, sort=rr
                pairs_resp = client.get(
                    "/pairs?pair_filter=condors&pair_min_volume=250&pair_max_spread=5&pair_sort=rr"
                )
                self.assertEqual(pairs_resp.status_code, 200)
                self.assertIn("Long Condor", pairs_resp.text)
                self.assertIn("Min Vol", pairs_resp.text)
                self.assertIn("10.1:1", pairs_resp.text)

                # Filtering out by high min_volume hides it
                pairs_empty = client.get("/pairs?pair_filter=condors&pair_min_volume=1000")
                self.assertEqual(pairs_empty.status_code, 200)
                self.assertNotIn("Long Condor", pairs_empty.text)

                # History renders By Options Strategy & Options Strategy Rollups
                hist_resp = client.get("/views/history")
                self.assertEqual(hist_resp.status_code, 200)
                self.assertIn("By Options Strategy", hist_resp.text)
                self.assertIn("Options Strategy Rollups", hist_resp.text)

                # Close All Legs route executes sequential guarded close
                with patch.object(
                    kalshi.kalshi_client,
                    "close_position",
                    return_value={"ok": True, "contracts": "5", "price": "0.39", "order_id": "PAPER-99"},
                ) as mock_close:
                    close_resp = client.post(
                        "/positions/strategy/close",
                        headers=hdr,
                        data={
                            "tickers": [
                                "KXNFLSPREAD-26DEC06JACCHI-CHI6",
                                "KXNFLSPREAD-26DEC06JACCHI-CHI7",
                            ],
                            "sides": ["YES", "NO"],
                            "contracts": ["5", "5"],
                            "prices": ["0.39", "0.62"],
                        },
                    )
                    self.assertEqual(close_resp.status_code, 200)
                    self.assertEqual(mock_close.call_count, 2)
                    self.assertIn("Closed strategy legs:", close_resp.text)

    def test_group_resting_orders_okc_condor_and_cancel_route(self) -> None:
        future = (datetime.now(UTC) + timedelta(hours=6)).isoformat()
        # Exact OKC resting orders from screenshot: SELL YES >4.5 @ 0.40 (== BUY NO @ 0.60) + BUY YES >2.5 @ 0.44
        resting = [
            {
                "id": "ord-1",
                "ticker": "KXNBASPREAD-26DEC06LALOKC-OKC5",
                "action": "SELL",
                "outcome_side": "YES",
                "book_side": "ask",
                "price": "0.40",
                "contracts": "5",
                "cost": "2.00",
                "market_label": "Oklahoma City wins by over 4.5 points",
                "matchup": "LAL at OKC",
                "bid_dollars": 0.39,
                "ask_dollars": 0.40,
                "bid_cents": "39¢",
                "ask_cents": "40¢",
                "volume": 750.0,
                "open_interest": 250.0,
                "commence_time": future,
                "kalshi_url": "https://kalshi.com/markets/kxnbaspread/KXNBASPREAD-26DEC06LALOKC-OKC5",
            },
            {
                "id": "ord-2",
                "ticker": "KXNBASPREAD-26DEC06LALOKC-OKC3",
                "action": "BUY",
                "outcome_side": "YES",
                "book_side": "bid",
                "price": "0.44",
                "contracts": "5",
                "cost": "2.20",
                "market_label": "Oklahoma City wins by over 2.5 points",
                "matchup": "LAL at OKC",
                "bid_dollars": 0.44,
                "ask_dollars": 0.45,
                "bid_cents": "44¢",
                "ask_cents": "45¢",
                "volume": 820.0,
                "open_interest": 310.0,
                "commence_time": future,
                "kalshi_url": "https://kalshi.com/markets/kxnbaspread/KXNBASPREAD-26DEC06LALOKC-OKC3",
            },
        ]
        grouped = options.group_resting_orders_into_strategies(resting)
        self.assertEqual(len(grouped), 1)
        so = grouped[0]
        self.assertTrue(so["is_multi_leg"])
        self.assertEqual(so["strategy_type"], "long_condor")
        self.assertEqual(so["strategy_badge"], "Long Condor")
        self.assertEqual(so["target_label"], "Oklahoma City wins by 3–4")
        self.assertEqual(so["matched_qty"], "5")
        self.assertAlmostEqual(so["net_risk_cents_per_ct"], 4.0)
        self.assertEqual(so["net_risk"], "0.20")
        self.assertEqual(so["gross_cost"], "5.20")
        self.assertEqual(so["max_profit"], "+4.80")
        self.assertEqual(so["rr_display"], "24.0:1")

        secret = "test-secret-key-with-plenty-of-entropy-123456"
        pw_hash = security.hash_password("owner-password")
        env = {
            "SPREAD_AUTH_MODE": "password",
            "SPREAD_SECRET_KEY": secret,
            "SPREAD_ADMIN_PASSWORD_HASH": pw_hash,
            "SPREAD_COOKIE_SECURE": "false",
            "SPREAD_DISABLE_STREAM": "true",
        }
        with patch.dict(os.environ, env, clear=False):
            with TestClient(app) as client:
                client.get("/login")
                csrf = security.verify_payload(
                    client.cookies[security.CSRF_COOKIE_NAME],
                    security.get_auth_settings().csrf_signing_secret(),
                )["csrf"]
                client.post(
                    "/login",
                    data={"password": "owner-password", "csrf_token": csrf},
                    follow_redirects=False,
                )
                sess_csrf = security.verify_payload(
                    client.cookies[security.SESSION_COOKIE_NAME], secret
                )["csrf"]
                hdr = {"X-CSRF-Token": sess_csrf}

                with patch.object(kalshi.kalshi_client, "list_resting_orders", return_value=resting):
                    resp = client.get("/orders")
                    self.assertEqual(resp.status_code, 200)
                    self.assertIn("Long Condor", resp.text)
                    self.assertIn("Oklahoma City wins by 3–4", resp.text)
                    self.assertIn("= BUY NO @ $0.60", resp.text)
                    self.assertIn("Cancel All Legs", resp.text)

                with (
                    patch.object(kalshi.kalshi_client, "list_resting_orders", return_value=[]),
                    patch.object(
                        kalshi.kalshi_client,
                        "cancel_order",
                        return_value={"ok": True},
                    ) as mock_cancel,
                ):
                    c_resp = client.post(
                        "/orders/strategy/cancel",
                        headers=hdr,
                        data={
                            "order_ids": ["ord-1", "ord-2"],
                            "tickers": [
                                "KXNBASPREAD-26DEC06LALOKC-OKC5",
                                "KXNBASPREAD-26DEC06LALOKC-OKC3",
                            ],
                        },
                    )
                    self.assertEqual(c_resp.status_code, 200)
                    self.assertEqual(mock_cancel.call_count, 2)
                    self.assertIn("Canceled strategy orders (2)", c_resp.text)
