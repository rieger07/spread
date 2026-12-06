import asyncio
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from spread import analytics, config, db, kalshi, paper, quoter, security, stream
from spread.app import app


class Phase8MarketMakerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.db_path = self.tmp / "test_phase8_mm.db"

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
        self._orig_mm_enabled = kalshi.MM_ENABLED
        self._orig_mm_min_width = kalshi.MM_MIN_WIDTH_CENTS
        self._orig_mm_safety = kalshi.MM_SAFETY_BUFFER_CENTS
        self._orig_mm_target = kalshi.MM_TARGET_MARGIN_CENTS
        self._orig_mm_max_mkt = kalshi.MM_MAX_MARKET_DOLLARS
        self._orig_mm_quote_usd = kalshi.MM_QUOTE_DOLLARS
        self._orig_mm_max_conc = kalshi.MM_MAX_CONCURRENT_MARKETS
        self._orig_mm_toxic = kalshi.MM_TOXIC_JUMP_CENTS
        self._orig_mm_cutoff = kalshi.MM_CUTOFF_MINS
        self._orig_mm_daily_loss = kalshi.MM_MAX_DAILY_LOSS
        self._orig_mm_fair_age = kalshi.MM_FAIR_MAX_AGE_MINS
        self._orig_mm_min_rt = kalshi.MM_MIN_PAPER_ROUNDTRIPS
        self._orig_mm_whitelist = kalshi.MM_WHITELIST
        self._orig_configured = kalshi.kalshi_client.configured
        self._orig_http = kalshi.kalshi_client.http

        db.DB_PATH = self.db_path
        db.PAPER_STARTING_CASH = Decimal("200.00")
        db.init_db()
        kalshi.TRADING_MODE = "paper"
        kalshi.MAX_ORDER_DOLLARS = Decimal("5.00")
        kalshi.MAX_DAILY_SPEND_DOLLARS = Decimal("50.00")
        kalshi.MIN_CASH_RESERVE_DOLLARS = Decimal("10.00")
        kalshi.PREVENT_DUPLICATE_TICKER = True
        kalshi.ALLOW_FRACTIONAL_CONTRACTS = True
        kalshi.SUBCENT_FEES = True
        kalshi.AUTO_SCALP_ENABLED = False
        kalshi.MM_ENABLED = False
        kalshi.MM_MIN_WIDTH_CENTS = 6
        kalshi.MM_SAFETY_BUFFER_CENTS = 2
        kalshi.MM_TARGET_MARGIN_CENTS = 2
        kalshi.MM_MAX_MARKET_DOLLARS = Decimal("5.00")
        kalshi.MM_QUOTE_DOLLARS = Decimal("2.00")
        kalshi.MM_MAX_CONCURRENT_MARKETS = 3
        kalshi.MM_TOXIC_JUMP_CENTS = 5
        kalshi.MM_CUTOFF_MINS = 15
        kalshi.MM_MAX_DAILY_LOSS = Decimal("5.00")
        kalshi.MM_FAIR_MAX_AGE_MINS = 30
        kalshi.MM_MIN_PAPER_ROUNDTRIPS = 100
        kalshi.MM_WHITELIST = ()
        kalshi.kalshi_client.configured = False
        kalshi.kalshi_client.invalidate_balance_cache()
        kalshi.kalshi_client._orderbook_cache.clear()
        kalshi.kalshi_client._shard_cache.clear()
        quoter.mm_engine.reset_state()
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
        kalshi.MM_ENABLED = self._orig_mm_enabled
        kalshi.MM_MIN_WIDTH_CENTS = self._orig_mm_min_width
        kalshi.MM_SAFETY_BUFFER_CENTS = self._orig_mm_safety
        kalshi.MM_TARGET_MARGIN_CENTS = self._orig_mm_target
        kalshi.MM_MAX_MARKET_DOLLARS = self._orig_mm_max_mkt
        kalshi.MM_QUOTE_DOLLARS = self._orig_mm_quote_usd
        kalshi.MM_MAX_CONCURRENT_MARKETS = self._orig_mm_max_conc
        kalshi.MM_TOXIC_JUMP_CENTS = self._orig_mm_toxic
        kalshi.MM_CUTOFF_MINS = self._orig_mm_cutoff
        kalshi.MM_MAX_DAILY_LOSS = self._orig_mm_daily_loss
        kalshi.MM_FAIR_MAX_AGE_MINS = self._orig_mm_fair_age
        kalshi.MM_MIN_PAPER_ROUNDTRIPS = self._orig_mm_min_rt
        kalshi.MM_WHITELIST = self._orig_mm_whitelist
        kalshi.kalshi_client.configured = self._orig_configured
        kalshi.kalshi_client.http = self._orig_http
        kalshi.kalshi_client._orderbook_cache.clear()
        kalshi.kalshi_client._shard_cache.clear()
        quoter.mm_engine.reset_state()
        security.login_rate_limiter._attempts.clear()
        self.tmpdir.cleanup()

    def _seed_sharp_edge(
        self,
        ticker: str,
        *,
        fair_yes: float = 0.50,
        yes_bid: float = 0.44,
        yes_ask: float = 0.56,
        commence_offset_mins: int = 120,
        book_source: str = "pinnacle",
        fractional: bool = True,
    ) -> None:
        now_dt = datetime.now(UTC)
        commence = (now_dt + timedelta(minutes=commence_offset_mins)).isoformat()
        db.upsert_edges(
            [
                SimpleNamespace(
                    sport="NBA",
                    market_type="ML",
                    matchup="LAL @ BOS",
                    commence_time=commence,
                    team="BOS",
                    side="YES",
                    fair_prob=fair_yes,
                    kalshi_ticker=ticker,
                    kalshi_ask=yes_ask,
                    est_fee=0.01,
                    net_edge=fair_yes - yes_ask - 0.01,
                    book_source=book_source,
                    volume=1000,
                    fractional_enabled=fractional,
                )
            ]
        )
        db.upsert_kalshi_snapshot(
            ticker=ticker,
            bid=yes_bid,
            ask=yes_ask,
            title="LAL @ BOS",
            subtitle="BOS",
            fractional_enabled=fractional,
            meta_hydrated_at=now_dt.isoformat(),
            updated_at=now_dt.isoformat(),
        )

    def test_config_mm_defaults_and_validation(self) -> None:
        s = config.load_settings({}, load_env_file=False)
        self.assertFalse(s.mm_enabled)
        self.assertEqual(s.mm_min_width_cents, 6)
        self.assertEqual(s.mm_safety_buffer_cents, 2)
        self.assertEqual(s.mm_target_margin_cents, 2)
        self.assertEqual(s.mm_max_market_dollars, Decimal("5.00"))
        self.assertEqual(s.mm_quote_dollars, Decimal("2.00"))
        self.assertEqual(s.mm_max_concurrent_markets, 3)
        self.assertEqual(s.mm_toxic_jump_cents, 5)
        self.assertEqual(s.mm_cutoff_mins, 15)
        self.assertEqual(s.mm_max_daily_loss, Decimal("5.00"))
        self.assertEqual(s.mm_min_paper_roundtrips, 100)
        self.assertEqual(s.mm_whitelist, ())

        s_wl = config.load_settings(
            {
                "SPREAD_MM_WHITELIST": "kxnbagame-26apr01, KXNFLGAME",
                "SPREAD_MM_QUOTE_DOLLARS": "6.00",
                "SPREAD_MM_MAX_MARKET_DOLLARS": "5.00",
            },
            load_env_file=False,
        )
        self.assertEqual(s_wl.mm_whitelist, ("KXNBAGAME-26APR01", "KXNFLGAME"))
        warns = s_wl.validate_startup()
        self.assertTrue(any("SPREAD_MM_QUOTE_DOLLARS" in w for w in warns))

    def test_fair_anchored_quote_pricing_and_eligibility(self) -> None:
        now_dt = datetime.now(UTC)
        future = (now_dt + timedelta(hours=2)).isoformat()

        # Wide book: YES 44c / 56c (12c wide), sharp fair_yes = 0.50
        plan = quoter.compute_two_sided_quotes(
            ticker="KXNBAGAME-26APR01LALBOS-BOS",
            fair_yes=0.50,
            market_yes_bid=0.44,
            market_yes_ask=0.56,
            commence_time=future,
            book_source="pinnacle",
            fair_updated_at=now_dt.isoformat(),
            now=now_dt,
        )
        self.assertTrue(plan.eligible)
        assert plan.yes_bid is not None and plan.no_bid is not None
        assert plan.combined_cost_per_pair is not None
        assert plan.guaranteed_pair_margin is not None
        # Strictly inside spread
        self.assertLess(plan.yes_bid, Decimal("0.56"))
        self.assertLess(plan.no_bid, Decimal("0.56"))
        # Neither side exceeds fair - safety_buffer (0.50 - 0.02 = 0.48)
        self.assertLessEqual(plan.yes_bid, Decimal("0.48"))
        self.assertLessEqual(plan.no_bid, Decimal("0.48"))
        # Combined pair cost + fees <= $0.99
        self.assertLessEqual(plan.combined_cost_per_pair, Decimal("0.9900"))
        self.assertGreater(plan.guaranteed_pair_margin, Decimal("0.0000"))

        # Narrow book rejected
        narrow = quoter.compute_two_sided_quotes(
            ticker="KXNBAGAME-26APR01LALBOS-BOS",
            fair_yes=0.50,
            market_yes_bid=0.49,
            market_yes_ask=0.52,
            min_width_cents=6,
            commence_time=future,
            now=now_dt,
        )
        self.assertFalse(narrow.eligible)
        self.assertIn("width", (narrow.reason or "").lower())

        # Non-sharp book source rejected
        soft = quoter.compute_two_sided_quotes(
            ticker="KXNBAGAME-26APR01LALBOS-BOS",
            fair_yes=0.50,
            market_yes_bid=0.44,
            market_yes_ask=0.56,
            commence_time=future,
            book_source="consensus",
            now=now_dt,
        )
        self.assertFalse(soft.eligible)

        # Stale fair_prob rejected
        stale = quoter.compute_two_sided_quotes(
            ticker="KXNBAGAME-26APR01LALBOS-BOS",
            fair_yes=0.50,
            market_yes_bid=0.44,
            market_yes_ask=0.56,
            commence_time=future,
            fair_updated_at=(now_dt - timedelta(minutes=45)).isoformat(),
            max_fair_age_mins=30,
            now=now_dt,
        )
        self.assertFalse(stale.eligible)
        self.assertIn("stale", (stale.reason or "").lower())

        # Pre-game cutoff rejected
        soon = quoter.compute_two_sided_quotes(
            ticker="KXNBAGAME-26APR01LALBOS-BOS",
            fair_yes=0.50,
            market_yes_bid=0.44,
            market_yes_ask=0.56,
            commence_time=(now_dt + timedelta(minutes=10)).isoformat(),
            cutoff_mins=15,
            now=now_dt,
        )
        self.assertFalse(soon.eligible)

    def test_inventory_skewing_flattens_without_chasing_negative_ev(self) -> None:
        now_dt = datetime.now(UTC)
        future = (now_dt + timedelta(hours=2)).isoformat()

        neutral = quoter.compute_two_sided_quotes(
            ticker="KXNBAGAME-SKEW",
            fair_yes=0.50,
            market_yes_bid=0.43,
            market_yes_ask=0.57,
            commence_time=future,
            now=now_dt,
        )
        assert neutral.yes_bid is not None and neutral.no_bid is not None

        # Long 3 YES @ 0.45 -> widen/lower YES bid, tighten NO bid toward 1.00 - 0.45 - 0.02 = 0.53,
        # but strictly capped at fair_no - safety_buffer = 0.48!
        inv_long_yes = quoter.MMInventory(
            ticker="KXNBAGAME-SKEW",
            yes_contracts=Decimal("3.00"),
            no_contracts=Decimal("0.00"),
            avg_yes_entry=Decimal("0.45"),
            total_exposure_dollars=Decimal("1.35"),
        )
        skewed = quoter.compute_two_sided_quotes(
            ticker="KXNBAGAME-SKEW",
            fair_yes=0.50,
            market_yes_bid=0.43,
            market_yes_ask=0.57,
            inventory=inv_long_yes,
            commence_time=future,
            now=now_dt,
        )
        self.assertTrue(skewed.eligible)
        self.assertEqual(skewed.skew_direction, "flatten_yes")
        assert skewed.yes_bid is not None and skewed.no_bid is not None
        self.assertLess(skewed.yes_bid, neutral.yes_bid)
        self.assertGreater(skewed.no_bid, neutral.no_bid)
        # Never chases above fair_no - safety_buffer (0.48)
        self.assertLessEqual(skewed.no_bid, Decimal("0.48"))
        self.assertLessEqual(
            skewed.combined_cost_per_pair or Decimal("1"), Decimal("0.9900")
        )

    def test_scoped_duplicate_ticker_and_exposure_caps(self) -> None:
        ticker = "KXNBAGAME-CAPS-BOS"
        self._seed_sharp_edge(ticker, fair_yes=0.50, yes_bid=0.44, yes_ask=0.56)
        quote = {
            "bid": 0.44,
            "ask": 0.56,
            "no_bid": 0.44,
            "no_ask": 0.56,
            "fractional_enabled": True,
        }

        # 1. Place 1 YES + 1 NO MM quote on same ticker (allowed by scoped exception!)
        r_yes = kalshi.kalshi_client.place_mm_quote_order(
            ticker=ticker,
            side="YES",
            limit_price=Decimal("0.45"),
            contracts=Decimal("4.00"),
            fair_prob=0.50,
            live_quote_override=quote,
        )
        self.assertTrue(r_yes["ok"], r_yes)

        r_no = kalshi.kalshi_client.place_mm_quote_order(
            ticker=ticker,
            side="NO",
            limit_price=Decimal("0.45"),
            contracts=Decimal("4.00"),
            fair_prob=0.50,
            live_quote_override=quote,
        )
        self.assertTrue(r_no["ok"], r_no)

        # 2. Second resting YES on same ticker is blocked
        r_yes_dup = kalshi.kalshi_client.place_mm_quote_order(
            ticker=ticker,
            side="YES",
            limit_price=Decimal("0.44"),
            contracts=Decimal("1.00"),
            fair_prob=0.50,
            live_quote_override=quote,
        )
        self.assertFalse(r_yes_dup["ok"])
        self.assertIn("duplicate side", r_yes_dup["error"].lower())

        # 3. Directional order on same ticker is still blocked by PREVENT_DUPLICATE_TICKER=true
        with patch.object(
            kalshi.kalshi_client, "get_live_market_quote", return_value=quote
        ):
            r_dir = kalshi.kalshi_client.place_guarded_order(
                ticker=ticker,
                max_cost=Decimal("2.00"),
                strategy_name="maker_1c_2pct",
                side="YES",
                fair_prob=0.60,
            )
        self.assertFalse(r_dir["ok"])
        self.assertIn("duplicate ticker", r_dir["error"].lower())

        # 4. Per-market cap ($5.00) blocks oversized MM quote
        ticker2 = "KXNBAGAME-CAPS-LAL"
        self._seed_sharp_edge(ticker2)
        kalshi.MM_MAX_MARKET_DOLLARS = Decimal("2.00")
        r_over = kalshi.kalshi_client.place_mm_quote_order(
            ticker=ticker2,
            side="YES",
            limit_price=Decimal("0.45"),
            contracts=Decimal("6.00"),
            fair_prob=0.50,
            live_quote_override=quote,
        )
        self.assertFalse(r_over["ok"])
        self.assertIn("per-market cap", r_over["error"].lower())

        # 5. Concurrent market cap enforced
        kalshi.MM_MAX_MARKET_DOLLARS = Decimal("5.00")
        kalshi.MM_MAX_CONCURRENT_MARKETS = 1
        r_conc = kalshi.kalshi_client.place_mm_quote_order(
            ticker=ticker2,
            side="YES",
            limit_price=Decimal("0.45"),
            contracts=Decimal("2.00"),
            fair_prob=0.50,
            live_quote_override=quote,
        )
        self.assertFalse(r_conc["ok"])
        self.assertIn("concurrent market cap", r_conc["error"].lower())

    def test_simulated_paper_tick_stream_roundtrip_and_kill_switches(self) -> None:
        kalshi.MM_ENABLED = True
        ticker = "KXNBAGAME-SIM-BOS"
        self._seed_sharp_edge(ticker, fair_yes=0.50, yes_bid=0.44, yes_ask=0.56)

        # Step 1: WS ticker tick arrives -> engine places resting YES + NO bids (45c / 45c)
        asyncio.run(
            stream._process_ws_payload(
                {
                    "type": "ticker",
                    "msg": {
                        "market_ticker": ticker,
                        "yes_bid_dollars": "0.44",
                        "yes_ask_dollars": "0.56",
                    },
                },
                1,
            )
        )
        inv1 = db.get_mm_inventory("paper", ticker)
        self.assertEqual(len(inv1["resting_yes_orders"]), 1)
        self.assertEqual(len(inv1["resting_no_orders"]), 1)
        yes_px = inv1["resting_yes_orders"][0]["price"]
        no_px = inv1["resting_no_orders"][0]["price"]
        self.assertEqual(yes_px, Decimal("0.45"))
        self.assertEqual(no_px, Decimal("0.45"))

        # Step 2: Wide book dips to fill YES bid @ 0.45 (width = 6c, stays eligible)
        # Engine skews to flatten YES by tightening NO bid toward 48c (fair_no - safety_buffer)
        kalshi.MM_TOXIC_JUMP_CENTS = 10
        asyncio.run(
            stream._process_ws_payload(
                {
                    "type": "ticker",
                    "msg": {
                        "market_ticker": ticker,
                        "yes_bid_dollars": "0.39",
                        "yes_ask_dollars": "0.45",
                    },
                },
                1,
            )
        )
        inv2 = db.get_mm_inventory("paper", ticker)
        self.assertGreater(inv2["yes_contracts"], Decimal("0.00"))
        self.assertEqual(len(inv2["resting_no_orders"]), 1)
        self.assertGreater(inv2["resting_no_orders"][0]["price"], no_px)

        # Step 3: Book ticks up so NO bid fills (yes_bid=0.55 -> no_ask=0.45 <= skewed NO bid)
        asyncio.run(
            stream._process_ws_payload(
                {
                    "type": "ticker",
                    "msg": {
                        "market_ticker": ticker,
                        "yes_bid_dollars": "0.55",
                        "yes_ask_dollars": "0.61",
                    },
                },
                1,
            )
        )
        inv3 = db.get_mm_inventory("paper", ticker)
        self.assertGreater(inv3["no_contracts"], Decimal("0.00"))

        # Step 4: Market settles YES -> verify paired spread capture is positive
        settled = paper.settle_paper_markets(
            batch_fetcher=lambda _t: {
                ticker: {
                    "ticker": ticker,
                    "yes_bid_dollars": "0.99",
                    "yes_ask_dollars": "1.00",
                    "status": "settled",
                    "result": "yes",
                }
            }
        )
        self.assertGreaterEqual(settled["settled"], 2)
        proof = analytics.get_proof_diagnostics("paper")
        mm_attr = proof["mm_attribution"]
        self.assertGreater(mm_attr["paired_contracts"], 0.0)
        self.assertGreater(mm_attr["paired_pnl_float"], 0.0)
        self.assertAlmostEqual(
            mm_attr["paired_pnl_float"] + mm_attr["unpaired_pnl_float"],
            mm_attr["total_pnl_float"],
            places=2,
        )

    def test_toxic_jump_pregame_disconnect_and_daily_loss_kill_switches(self) -> None:
        kalshi.MM_ENABLED = True
        kalshi.MM_TOXIC_JUMP_CENTS = 5
        ticker = "KXNBAGAME-KILL-BOS"
        self._seed_sharp_edge(ticker, fair_yes=0.50, yes_bid=0.44, yes_ask=0.56)

        t0 = datetime.now(UTC)
        # Initial quote
        res0 = quoter.mm_engine.on_ticker_update(ticker, 0.44, 0.56, now=t0)
        self.assertEqual(res0["action"], "quoted")
        self.assertEqual(len(db.get_resting_mm_orders("paper", ticker)), 2)

        # 1. Rapid move / toxic jump (>= 5c midpoint jump in 10s) cancels both resting quotes
        res_toxic = quoter.mm_engine.on_ticker_update(
            ticker, 0.52, 0.64, now=t0 + timedelta(seconds=10)
        )
        self.assertEqual(res_toxic["action"], "canceled_toxic_jump")
        self.assertEqual(res_toxic["canceled"], 2)
        self.assertEqual(len(db.get_resting_mm_orders("paper", ticker)), 0)

        # 2. After cooldown expires, re-quote then trigger WS disconnect kill-switch
        t_after = t0 + timedelta(seconds=90)
        res_re = quoter.mm_engine.on_ticker_update(ticker, 0.44, 0.56, now=t_after)
        self.assertEqual(res_re["action"], "quoted")
        self.assertEqual(len(db.get_resting_mm_orders("paper", ticker)), 2)

        disc_canceled = quoter.mm_engine.on_ws_disconnect("paper")
        self.assertEqual(disc_canceled, 2)
        self.assertEqual(len(db.get_resting_mm_orders("paper", ticker)), 0)

        # 3. Pre-game cutoff cancels resting quotes
        t_re2 = t_after + timedelta(seconds=5)
        quoter.mm_engine.on_ticker_update(ticker, 0.44, 0.56, now=t_re2)
        self.assertEqual(len(db.get_resting_mm_orders("paper", ticker)), 2)
        # Advance to 10m before commence_time (cutoff is 15m)
        edge = db.get_edge(ticker, side="YES")
        assert edge is not None
        commence_dt = datetime.fromisoformat(edge["commence_time"].replace("Z", "+00:00"))
        pre_canceled = quoter.mm_engine.cancel_prestart_mm_quotes(
            "paper", now=commence_dt - timedelta(minutes=10)
        )
        self.assertEqual(pre_canceled, 2)

        # 4. Daily loss kill-switch halts quoting
        pid = db.record_paper_order(
            ticker="KXNBAGAME-LOSS",
            strategy=db.MM_STRATEGY_NAME,
            order_style="maker",
            side="yes",
            price="0.48",
            contracts=Decimal("12"),
            cost="5.76",
            fair_prob=0.50,
            status="filled",
            fee_dollars="0.06",
        )
        db.settle_paper_order(
            pid,
            pnl_dollars="-5.82",
            result="no",
            settled_at=t_re2.isoformat(),
        )
        res_halt = quoter.mm_engine.on_ticker_update(ticker, 0.44, 0.56, now=t_re2)
        self.assertEqual(res_halt["action"], "halted_daily_loss")

    def test_prod_go_live_gate_and_history_diagnostics_render(self) -> None:
        # Prod MM is blocked with 0 paper round-trips
        kalshi.TRADING_MODE = "prod"
        kalshi.kalshi_client.configured = True
        r_blocked = kalshi.kalshi_client.place_mm_quote_order(
            ticker="KXNBAGAME-GATE",
            side="YES",
            limit_price=Decimal("0.45"),
            contracts=Decimal("2.00"),
            fair_prob=0.50,
            live_quote_override={
                "bid": 0.44,
                "ask": 0.56,
                "no_bid": 0.44,
                "no_ask": 0.56,
                "fractional_enabled": True,
            },
        )
        self.assertFalse(r_blocked["ok"])
        self.assertIn("go-live gate", r_blocked["error"].lower())

        # Seed 100 positive paper round-trips (YES @ 0.45 + NO @ 0.45, fee 0.01 each -> +$0.08/pair)
        kalshi.TRADING_MODE = "paper"
        now_iso = datetime.now(UTC).isoformat()
        for i in range(100):
            tkr = f"KXNBAGAME-RT-{i:03d}"
            y_id = db.record_paper_order(
                ticker=tkr,
                strategy=db.MM_STRATEGY_NAME,
                order_style="maker",
                side="yes",
                price="0.45",
                contracts=Decimal("1"),
                cost="0.45",
                fair_prob=0.50,
                status="filled",
                fee_dollars="0.01",
            )
            n_id = db.record_paper_order(
                ticker=tkr,
                strategy=db.MM_STRATEGY_NAME,
                order_style="maker",
                side="no",
                price="0.45",
                contracts=Decimal("1"),
                cost="0.45",
                fair_prob=0.50,
                status="filled",
                fee_dollars="0.01",
            )
            db.settle_paper_order(y_id, pnl_dollars="0.54", result="yes", settled_at=now_iso)
            db.settle_paper_order(n_id, pnl_dollars="-0.46", result="yes", settled_at=now_iso)

        gate = analytics.get_mm_paper_go_live_status(min_roundtrips=100)
        self.assertTrue(gate["passed"])
        self.assertEqual(gate["completed_roundtrips"], 100)
        self.assertEqual(gate["paired_pnl"], "+8.00")

        # Verify diagnostics HTML renders the MM attribution card
        with patch.dict(
            os.environ,
            {"SPREAD_AUTH_MODE": "disabled", "SPREAD_ALLOW_INSECURE_LOCAL": "true"},
        ):
            client = TestClient(app)
            resp = client.get("/history?section=diagnostics&history_mode=paper")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Two-Sided MM Attribution", resp.text)
        self.assertIn("GO-LIVE GATE READY (100/100)", resp.text)
        self.assertIn("Paired Spread Capture", resp.text)
        self.assertIn("Unpaired / Skewed Inventory", resp.text)


if __name__ == "__main__":
    unittest.main()
