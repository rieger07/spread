import asyncio
import os
import re
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from spread import analytics, config, db, kalshi, paper, security, strategy, stream
from spread.app import app


class Phase7ScalpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.db_path = self.tmp / "test_phase7_scalp.db"

        self._orig_db_path = db.DB_PATH
        self._orig_paper_cash = db.PAPER_STARTING_CASH
        self._orig_mode = kalshi.TRADING_MODE
        self._orig_max_order = kalshi.MAX_ORDER_DOLLARS
        self._orig_max_daily = kalshi.MAX_DAILY_SPEND_DOLLARS
        self._orig_min_reserve = kalshi.MIN_CASH_RESERVE_DOLLARS
        self._orig_prevent_dup = kalshi.PREVENT_DUPLICATE_TICKER
        self._orig_allow_frac = kalshi.ALLOW_FRACTIONAL_CONTRACTS
        self._orig_subcent = kalshi.SUBCENT_FEES
        self._orig_auto_scalp = kalshi.AUTO_SCALP_ENABLED
        self._orig_min_profit = kalshi.SCALP_MIN_PROFIT_CENTS
        self._orig_cancel_mins = kalshi.SCALP_CANCEL_BEFORE_START_MINS
        self._orig_configured = kalshi.kalshi_client.configured
        self._orig_http = kalshi.kalshi_client.http

        db.DB_PATH = self.db_path
        db.PAPER_STARTING_CASH = Decimal("100.00")
        db.init_db()
        kalshi.TRADING_MODE = "paper"
        kalshi.MAX_ORDER_DOLLARS = Decimal("5.00")
        kalshi.MAX_DAILY_SPEND_DOLLARS = Decimal("15.00")
        kalshi.MIN_CASH_RESERVE_DOLLARS = Decimal("10.00")
        kalshi.PREVENT_DUPLICATE_TICKER = True
        kalshi.ALLOW_FRACTIONAL_CONTRACTS = True
        kalshi.SUBCENT_FEES = True
        kalshi.AUTO_SCALP_ENABLED = False
        kalshi.SCALP_MIN_PROFIT_CENTS = 2
        kalshi.SCALP_CANCEL_BEFORE_START_MINS = 10
        kalshi.kalshi_client.configured = False
        kalshi.kalshi_client.invalidate_balance_cache()
        kalshi.kalshi_client._orderbook_cache.clear()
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
        kalshi.ALLOW_FRACTIONAL_CONTRACTS = self._orig_allow_frac
        kalshi.SUBCENT_FEES = self._orig_subcent
        kalshi.AUTO_SCALP_ENABLED = self._orig_auto_scalp
        kalshi.SCALP_MIN_PROFIT_CENTS = self._orig_min_profit
        kalshi.SCALP_CANCEL_BEFORE_START_MINS = self._orig_cancel_mins
        kalshi.kalshi_client.configured = self._orig_configured
        kalshi.kalshi_client.http = self._orig_http
        kalshi.kalshi_client._orderbook_cache.clear()
        kalshi.kalshi_client._shard_cache.clear()
        security.login_rate_limiter._attempts.clear()
        self.tmpdir.cleanup()

    def test_scalp_calculator_round_trip_fees_and_sharp_filter(self) -> None:
        # 1. Round-trip whole-cent fees: 10x @ 0.48 -> 0.56 (maker coeff 0.0175)
        rt = strategy.compute_round_trip_fees(0.48, 0.56, 10)
        self.assertEqual(rt["entry_cost"], Decimal("4.80"))
        self.assertEqual(rt["exit_proceeds"], Decimal("5.60"))
        self.assertEqual(rt["entry_fee"], Decimal("0.05"))
        self.assertEqual(rt["exit_fee"], Decimal("0.05"))
        self.assertEqual(rt["total_fee"], Decimal("0.10"))
        self.assertEqual(rt["net_profit"], Decimal("0.70"))
        self.assertAlmostEqual(rt["roi_pct"], 14.4, places=1)

        # 2. Sub-cent fractional ($0.0001) round-trip fees
        rt_sub = strategy.compute_round_trip_fees(
            0.28, 0.35, Decimal("0.78"), subcent=True
        )
        self.assertEqual(rt_sub["entry_fee"], Decimal("0.0028"))
        self.assertEqual(rt_sub["exit_fee"], Decimal("0.0032"))
        self.assertEqual(rt_sub["total_fee"], Decimal("0.0060"))
        self.assertEqual(rt_sub["net_profit_exact"], Decimal("0.0440"))

        # 3. Baseline fair+1c when ask sits higher
        base = strategy.compute_scalp_target(
            entry_price=0.45,
            contracts=10,
            fair_prob=0.52,
            current_bid=0.46,
            current_ask=0.58,
            min_profit_cents=2,
        )
        self.assertTrue(base["eligible"])
        self.assertEqual(base["target_price"], Decimal("0.53"))
        self.assertEqual(base["profit_cents"], 8)

        # 4. Competing ask undercut (ask - 1c) when >= max(entry + min_profit, fair)
        undercut = strategy.compute_scalp_target(
            entry_price=0.45,
            contracts=10,
            fair_prob=0.54,
            current_bid=0.48,
            current_ask=0.55,
            min_profit_cents=2,
        )
        self.assertTrue(undercut["eligible"])
        self.assertEqual(undercut["target_price"], Decimal("0.54"))

        # 5. Rising book post-only clamp (strictly above live bid, even if ask = bid + 1c)
        rising = strategy.compute_scalp_target(
            entry_price=0.45,
            contracts=10,
            fair_prob=0.50,
            current_bid=0.55,
            current_ask=0.56,
            min_profit_cents=2,
        )
        self.assertTrue(rising["eligible"])
        self.assertTrue(rising["is_post_only_valid"])
        self.assertEqual(rising["target_price"], Decimal("0.56"))

        # 6. 99c bid cannot place post-only sell
        at_cap = strategy.compute_scalp_target(
            entry_price=0.80,
            contracts=5,
            fair_prob=0.90,
            current_bid=0.99,
            current_ask=None,
            min_profit_cents=2,
        )
        self.assertFalse(at_cap["eligible"])
        self.assertFalse(at_cap["is_post_only_valid"])
        self.assertIn("99¢", str(at_cap["reason"]))

        # 7. Whole-cent 1-contract fee bump vs sub-cent no-bump
        whole_bump = strategy.compute_scalp_target(
            entry_price=0.48,
            contracts=1,
            fair_prob=0.49,
            current_bid=0.48,
            current_ask=0.55,
            min_profit_cents=2,
            subcent=False,
        )
        self.assertTrue(whole_bump["eligible"])
        self.assertEqual(whole_bump["target_price"], Decimal("0.51"))
        self.assertEqual(whole_bump["net_profit"], Decimal("0.01"))

        sub_nobump = strategy.compute_scalp_target(
            entry_price=0.48,
            contracts=1,
            fair_prob=0.49,
            current_bid=0.48,
            current_ask=0.55,
            min_profit_cents=2,
            subcent=True,
        )
        self.assertTrue(sub_nobump["eligible"])
        self.assertEqual(sub_nobump["target_price"], Decimal("0.50"))
        self.assertGreater(sub_nobump["net_profit_exact"], Decimal("0.0000"))

        # 8. Sharp vs consensus/pair source classifier
        self.assertTrue(strategy.is_sharp_book_source("sharp (lowvig, pinnacle)"))
        self.assertTrue(strategy.is_sharp_book_source("pinnacle"))
        self.assertFalse(strategy.is_sharp_book_source("consensus (fanduel, draftkings)"))
        self.assertFalse(strategy.is_sharp_book_source("pair:ml_parity"))
        self.assertFalse(strategy.is_sharp_book_source(""))

    def test_scalp_config_defaults_validation_and_prod_warning(self) -> None:
        s_def = config.load_settings(env={})
        self.assertFalse(s_def.auto_scalp_enabled)
        self.assertEqual(s_def.scalp_min_profit_cents, 2)
        self.assertEqual(s_def.scalp_cancel_before_start_mins, 10)

        s_custom = config.load_settings(
            env={
                "SPREAD_AUTO_SCALP_ENABLED": "true",
                "SPREAD_SCALP_MIN_PROFIT_CENTS": "3",
                "SPREAD_SCALP_CANCEL_BEFORE_START_MINS": "15",
            }
        )
        self.assertTrue(s_custom.auto_scalp_enabled)
        self.assertEqual(s_custom.scalp_min_profit_cents, 3)
        self.assertEqual(s_custom.scalp_cancel_before_start_mins, 15)

        for bad in (
            {"SPREAD_AUTO_SCALP_ENABLED": "maybe"},
            {"SPREAD_SCALP_MIN_PROFIT_CENTS": "0"},
            {"SPREAD_SCALP_MIN_PROFIT_CENTS": "51"},
            {"SPREAD_SCALP_CANCEL_BEFORE_START_MINS": "-1"},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    config.load_settings(env=bad)

        pem = self.tmp / "kalshi.pem"
        pem.write_text("dummy", encoding="utf-8")
        s_prod = config.load_settings(
            env={
                "TRADING_MODE": "prod",
                "KALSHI_API_KEY_ID": "kid",
                "KALSHI_PRIVATE_KEY_PATH": str(pem),
                "SPREAD_AUTO_SCALP_ENABLED": "true",
            }
        )
        warnings = s_prod.validate_startup()
        self.assertTrue(any("SPREAD_AUTO_SCALP_ENABLED=true" in w for w in warnings))

    def test_paper_resting_maker_sell_partial_fractional_amend_cancel_and_settlement(
        self,
    ) -> None:
        future = (datetime.now(UTC) + timedelta(hours=6)).isoformat()
        now = datetime.now(UTC).isoformat()
        with db.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO edges (
                    kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, status, updated_at
                ) VALUES ('KX-SCALP-YES', 'YES', 'NBA', 'ML', 'LAL @ BOS', ?, 'Boston Celtics', 0.49, 0.56, 0.01, 0.06, 'sharp (pinnacle)', 100, 'placed', ?)
                """,
                (future, now),
            )
            conn.execute(
                """
                INSERT INTO edges (
                    kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, status, updated_at
                ) VALUES ('KX-SCALP-NO', 'NO', 'NHL', 'ML', 'NYR @ NJD', ?, 'New Jersey Devils', 0.42, 0.49, 0.01, 0.06, 'sharp (lowvig)', 100, 'placed', ?)
                """,
                (future, now),
            )

        # Seed filled paper BUY lots: 10x YES @ 0.48 (fee 0.05) and 5x NO @ 0.41 (fee 0.03)
        buy_yes = db.record_paper_order(
            ticker="KX-SCALP-YES",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="yes",
            price="0.48",
            contracts=10,
            cost="4.80",
            fair_prob=0.56,
            status="filled",
            fee_dollars="0.05",
            book_source="sharp (pinnacle)",
            commence_time=future,
        )
        buy_no = db.record_paper_order(
            ticker="KX-SCALP-NO",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="no",
            price="0.41",
            contracts=5,
            cost="2.05",
            fair_prob=0.49,
            status="filled",
            fee_dollars="0.03",
            book_source="sharp (lowvig)",
            commence_time=future,
        )
        # Cash = 100.00 - (4.80 + 0.05) - (2.05 + 0.03) = 93.07
        self.assertEqual(db.get_paper_cash(), Decimal("93.07"))
        daily_before = db.get_local_daily_spend("paper")

        # 1. Fail closed when live quote fails, and reject crossing live best bid (YES & NO)
        with patch.object(
            kalshi.kalshi_client,
            "get_live_market_quote",
            side_effect=RuntimeError("network down"),
        ):
            fail_q = kalshi.kalshi_client.close_position(
                "KX-SCALP-YES", "YES", 4, 0.56, post_only=True
            )
            self.assertFalse(fail_q["ok"])
            self.assertIn("fail-closed", fail_q["error"])

        with patch.object(
            kalshi.kalshi_client,
            "get_live_market_quote",
            return_value={
                "bid": 0.52,
                "ask": 0.58,
                "no_bid": 0.42,
                "no_ask": 0.48,
                "fractional_enabled": False,
            },
        ):
            cross_yes = kalshi.kalshi_client.close_position(
                "KX-SCALP-YES", "YES", 4, 0.52, post_only=True
            )
            self.assertFalse(cross_yes["ok"])
            self.assertIn("cross live YES bid", cross_yes["error"])

            cross_no = kalshi.kalshi_client.close_position(
                "KX-SCALP-NO", "NO", 5, 0.42, post_only=True
            )
            self.assertFalse(cross_no["ok"])
            self.assertIn("cross live NO bid", cross_no["error"])

            # 2. Place partial resting YES maker exit (4 of 10 @ 0.57) and full NO maker exit (5 @ 0.50)
            ok_yes = kalshi.kalshi_client.close_position(
                "KX-SCALP-YES", "YES", 4, 0.57, post_only=True
            )
            self.assertTrue(ok_yes["ok"])
            self.assertEqual(ok_yes["status"], "resting")
            self.assertEqual(ok_yes["fee"], "0.0172")

            ok_no = kalshi.kalshi_client.close_position(
                "KX-SCALP-NO", "NO", 5, 0.50, post_only=True
            )
            self.assertTrue(ok_no["ok"])

            # Oversell blocked (only 6 unencumbered YES left, trying 7)
            oversell = kalshi.kalshi_client.close_position(
                "KX-SCALP-YES", "YES", 7, 0.58, post_only=True
            )
            self.assertFalse(oversell["ok"])
            self.assertIn("exceeds available unencumbered", oversell["error"])

        # Resting SELL does not reduce paper cash or inflate daily spend
        self.assertEqual(db.get_paper_cash(), Decimal("93.07"))
        self.assertEqual(db.get_local_daily_spend("paper"), daily_before)

        # Resting SELLs show cleanly in list_resting_orders()
        with patch("spread.stream.hydrate_quotes_batch", return_value={}):
            resting = kalshi.kalshi_client.list_resting_orders()
        sell_yes_row = next(
            o for o in resting if o["ticker"] == "KX-SCALP-YES" and o["action"] == "SELL"
        )
        self.assertTrue(sell_yes_row["post_only"])
        self.assertEqual(sell_yes_row["book_side"], "ask")
        sell_no_row = next(
            o for o in resting if o["ticker"] == "KX-SCALP-NO" and o["action"] == "SELL"
        )
        self.assertEqual(sell_no_row["book_side"], "bid")

        # Amend resting YES sell price 0.57 -> 0.56 and qty 4 -> 5
        amend_ok = kalshi.kalshi_client.amend_order(
            sell_yes_row["id"],
            "KX-SCALP-YES",
            0.56,
            5,
            side="ask",
            outcome_side="YES",
            action="SELL",
        )
        self.assertTrue(amend_ok["ok"])
        amend_bad = kalshi.kalshi_client.amend_order(
            sell_yes_row["id"],
            "KX-SCALP-YES",
            0.56,
            11,
            side="ask",
            outcome_side="YES",
            action="SELL",
        )
        self.assertFalse(amend_bad["ok"])

        # Non-crossing quotes leave resting sells resting
        self.assertEqual(
            paper.try_fill_resting_paper_orders_for_quote("KX-SCALP-YES", 0.55, 0.57), 0
        )
        self.assertEqual(
            paper.try_fill_resting_paper_orders_for_quote("KX-SCALP-NO", 0.51, 0.53), 0
        )

        # Crossing quotes fill both resting sells (YES bid=0.56, NO bid=1-0.50=0.50 when yes_ask=0.50)
        self.assertEqual(
            paper.try_fill_resting_paper_orders_for_quote("KX-SCALP-YES", 0.56, 0.58), 1
        )
        self.assertEqual(
            paper.try_fill_resting_paper_orders_for_quote("KX-SCALP-NO", 0.48, 0.50), 1
        )

        # Check partial split YES: 5 kept filled (fee 0.03), 5 closed (fee 0.02, exit_fee 0.0216) -> pnl 0.36
        kept_yes = db.get_paper_order(buy_yes)
        assert kept_yes is not None
        self.assertEqual(kept_yes["status"], "filled")
        self.assertEqual(kept_yes["contracts"], 5)
        self.assertEqual(kept_yes["fee_dollars"], "0.03")

        closed_yes = [
            r
            for r in db.get_paper_orders(("closed",), order_action="buy")
            if r["kalshi_ticker"] == "KX-SCALP-YES"
        ][0]
        self.assertEqual(closed_yes["exit_price_dollars"], "0.56")
        self.assertEqual(closed_yes["exit_fee_dollars"], "0.0216")
        # 5 * 0.56 = 2.80 - cost 2.40 - entry_fee 0.02 - exit_fee 0.0216 = 0.3584 -> 0.36
        self.assertEqual(closed_yes["settled_pnl_dollars"], "0.36")

        # Check NO filled sell: 5 * 0.50 = 2.50 - 2.05 - 0.03 - 0.0219 = 0.3981 -> 0.40
        closed_no = db.get_paper_order(buy_no)
        assert closed_no is not None
        self.assertEqual(closed_no["status"], "closed")
        self.assertEqual(closed_no["settled_pnl_dollars"], "0.40")
        sell_no_db = db.get_paper_order(int(sell_no_row["id"]))
        assert sell_no_db is not None
        self.assertEqual(sell_no_db["status"], "executed")

        # Cash = 100.00 - locked(2.40 + 0.03) + 0.36 + 0.40 = 98.33
        self.assertEqual(db.get_paper_cash(), Decimal("98.33"))

        # Place another resting YES sell (for remaining 5), cancel it, ensure edge stays 'placed'
        with patch.object(
            kalshi.kalshi_client,
            "get_live_market_quote",
            return_value={"bid": 0.52, "ask": 0.58, "fractional_enabled": False},
        ):
            extra_sell = kalshi.kalshi_client.close_position(
                "KX-SCALP-YES", "YES", 5, 0.60, post_only=True
            )
            self.assertTrue(extra_sell["ok"])
            cancel_res = kalshi.kalshi_client.cancel_order(
                str(extra_sell["paper_order_id"]), "KX-SCALP-YES"
            )
            self.assertTrue(cancel_res["ok"])
        edge_after = db.get_edge("KX-SCALP-YES", side="YES")
        assert edge_after is not None
        self.assertEqual(edge_after["status"], "placed")

        # Place resting YES sell @ 0.65, then finalize market -> unfilled sell canceled & remaining 5 YES settled!
        with patch.object(
            kalshi.kalshi_client,
            "get_live_market_quote",
            return_value={"bid": 0.52, "ask": 0.58, "fractional_enabled": False},
        ):
            unfilled_sell = kalshi.kalshi_client.close_position(
                "KX-SCALP-YES", "YES", 5, 0.65, post_only=True
            )
            self.assertTrue(unfilled_sell["ok"])

        settle_summary = paper.settle_paper_markets(
            batch_fetcher=lambda _t: {
                "KX-SCALP-YES": {
                    "ticker": "KX-SCALP-YES",
                    "status": "finalized",
                    "result": "yes",
                    "yes_bid_dollars": "0.52",
                    "yes_ask_dollars": "0.58",
                }
            }
        )
        self.assertEqual(settle_summary["canceled"], 1)
        self.assertEqual(settle_summary["settled"], 1)
        unfilled_db = db.get_paper_order(int(unfilled_sell["paper_order_id"]))
        assert unfilled_db is not None
        self.assertEqual(unfilled_db["status"], "canceled")
        settled_yes = db.get_paper_order(buy_yes)
        assert settled_yes is not None
        self.assertEqual(settled_yes["status"], "settled")
        self.assertEqual(settled_yes["settled_pnl_dollars"], "2.57")

        # 3. Fractional $0.0001 sub-cent resting paper sell
        frac_id = db.record_paper_order(
            ticker="KX-SCALP-FRAC",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="yes",
            price="0.28",
            contracts=Decimal("1.25"),
            cost="0.35",
            fair_prob=0.38,
            status="filled",
            fee_dollars="0.0045",
        )
        with patch.object(
            kalshi.kalshi_client,
            "get_live_market_quote",
            return_value={"bid": 0.30, "ask": 0.36, "fractional_enabled": True},
        ):
            frac_sell = kalshi.kalshi_client.close_position(
                "KX-SCALP-FRAC", "YES", 0.50, 0.35, post_only=True
            )
            self.assertTrue(frac_sell["ok"])
            self.assertEqual(frac_sell["fee"], "0.002")
        self.assertEqual(
            paper.try_fill_resting_paper_orders_for_quote("KX-SCALP-FRAC", 0.35, 0.37), 1
        )
        kept_frac = db.get_paper_order(frac_id)
        assert kept_frac is not None
        self.assertEqual(kept_frac["contracts"], 0.75)
        self.assertEqual(kept_frac["fee_dollars"], "0.0027")

    def test_prod_post_only_exit_ws_fill_and_settlement_sync(self) -> None:
        kalshi.TRADING_MODE = "prod"
        kalshi.kalshi_client.configured = True
        future = (datetime.now(UTC) + timedelta(hours=5)).isoformat()
        now = datetime.now(UTC).isoformat()

        with db.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO edges (
                    kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, status, updated_at
                ) VALUES ('KX-PROD-SCALP', 'YES', 'NBA', 'ML', 'NYK @ BOS', ?, 'Boston Celtics', 0.49, 0.56, 0.01, 0.06, 'sharp (pinnacle)', 100, 'placed', ?)
                """,
                (future, now),
            )
        db.record_order(
            ticker="KX-PROD-SCALP",
            env="prod",
            side="yes",
            price="0.48",
            contracts=10,
            cost="4.80",
            fair_prob=0.56,
            order_id="PROD-BUY-1",
            strategy="maker_1c_2pct",
            order_style="maker",
            fee_dollars="0.05",
            commence_time=future,
            book_source="sharp (pinnacle)",
        )
        db.mark_order_filled("PROD-BUY-1")

        captured_payloads: list[dict] = []

        def _fake_post(ticker: str, payload: dict, required_dollars: Decimal) -> dict:
            captured_payloads.append(payload)
            return {"order_id": f"PROD-EXIT-{len(captured_payloads)}"}

        with (
            patch.object(
                kalshi.kalshi_client,
                "get_live_market_quote",
                return_value={
                    "bid": 0.52,
                    "ask": 0.58,
                    "no_bid": 0.42,
                    "no_ask": 0.48,
                    "fractional_enabled": False,
                },
            ),
            patch.object(
                kalshi.kalshi_client,
                "_post_order_with_shard_retry",
                side_effect=_fake_post,
            ),
        ):
            # Bid crossing rejected
            bad = kalshi.kalshi_client.close_position(
                "KX-PROD-SCALP", "YES", 10, 0.52, post_only=True
            )
            self.assertFalse(bad["ok"])

            # Valid post-only exit sends post_only=True and records sell order intent
            ok = kalshi.kalshi_client.close_position(
                "KX-PROD-SCALP", "YES", 10, 0.57, post_only=True
            )
            self.assertTrue(ok["ok"])
            self.assertTrue(ok["post_only"])
            self.assertTrue(captured_payloads[0]["post_only"])
            self.assertEqual(captured_payloads[0]["side"], "ask")
            self.assertEqual(captured_payloads[0]["price"], "0.5700")

        sell_row = db.get_order_by_kalshi_id("PROD-EXIT-1")
        assert sell_row is not None
        self.assertEqual(sell_row["order_action"], "sell")
        self.assertEqual(sell_row["post_only"], 1)

        # WS fill closes underlying prod buy and marks sell executed
        with patch.object(stream.alert_manager, "notify_fill", return_value=True):
            asyncio.run(
                stream._process_ws_payload(
                    {
                        "type": "fill",
                        "msg": {
                            "order_id": "PROD-EXIT-1",
                            "market_ticker": "KX-PROD-SCALP",
                            "side": "yes",
                            "yes_price_dollars": "0.57",
                            "count_fp": "10.00",
                            "fee_cost": "0.05",
                            "is_filled": True,
                        },
                    },
                    None,
                )
            )
        buy_closed = db.get_order_by_kalshi_id("PROD-BUY-1")
        assert buy_closed is not None
        self.assertEqual(buy_closed["status"], "closed")
        self.assertEqual(buy_closed["exit_price_dollars"], "0.57")
        self.assertEqual(buy_closed["exit_fee_dollars"], "0.05")
        # 5.70 - 4.80 - 0.05 - 0.05 = 0.80
        self.assertEqual(buy_closed["settled_pnl_dollars"], "0.80")
        sell_done = db.get_order_by_kalshi_id("PROD-EXIT-1")
        assert sell_done is not None
        self.assertEqual(sell_done["status"], "executed")

        # sync_prod_settlements reconciles open prod SELL orders via get_order_status
        db.record_order(
            ticker="KX-PROD-SYNC",
            env="prod",
            side="yes",
            price="0.40",
            contracts=10,
            cost="4.00",
            fair_prob=0.48,
            order_id="PROD-BUY-2",
            strategy="maker_1c_2pct",
            order_style="maker",
            fee_dollars="0.04",
            commence_time=future,
        )
        db.mark_order_filled("PROD-BUY-2")
        db.record_order(
            ticker="KX-PROD-SYNC",
            env="prod",
            side="yes",
            price="0.50",
            contracts=10,
            cost="5.00",
            fair_prob=0.48,
            order_id="PROD-EXIT-2",
            strategy="maker_scalp",
            order_style="maker",
            fee_dollars="0.05",
            commence_time=future,
            order_action="sell",
            post_only=True,
        )
        sync_res = analytics.sync_prod_settlements(
            batch_fetcher=lambda _t: {
                "KX-PROD-SYNC": {"ticker": "KX-PROD-SYNC", "status": "open"}
            },
            order_fetcher=lambda oid: (
                {
                    "status": "executed",
                    "fill_count": 10,
                    "remaining_count": 0,
                    "fee_dollars": "0.04",
                }
                if oid == "PROD-EXIT-2"
                else None
            ),
        )
        self.assertEqual(sync_res["filled"], 1)
        buy2 = db.get_order_by_kalshi_id("PROD-BUY-2")
        assert buy2 is not None
        self.assertEqual(buy2["status"], "closed")
        self.assertEqual(buy2["settled_pnl_dollars"], "0.92")  # 5.00 - 4.00 - 0.04 - 0.04

    def test_opt_in_auto_scalp_sharp_only_idempotent_and_prestart_cancel(self) -> None:
        far_future = (datetime.now(UTC) + timedelta(hours=3)).isoformat()
        soon_start = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()

        # 1. Disabled by default: paper buy fill does NOT submit resting sell
        kalshi.AUTO_SCALP_ENABLED = False
        b_off = db.record_paper_order(
            ticker="KX-AUTO-OFF",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="yes",
            price="0.45",
            contracts=10,
            cost="4.50",
            fair_prob=0.52,
            status="resting",
            fee_dollars="0.05",
            book_source="sharp (pinnacle)",
            commence_time=far_future,
        )
        paper.try_fill_resting_paper_orders_for_quote("KX-AUTO-OFF", 0.44, 0.45)
        self.assertEqual(db.get_resting_sell_contracts("paper", "KX-AUTO-OFF", "YES"), Decimal("0.00"))
        self.assertEqual(db.get_paper_order(b_off)["status"], "filled")  # type: ignore[index]

        # 2. Enabled: skips consensus & pair:*, submits for sharp far-start, skips inside cutoff
        kalshi.AUTO_SCALP_ENABLED = True
        kalshi.SCALP_MIN_PROFIT_CENTS = 2
        kalshi.SCALP_CANCEL_BEFORE_START_MINS = 10

        db.record_paper_order(
            ticker="KX-AUTO-CONS",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="yes",
            price="0.45",
            contracts=10,
            cost="4.50",
            fair_prob=0.52,
            status="resting",
            fee_dollars="0.05",
            book_source="consensus (fanduel, draftkings)",
            commence_time=far_future,
        )
        db.record_paper_order(
            ticker="KX-AUTO-PAIR",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="yes",
            price="0.45",
            contracts=10,
            cost="4.50",
            fair_prob=0.52,
            status="resting",
            fee_dollars="0.05",
            book_source="pair:ml_parity",
            commence_time=far_future,
        )
        db.record_paper_order(
            ticker="KX-AUTO-SOON",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="yes",
            price="0.45",
            contracts=10,
            cost="4.50",
            fair_prob=0.52,
            status="resting",
            fee_dollars="0.05",
            book_source="sharp (pinnacle)",
            commence_time=soon_start,
        )
        sharp_id = db.record_paper_order(
            ticker="KX-AUTO-SHARP",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="yes",
            price="0.45",
            contracts=10,
            cost="4.50",
            fair_prob=0.52,
            status="resting",
            fee_dollars="0.05",
            book_source="sharp (lowvig, pinnacle)",
            commence_time=far_future,
        )

        paper.try_fill_resting_paper_orders_for_quote("KX-AUTO-CONS", 0.44, 0.45)
        paper.try_fill_resting_paper_orders_for_quote("KX-AUTO-PAIR", 0.44, 0.45)
        paper.try_fill_resting_paper_orders_for_quote("KX-AUTO-SOON", 0.44, 0.45)
        paper.try_fill_resting_paper_orders_for_quote("KX-AUTO-SHARP", 0.44, 0.45)

        self.assertEqual(db.get_resting_sell_contracts("paper", "KX-AUTO-CONS", "YES"), Decimal("0.00"))
        self.assertEqual(db.get_resting_sell_contracts("paper", "KX-AUTO-PAIR", "YES"), Decimal("0.00"))
        self.assertEqual(db.get_resting_sell_contracts("paper", "KX-AUTO-SOON", "YES"), Decimal("0.00"))
        self.assertEqual(db.get_resting_sell_contracts("paper", "KX-AUTO-SHARP", "YES"), Decimal("10.00"))

        # Idempotent on duplicate call
        dup = kalshi.kalshi_client.maybe_submit_auto_scalp(
            "paper",
            paper_order_id=sharp_id,
            live_quote_override={"bid": 0.44, "ask": 0.48, "fractional_enabled": False},
        )
        self.assertIsNone(dup)

        # Pre-start cancel guard cancels resting exit inside cutoff while keeping filled BUY
        resting_sharp_sell = db.get_paper_orders(("resting",), order_action="sell")[0]
        self.assertEqual(resting_sharp_sell["price_dollars"], "0.53")
        canceled_n = paper.cancel_prestart_resting_exits(
            "paper",
            now=datetime.fromisoformat(far_future) - timedelta(minutes=8),
        )
        self.assertEqual(canceled_n, 1)
        self.assertEqual(db.get_resting_sell_contracts("paper", "KX-AUTO-SHARP", "YES"), Decimal("0.00"))
        self.assertEqual(db.get_paper_order(sharp_id)["status"], "filled")  # type: ignore[index]

        # 3. Prod WS fill auto-scalp + pre-start cancel
        kalshi.TRADING_MODE = "prod"
        kalshi.kalshi_client.configured = True
        db.record_order(
            ticker="KX-PROD-AUTO",
            env="prod",
            side="yes",
            price="0.46",
            contracts=10,
            cost="4.60",
            fair_prob=0.54,
            order_id="PROD-AUTO-BUY",
            strategy="maker_1c_2pct",
            order_style="maker",
            fee_dollars="0.05",
            commence_time=far_future,
            book_source="sharp (pinnacle)",
        )
        with (
            patch.object(
                kalshi.kalshi_client,
                "get_live_market_quote",
                return_value={"bid": 0.46, "ask": 0.56, "fractional_enabled": False},
            ),
            patch.object(
                kalshi.kalshi_client,
                "_post_order_with_shard_retry",
                return_value={"order_id": "PROD-AUTO-EXIT"},
            ) as mock_post,
            patch.object(stream.alert_manager, "notify_fill", return_value=True),
        ):
            asyncio.run(
                stream._process_ws_payload(
                    {
                        "type": "fill",
                        "msg": {
                            "order_id": "PROD-AUTO-BUY",
                            "market_ticker": "KX-PROD-AUTO",
                            "side": "yes",
                            "yes_price_dollars": "0.46",
                            "count_fp": "10.00",
                            "is_filled": True,
                        },
                    },
                    None,
                )
            )
        mock_post.assert_called_once()
        prod_sell = db.get_order_by_kalshi_id("PROD-AUTO-EXIT")
        assert prod_sell is not None
        self.assertEqual(prod_sell["order_action"], "sell")
        self.assertEqual(prod_sell["price_dollars"], "0.55")

        with patch.object(kalshi.kalshi_client, "request", return_value={}) as mock_del:
            prod_canc = paper.cancel_prestart_resting_exits(
                "prod",
                now=datetime.fromisoformat(far_future) - timedelta(minutes=5),
            )
        self.assertEqual(prod_canc, 1)
        mock_del.assert_called_once()
        self.assertEqual(db.get_order_by_kalshi_id("PROD-AUTO-EXIT")["status"], "canceled")  # type: ignore[index]

    def test_scalp_vs_hold_analytics_and_http_ui(self) -> None:
        base_dt = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
        future = (datetime.now(UTC) + timedelta(hours=6)).isoformat()

        # Insert 1 scalped (2h lockup) + 1 held (24h lockup) settled paper trade
        p_scalp = db.record_paper_order(
            ticker="KX-HIST-SCALP",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="yes",
            price="0.48",
            contracts=10,
            cost="4.80",
            fair_prob=0.56,
            status="filled",
            fee_dollars="0.05",
            sport="NBA",
            market_type="ML",
            matchup="LAL @ BOS",
            team="Boston Celtics",
            book_source="sharp (pinnacle)",
            commence_time=future,
        )
        db.close_paper_position(
            "KX-HIST-SCALP",
            Decimal("0.56"),
            contracts=10,
            exit_fee=Decimal("0.05"),
            side="YES",
            closed_at=(base_dt + timedelta(hours=2)).isoformat(),
        )
        p_held = db.record_paper_order(
            ticker="KX-HIST-HELD",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="yes",
            price="0.50",
            contracts=10,
            cost="5.00",
            fair_prob=0.56,
            status="filled",
            fee_dollars="0.05",
            sport="NBA",
            market_type="ML",
            matchup="NYK @ MIA",
            team="Miami Heat",
            book_source="sharp (pinnacle)",
            commence_time=future,
        )
        db.settle_paper_order(
            p_held,
            pnl_dollars="4.95",
            result="yes",
            closing_price=0.55,
            settled_at=(base_dt + timedelta(hours=24)).isoformat(),
        )
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE paper_orders SET created_at = ?, filled_at = ? WHERE id IN (?, ?)",
                (base_dt.isoformat(), base_dt.isoformat(), p_scalp, p_held),
            )

        proof = analytics.get_proof_diagnostics("paper")
        cohorts = {r["cohort_key"]: r for r in proof["scalp_vs_hold"]}
        self.assertEqual(cohorts["closed"]["trades"], 1)
        self.assertEqual(cohorts["closed"]["pnl"], "+0.70")
        self.assertEqual(cohorts["closed"]["fees"], "0.10")
        self.assertAlmostEqual(cohorts["closed"]["avg_lockup_hours"], 2.0, places=1)
        self.assertAlmostEqual(cohorts["closed"]["weekly_turnover"], 84.0, places=1)
        self.assertEqual(cohorts["settled"]["trades"], 1)
        self.assertEqual(cohorts["settled"]["pnl"], "+4.95")
        self.assertAlmostEqual(cohorts["settled"]["avg_lockup_hours"], 24.0, places=1)
        self.assertEqual(cohorts["all"]["trades"], 2)

        # Active position for HTTP Positions / Orders UI tests
        db.record_paper_order(
            ticker="KX-UI-SCALP",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="yes",
            price="0.48",
            contracts=10,
            cost="4.80",
            fair_prob=0.56,
            status="filled",
            fee_dollars="0.05",
            sport="NBA",
            market_type="ML",
            matchup="GSW @ DEN",
            team="Denver Nuggets",
            book_source="sharp (pinnacle)",
            commence_time=future,
        )

        env = {
            "SPREAD_DISABLE_STREAM": "true",
            "SPREAD_AUTH_MODE": "disabled",
            "SPREAD_ALLOW_INSECURE_LOCAL": "true",
            "SPREAD_COOKIE_SECURE": "false",
        }
        with (
            patch.dict(os.environ, env, clear=False),
            patch(
                "spread.stream.hydrate_quotes_batch",
                return_value={
                    "KX-UI-SCALP": {
                        "bid": 0.50,
                        "ask": 0.60,
                        "title": "GSW @ DEN",
                        "subtitle": "Denver Nuggets",
                        "fractional_enabled": False,
                    }
                },
            ),
            patch.object(
                kalshi.kalshi_client,
                "get_live_market_quote",
                return_value={
                    "bid": 0.50,
                    "ask": 0.60,
                    "no_bid": 0.40,
                    "no_ask": 0.50,
                    "title": "GSW @ DEN",
                    "subtitle": "Denver Nuggets",
                    "fractional_enabled": False,
                },
            ),
        ):
            with TestClient(app) as client:
                dash = client.get("/")
                self.assertEqual(dash.status_code, 200)
                self.assertIn("[MAKER POST-ONLY]", dash.text)
                self.assertIn("fillMakerExitForm", dash.text)
                csrf = re.search(
                    r'hx-headers=\'\{"X-CSRF-Token": "([^"]+)"\}\'', dash.text
                )
                assert csrf is not None
                hdr = {"X-CSRF-Token": csrf.group(1)}

                pos_resp = client.get("/positions")
                self.assertEqual(pos_resp.status_code, 200)
                self.assertIn("List Maker Exit (+9¢)", pos_resp.text)
                self.assertIn("Maker Scalp", pos_resp.text)
                self.assertIn("Net $+0.81", pos_resp.text)

                live_resp = client.get("/positions/live")
                self.assertEqual(live_resp.status_code, 200)
                live_pos = live_resp.json()["positions"]["KX-UI-SCALP:YES"]
                self.assertEqual(live_pos["scalp_price"], "0.57")
                self.assertEqual(live_pos["scalp_net_profit"], "+0.81")

                close_resp = client.post(
                    "/positions/KX-UI-SCALP/close",
                    data={
                        "side": "YES",
                        "contracts": "10",
                        "price": "0.57",
                        "post_only": "true",
                    },
                    headers=hdr,
                )
                self.assertEqual(close_resp.status_code, 200)
                self.assertIn("Listed maker exit:", close_resp.text)
                self.assertIn("Resting Exit: 10x @ $0.57", close_resp.text)

                orders_resp = client.get("/orders")
                self.assertEqual(orders_resp.status_code, 200)
                self.assertIn("SELL YES", orders_resp.text)
                self.assertIn("POST-ONLY", orders_resp.text)

                diag_resp = client.get("/history?section=diagnostics")
                self.assertEqual(diag_resp.status_code, 200)
                self.assertIn("Scalped vs. Held Capital Efficiency", diag_resp.text)
                self.assertIn("Scalped (Closed)", diag_resp.text)

                jour_resp = client.get("/history?section=journal")
                self.assertEqual(jour_resp.status_code, 200)
                self.assertIn("Exit $0.56", jour_resp.text)
