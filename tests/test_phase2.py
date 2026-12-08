import os
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
from fastapi.testclient import TestClient

import spread as spread_pkg
from spread import db, kalshi, quota, scanner, security, watcher
from spread.app import app


class Phase2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_phase2.db"
        self._orig_db_path = db.DB_PATH
        self._orig_paper_cash = db.PAPER_STARTING_CASH
        self._orig_mode = kalshi.TRADING_MODE
        self._orig_max_order = kalshi.MAX_ORDER_DOLLARS
        self._orig_max_daily = kalshi.MAX_DAILY_SPEND_DOLLARS
        self._orig_min_reserve = kalshi.MIN_CASH_RESERVE_DOLLARS
        self._orig_prevent_dup = kalshi.PREVENT_DUPLICATE_TICKER
        self._orig_subcent_k = kalshi.SUBCENT_FEES
        self._orig_subcent_s = scanner.SUBCENT_FEES
        self._orig_configured = kalshi.kalshi_client.configured
        self._orig_odds_key = scanner.ODDS_API_KEY
        self._orig_daily_cap = quota.DAILY_MAX_CREDITS
        self._orig_watcher_enabled = watcher.watcher_controller.enabled

        db.DB_PATH = self.db_path
        db.PAPER_STARTING_CASH = Decimal("30.00")
        db.init_db()
        kalshi.TRADING_MODE = "paper"
        kalshi.SUBCENT_FEES = True
        scanner.SUBCENT_FEES = True
        kalshi.kalshi_client.invalidate_balance_cache()
        kalshi.kalshi_client._shard_cache.clear()
        scanner.ODDS_API_KEY = "test-odds-key"
        quota.DAILY_MAX_CREDITS = 16
        watcher.watcher_controller.enabled = False
        security.login_rate_limiter._attempts.clear()

    def tearDown(self) -> None:
        db.DB_PATH = self._orig_db_path
        db.PAPER_STARTING_CASH = self._orig_paper_cash
        kalshi.TRADING_MODE = self._orig_mode
        kalshi.MAX_ORDER_DOLLARS = self._orig_max_order
        kalshi.MAX_DAILY_SPEND_DOLLARS = self._orig_max_daily
        kalshi.MIN_CASH_RESERVE_DOLLARS = self._orig_min_reserve
        kalshi.PREVENT_DUPLICATE_TICKER = self._orig_prevent_dup
        kalshi.SUBCENT_FEES = self._orig_subcent_k
        scanner.SUBCENT_FEES = self._orig_subcent_s
        kalshi.kalshi_client.configured = self._orig_configured
        scanner.ODDS_API_KEY = self._orig_odds_key
        quota.DAILY_MAX_CREDITS = self._orig_daily_cap
        watcher.watcher_controller.enabled = self._orig_watcher_enabled
        security.login_rate_limiter._attempts.clear()
        self.tmpdir.cleanup()

    def test_quota_daily_cap_cooldown_and_kalshi_first_gating(self) -> None:
        # 1. Empty Kalshi markets -> 0 Odds API credits spent
        with (
            patch("spread.scanner.fetch_kalshi_markets", return_value=[]),
            patch("spread.scanner.fetch_sportsbook_fair_probs") as mock_odds,
        ):
            report = scanner.scan_edges_with_report(
                sports=["basketball_nba"],
                market_types=["ML", "SPREAD"],
                respect_quota=True,
            )
            mock_odds.assert_not_called()
            self.assertEqual(report.credits_used, 0)
            self.assertEqual(
                report.skipped_sports["basketball_nba"], "no open Kalshi markets"
            )

        # 2. Live Kalshi ML market present -> requests bookmakers= (not regions) and records credits
        future_iso = (datetime.now(UTC) + timedelta(hours=6)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        local_dt = datetime.fromisoformat(future_iso.replace("Z", "+00:00")).astimezone(
            scanner.LOCAL_TZ
        )
        t_date = local_dt.strftime("%y%b%d").upper()
        kalshi_ml = [
            {
                "ticker": f"KXNBAGAME-{t_date}LALBOS-BOS",
                "title": "Boston wins",
                "yes_sub_title": "Boston",
                "yes_bid_dollars": "0.49",
                "yes_ask_dollars": "0.50",
            }
        ]
        odds_payload = [
            {
                "home_team": "Boston Celtics",
                "away_team": "Los Angeles Lakers",
                "commence_time": future_iso,
                "bookmakers": [
                    {
                        "key": "pinnacle",
                        "markets": [
                            {
                                "key": "h2h",
                                "outcomes": [
                                    {"name": "Boston Celtics", "price": 1.65},
                                    {"name": "Los Angeles Lakers", "price": 2.40},
                                ],
                            }
                        ],
                    }
                ],
            }
        ]

        captured_params: list[dict] = []

        def fake_get(self_client, url, params=None, **kwargs):
            if "the-odds-api.com" in url:
                captured_params.append(dict(params or {}))
                req = httpx.Request("GET", url, params=params)
                return httpx.Response(
                    200,
                    json=odds_payload,
                    headers={
                        "x-requests-remaining": "490",
                        "x-requests-used": "10",
                        "x-requests-last": "1",
                    },
                    request=req,
                )
            raise AssertionError(f"Unexpected URL: {url}")

        with (
            patch(
                "spread.scanner.fetch_kalshi_markets",
                side_effect=lambda c, series: kalshi_ml if series == "KXNBAGAME" else [],
            ),
            patch.object(httpx.Client, "get", autospec=True, side_effect=fake_get),
        ):
            report = scanner.scan_edges_with_report(
                sports=["basketball_nba"],
                market_types=["ML", "SPREAD"],
                min_edge=0.02,
                respect_quota=True,
            )

        self.assertEqual(len(captured_params), 1)
        self.assertIn("bookmakers", captured_params[0])
        self.assertIn("pinnacle", captured_params[0]["bookmakers"])
        self.assertNotIn("regions", captured_params[0])
        self.assertEqual(captured_params[0]["markets"], "h2h")
        self.assertEqual(report.credits_used, 1)
        self.assertEqual(report.scanned_sports, ["basketball_nba"])
        self.assertEqual(quota.quota_manager.status()["daily_used"], 1)
        self.assertEqual(quota.quota_manager.status()["remaining"], 490)

        # 3. Cooldown skips unless force=True
        with patch("spread.scanner.fetch_kalshi_markets", return_value=kalshi_ml):
            skipped = scanner.scan_edges_with_report(
                sports=["basketball_nba"], market_types=["ML"], respect_quota=True
            )
            self.assertIn("cooldown", skipped.skipped_sports["basketball_nba"])

        # 4. Daily cap blocks even when force=True
        quota.DAILY_MAX_CREDITS = 1
        with patch("spread.scanner.fetch_kalshi_markets", return_value=kalshi_ml):
            capped = scanner.scan_edges_with_report(
                sports=["basketball_nba"],
                market_types=["ML"],
                force=True,
                respect_quota=True,
            )
            self.assertIn("Daily Odds API cap reached", capped.skipped_sports["basketball_nba"])

    def test_kalshi_cursor_pagination(self) -> None:
        pages = [
            {"markets": [{"ticker": "M1"}], "cursor": "cur-2"},
            {"markets": [{"ticker": "M2"}], "cursor": ""},
        ]

        def fake_get(url, params=None):
            req = httpx.Request("GET", url, params=params)
            idx = 1 if (params or {}).get("cursor") == "cur-2" else 0
            return httpx.Response(200, json=pages[idx], request=req)

        mock_client = MagicMock(spec=httpx.Client)
        mock_client.get.side_effect = fake_get
        markets = scanner.fetch_kalshi_markets(mock_client, "KXNBAGAME")
        self.assertEqual([m["ticker"] for m in markets], ["M1", "M2"])

        # Paginate portfolio positions & resting orders
        kalshi.TRADING_MODE = "prod"
        client = kalshi.kalshi_client
        client.configured = True
        with (
            patch.object(
                client,
                "request",
                side_effect=[
                    {
                        "market_positions": [{"ticker": "P1", "position_fp": "2.00"}],
                        "cursor": "next-p",
                    },
                    {
                        "market_positions": [{"ticker": "P2", "position_fp": "-3.00"}],
                        "cursor": None,
                    },
                ],
            ),
            patch.object(
                client,
                "_attach_quote",
                side_effect=lambda item: {
                    **item,
                    "bid_dollars": 0.45,
                    "ask_dollars": 0.47,
                    "bid_cents": "45¢",
                    "ask_cents": "47¢",
                },
            ),
        ):
            pos = client.list_active_positions()
            self.assertEqual([p["ticker"] for p in pos], ["P1", "P2"])
            self.assertEqual([p["side"] for p in pos], ["YES", "NO"])

        with (
            patch.object(
                client,
                "request",
                side_effect=[
                    {
                        "orders": [
                            {
                                "order_id": "O1",
                                "ticker": "T1",
                                "action": "buy",
                                "side": "yes",
                                "yes_price_dollars": "0.40",
                                "remaining_count_fp": "5.00",
                            }
                        ],
                        "cursor": "next-o",
                    },
                    {
                        "orders": [
                            {
                                "order_id": "O2",
                                "ticker": "T2",
                                "action": "buy",
                                "side": "no",
                                "no_price_dollars": "0.35",
                                "remaining_count_fp": "4.00",
                            }
                        ],
                        "cursor": "",
                    },
                ],
            ),
            patch.object(
                client,
                "_attach_quote",
                side_effect=lambda item: {
                    **item,
                    "bid_dollars": 0.40,
                    "ask_dollars": 0.42,
                    "bid_cents": "40¢",
                    "ask_cents": "42¢",
                },
            ),
        ):
            orders = client.list_resting_orders()
            self.assertEqual([o["id"] for o in orders], ["O1", "O2"])
            self.assertEqual([o["outcome_side"] for o in orders], ["YES", "NO"])
            self.assertEqual(orders[1]["book_side"], "ask")
            self.assertEqual(orders[1]["cost"], "1.40")

    def test_dst_date_matching_and_robust_team_matching(self) -> None:
        # July (EDT = UTC-4): 04:30Z is 00:30 EDT on July 2 (NOT July 1 EST)
        self.assertTrue(
            scanner.date_matches("2026-07-02T04:30:00Z", "KXTEST-26JUL02ABC-ABC")
        )
        self.assertFalse(
            scanner.date_matches("2026-07-02T04:30:00Z", "KXTEST-26JUL01ABC-ABC")
        )
        # December (EST = UTC-5): 03:00Z on Dec 2 is 22:00 EST on Dec 1
        self.assertTrue(
            scanner.date_matches("2026-12-02T03:00:00Z", "KXNBAGAME-26DEC01BOSLAL-BOS")
        )

        # Diacritics & multi-word mascots
        self.assertTrue(scanner.team_matches("Montréal Canadiens", "Montreal wins"))
        self.assertTrue(scanner.team_matches("Portland Trail Blazers", "Portland"))
        self.assertTrue(
            scanner.team_matches(
                "Portland Trail Blazers", "Portland Trail Blazers win by over 3.5 points"
            )
        )
        self.assertTrue(scanner.team_matches("Columbus Blue Jackets", "Columbus"))
        self.assertTrue(scanner.team_matches("Vegas Golden Knights", "Vegas"))
        self.assertTrue(scanner.team_matches("Duke Blue Devils", "Duke"))

        # Abbreviated city & mascot initial disambiguation
        self.assertTrue(
            scanner.team_matches(
                "San Francisco 49ers", "SF 49ers win by over 6.5 points"
            )
        )
        self.assertTrue(scanner.team_matches("New York Islanders", "New York I"))
        self.assertFalse(scanner.team_matches("New York Rangers", "New York I"))

        # Canonical league ticker codes reject wrong opponent even when team name matches
        self.assertTrue(
            scanner.ticker_matches_game(
                "KXNBAGAME-26DEC01BOSLAL-BOS",
                "Boston Celtics",
                "Los Angeles Lakers",
                "basketball_nba",
            )
        )
        self.assertFalse(
            scanner.ticker_matches_game(
                "KXNBAGAME-26DEC01BOSLAL-BOS",
                "Boston Celtics",
                "Miami Heat",
                "basketball_nba",
            )
        )

        # College qualifier collision guards
        self.assertFalse(scanner.team_matches("Miami Hurricanes", "Miami OH wins"))
        self.assertTrue(scanner.team_matches("Miami (OH) RedHawks", "Miami OH"))
        self.assertFalse(scanner.team_matches("Ohio Bobcats", "Ohio State"))
        self.assertFalse(scanner.team_matches("Indiana Hoosiers", "Indiana State"))

    def test_power_devigging_and_exact_fee(self) -> None:
        p1, p2 = scanner.devig_two_way(1.91, 1.91)
        self.assertAlmostEqual(p1, 0.5, places=6)
        self.assertAlmostEqual(p2, 0.5, places=6)

        # Favorite-longshot bias removal: power devig gives higher favorite prob than proportional
        p_fav, p_dog = scanner.devig_two_way(1.25, 4.00)
        self.assertAlmostEqual(p_fav + p_dog, 1.0, places=9)
        prop_fav = (1 / 1.25) / ((1 / 1.25) + (1 / 4.00))
        self.assertGreater(p_fav, prop_fav)

        # Sub-cent taker fee @ 0.50 -> 0.07 * 0.50 * 0.50 = $0.0175/contract
        self.assertAlmostEqual(scanner.kalshi_taker_fee(0.50), 0.0175, places=6)
        # Whole-cent mode: 10 contracts @ 0.50 on $5 stake -> $0.18 total fee -> $0.018/contract
        with patch.object(scanner, "SUBCENT_FEES", False):
            self.assertAlmostEqual(scanner.kalshi_taker_fee(0.50), 0.018, places=6)

    def test_two_sided_scanning_db_migration_and_stale_expiry(self) -> None:
        # Migrate legacy edges table (without `side`) -> composite PK (kalshi_ticker, side)
        legacy_db = Path(self.tmpdir.name) / "legacy_edges.db"
        with sqlite3.connect(legacy_db) as c:
            c.executescript(
                """
                CREATE TABLE edges (
                    kalshi_ticker TEXT PRIMARY KEY,
                    sport TEXT NOT NULL,
                    market_type TEXT NOT NULL DEFAULT 'ML',
                    matchup TEXT NOT NULL,
                    commence_time TEXT NOT NULL,
                    team TEXT NOT NULL,
                    kalshi_ask REAL NOT NULL,
                    fair_prob REAL NOT NULL,
                    est_fee REAL NOT NULL,
                    net_edge REAL NOT NULL,
                    book_source TEXT NOT NULL,
                    volume REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'open',
                    updated_at TEXT NOT NULL
                );
                INSERT INTO edges VALUES (
                    'KXNBAGAME-OLD-BOS', 'NBA', 'ML', 'LAL @ BOS', '2099-01-01T00:00:00Z',
                    'Boston Celtics', 0.45, 0.55, 0.02, 0.08, 'sharp', 100, 'open', '2026-01-01T00:00:00Z'
                );
                """
            )
        db.DB_PATH = legacy_db
        db.init_db()

        row_yes = db.get_edge("KXNBAGAME-OLD-BOS", side="YES")
        self.assertIsNotNone(row_yes)
        self.assertEqual(row_yes["side"], "YES")

        # Two-sided scanning finds +EV NO opportunities for Spread, Total, and ML
        future_iso = (datetime.now(UTC) + timedelta(hours=5)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        t_date = (
            datetime.fromisoformat(future_iso.replace("Z", "+00:00"))
            .astimezone(scanner.LOCAL_TZ)
            .strftime("%y%b%d")
            .upper()
        )
        games = [
            {
                "matchup": "Los Angeles Lakers @ Boston Celtics",
                "home": "Boston Celtics",
                "away": "Los Angeles Lakers",
                "commence_time": future_iso,
                "source": "sharp (2 books)",
                "teams": {"Boston Celtics": 0.40, "Los Angeles Lakers": 0.60},
                "spreads": {("Boston Celtics", -6.5): (0.48, "sharp (2 books)")},
                "totals": {("Over", 225.5): (0.48, "sharp (2 books)")},
            }
        ]
        markets_map = {
            "KXNBAGAME": [
                {
                    "ticker": f"KXNBAGAME-{t_date}LALBOS-BOS",
                    "title": "Boston wins",
                    "yes_sub_title": "Boston",
                    "yes_bid_dollars": "0.52",  # NO ask = 0.48 vs fair_no = 0.60
                    "yes_ask_dollars": "0.55",
                }
            ],
            "KXNBASPREAD": [
                {
                    "ticker": f"KXNBASPREAD-{t_date}LALBOS-BOS7",
                    "title": "Boston wins by over 6.5 points",
                    "yes_sub_title": "Boston wins by over 6.5 points",
                    "yes_bid_dollars": "0.65",  # NO ask = 0.35 vs fair_no = 0.52 (LAL +6.5)
                    "yes_ask_dollars": "0.67",
                }
            ],
            "KXNBATOTAL": [
                {
                    "ticker": f"KXNBATOTAL-{t_date}LALBOS-225",
                    "title": "Los Angeles Lakers at Boston Celtics: Total Points",
                    "yes_sub_title": "Over 225.5",
                    "yes_bid_dollars": "0.65",  # NO ask = 0.35 vs fair_no = 0.52 (Under 225.5)
                    "yes_ask_dollars": "0.67",
                }
            ],
        }

        with (
            patch(
                "spread.scanner.fetch_kalshi_markets",
                side_effect=lambda c, s: markets_map.get(s, []),
            ),
            patch("spread.scanner.fetch_sportsbook_fair_probs", return_value=games),
        ):
            report = scanner.scan_edges_with_report(
                sports=["basketball_nba"],
                market_types=["ML", "SPREAD", "TOTAL"],
                min_edge=0.03,
                respect_quota=False,
            )

        by_type = {(o.market_type, o.side): o for o in report.opportunities}
        self.assertIn(("ML", "NO"), by_type)
        self.assertIn(("SPREAD", "NO"), by_type)
        self.assertIn(("TOTAL", "NO"), by_type)
        self.assertEqual(by_type[("SPREAD", "NO")].team, "Los Angeles Lakers +6.5")
        self.assertEqual(by_type[("TOTAL", "NO")].team, "Under 225.5")

        # Upsert NBA edges + expire stale NBA open edges (leaving dismissed/placed/NFL untouched)
        with db.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO edges (
                    kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, status, updated_at
                ) VALUES (
                    'KXNBAGAME-DISMISSED-BOS', 'YES', 'NBA', 'ML', 'LAL @ BOS',
                    '2099-01-01T00:00:00Z', 'Boston Celtics', 0.40, 0.50, 0.02, 0.08,
                    'sharp', 100, 'dismissed', '2026-01-01T00:00:00Z'
                )
                """
            )
            conn.execute(
                """
                INSERT INTO edges (
                    kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, status, updated_at
                ) VALUES (
                    'KXNFLGAME-OTHER-BUF', 'YES', 'NFL', 'ML', 'NE @ BUF',
                    '2099-01-01T00:00:00Z', 'Buffalo Bills', 0.40, 0.50, 0.02, 0.08,
                    'sharp', 100, 'open', '2026-01-01T00:00:00Z'
                )
                """
            )

        expired = db.upsert_edges(
            report.opportunities,
            scanned_sports=["basketball_nba"],
            scanned_market_types=["ML", "SPREAD", "TOTAL"],
        )
        self.assertEqual(expired, 1)
        self.assertEqual(db.get_edge("KXNBAGAME-OLD-BOS", side="YES")["status"], "expired")
        self.assertEqual(
            db.get_edge("KXNBAGAME-DISMISSED-BOS", side="YES")["status"], "dismissed"
        )
        self.assertEqual(db.get_edge("KXNFLGAME-OTHER-BUF", side="YES")["status"], "open")

    def test_two_sided_no_order_execution(self) -> None:
        kalshi.TRADING_MODE = "prod"
        kalshi.PREVENT_DUPLICATE_TICKER = False
        kalshi.MAX_ORDER_DOLLARS = Decimal("5.00")
        kalshi.MAX_DAILY_SPEND_DOLLARS = Decimal("15.00")
        kalshi.MIN_CASH_RESERVE_DOLLARS = Decimal("10.00")
        client = kalshi.kalshi_client
        client.configured = True

        future = (datetime.now(UTC) + timedelta(hours=4)).isoformat()
        with db.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO edges (
                    kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, status, updated_at
                ) VALUES ('KXNBAGAME-NO-TEST', 'NO', 'NBA', 'ML', 'LAL @ BOS', ?, 'Boston Celtics',
                          0.50, 0.62, 0.018, 0.102, 'sharp', 500, 'open', ?)
                """,
                (future, datetime.now(UTC).isoformat()),
            )

        # Taker NO: no_ask = 0.50 -> YES-book ask at 0.5000, shard funded with 5.1750
        with (
            patch.object(
                client,
                "get_live_market_quote",
                return_value={
                    "bid": 0.50,
                    "ask": 0.53,
                    "no_bid": 0.47,
                    "no_ask": 0.50,
                    "title": "Boston wins",
                    "subtitle": "Boston",
                },
            ),
            patch.object(
                client, "get_daily_spend_dollars", return_value=Decimal("0.00")
            ),
            patch.object(
                client,
                "get_balance",
                return_value={"cash": "40.00", "portfolio": "0.00", "configured": "true"},
            ),
            patch.object(
                client,
                "_post_order_with_shard_retry",
                return_value={"order_id": "NO-ORD-1"},
            ) as mock_post,
        ):
            res = client.place_guarded_order(
                ticker="KXNBAGAME-NO-TEST",
                max_cost=Decimal("5.00"),
                strategy_name="taker_3pct",
                side="NO",
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["side"], "NO")
            _, payload, req_dollars = mock_post.call_args[0]
            self.assertEqual(payload["side"], "ask")
            self.assertEqual(payload["price"], "0.5000")
            self.assertEqual(req_dollars, Decimal("5.1750"))
            row = db.get_order_by_kalshi_id("NO-ORD-1")
            self.assertEqual(row["side"], "no")

        # Maker NO: no_ask = 0.50 -> maker price 0.49 -> YES-book ask at 0.5100, post_only=True
        with (
            patch.object(
                client,
                "get_live_market_quote",
                return_value={
                    "bid": 0.50,
                    "ask": 0.53,
                    "no_bid": 0.47,
                    "no_ask": 0.50,
                    "title": "Boston wins",
                    "subtitle": "Boston",
                },
            ),
            patch.object(
                client, "get_daily_spend_dollars", return_value=Decimal("0.00")
            ),
            patch.object(
                client,
                "get_balance",
                return_value={"cash": "40.00", "portfolio": "0.00", "configured": "true"},
            ),
            patch.object(
                client,
                "_post_order_with_shard_retry",
                return_value={"order_id": "NO-ORD-2"},
            ) as mock_post,
        ):
            res = client.place_guarded_order(
                ticker="KXNBAGAME-NO-TEST",
                max_cost=Decimal("5.00"),
                strategy_name="maker_1c_2pct",
                side="NO",
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["price"], "0.49")
            _, payload, _ = mock_post.call_args[0]
            self.assertEqual(payload["side"], "ask")
            self.assertEqual(payload["price"], "0.5100")
            self.assertTrue(payload["post_only"])

    def test_watcher_triggers_and_cli_entrypoint(self) -> None:
        m1 = [{"ticker": "KXNBAGAME-T1", "yes_bid_dollars": "0.44", "yes_ask_dollars": "0.45"}]
        # Cold start seeds snapshots without firing triggers
        with patch(
            "spread.watcher.fetch_kalshi_markets",
            side_effect=lambda c, series: m1 if series == "KXNBAGAME" else [],
        ):
            triggered = watcher.detect_kalshi_triggers(
                sports=["basketball_nba"], market_types=["ML"]
            )
            self.assertEqual(triggered, [])
            self.assertEqual(db.get_last_kalshi_ask("KXNBAGAME-T1"), 0.45)

        # >= 2c move fires trigger
        m2 = [{"ticker": "KXNBAGAME-T1", "yes_bid_dollars": "0.47", "yes_ask_dollars": "0.48"}]
        with patch(
            "spread.watcher.fetch_kalshi_markets",
            side_effect=lambda c, series: m2 if series == "KXNBAGAME" else [],
        ):
            triggered = watcher.detect_kalshi_triggers(
                sports=["basketball_nba"], market_types=["ML"]
            )
            self.assertEqual(triggered, ["basketball_nba"])

        # Exhausted daily quota stops watcher
        quota.DAILY_MAX_CREDITS = 0
        self.assertEqual(
            watcher.detect_kalshi_triggers(
                sports=["basketball_nba"], market_types=["ML"]
            ),
            [],
        )

        # CLI entrypoint passes args to uvicorn.run with workers=1
        with patch("spread.uvicorn.run") as mock_uv:
            spread_pkg.main(
                ["--host", "0.0.0.0", "--port", "9000", "--log-level", "debug"]
            )
            mock_uv.assert_called_once_with(
                "spread.app:app",
                host="0.0.0.0",
                port=9000,
                reload=False,
                log_level="debug",
                workers=1,
            )

    def test_http_scan_oob_quota_watcher_toggle_and_no_bet(self) -> None:
        future_iso = (datetime.now(UTC) + timedelta(hours=5)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        no_opp = scanner.EdgeOpportunity(
            sport="NBA",
            matchup="Los Angeles Lakers @ Boston Celtics",
            commence_time=future_iso,
            team="Los Angeles Lakers +6.5",
            kalshi_ticker="KXNBASPREAD-HTTP-NO",
            kalshi_ask=0.40,
            fair_prob=0.55,
            est_fee=0.018,
            net_edge=0.132,
            book_source="sharp (2 books)",
            volume=200.0,
            market_type="SPREAD",
            side="NO",
        )
        yes_opp = scanner.EdgeOpportunity(
            sport="NBA",
            matchup="Los Angeles Lakers @ Boston Celtics",
            commence_time=future_iso,
            team="Boston Celtics -6.5",
            kalshi_ticker="KXNBASPREAD-HTTP-NO",
            kalshi_ask=0.60,
            fair_prob=0.45,
            est_fee=0.018,
            net_edge=-0.168,
            book_source="sharp (2 books)",
            volume=200.0,
            market_type="SPREAD",
            side="YES",
        )
        db.upsert_edges([yes_opp, no_opp])

        with patch.dict(
            os.environ,
            {
                "SPREAD_DISABLE_STREAM": "true",
                "SPREAD_AUTH_MODE": "disabled",
                "SPREAD_ALLOW_INSECURE_LOCAL": "true",
                "SPREAD_COOKIE_SECURE": "false",
            },
        ):
            with TestClient(app) as client:
                dash = client.get("/")
                self.assertEqual(dash.status_code, 200)
                self.assertIn("Watcher: OFF", dash.text)
                self.assertIn('id="quota-badge"', dash.text)
                csrf = dash.text.split('"X-CSRF-Token": "')[1].split('"')[0]

                # Toggle watcher requires CSRF and switches state
                self.assertEqual(client.post("/watcher/toggle").status_code, 403)
                toggled = client.post(
                    "/watcher/toggle", headers={"X-CSRF-Token": csrf}
                )
                self.assertEqual(toggled.status_code, 200)
                self.assertIn("Watcher: ON", toggled.text)

                # POST /scan returns OOB quota badge + summary + NO edge card
                fake_report = scanner.ScanReport(
                    opportunities=[no_opp],
                    scanned_sports=["basketball_nba"],
                    skipped_sports={"americanfootball_nfl": "no open Kalshi markets"},
                    credits_used=1,
                )
                with patch(
                    "spread.app.scan_edges_with_report", return_value=fake_report
                ):
                    scan_resp = client.post(
                        "/scan",
                        data={
                            "sports": ["basketball_nba"],
                            "markets": ["SPREAD"],
                            "min_edge_pct": "2.5",
                        },
                        headers={"X-CSRF-Token": csrf},
                    )
                self.assertEqual(scan_resp.status_code, 200)
                self.assertIn('hx-swap-oob="outerHTML"', scan_resp.text)
                self.assertIn("BUY NO", scan_resp.text)
                self.assertIn("Scanned 1 sport(s) (1 cr)", scan_resp.text)

                # Bet NO side via HTTP
                with patch.object(
                    kalshi.kalshi_client,
                    "get_live_market_quote",
                    return_value={
                        "bid": 0.60,
                        "ask": 0.62,
                        "no_bid": 0.38,
                        "no_ask": 0.40,
                        "title": "Boston",
                        "subtitle": "Boston",
                    },
                ):
                    bet_resp = client.post(
                        "/edges/KXNBASPREAD-HTTP-NO/bet",
                        data={
                            "stake": "5.00",
                            "strategy_name": "maker_1c_2pct",
                            "side": "NO",
                        },
                        headers={"X-CSRF-Token": csrf},
                    )
                self.assertEqual(bet_resp.status_code, 200)
                self.assertIn("NO KXNBASPREAD-HTTP-NO", bet_resp.text)
                self.assertEqual(
                    db.get_edge("KXNBASPREAD-HTTP-NO", side="NO")["status"], "placed"
                )
                # YES edge on same ticker remained independent
                self.assertEqual(
                    db.get_edge("KXNBASPREAD-HTTP-NO", side="YES")["status"], "expired"
                )

                # Dismiss YES side leaves NO status untouched
                db.set_edge_status("KXNBASPREAD-HTTP-NO", "open", side="YES")
                dis = client.post(
                    "/edges/KXNBASPREAD-HTTP-NO/dismiss",
                    data={"side": "YES"},
                    headers={"X-CSRF-Token": csrf},
                )
                self.assertEqual(dis.status_code, 200)
                self.assertEqual(
                    db.get_edge("KXNBASPREAD-HTTP-NO", side="YES")["status"],
                    "dismissed",
                )
                self.assertEqual(
                    db.get_edge("KXNBASPREAD-HTTP-NO", side="NO")["status"], "placed"
                )


if __name__ == "__main__":
    unittest.main()
