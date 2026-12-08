import os
import re
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx
from cryptography.hazmat.primitives.asymmetric import ed25519
from fastapi.testclient import TestClient

from spread import db, kalshi, pairs, quota, scanner, security
from spread.app import app


def _future_iso(hours: int = 6) -> tuple[str, str]:
    dt = datetime.now(UTC) + timedelta(hours=hours)
    iso = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    t_date = dt.astimezone(scanner.LOCAL_TZ).strftime("%y%b%d").upper()
    return iso, t_date


class Phase6PairsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.db_path = self.tmp / "test_phase6_pairs.db"

        self._orig_db_path = db.DB_PATH
        self._orig_paper_cash = db.PAPER_STARTING_CASH
        self._orig_mode = kalshi.TRADING_MODE
        self._orig_max_order = kalshi.MAX_ORDER_DOLLARS
        self._orig_max_daily = kalshi.MAX_DAILY_SPEND_DOLLARS
        self._orig_min_reserve = kalshi.MIN_CASH_RESERVE_DOLLARS
        self._orig_prevent_dup = kalshi.PREVENT_DUPLICATE_TICKER
        self._orig_allow_frac_k = kalshi.ALLOW_FRACTIONAL_CONTRACTS
        self._orig_subcent_k = kalshi.SUBCENT_FEES
        self._orig_enforce_depth = kalshi.ENFORCE_TAKER_DEPTH
        self._orig_configured = kalshi.kalshi_client.configured
        self._orig_http = kalshi.kalshi_client.http
        self._orig_priv_key = kalshi.kalshi_client.private_key
        self._orig_allow_frac_s = scanner.ALLOW_FRACTIONAL_CONTRACTS
        self._orig_subcent_s = scanner.SUBCENT_FEES
        self._orig_max_order_s = scanner.MAX_ORDER_DOLLARS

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
        kalshi.ENFORCE_TAKER_DEPTH = False
        kalshi.kalshi_client.configured = False
        scanner.ALLOW_FRACTIONAL_CONTRACTS = True
        scanner.SUBCENT_FEES = True
        scanner.MAX_ORDER_DOLLARS = Decimal("5.00")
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
        kalshi.ALLOW_FRACTIONAL_CONTRACTS = self._orig_allow_frac_k
        kalshi.SUBCENT_FEES = self._orig_subcent_k
        kalshi.ENFORCE_TAKER_DEPTH = self._orig_enforce_depth
        kalshi.kalshi_client.configured = self._orig_configured
        kalshi.kalshi_client.http = self._orig_http
        kalshi.kalshi_client.private_key = self._orig_priv_key
        scanner.ALLOW_FRACTIONAL_CONTRACTS = self._orig_allow_frac_s
        scanner.SUBCENT_FEES = self._orig_subcent_s
        scanner.MAX_ORDER_DOLLARS = self._orig_max_order_s
        kalshi.kalshi_client._orderbook_cache.clear()
        kalshi.kalshi_client._shard_cache.clear()
        security.login_rate_limiter._attempts.clear()
        self.tmpdir.cleanup()

    def test_zero_credit_guarantee(self) -> None:
        future_iso, t_date = _future_iso(5)
        ml_markets = [
            {
                "ticker": f"KXNBAGAME-{t_date}LALBOS-BOS",
                "event_ticker": f"KXNBAGAME-{t_date}LALBOS",
                "title": "Los Angeles Lakers at Boston Celtics",
                "yes_sub_title": "Boston",
                "yes_bid_dollars": "0.46",
                "yes_ask_dollars": "0.48",
                "no_ask_dollars": "0.54",
                "expected_expiration_time": future_iso,
                "status": "open",
            },
            {
                "ticker": f"KXNBAGAME-{t_date}LALBOS-LAL",
                "event_ticker": f"KXNBAGAME-{t_date}LALBOS",
                "title": "Los Angeles Lakers at Boston Celtics",
                "yes_sub_title": "Los Angeles L",
                "yes_bid_dollars": "0.46",
                "yes_ask_dollars": "0.48",
                "no_ask_dollars": "0.54",
                "expected_expiration_time": future_iso,
                "status": "open",
            },
        ]

        self.assertEqual(quota.quota_manager.status()["daily_used"], 0)
        with (
            patch(
                "spread.scanner.fetch_sportsbook_fair_probs",
                side_effect=AssertionError("Odds API must never be called"),
            ),
            patch(
                "spread.scanner.fetch_kalshi_markets",
                side_effect=lambda _c, s: ml_markets if s == "KXNBAGAME" else [],
            ),
        ):
            report = pairs.scan_kalshi_pairs(sports=["basketball_nba"])
            self.assertEqual(report.scanned_sports, ["basketball_nba"])
            self.assertGreaterEqual(len(report.opportunities), 1)
        self.assertEqual(quota.quota_manager.status()["daily_used"], 0)

        env = {
            "SPREAD_DISABLE_STREAM": "true",
            "SPREAD_AUTH_MODE": "disabled",
            "SPREAD_ALLOW_INSECURE_LOCAL": "true",
            "SPREAD_COOKIE_SECURE": "false",
        }
        with (
            patch.dict(os.environ, env, clear=False),
            patch(
                "spread.scanner.fetch_sportsbook_fair_probs",
                side_effect=AssertionError("Odds API must never be called"),
            ),
            patch(
                "spread.scanner.fetch_kalshi_markets",
                side_effect=lambda _c, s: ml_markets if s == "KXNBAGAME" else [],
            ),
        ):
            with TestClient(app) as client:
                home = client.get("/")
                csrf = re.search(
                    r'hx-headers=\'\{"X-CSRF-Token": "([^"]+)"\}\'', home.text
                )
                assert csrf is not None
                resp = client.post(
                    "/pairs/scan",
                    data={"sports": ["basketball_nba"]},
                    headers={"X-CSRF-Token": csrf.group(1)},
                )
                self.assertEqual(resp.status_code, 200)
                self.assertIn("0 Odds cr", resp.text)
        self.assertEqual(quota.quota_manager.status()["daily_used"], 0)

    def test_ml_parity_arb_no_no_mirror_note_and_skip_three_way(self) -> None:
        future_iso, t_date = _future_iso(6)
        # 1. Dual-ticker ML YES+YES arb + mirror-side savings note + NO+NO pair
        ml_markets = [
            {
                "ticker": f"KXNBAGAME-{t_date}LALBOS-BOS",
                "event_ticker": f"KXNBAGAME-{t_date}LALBOS",
                "title": "Los Angeles Lakers at Boston Celtics",
                "yes_sub_title": "Boston",
                "yes_bid_dollars": "0.49",
                "yes_ask_dollars": "0.48",
                "no_ask_dollars": "0.49",
                "expected_expiration_time": future_iso,
                "status": "open",
                "fractional_trading_enabled": False,
            },
            {
                "ticker": f"KXNBAGAME-{t_date}LALBOS-LAL",
                "event_ticker": f"KXNBAGAME-{t_date}LALBOS",
                "title": "Los Angeles Lakers at Boston Celtics",
                "yes_sub_title": "Los Angeles L",
                "yes_bid_dollars": "0.52",
                "yes_ask_dollars": "0.48",
                "no_ask_dollars": "0.46",
                "expected_expiration_time": future_iso,
                "status": "open",
                "fractional_trading_enabled": False,
            },
            # 2. 3-way event must be skipped cleanly
            {
                "ticker": f"KXNBAGAME-{t_date}THREE-A",
                "event_ticker": f"KXNBAGAME-{t_date}THREE",
                "yes_sub_title": "Team A",
                "yes_ask_dollars": "0.30",
                "no_ask_dollars": "0.70",
                "expected_expiration_time": future_iso,
                "status": "open",
            },
            {
                "ticker": f"KXNBAGAME-{t_date}THREE-B",
                "event_ticker": f"KXNBAGAME-{t_date}THREE",
                "yes_sub_title": "Team B",
                "yes_ask_dollars": "0.30",
                "no_ask_dollars": "0.70",
                "expected_expiration_time": future_iso,
                "status": "open",
            },
            {
                "ticker": f"KXNBAGAME-{t_date}THREE-DRAW",
                "event_ticker": f"KXNBAGAME-{t_date}THREE",
                "yes_sub_title": "Draw",
                "yes_ask_dollars": "0.30",
                "no_ask_dollars": "0.70",
                "expected_expiration_time": future_iso,
                "status": "open",
            },
        ]

        with patch(
            "spread.scanner.fetch_kalshi_markets",
            side_effect=lambda _c, s: ml_markets if s == "KXNBAGAME" else [],
        ):
            rep = pairs.scan_kalshi_pairs(sports=["basketball_nba"])

        self.assertEqual(len(rep.opportunities), 2)
        by_key = {p.pair_key: p for p in rep.opportunities}

        yes_key = (
            f"ml_parity:KXNBAGAME-{t_date}LALBOS-BOS:YES:"
            f"KXNBAGAME-{t_date}LALBOS-LAL:YES"
        )
        no_key = (
            f"ml_parity:KXNBAGAME-{t_date}LALBOS-BOS:NO:"
            f"KXNBAGAME-{t_date}LALBOS-LAL:NO"
        )
        self.assertIn(yes_key, by_key)
        self.assertIn(no_key, by_key)

        yes_opp = by_key[yes_key]
        # Maker: 0.47 + 0.47 = 0.94, sub-cent fee 0.0044 + 0.0044 = 0.0088 -> floor_pnl = +0.0512!
        self.assertTrue(yes_opp.is_strict_maker_arb)
        self.assertAlmostEqual(yes_opp.maker_total_cost, 0.94, places=4)
        self.assertAlmostEqual(yes_opp.maker_total_fee, 0.0088, places=4)
        self.assertAlmostEqual(yes_opp.maker_floor_pnl, 0.0512, places=4)
        self.assertAlmostEqual(yes_opp.taker_total_cost, 0.96, places=4)
        self.assertIn("Mirror saving:", yes_opp.mirror_note)
        self.assertIn("NO", yes_opp.mirror_note)

        # Verify strict taker arb when combined price + taker fees < $1.00 (45c + 45c = 90c + 4c fee = 94c)
        ml_markets[0]["yes_ask_dollars"] = "0.45"
        ml_markets[1]["yes_ask_dollars"] = "0.45"
        with patch(
            "spread.scanner.fetch_kalshi_markets",
            side_effect=lambda _c, s: ml_markets[:2] if s == "KXNBAGAME" else [],
        ):
            rep_strict = pairs.scan_kalshi_pairs(sports=["basketball_nba"])
        strict_yes = next(p for p in rep_strict.opportunities if p.leg1_side == "YES")
        self.assertTrue(strict_yes.is_strict_taker_arb)
        self.assertTrue(strict_yes.is_strict_maker_arb)
        self.assertGreater(strict_yes.taker_floor_pnl, 0.0)

        # Normal 60/40 book where opposite NO is 1c dearer than direct YES emits no mirror_note and 0 pairs above 0 EV
        normal_ml = [
            {
                "ticker": f"KXNBAGAME-{t_date}LALBOS-BOS",
                "event_ticker": f"KXNBAGAME-{t_date}LALBOS",
                "title": "Los Angeles Lakers at Boston Celtics",
                "yes_sub_title": "Boston",
                "yes_bid_dollars": "0.58",
                "yes_ask_dollars": "0.61",
                "no_ask_dollars": "0.42",
                "expected_expiration_time": future_iso,
                "status": "open",
            },
            {
                "ticker": f"KXNBAGAME-{t_date}LALBOS-LAL",
                "event_ticker": f"KXNBAGAME-{t_date}LALBOS",
                "title": "Los Angeles Lakers at Boston Celtics",
                "yes_sub_title": "Los Angeles L",
                "yes_bid_dollars": "0.38",
                "yes_ask_dollars": "0.41",
                "no_ask_dollars": "0.62",
                "expected_expiration_time": future_iso,
                "status": "open",
            },
        ]
        with patch(
            "spread.scanner.fetch_kalshi_markets",
            side_effect=lambda _c, s: normal_ml if s == "KXNBAGAME" else [],
        ):
            rep_normal_all = pairs.scan_kalshi_pairs(sports=["basketball_nba"], min_ev=-0.20)
            rep_normal_filt = pairs.scan_kalshi_pairs(sports=["basketball_nba"], min_ev=0.0)
        self.assertEqual(len(rep_normal_filt.opportunities), 0)
        self.assertTrue(all(p.mirror_note == "" for p in rep_normal_all.opportunities))

    def test_ml_vs_minus_1_5_inversion_and_nba_nfl_nhl_priors_and_collision_safety(self) -> None:
        future_iso, t_date = _future_iso(7)
        nba_ml = [
            {
                "ticker": f"KXNBAGAME-{t_date}LALBOS-BOS",
                "event_ticker": f"KXNBAGAME-{t_date}LALBOS",
                "title": "Los Angeles Lakers at Boston Celtics",
                "yes_sub_title": "Boston",
                "yes_ask_dollars": "0.50",
                "no_ask_dollars": "0.52",
                "expected_expiration_time": future_iso,
                "status": "open",
            },
            {
                "ticker": f"KXNBAGAME-{t_date}LALBOS-LAL",
                "event_ticker": f"KXNBAGAME-{t_date}LALBOS",
                "title": "Los Angeles Lakers at Boston Celtics",
                "yes_sub_title": "Los Angeles L",
                "yes_ask_dollars": "0.52",
                "no_ask_dollars": "0.52",
                "expected_expiration_time": future_iso,
                "status": "open",
            },
        ]
        nba_spread = [
            {
                "ticker": f"KXNBASPREAD-{t_date}LALBOS-BOS2",
                "event_ticker": f"KXNBASPREAD-{t_date}LALBOS",
                "title": "Boston wins by over 1.5 points?",
                "yes_sub_title": "Boston wins by over 1.5 points",
                "yes_ask_dollars": "0.51",
                "no_ask_dollars": "0.51",
                "expected_expiration_time": future_iso,
                "status": "open",
            },
            # Strict inversion on LAL: ML YES 45c + -1.5 NO 50c
            {
                "ticker": f"KXNBASPREAD-{t_date}LALBOS-LAL2",
                "event_ticker": f"KXNBASPREAD-{t_date}LALBOS",
                "title": "Los Angeles L wins by over 1.5 points?",
                "yes_sub_title": "Los Angeles L wins by over 1.5 points",
                "yes_ask_dollars": "0.52",
                "no_ask_dollars": "0.50",
                "expected_expiration_time": future_iso,
                "status": "open",
            },
        ]
        # Make LAL ML 45c for strict inversion test
        nba_ml[1]["yes_ask_dollars"] = "0.45"

        with patch(
            "spread.scanner.fetch_kalshi_markets",
            side_effect=lambda _c, s: (
                nba_ml if s == "KXNBAGAME" else (nba_spread if s == "KXNBASPREAD" else [])
            ),
        ):
            rep_nba = pairs.scan_kalshi_pairs(sports=["basketball_nba"], min_ev=-0.20)

        middles_nba = [
            p for p in rep_nba.opportunities if p.pair_type == "ml_spread_middle"
        ]
        self.assertEqual(len(middles_nba), 2)
        bos_mid = next(p for p in middles_nba if p.leg1_ticker.endswith("-BOS"))
        lal_mid = next(p for p in middles_nba if p.leg1_ticker.endswith("-LAL"))

        # BOS: ML 50c + (-1.5 NO) 51c -> maker 49c + 50c = 99c + sub-cent fee $0.0088 = $0.9988 -> floor +0.0012
        # middle_prior_prob = 0.035 (at p=0.50 bell=1.0) -> maker_middle_ev = +0.0362!
        self.assertTrue(bos_mid.is_strict_maker_arb)
        self.assertAlmostEqual(bos_mid.middle_prior_prob, 0.035, places=4)
        self.assertAlmostEqual(bos_mid.maker_floor_pnl, 0.0012, places=4)
        self.assertAlmostEqual(bos_mid.maker_middle_ev, 0.0362, places=4)
        self.assertIn("Historical Margin Prior", bos_mid.middle_label)

        # LAL strict inversion: ML 45c + (-1.5 NO) 50c -> taker 0.95 + 0.04 = 0.99 -> floor +0.01!
        self.assertTrue(lal_mid.is_strict_taker_arb)
        self.assertTrue(lal_mid.is_strict_maker_arb)
        self.assertGreater(lal_mid.taker_floor_pnl, 0.0)

        # NHL & NFL cross-team collision safety: NYG vs NYJ must never cross-match
        nfl_ml = [
            {
                "ticker": f"KXNFLGAME-{t_date}NYGNYJ-NYG",
                "event_ticker": f"KXNFLGAME-{t_date}NYGNYJ",
                "title": "New York Giants at New York Jets",
                "yes_sub_title": "New York G",
                "yes_ask_dollars": "0.50",
                "no_ask_dollars": "0.52",
                "expected_expiration_time": future_iso,
                "status": "open",
            },
            {
                "ticker": f"KXNFLGAME-{t_date}NYGNYJ-NYJ",
                "event_ticker": f"KXNFLGAME-{t_date}NYGNYJ",
                "title": "New York Giants at New York Jets",
                "yes_sub_title": "New York J",
                "yes_ask_dollars": "0.52",
                "no_ask_dollars": "0.50",
                "expected_expiration_time": future_iso,
                "status": "open",
            },
        ]
        nfl_spread = [
            {
                "ticker": f"KXNFLSPREAD-{t_date}NYGNYJ-NYG2",
                "event_ticker": f"KXNFLSPREAD-{t_date}NYGNYJ",
                "title": "New York G wins by over 1.5 points?",
                "yes_sub_title": "New York G wins by over 1.5 points",
                "yes_ask_dollars": "0.50",
                "no_ask_dollars": "0.52",
                "expected_expiration_time": future_iso,
                "status": "open",
            }
        ]
        nhl_ml = [
            {
                "ticker": f"KXNHLGAME-{t_date}BOSMTL-BOS",
                "event_ticker": f"KXNHLGAME-{t_date}BOSMTL",
                "title": "Boston at Montreal",
                "yes_sub_title": "Boston",
                "yes_ask_dollars": "0.50",
                "no_ask_dollars": "0.52",
                "expected_expiration_time": future_iso,
                "status": "open",
            }
        ]
        nhl_spread = [
            {
                "ticker": f"KXNHLSPREAD-{t_date}BOSMTL-BOS2",
                "event_ticker": f"KXNHLSPREAD-{t_date}BOSMTL",
                "title": "Boston wins by over 1.5 goals?",
                "yes_sub_title": "Boston wins by over 1.5 goals",
                "yes_ask_dollars": "0.35",
                "no_ask_dollars": "0.66",
                "expected_expiration_time": future_iso,
                "status": "open",
            }
        ]

        def _fake_fetch(_c: httpx.Client, series: str) -> list[dict]:
            return {
                "KXNFLGAME": nfl_ml,
                "KXNFLSPREAD": nfl_spread,
                "KXNHLGAME": nhl_ml,
                "KXNHLSPREAD": nhl_spread,
            }.get(series, [])

        with patch("spread.scanner.fetch_kalshi_markets", side_effect=_fake_fetch):
            rep_multi = pairs.scan_kalshi_pairs(
                sports=["americanfootball_nfl", "icehockey_nhl"], min_ev=-0.20
            )

        nfl_mids = [
            p
            for p in rep_multi.opportunities
            if p.sport == "NFL" and p.pair_type == "ml_spread_middle"
        ]
        self.assertEqual(len(nfl_mids), 1)
        self.assertEqual(nfl_mids[0].leg1_ticker, f"KXNFLGAME-{t_date}NYGNYJ-NYG")
        self.assertEqual(nfl_mids[0].leg2_ticker, f"KXNFLSPREAD-{t_date}NYGNYJ-NYG2")
        self.assertAlmostEqual(nfl_mids[0].middle_prior_prob, 0.0175, places=4)

        nhl_mids = [
            p
            for p in rep_multi.opportunities
            if p.sport == "NHL" and p.pair_type == "ml_spread_middle"
        ]
        self.assertEqual(len(nhl_mids), 1)
        # NHL single-team exact-1 prior is 0.20 (half of ~40% game rate) -> not +0.19 fake EV!
        self.assertAlmostEqual(nhl_mids[0].middle_prior_prob, 0.20, places=4)
        self.assertIn("~40% game 1-goal/OT rate", nhl_mids[0].middle_label)
        # Maker cost: 0.49 + 0.65 = 1.14 + 0.0084 sub-cent fee = 1.1484 -> floor -0.1484, EV = +0.0516
        self.assertAlmostEqual(nhl_mids[0].maker_middle_ev, 0.0516, places=4)

    def test_nfl_spread_ladder_key_numbers_and_non_adjacent_filtering(self) -> None:
        future_iso, t_date = _future_iso(8)
        nfl_spreads = [
            {
                "ticker": f"KXNFLSPREAD-{t_date}BUFKC-KC3",
                "event_ticker": f"KXNFLSPREAD-{t_date}BUFKC",
                "title": "Kansas City wins by over 2.5 points?",
                "yes_sub_title": "Kansas City wins by over 2.5 points",
                "yes_ask_dollars": "0.52",
                "no_ask_dollars": "0.50",
                "expected_expiration_time": future_iso,
                "status": "open",
            },
            {
                "ticker": f"KXNFLSPREAD-{t_date}BUFKC-KC4",
                "event_ticker": f"KXNFLSPREAD-{t_date}BUFKC",
                "title": "Kansas City wins by over 3.5 points?",
                "yes_sub_title": "Kansas City wins by over 3.5 points",
                "yes_ask_dollars": "0.45",
                "no_ask_dollars": "0.57",
                "expected_expiration_time": future_iso,
                "status": "open",
            },
            # Gap (-4.5 skipped) -> -5.5 must NOT pair with -3.5 as width-1
            {
                "ticker": f"KXNFLSPREAD-{t_date}BUFKC-KC6",
                "event_ticker": f"KXNFLSPREAD-{t_date}BUFKC",
                "title": "Kansas City wins by over 5.5 points?",
                "yes_sub_title": "Kansas City wins by over 5.5 points",
                "yes_ask_dollars": "0.40",
                "no_ask_dollars": "0.62",
                "expected_expiration_time": future_iso,
                "status": "open",
            },
            # Key number 7 (-6.5 vs -7.5) with strict inversion (0.35 + 0.55 = 0.90)
            {
                "ticker": f"KXNFLSPREAD-{t_date}BUFKC-KC7",
                "event_ticker": f"KXNFLSPREAD-{t_date}BUFKC",
                "title": "Kansas City wins by over 6.5 points?",
                "yes_sub_title": "Kansas City wins by over 6.5 points",
                "yes_ask_dollars": "0.35",
                "no_ask_dollars": "0.66",
                "expected_expiration_time": future_iso,
                "status": "open",
            },
            {
                "ticker": f"KXNFLSPREAD-{t_date}BUFKC-KC8",
                "event_ticker": f"KXNFLSPREAD-{t_date}BUFKC",
                "title": "Kansas City wins by over 7.5 points?",
                "yes_sub_title": "Kansas City wins by over 7.5 points",
                "yes_ask_dollars": "0.46",
                "no_ask_dollars": "0.55",
                "expected_expiration_time": future_iso,
                "status": "open",
            },
        ]

        with patch(
            "spread.scanner.fetch_kalshi_markets",
            side_effect=lambda _c, s: nfl_spreads if s == "KXNFLSPREAD" else [],
        ):
            rep = pairs.scan_kalshi_pairs(sports=["americanfootball_nfl"], min_ev=-0.20)

        ladders = [
            p for p in rep.opportunities if p.pair_type == "spread_ladder_middle"
        ]
        # Should produce (-2.5/-3.5 -> exact 3), (-5.5/-6.5 -> exact 6), (-6.5/-7.5 -> exact 7)
        self.assertEqual(len(ladders), 3)
        key3 = next(p for p in ladders if "exactly 3 " in p.middle_label)
        key7 = next(p for p in ladders if "exactly 7 " in p.middle_label)
        self.assertEqual(key3.leg1_ticker, f"KXNFLSPREAD-{t_date}BUFKC-KC3")
        self.assertEqual(key3.leg1_side, "YES")
        self.assertEqual(key3.leg2_ticker, f"KXNFLSPREAD-{t_date}BUFKC-KC4")
        self.assertEqual(key3.leg2_side, "NO")
        self.assertIn("NFL key #", key3.middle_label)
        self.assertIn("14.5%", key3.middle_label)
        self.assertGreater(key3.middle_prior_prob, 0.08)

        self.assertTrue(key7.is_strict_taker_arb)
        self.assertTrue(key7.is_strict_maker_arb)
        self.assertIn("NFL key #", key7.middle_label)
        self.assertIn("9.5%", key7.middle_label)

    def test_fractional_subcent_fee_math_vs_whole_cent(self) -> None:
        future_iso, t_date = _future_iso(5)

        def _mk_markets(frac: bool) -> list[dict]:
            return [
                {
                    "ticker": f"KXNBAGAME-{t_date}MIANYK-MIA",
                    "event_ticker": f"KXNBAGAME-{t_date}MIANYK",
                    "title": "Miami at New York",
                    "yes_sub_title": "Miami",
                    "yes_ask_dollars": "0.50",
                    "no_ask_dollars": "0.52",
                    "expected_expiration_time": future_iso,
                    "status": "open",
                    "fractional_trading_enabled": frac,
                },
                {
                    "ticker": f"KXNBAGAME-{t_date}MIANYK-NYK",
                    "event_ticker": f"KXNBAGAME-{t_date}MIANYK",
                    "title": "Miami at New York",
                    "yes_sub_title": "New York",
                    "yes_ask_dollars": "0.50",
                    "no_ask_dollars": "0.52",
                    "expected_expiration_time": future_iso,
                    "status": "open",
                    "fractional_trading_enabled": frac,
                },
            ]

        # At 50c ask -> Maker 49c + 49c = 98c (2c gross edge).
        # Whole-cent mode (subcent_fees=False): 1c + 1c = 2c -> floor_pnl = $0.00 (not strict arb).
        with patch(
            "spread.scanner.fetch_kalshi_markets",
            side_effect=lambda _c, s: _mk_markets(False) if s == "KXNBAGAME" else [],
        ):
            rep_whole = pairs.scan_kalshi_pairs(
                sports=["basketball_nba"], min_ev=-0.10, subcent_fees=False
            )
        yes_whole = next(p for p in rep_whole.opportunities if p.leg1_side == "YES")
        self.assertAlmostEqual(yes_whole.maker_total_cost, 0.98, places=4)
        self.assertAlmostEqual(yes_whole.maker_total_fee, 0.02, places=4)
        self.assertAlmostEqual(yes_whole.maker_floor_pnl, 0.0, places=4)
        self.assertFalse(yes_whole.is_strict_maker_arb)

        # Sub-cent ($0.0001) fees apply across whole-contract markets too (fractional_trading_enabled=False):
        # 0.0175*0.49*0.51 = 0.00437 -> ceil($0.0044) each -> $0.0088 total, floor_pnl = +$0.0112!
        with patch(
            "spread.scanner.fetch_kalshi_markets",
            side_effect=lambda _c, s: _mk_markets(False) if s == "KXNBAGAME" else [],
        ):
            rep_int = pairs.scan_kalshi_pairs(
                sports=["basketball_nba"], min_ev=-0.10, subcent_fees=True
            )
        yes_int = next(p for p in rep_int.opportunities if p.leg1_side == "YES")
        self.assertFalse(yes_int.leg1_fractional)
        self.assertAlmostEqual(yes_int.maker_total_cost, 0.98, places=4)
        self.assertAlmostEqual(yes_int.maker_total_fee, 0.0088, places=4)
        self.assertAlmostEqual(yes_int.maker_floor_pnl, 0.0112, places=4)
        self.assertTrue(yes_int.is_strict_maker_arb)

        # Fractional markets with sub-cent ($0.0001) fees match the same fee math while marking leg1_fractional=True
        with patch(
            "spread.scanner.fetch_kalshi_markets",
            side_effect=lambda _c, s: _mk_markets(True) if s == "KXNBAGAME" else [],
        ):
            rep_frac = pairs.scan_kalshi_pairs(
                sports=["basketball_nba"], min_ev=-0.10, subcent_fees=True
            )
        yes_frac = next(p for p in rep_frac.opportunities if p.leg1_side == "YES")
        self.assertTrue(yes_frac.leg1_fractional)
        self.assertAlmostEqual(yes_frac.maker_total_cost, 0.98, places=4)
        self.assertAlmostEqual(yes_frac.maker_total_fee, 0.0088, places=4)
        self.assertAlmostEqual(yes_frac.maker_floor_pnl, 0.0112, places=4)
        self.assertTrue(yes_frac.is_strict_maker_arb)

    def test_db_persistence_expiry_dismiss_and_reopen(self) -> None:
        future_iso, t_date = _future_iso(6)
        past_iso = (datetime.now(UTC) - timedelta(hours=1)).isoformat()

        opp_nba = pairs.PairOpportunity(
            pair_key=f"ml_parity:KXNBAGAME-{t_date}A-1:YES:KXNBAGAME-{t_date}A-2:YES",
            pair_type="ml_parity",
            sport="NBA",
            matchup="A vs B",
            commence_time=future_iso,
            leg1_ticker=f"KXNBAGAME-{t_date}A-1",
            leg1_side="YES",
            leg1_label="A ML",
            leg1_ask=0.48,
            leg1_maker_price=0.47,
            leg1_fractional=True,
            leg2_ticker=f"KXNBAGAME-{t_date}A-2",
            leg2_side="YES",
            leg2_label="B ML",
            leg2_ask=0.48,
            leg2_maker_price=0.47,
            leg2_fractional=True,
            middle_label="Parity",
            middle_prior_prob=0.0,
            maker_total_cost=0.94,
            maker_total_fee=0.0088,
            maker_floor_pnl=0.0512,
            maker_middle_ev=0.0512,
            is_strict_maker_arb=True,
            taker_total_cost=0.96,
            taker_total_fee=0.035,
            taker_floor_pnl=0.005,
            taker_middle_ev=0.005,
            is_strict_taker_arb=True,
        )
        opp_nfl = pairs.PairOpportunity(
            pair_key=f"ml_parity:KXNFLGAME-{t_date}C-1:YES:KXNFLGAME-{t_date}C-2:YES",
            pair_type="ml_parity",
            sport="NFL",
            matchup="C vs D",
            commence_time=future_iso,
            leg1_ticker=f"KXNFLGAME-{t_date}C-1",
            leg1_side="YES",
            leg1_label="C ML",
            leg1_ask=0.48,
            leg1_maker_price=0.47,
            leg1_fractional=False,
            leg2_ticker=f"KXNFLGAME-{t_date}C-2",
            leg2_side="YES",
            leg2_label="D ML",
            leg2_ask=0.48,
            leg2_maker_price=0.47,
            leg2_fractional=False,
            middle_label="Parity",
            middle_prior_prob=0.0,
            maker_total_cost=0.94,
            maker_total_fee=0.02,
            maker_floor_pnl=0.04,
            maker_middle_ev=0.04,
            is_strict_maker_arb=True,
            taker_total_cost=0.96,
            taker_total_fee=0.04,
            taker_floor_pnl=0.0,
            taker_middle_ev=0.0,
            is_strict_taker_arb=False,
        )
        opp_past = pairs.PairOpportunity(
            **{
                **opp_nba.__dict__,
                "pair_key": "ml_parity:PAST-1:YES:PAST-2:YES",
                "commence_time": past_iso,
            }
        )

        expired = db.upsert_pair_opportunities(
            [opp_nba, opp_nfl, opp_past],
            scanned_sports=["basketball_nba", "americanfootball_nfl"],
        )
        self.assertEqual(expired, 1)  # opp_past expired immediately
        self.assertEqual(len(db.get_open_pairs("open")), 2)

        # Dismiss NBA pair; rescanning NBA preserves dismissed status and leaves NFL untouched
        db.set_pair_status(opp_nba.pair_key, "dismissed")
        self.assertEqual(db.count_active_dismissed_pairs(), 1)
        self.assertEqual(len(db.get_open_pairs("dismissed")), 1)

        db.upsert_pair_opportunities([opp_nba], scanned_sports=["basketball_nba"])
        nba_row = db.get_pair(opp_nba.pair_key)
        nfl_row = db.get_pair(opp_nfl.pair_key)
        assert nba_row is not None and nfl_row is not None
        self.assertEqual(nba_row["status"], "dismissed")
        self.assertEqual(nfl_row["status"], "open")

        # Missing from scanned sport -> expires, then reappears -> reopens!
        db.set_pair_status(opp_nba.pair_key, "open")
        expired2 = db.upsert_pair_opportunities([], scanned_sports=["basketball_nba"])
        self.assertEqual(expired2, 1)
        row_exp = db.get_pair(opp_nba.pair_key)
        assert row_exp is not None
        self.assertEqual(row_exp["status"], "expired")

        db.upsert_pair_opportunities([opp_nba], scanned_sports=["basketball_nba"])
        row_reopen = db.get_pair(opp_nba.pair_key)
        assert row_reopen is not None
        self.assertEqual(row_reopen["status"], "open")

    def test_guarded_pair_leg_execution_paper_and_prod(self) -> None:
        future_iso, t_date = _future_iso(5)
        t1 = f"KXNBAGAME-{t_date}BOSMIL-BOS"
        t2 = f"KXNBAGAME-{t_date}BOSMIL-MIL"
        opp = pairs.PairOpportunity(
            pair_key=f"ml_parity:{t1}:YES:{t2}:YES",
            pair_type="ml_parity",
            sport="NBA",
            matchup="Milwaukee Bucks @ Boston Celtics",
            commence_time=future_iso,
            leg1_ticker=t1,
            leg1_side="YES",
            leg1_label="Boston ML",
            leg1_ask=0.48,
            leg1_maker_price=0.47,
            leg1_fractional=True,
            leg2_ticker=t2,
            leg2_side="YES",
            leg2_label="Milwaukee ML",
            leg2_ask=0.48,
            leg2_maker_price=0.47,
            leg2_fractional=True,
            middle_label="Dual-ticker ML parity",
            middle_prior_prob=0.0,
            maker_total_cost=0.94,
            maker_total_fee=0.0088,
            maker_floor_pnl=0.0512,
            maker_middle_ev=0.0512,
            is_strict_maker_arb=True,
            taker_total_cost=0.96,
            taker_total_fee=0.035,
            taker_floor_pnl=0.005,
            taker_middle_ev=0.005,
            is_strict_taker_arb=True,
        )
        db.upsert_pair_opportunities([opp], scanned_sports=["basketball_nba"])

        live_quotes = {
            t1: {"bid": 0.46, "ask": 0.48, "no_bid": 0.52, "no_ask": 0.54, "title": "MIL @ BOS", "subtitle": "Boston", "fractional_enabled": True},
            t2: {"bid": 0.46, "ask": 0.48, "no_bid": 0.52, "no_ask": 0.54, "title": "MIL @ BOS", "subtitle": "Milwaukee", "fractional_enabled": True},
        }

        with patch.object(
            kalshi.kalshi_client,
            "get_live_market_quote",
            side_effect=lambda tk: live_quotes[tk],
        ):
            # 1. Place Leg 1 cleanly without any row in directional `edges`
            r1 = kalshi.kalshi_client.place_pair_leg_order(
                opp.pair_key, 1, contracts=Decimal("2"), strategy_name="maker_1c_2pct"
            )
            self.assertTrue(r1["ok"], r1)
            self.assertEqual(r1["mode"], "paper")
            self.assertEqual(r1["price"], "0.47")
            self.assertEqual(r1["contracts"], 2)
            self.assertEqual(r1["matched_contracts"], "2")
            self.assertFalse(r1["both_legs_placed"])
            row_mid = db.get_pair(opp.pair_key)
            assert row_mid is not None
            self.assertEqual(row_mid["status"], "open")

            # 2. Duplicate ticker check stays strictly enforced on Leg 1!
            dup = kalshi.kalshi_client.place_pair_leg_order(
                opp.pair_key, 1, contracts=Decimal("2"), strategy_name="maker_1c_2pct"
            )
            self.assertFalse(dup["ok"])
            self.assertIn("Duplicate ticker blocked", dup["error"])

            # 3. Live quote drift (Leg 2 ask jumps to 56c -> maker 55c -> negative pair EV) fails closed!
            live_quotes[t2]["ask"] = 0.56
            drifted = kalshi.kalshi_client.place_pair_leg_order(
                opp.pair_key, 2, contracts=Decimal("2"), strategy_name="maker_1c_2pct"
            )
            self.assertFalse(drifted["ok"])
            self.assertIn("below", drifted["error"])

            # 4. Restore Leg 2 quote & test Max Order cap
            live_quotes[t2]["ask"] = 0.48
            capped = kalshi.kalshi_client.place_pair_leg_order(
                opp.pair_key, 2, contracts=Decimal("20"), strategy_name="maker_1c_2pct"
            )
            self.assertFalse(capped["ok"])
            self.assertIn("exceeds", capped["error"])

            # 4b. Fractional contract on non-fractional market is rejected
            live_quotes[t2]["ask"] = 0.48
            live_quotes[t2]["fractional_enabled"] = False
            non_frac_err = kalshi.kalshi_client.place_pair_leg_order(
                opp.pair_key, 2, contracts=Decimal("1.50"), strategy_name="maker_1c_2pct"
            )
            self.assertFalse(non_frac_err["ok"])
            self.assertIn("Fractional contracts not enabled", non_frac_err["error"])

            # 4c. Post-only cross check when live_ask == $0.01
            live_quotes[t2]["fractional_enabled"] = True
            live_quotes[t2]["ask"] = 0.01
            cross_err = kalshi.kalshi_client.place_pair_leg_order(
                opp.pair_key, 2, contracts=Decimal("2"), strategy_name="maker_1c_2pct"
            )
            self.assertFalse(cross_err["ok"])
            self.assertIn("would cross live", cross_err["error"])

            # 4d. Cash reserve & daily cap guardrails
            live_quotes[t2]["ask"] = 0.48
            with patch.object(kalshi, "MIN_CASH_RESERVE_DOLLARS", Decimal("99.00")):
                res_err = kalshi.kalshi_client.place_pair_leg_order(
                    opp.pair_key, 2, contracts=Decimal("2"), strategy_name="maker_1c_2pct"
                )
                self.assertFalse(res_err["ok"])
                self.assertIn("reserve", res_err["error"])
            with patch.object(kalshi, "MAX_DAILY_SPEND_DOLLARS", Decimal("1.00")):
                daily_err = kalshi.kalshi_client.place_pair_leg_order(
                    opp.pair_key, 2, contracts=Decimal("2"), strategy_name="maker_1c_2pct"
                )
                self.assertFalse(daily_err["ok"])
                self.assertIn("Daily spend", daily_err["error"])

            # 4e. Started event guard
            past_pair = pairs.PairOpportunity(
                **{
                    **opp.__dict__,
                    "pair_key": "ml_parity:PASTSTART-1:YES:PASTSTART-2:YES",
                    "leg1_ticker": "PASTSTART-1",
                    "leg2_ticker": "PASTSTART-2",
                    "commence_time": (datetime.now(UTC) - timedelta(minutes=5)).isoformat(),
                }
            )
            with db.get_conn() as conn:
                conn.execute(
                    """
                    INSERT INTO pair_opportunities (
                        pair_key, pair_type, sport, matchup, commence_time,
                        leg1_ticker, leg1_side, leg1_label, leg1_ask, leg1_maker_price, leg1_fractional,
                        leg2_ticker, leg2_side, leg2_label, leg2_ask, leg2_maker_price, leg2_fractional,
                        middle_label, middle_prior_prob,
                        maker_total_cost, maker_total_fee, maker_floor_pnl, maker_middle_ev,
                        taker_total_cost, taker_total_fee, taker_floor_pnl, taker_middle_ev,
                        is_strict_arb, is_strict_maker_arb, is_strict_taker_arb, mirror_note, status, updated_at
                    ) VALUES (?, 'ml_parity', 'NBA', 'Past', ?, 'PASTSTART-1', 'YES', 'A', 0.48, 0.47, 1,
                              'PASTSTART-2', 'YES', 'B', 0.48, 0.47, 1, 'Parity', 0.0,
                              0.94, 0.0088, 0.0512, 0.0512, 0.96, 0.035, 0.005, 0.005, 1, 1, 1, '', 'open', ?)
                    """,
                    (past_pair.pair_key, past_pair.commence_time, datetime.now(UTC).isoformat()),
                )
            started_err = kalshi.kalshi_client.place_pair_leg_order(
                past_pair.pair_key, 1, contracts=Decimal("1"), strategy_name="maker_1c_2pct"
            )
            self.assertFalse(started_err["ok"])
            self.assertIn("already started", started_err["error"])

            # 5. Place Leg 2 cleanly -> marks pair status 'placed'
            r2 = kalshi.kalshi_client.place_pair_leg_order(
                opp.pair_key, 2, contracts=Decimal("2"), strategy_name="maker_1c_2pct"
            )
            self.assertTrue(r2["ok"], r2)
            self.assertTrue(r2["both_legs_placed"])
            row_done = db.get_pair(opp.pair_key)
            assert row_done is not None
            self.assertEqual(row_done["status"], "placed")

            # 6. Paper mode still blocks direct mutating Kalshi POST
            kalshi.kalshi_client.configured = True
            kalshi.kalshi_client.private_key = ed25519.Ed25519PrivateKey.generate()
            with self.assertRaises(RuntimeError):
                kalshi.kalshi_client.request("POST", "/portfolio/events/orders", json_body={})

        # 7. PROD mode verification (post_only: True, duplicate check, real HTTP payload)
        posted_payloads: list[dict] = []

        def _prod_handler(req: httpx.Request) -> httpx.Response:
            path = req.url.path
            if req.method == "GET" and path.endswith(f"/markets/{t1}"):
                return httpx.Response(
                    200,
                    json={
                        "market": {
                            "ticker": t1,
                            "exchange_index": 0,
                            "yes_bid_dollars": "0.46",
                            "yes_ask_dollars": "0.48",
                            "title": "MIL @ BOS",
                            "yes_sub_title": "Boston",
                            "fractional_trading_enabled": True,
                        }
                    },
                    request=req,
                )
            if req.method == "GET" and path.endswith("/portfolio/orders"):
                return httpx.Response(200, json={"orders": []}, request=req)
            if req.method == "GET" and path.endswith("/portfolio/positions"):
                return httpx.Response(200, json={"market_positions": []}, request=req)
            if req.method == "GET" and path.endswith("/portfolio/fills"):
                return httpx.Response(200, json={"fills": []}, request=req)
            if req.method == "GET" and path.endswith("/portfolio/balance"):
                return httpx.Response(
                    200, json={"balance": 10000, "portfolio_value": 0}, request=req
                )
            if req.method == "POST" and path.endswith("/portfolio/events/orders"):
                import json

                posted_payloads.append(json.loads(req.content.decode("utf-8")))
                return httpx.Response(
                    200, json={"order_id": "KALSHI-PAIR-PROD-1"}, request=req
                )
            raise AssertionError(f"Unexpected prod request: {req.method} {path}")

        kalshi.TRADING_MODE = "prod"
        kalshi.kalshi_client.configured = True
        kalshi.kalshi_client.private_key = ed25519.Ed25519PrivateKey.generate()
        kalshi.kalshi_client.http = httpx.Client(
            transport=httpx.MockTransport(_prod_handler)
        )
        prod_res = kalshi.kalshi_client.place_pair_leg_order(
            opp.pair_key, 1, contracts=Decimal("1.50"), strategy_name="maker_1c_2pct"
        )
        self.assertTrue(prod_res["ok"], prod_res)
        self.assertEqual(prod_res["mode"], "prod")
        self.assertEqual(prod_res["order_id"], "KALSHI-PAIR-PROD-1")
        self.assertEqual(len(posted_payloads), 1)
        self.assertIs(posted_payloads[0]["post_only"], True)
        self.assertEqual(posted_payloads[0]["count"], "1.50")
        self.assertEqual(posted_payloads[0]["price"], "0.4700")

    def test_http_pair_routes_modal_csrf_and_ui(self) -> None:
        future_iso, t_date = _future_iso(6)
        t1 = f"KXNBAGAME-{t_date}DENPHX-DEN"
        t2 = f"KXNBASPREAD-{t_date}DENPHX-DEN2"
        ml_markets = [
            {
                "ticker": t1,
                "event_ticker": f"KXNBAGAME-{t_date}DENPHX",
                "title": "Denver at Phoenix",
                "yes_sub_title": "Denver",
                "yes_ask_dollars": "0.50",
                "no_ask_dollars": "0.52",
                "expected_expiration_time": future_iso,
                "status": "open",
                "fractional_trading_enabled": True,
            }
        ]
        sp_markets = [
            {
                "ticker": t2,
                "event_ticker": f"KXNBASPREAD-{t_date}DENPHX",
                "title": "Denver wins by over 1.5 points?",
                "yes_sub_title": "Denver wins by over 1.5 points",
                "yes_ask_dollars": "0.51",
                "no_ask_dollars": "0.51",
                "expected_expiration_time": future_iso,
                "status": "open",
                "fractional_trading_enabled": True,
            }
        ]

        secret = "test-secret-key-with-plenty-of-entropy-123456"
        pw_hash = security.hash_password("owner-password")
        env = {
            "SPREAD_AUTH_MODE": "password",
            "SPREAD_SECRET_KEY": secret,
            "SPREAD_ADMIN_PASSWORD_HASH": pw_hash,
            "SPREAD_COOKIE_SECURE": "false",
            "SPREAD_DISABLE_STREAM": "true",
        }

        with (
            patch.dict(os.environ, env, clear=False),
            patch(
                "spread.scanner.fetch_sportsbook_fair_probs",
                side_effect=AssertionError("Odds API must never be called"),
            ),
            patch(
                "spread.scanner.fetch_kalshi_markets",
                side_effect=lambda _c, s: (
                    ml_markets if s == "KXNBAGAME" else (sp_markets if s == "KXNBASPREAD" else [])
                ),
            ),
        ):
            with TestClient(app) as client:
                # 1. Unauthenticated POST /pairs/scan is blocked
                unauth = client.post("/pairs/scan", follow_redirects=False)
                self.assertIn(unauth.status_code, (303, 401, 403))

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

                # 2. Missing CSRF token rejected
                bad_csrf = client.post("/pairs/scan", data={"sports": ["basketball_nba"]})
                self.assertEqual(bad_csrf.status_code, 403)

                # 3. Dashboard Leads tab keeps sub-mode switcher & Scan Pairs (0 cr)
                dash = client.get("/?lead_mode=pairs")
                self.assertEqual(dash.status_code, 200)
                self.assertIn("Directional (Odds API)", dash.text)
                self.assertIn("Pairs &amp; Middles (0 cr)", dash.text)
                self.assertIn("Scan Pairs (0 cr)", dash.text)

                view_pairs = client.get("/views/leads?lead_mode=pairs")
                self.assertEqual(view_pairs.status_code, 200)
                self.assertIn("Cross-Market Pairs", view_pairs.text)

                panel_scan = client.post(
                    "/pairs/scan",
                    data={"sports": ["basketball_nba"], "render_panel": "true"},
                    headers=hdr,
                )
                self.assertEqual(panel_scan.status_code, 200)
                self.assertIn("Cross-Market Pairs", panel_scan.text)
                self.assertIn("0 Odds cr", panel_scan.text)

                # 4. Scan Pairs (0 cr)
                scan_resp = client.post(
                    "/pairs/scan",
                    data={"sports": ["basketball_nba"]},
                    headers=hdr,
                )
                self.assertEqual(scan_resp.status_code, 200)
                self.assertIn("0 Odds cr", scan_resp.text)
                self.assertIn("0 Odds Cr", scan_resp.text)
                self.assertIn("Historical Prior", scan_resp.text)
                self.assertIn('data-confirm-trade="true"', scan_resp.text)
                self.assertIn('data-pair-leg="1"', scan_resp.text)
                self.assertIn('data-pair-leg="2"', scan_resp.text)
                self.assertIn("Place Maker Leg 1", scan_resp.text)
                self.assertIn("Place Maker Leg 2", scan_resp.text)
                self.assertEqual(quota.quota_manager.status()["daily_used"], 0)

                pair_key = f"ml_spread_middle:{t1}:YES:{t2}:NO"
                live_quotes = {
                    t1: {"bid": 0.48, "ask": 0.50, "no_bid": 0.50, "no_ask": 0.52, "title": "DEN", "subtitle": "Denver", "fractional_enabled": True},
                    t2: {"bid": 0.49, "ask": 0.51, "no_bid": 0.49, "no_ask": 0.51, "title": "DEN -1.5", "subtitle": "Denver wins by over 1.5", "fractional_enabled": True},
                }
                with patch.object(
                    kalshi.kalshi_client,
                    "get_live_market_quote",
                    side_effect=lambda tk: live_quotes[tk],
                ):
                    b1 = client.post(
                        f"/pairs/{pair_key}/leg/1/bet",
                        data={"contracts": "2", "strategy_name": "maker_1c_2pct"},
                        headers=hdr,
                    )
                    self.assertEqual(b1.status_code, 200)
                    self.assertIn("PAPER", b1.text)
                    self.assertIn("Match Leg 2 qty: 2x", b1.text)

                    b2 = client.post(
                        f"/pairs/{pair_key}/leg/2/bet",
                        data={"contracts": "2", "strategy_name": "maker_1c_2pct"},
                        headers=hdr,
                    )
                    self.assertEqual(b2.status_code, 200)
                    self.assertIn("Both legs placed", b2.text)

                # 5. Dismiss & Restore
                dis = client.post(
                    f"/pairs/{pair_key}/dismiss",
                    data={"pair_view": "open"},
                    headers=hdr,
                )
                self.assertEqual(dis.status_code, 200)
                self.assertIn("View Dismissed (1)", dis.text)

                list_dis = client.get("/pairs?pair_view=dismissed")
                self.assertEqual(list_dis.status_code, 200)
                self.assertIn(t1, list_dis.text)

                res_resp = client.post(
                    f"/pairs/{pair_key}/restore",
                    data={"pair_view": "dismissed"},
                    headers=hdr,
                )
                self.assertEqual(res_resp.status_code, 200)
                self.assertEqual(db.count_active_dismissed_pairs(), 0)

    def test_pair_filters_sorting_and_strict_taker_vs_maker_badges(self) -> None:
        soon_iso, _ = _future_iso(6)
        mid_iso, _ = _future_iso(36)
        far_iso, _ = _future_iso(24 * 8)

        # 1. Strict Taker Arb (NBA, 6h)
        opp_taker = pairs.PairOpportunity(
            pair_key="ml_parity:T1-TAKER:YES:T2-TAKER:YES",
            pair_type="ml_parity",
            sport="NBA",
            matchup="Taker Arb Game",
            commence_time=soon_iso,
            leg1_ticker="T1-TAKER",
            leg1_side="YES",
            leg1_label="Team 1 ML",
            leg1_ask=0.44,
            leg1_maker_price=0.43,
            leg1_fractional=False,
            leg2_ticker="T2-TAKER",
            leg2_side="YES",
            leg2_label="Team 2 ML",
            leg2_ask=0.44,
            leg2_maker_price=0.43,
            leg2_fractional=False,
            middle_label="Dual-ticker ML parity",
            middle_prior_prob=0.0,
            maker_total_cost=0.86,
            maker_total_fee=0.02,
            maker_floor_pnl=0.12,
            maker_middle_ev=0.12,
            is_strict_maker_arb=True,
            taker_total_cost=0.88,
            taker_total_fee=0.04,
            taker_floor_pnl=0.08,
            taker_middle_ev=0.08,
            is_strict_taker_arb=True,
        )
        # 2. Strict Maker Arb only, long lockup (NFL, 8d)
        opp_maker = pairs.PairOpportunity(
            pair_key="ml_parity:T1-MAKER:NO:T2-MAKER:NO",
            pair_type="ml_parity",
            sport="NFL",
            matchup="Maker Only 8d Game",
            commence_time=far_iso,
            leg1_ticker="T1-MAKER",
            leg1_side="NO",
            leg1_label="CIN ML",
            leg1_ask=0.50,
            leg1_maker_price=0.49,
            leg1_fractional=False,
            leg2_ticker="T2-MAKER",
            leg2_side="NO",
            leg2_label="KC ML",
            leg2_ask=0.49,
            leg2_maker_price=0.48,
            leg2_fractional=False,
            middle_label="Dual-ticker ML parity",
            middle_prior_prob=0.0,
            maker_total_cost=0.97,
            maker_total_fee=0.02,
            maker_floor_pnl=0.01,
            maker_middle_ev=0.01,
            is_strict_maker_arb=True,
            taker_total_cost=0.99,
            taker_total_fee=0.04,
            taker_floor_pnl=-0.03,
            taker_middle_ev=-0.03,
            is_strict_taker_arb=False,
        )
        # 3. NFL Key # Middle (+EV, 36h)
        opp_middle = pairs.PairOpportunity(
            pair_key="spread_ladder_middle:T1-MID:YES:T2-MID:NO",
            pair_type="spread_ladder_middle",
            sport="NFL",
            matchup="NFL Key 3 Middle",
            commence_time=mid_iso,
            leg1_ticker="T1-MID",
            leg1_side="YES",
            leg1_label="KC -2.5",
            leg1_ask=0.52,
            leg1_maker_price=0.51,
            leg1_fractional=False,
            leg2_ticker="T2-MID",
            leg2_side="NO",
            leg2_label="KC -3.5",
            leg2_ask=0.52,
            leg2_maker_price=0.51,
            leg2_fractional=False,
            middle_label="KC wins by exactly 3 (NFL key # · ~14.5% game rate · Historical Margin Prior)",
            middle_prior_prob=0.095,
            maker_total_cost=1.02,
            maker_total_fee=0.02,
            maker_floor_pnl=-0.04,
            maker_middle_ev=0.055,
            is_strict_maker_arb=False,
            taker_total_cost=1.04,
            taker_total_fee=0.04,
            taker_floor_pnl=-0.08,
            taker_middle_ev=0.015,
            is_strict_taker_arb=False,
        )
        # 4. Negative-EV mirror-only parity row (NHL, 6h)
        opp_neg = pairs.PairOpportunity(
            pair_key="ml_parity:T1-NEG:NO:T2-NEG:NO",
            pair_type="ml_parity",
            sport="NHL",
            matchup="Mirror Only Neg EV",
            commence_time=soon_iso,
            leg1_ticker="T1-NEG",
            leg1_side="NO",
            leg1_label="MIN ML",
            leg1_ask=0.33,
            leg1_maker_price=0.32,
            leg1_fractional=False,
            leg2_ticker="T2-NEG",
            leg2_side="NO",
            leg2_label="PHI ML",
            leg2_ask=0.68,
            leg2_maker_price=0.67,
            leg2_fractional=False,
            middle_label="Dual-ticker ML parity",
            middle_prior_prob=0.0,
            maker_total_cost=0.99,
            maker_total_fee=0.02,
            maker_floor_pnl=-0.01,
            maker_middle_ev=-0.01,
            is_strict_maker_arb=False,
            taker_total_cost=1.01,
            taker_total_fee=0.04,
            taker_floor_pnl=-0.05,
            taker_middle_ev=-0.05,
            is_strict_taker_arb=False,
            mirror_note="Mirror saving: Buy PHI NO (68c)",
        )

        all_opps = [opp_taker, opp_maker, opp_middle, opp_neg]
        db.upsert_pair_opportunities(
            all_opps,
            scanned_sports=["basketball_nba", "americanfootball_nfl", "icehockey_nhl"],
        )

        env = {
            "SPREAD_DISABLE_STREAM": "true",
            "SPREAD_AUTH_MODE": "disabled",
            "SPREAD_ALLOW_INSECURE_LOCAL": "true",
            "SPREAD_COOKIE_SECURE": "false",
        }
        with patch.dict(os.environ, env, clear=False):
            with TestClient(app) as client:
                home = client.get("/")
                csrf_m = re.search(
                    r'hx-headers=\'\{"X-CSRF-Token": "([^"]+)"\}\'', home.text
                )
                assert csrf_m is not None
                hdr = {"X-CSRF-Token": csrf_m.group(1)}

                # strict_taker filter
                r_taker = client.get("/pairs?pair_filter=strict_taker")
                self.assertEqual(r_taker.status_code, 200)
                self.assertIn("Taker Arb Game", r_taker.text)
                self.assertIn("Strict Taker Arb", r_taker.text)
                self.assertNotIn("Maker Only 8d Game", r_taker.text)
                self.assertNotIn("NFL Key 3 Middle", r_taker.text)
                self.assertIn("Showing 1 of 4", r_taker.text)

                # strict_arb filter distinguishes Strict Taker Arb vs Strict Maker Arb (Fill Risk)
                r_arb = client.get("/pairs?pair_filter=strict_arb")
                self.assertEqual(r_arb.status_code, 200)
                self.assertIn("Taker Arb Game", r_arb.text)
                self.assertIn("Maker Only 8d Game", r_arb.text)
                self.assertIn("Strict Taker Arb", r_arb.text)
                self.assertIn("Strict Maker Arb (Fill Risk)", r_arb.text)
                self.assertNotIn("NFL Key 3 Middle", r_arb.text)

                # positive_ev excludes negative-EV mirror-only row
                r_pos = client.get("/pairs?pair_filter=positive_ev")
                self.assertEqual(r_pos.status_code, 200)
                self.assertIn("Taker Arb Game", r_pos.text)
                self.assertIn("Maker Only 8d Game", r_pos.text)
                self.assertIn("NFL Key 3 Middle", r_pos.text)
                self.assertNotIn("Mirror Only Neg EV", r_pos.text)

                # middles filter
                r_mid = client.get("/pairs?pair_filter=middles")
                self.assertEqual(r_mid.status_code, 200)
                self.assertIn("NFL Key 3 Middle", r_mid.text)
                self.assertNotIn("Taker Arb Game", r_mid.text)
                self.assertNotIn("Maker Only 8d Game", r_mid.text)

                # pair_max_hours=24 keeps 6h pairs, drops 36h and 8d pairs
                r_24h = client.get("/pairs?pair_max_hours=24")
                self.assertEqual(r_24h.status_code, 200)
                self.assertIn("Taker Arb Game", r_24h.text)
                self.assertIn("Mirror Only Neg EV", r_24h.text)
                self.assertNotIn("NFL Key 3 Middle", r_24h.text)
                self.assertNotIn("Maker Only 8d Game", r_24h.text)

                # pair_sport=NFL
                r_nfl = client.get("/pairs?pair_sport=NFL")
                self.assertEqual(r_nfl.status_code, 200)
                self.assertIn("Maker Only 8d Game", r_nfl.text)
                self.assertIn("NFL Key 3 Middle", r_nfl.text)
                self.assertNotIn("Taker Arb Game", r_nfl.text)

                # Sorting: pair_sort=date puts 6h before 36h before 8d; pair_sort=taker puts +0.08 before +0.015 before -0.03
                r_date = client.get("/pairs?pair_sort=date")
                self.assertLess(
                    r_date.text.index("Taker Arb Game"),
                    r_date.text.index("NFL Key 3 Middle"),
                )
                self.assertLess(
                    r_date.text.index("NFL Key 3 Middle"),
                    r_date.text.index("Maker Only 8d Game"),
                )
                r_tsort = client.get("/pairs?pair_sort=taker")
                self.assertLess(
                    r_tsort.text.index("Taker Arb Game"),
                    r_tsort.text.index("NFL Key 3 Middle"),
                )
                self.assertLess(
                    r_tsort.text.index("NFL Key 3 Middle"),
                    r_tsort.text.index("Maker Only 8d Game"),
                )

                # Dashboard URL params preserve filter bar state & filtered list
                r_dash = client.get(
                    "/?lead_mode=pairs&pair_filter=middles&pair_max_hours=48"
                )
                self.assertEqual(r_dash.status_code, 200)
                self.assertIn('id="pair-filters-bar"', r_dash.text)
                self.assertIn('<option value="48" selected>', r_dash.text)
                self.assertIn("NFL Key 3 Middle", r_dash.text)
                self.assertNotIn("Maker Only 8d Game", r_dash.text)

                # Empty filtered results offer Reset Filters button
                r_empty = client.get("/pairs?pair_filter=strict_taker&pair_sport=NHL")
                self.assertEqual(r_empty.status_code, 200)
                self.assertIn("No pairs match the current filters (4 open total).", r_empty.text)
                self.assertIn("Reset Filters", r_empty.text)

                # POST /pairs/scan honors active filter & sort form inputs
                mock_report = pairs.PairScanReport(
                    opportunities=all_opps,
                    scanned_sports=[
                        "basketball_nba",
                        "americanfootball_nfl",
                        "icehockey_nhl",
                    ],
                    markets_inspected=12,
                )
                with patch("spread.pairs.scan_kalshi_pairs", return_value=mock_report):
                    r_scan = client.post(
                        "/pairs/scan",
                        data={
                            "sports": ["basketball_nba", "americanfootball_nfl"],
                            "pair_filter": "middles",
                            "pair_max_hours": "48",
                            "pair_sport": "NFL",
                            "pair_sort": "taker",
                        },
                        headers=hdr,
                    )
                self.assertEqual(r_scan.status_code, 200)
                self.assertIn("NFL Key 3 Middle", r_scan.text)
                self.assertNotIn("Taker Arb Game", r_scan.text)
                self.assertIn("Showing 1 of 4", r_scan.text)
