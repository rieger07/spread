import logging
import os
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from spread import (
    config,
    db,
    kalshi,
    quota,
    scanner,
    scores,
    security,
    time_utils,
)
from spread.app import app


def _make_espn_event(
    *,
    event_id: str,
    away_abbr: str,
    away_name: str,
    away_short: str,
    away_location: str,
    away_score: str | None,
    home_abbr: str,
    home_name: str,
    home_short: str,
    home_location: str,
    home_score: str | None,
    state: str,
    completed: bool = False,
    short_detail: str = "",
    display_clock: str = "",
    period: int = 0,
    date_iso: str = "2026-12-07T00:00:00Z",
    situation: dict | None = None,
) -> dict:
    comp: dict = {
        "id": event_id,
        "date": date_iso,
        "competitors": [
            {
                "id": f"home-{home_abbr}",
                "homeAway": "home",
                "score": home_score if home_score is not None else "0",
                "team": {
                    "abbreviation": home_abbr,
                    "displayName": home_name,
                    "shortDisplayName": home_short,
                    "location": home_location,
                },
            },
            {
                "id": f"away-{away_abbr}",
                "homeAway": "away",
                "score": away_score if away_score is not None else "0",
                "team": {
                    "abbreviation": away_abbr,
                    "displayName": away_name,
                    "shortDisplayName": away_short,
                    "location": away_location,
                },
            },
        ],
        "status": {
            "displayClock": display_clock,
            "period": period,
            "type": {
                "state": state,
                "completed": completed,
                "shortDetail": short_detail,
            },
        },
    }
    if situation is not None:
        comp["situation"] = situation
    return {
        "id": event_id,
        "date": date_iso,
        "name": f"{away_name} at {home_name}",
        "competitions": [comp],
    }


class Phase11TimezoneAndScoresTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.db_path = self.tmp / "test_phase11.db"

        self._orig_db_path = db.DB_PATH
        self._orig_paper_cash = db.PAPER_STARTING_CASH
        self._orig_mode = kalshi.TRADING_MODE
        self._orig_configured = kalshi.kalshi_client.configured
        self._orig_max_order = kalshi.MAX_ORDER_DOLLARS
        self._orig_max_daily = kalshi.MAX_DAILY_SPEND_DOLLARS
        self._orig_min_reserve = kalshi.MIN_CASH_RESERVE_DOLLARS

        db.DB_PATH = self.db_path
        db.PAPER_STARTING_CASH = Decimal("100.00")
        db.init_db()
        kalshi.TRADING_MODE = "paper"
        kalshi.kalshi_client.configured = False
        kalshi.MAX_ORDER_DOLLARS = Decimal("10.00")
        kalshi.MAX_DAILY_SPEND_DOLLARS = Decimal("50.00")
        kalshi.MIN_CASH_RESERVE_DOLLARS = Decimal("5.00")
        kalshi.kalshi_client.invalidate_balance_cache()
        scores.live_score_manager.clear_cache()

    def tearDown(self) -> None:
        scores.live_score_manager.clear_cache()
        db.DB_PATH = self._orig_db_path
        db.PAPER_STARTING_CASH = self._orig_paper_cash
        kalshi.TRADING_MODE = self._orig_mode
        kalshi.kalshi_client.configured = self._orig_configured
        kalshi.MAX_ORDER_DOLLARS = self._orig_max_order
        kalshi.MAX_DAILY_SPEND_DOLLARS = self._orig_max_daily
        kalshi.MIN_CASH_RESERVE_DOLLARS = self._orig_min_reserve
        self.tmpdir.cleanup()

    def _auth_client_login(self, client: TestClient, secret: str) -> dict[str, str]:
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
        return {"X-CSRF-Token": sess_csrf}

    def test_utc_daily_spend_quota_and_kalshi_cutoffs(self) -> None:
        # Paper and prod orders crossing UTC midnight vs non-UTC offsets
        with db.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO paper_orders (
                    kalshi_ticker, strategy, order_style, side, price_dollars,
                    contracts, cost_dollars, fee_dollars, fair_prob_at_bet, status,
                    order_action, created_at
                ) VALUES
                    ('KX-DEC06', 'taker_3pct', 'taker', 'yes', '0.50', 4, '2.00', '0.10', 0.55, 'filled', 'buy', '2026-12-06T23:30:00+00:00'),
                    ('KX-DEC07-UTC', 'taker_3pct', 'taker', 'yes', '0.50', 6, '3.00', '0.15', 0.55, 'filled', 'buy', '2026-12-07T01:30:00+00:00'),
                    ('KX-DEC07-OFF', 'taker_3pct', 'taker', 'yes', '0.50', 2, '1.00', '0.05', 0.55, 'filled', 'buy', '2026-12-06T22:00:00-05:00')
                """
            )
            conn.execute(
                """
                INSERT INTO orders (
                    kalshi_ticker, env, strategy, order_style, side, price_dollars,
                    contracts, cost_dollars, fee_dollars, fair_prob_at_bet, status,
                    order_action, created_at
                ) VALUES
                    ('KX-PROD-06', 'prod', 'taker_3pct', 'taker', 'yes', '0.50', 4, '2.00', '0.00', 0.55, 'filled', 'buy', '2026-12-06T23:59:00+00:00'),
                    ('KX-PROD-07', 'prod', 'taker_3pct', 'taker', 'yes', '0.50', 8, '4.00', '0.00', 0.55, 'filled', 'buy', '2026-12-06T20:00:00-05:00')
                """
            )

        self.assertEqual(
            db.get_local_daily_spend("paper", utc_date="2026-12-06"),
            Decimal("2.10"),
        )
        self.assertEqual(
            db.get_local_daily_spend("paper", utc_date="2026-12-07"),
            Decimal("4.20"),
        )
        self.assertEqual(
            db.get_local_daily_spend("prod", utc_date="2026-12-06"),
            Decimal("2.00"),
        )
        self.assertEqual(
            db.get_local_daily_spend("prod", utc_date="2026-12-07"),
            Decimal("4.00"),
        )

        # Odds credits record/read strictly by UTC date
        with patch("spread.db.utc_today_str", return_value="2026-12-07"):
            self.assertEqual(db.record_odds_credits(3), 3)
            self.assertEqual(db.get_today_odds_credits(), 3)
        self.assertEqual(db.get_today_odds_credits(utc_date="2026-12-06"), 0)

        qm = quota.QuotaManager(db_path=self.db_path)
        with patch("spread.quota.utc_today_str", return_value="2026-12-07"):
            qm.record_headers(
                {"x-requests-remaining": "490", "x-requests-used": "10", "x-requests-last": "2"}
            )
            st = qm.status()
            self.assertEqual(st["daily_used"], 5)

        # Kalshi REST fills/resting spend use UTC midnight boundary
        fixed_utc_day_start = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)
        expected_min_ts = int(fixed_utc_day_start.timestamp())
        seen_params: list[dict] = []

        def fake_request(method: str, path: str, params=None, **_kwargs):
            if path == "/portfolio/fills":
                seen_params.append(dict(params or {}))
                return {
                    "fills": [
                        {
                            "action": "buy",
                            "side": "yes",
                            "count_fp": "2",
                            "yes_price_dollars": "0.50",
                            "fee_cost": "0.04",
                        }
                    ]
                }
            if path == "/portfolio/orders":
                return {
                    "orders": [
                        {
                            "action": "buy",
                            "side": "yes",
                            "remaining_count_fp": "2",
                            "yes_price_dollars": "0.40",
                            "created_time": "2026-12-06T23:55:00Z",
                        },
                        {
                            "action": "buy",
                            "side": "yes",
                            "remaining_count_fp": "3",
                            "yes_price_dollars": "0.40",
                            "created_time": "2026-12-07T00:05:00Z",
                        },
                    ]
                }
            return {}

        kalshi.kalshi_client.configured = True
        with (
            patch("spread.kalshi.utc_day_start", return_value=fixed_utc_day_start),
            patch.object(kalshi.kalshi_client, "request", side_effect=fake_request),
        ):
            fills_spend = kalshi.kalshi_client.get_today_buy_spend_dollars()
            resting_spend = kalshi.kalshi_client.get_resting_buy_exposure_dollars()

        self.assertEqual(seen_params[0]["min_ts"], expected_min_ts)
        self.assertEqual(fills_spend, Decimal("1.04"))
        self.assertEqual(resting_spend, Decimal("1.20"))

    def test_utc_logging_config_settings_and_kalshi_ticker_date_matches(self) -> None:
        # Logging formats strictly in UTC with Z suffix
        spread_log = config.configure_logging("INFO")
        self.assertEqual(spread_log.level, logging.INFO)
        root_handlers = logging.getLogger().handlers
        self.assertTrue(root_handlers)
        fmt = root_handlers[0].formatter
        self.assertIsNotNone(fmt)
        assert fmt is not None
        self.assertIs(fmt.converter, time.gmtime)
        rec = logging.LogRecord("spread.test", logging.INFO, __file__, 1, "hello", (), None)
        self.assertIn("Z INFO [spread.test] hello", fmt.format(rec))

        # SPREAD_DISPLAY_TIMEZONE validation
        s_default = config.load_settings(env={}, load_env_file=False)
        self.assertEqual(s_default.display_timezone, "UTC")
        self.assertTrue(s_default.live_scores_enabled)

        s_tokyo = config.load_settings(
            env={"SPREAD_DISPLAY_TIMEZONE": "Asia/Tokyo", "SPREAD_LIVE_SCORES_ENABLED": "false"},
            load_env_file=False,
        )
        self.assertEqual(s_tokyo.display_timezone, "Asia/Tokyo")
        self.assertFalse(s_tokyo.live_scores_enabled)

        with self.assertRaises(ValueError):
            config.load_settings(
                env={"SPREAD_DISPLAY_TIMEZONE": "Mars/Olympus_Mons"},
                load_env_file=False,
            )

        # Kalshi ticker date matching stays anchored to US Eastern schedule dates
        # 2026-12-07 03:00 UTC == 2026-12-06 22:00 EST
        self.assertTrue(scanner.date_matches("2026-12-07T03:00:00Z", "KXNBAGAME-26DEC06BOSNYK-BOS"))
        self.assertFalse(scanner.date_matches("2026-12-07T03:00:00Z", "KXNBAGAME-26DEC07BOSNYK-BOS"))

    def test_time_utils_formatting_and_settings_modal_routes(self) -> None:
        self.assertEqual(time_utils.validate_timezone(""), "UTC")
        self.assertEqual(time_utils.validate_timezone("utc"), "UTC")
        self.assertEqual(time_utils.validate_timezone("America/Los_Angeles"), "America/Los_Angeles")
        for bad in ("Mars/Olympus", "../../etc/passwd", "/UTC"):
            with self.assertRaises(ValueError):
                time_utils.validate_timezone(bad)

        sample_utc = "2026-12-07T03:00:00Z"
        self.assertEqual(time_utils.format_display_event_dt(sample_utc, tz_name="UTC"), "Mon, Dec 7 · 3:00 AM UTC")
        self.assertEqual(
            time_utils.format_display_event_dt(sample_utc, tz_name="America/New_York"),
            "Sun, Dec 6 · 10:00 PM EST",
        )
        self.assertEqual(
            time_utils.format_display_event_dt(sample_utc, tz_name="America/Los_Angeles"),
            "Sun, Dec 6 · 7:00 PM PST",
        )
        self.assertEqual(
            time_utils.format_display_event_dt(sample_utc, tz_name="Asia/Tokyo"),
            "Mon, Dec 7 · 12:00 PM JST",
        )
        self.assertEqual(
            time_utils.format_display_short_ts(sample_utc, tz_name="America/Los_Angeles"),
            "Dec 6, 7:00 PM PST",
        )
        self.assertEqual(time_utils.get_timezone_abbr("Asia/Tokyo"), "JST")
        self.assertEqual(time_utils.get_timezone_offset_label("Asia/Tokyo"), "UTC+09:00")

        # Seed open edge, pair, and trade history row to verify dynamic TZ across views
        future_dt = (datetime.now(UTC) + timedelta(hours=6)).replace(
            hour=3, minute=0, second=0, microsecond=0
        )
        if future_dt <= datetime.now(UTC):
            future_dt += timedelta(days=1)
        future_iso = future_dt.isoformat()
        with db.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO edges (
                    kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, status, updated_at
                ) VALUES ('KXNBAGAME-26DEC06BOSNYK-BOS', 'YES', 'NBA', 'ML', 'BOS @ NYK', ?, 'Boston Celtics',
                          0.45, 0.55, 0.02, 0.08, 'sharp (pinnacle)', 500, 'open', ?)
                """,
                (future_iso, datetime.now(UTC).isoformat()),
            )
            conn.execute(
                """
                INSERT INTO pair_opportunities (
                    pair_key, pair_type, sport, matchup, commence_time,
                    leg1_ticker, leg1_side, leg1_label, leg1_ask, leg1_maker_price, leg1_fractional,
                    leg2_ticker, leg2_side, leg2_label, leg2_ask, leg2_maker_price, leg2_fractional,
                    middle_label, middle_prior_prob,
                    maker_total_cost, maker_total_fee, maker_floor_pnl, maker_middle_ev,
                    taker_total_cost, taker_total_fee, taker_floor_pnl, taker_middle_ev,
                    is_strict_arb, is_strict_maker_arb, is_strict_taker_arb,
                    mirror_note, status, updated_at
                ) VALUES (
                    'ml_parity:BOS:NYK', 'ml_parity', 'NBA', 'BOS @ NYK', ?,
                    'KXNBAGAME-26DEC06BOSNYK-BOS', 'YES', 'Boston', 0.45, 0.44, 0,
                    'KXNBAGAME-26DEC06BOSNYK-NYK', 'YES', 'New York', 0.50, 0.49, 0,
                    'Box', 0.0, 0.93, 0.02, 0.05, 0.05, 0.95, 0.04, 0.01, 0.01,
                    1, 1, 1, '', 'open', '2026-12-06T20:00:00+00:00'
                )
                """,
                (future_iso,),
            )
            conn.execute(
                """
                INSERT INTO paper_orders (
                    kalshi_ticker, strategy, order_style, side, team, sport, market_type, matchup,
                    commence_time, price_dollars, contracts, cost_dollars, fee_dollars,
                    fair_prob_at_bet, status, created_at
                ) VALUES (
                    'KXNBAGAME-26DEC06BOSNYK-BOS', 'maker_1c_2pct', 'maker', 'yes', 'Boston Celtics',
                    'NBA', 'ML', 'BOS @ NYK', ?, '0.44', 5, '2.20', '0.04',
                    0.55, 'filled', '2026-12-07T03:00:00+00:00'
                )
                """,
                (future_iso,),
            )

        secret = "test-secret-key-phase11-min-32-bytes"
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
                hdr = self._auth_client_login(client, secret)

                dash = client.get("/")
                self.assertEqual(dash.status_code, 200)
                self.assertIn("settings-modal-btn", dash.text)
                self.assertIn("Settings (UTC)", dash.text)
                self.assertIn("settings-modal", dash.text)

                # CSRF required for POST /settings
                self.assertEqual(
                    client.post("/settings", data={"display_timezone": "America/New_York"}).status_code,
                    403,
                )

                get_cfg = client.get("/settings")
                self.assertEqual(get_cfg.status_code, 200)
                self.assertIn("App Settings", get_cfg.text)
                self.assertIn("settings-tz-select", get_cfg.text)

                # Invalid timezone rejected cleanly without persisting
                bad_save = client.post(
                    "/settings",
                    data={"display_timezone": "UTC", "custom_timezone": "Mars/Olympus_Mons"},
                    headers=hdr,
                )
                self.assertEqual(bad_save.status_code, 200)
                self.assertIn("Unsupported IANA timezone", bad_save.text)
                self.assertIsNone(db.get_app_setting("display_timezone"))

                # Valid timezone saves, emits HX-Trigger + OOB badge, updates all views
                good_save = client.post(
                    "/settings",
                    data={"display_timezone": "America/Los_Angeles", "custom_timezone": ""},
                    headers=hdr,
                )
                self.assertEqual(good_save.status_code, 200)
                self.assertIn("Saved!", good_save.text)
                self.assertIn('hx-swap-oob="outerHTML"', good_save.text)
                self.assertIn("Settings (PST)", good_save.text)
                self.assertEqual(good_save.headers.get("HX-Trigger"), "settingsUpdated")
                self.assertEqual(db.get_app_setting("display_timezone"), "America/Los_Angeles")

                edges_html = client.get("/edges").text
                pairs_html = client.get("/pairs").text
                history_html = client.get("/history?section=journal").text
                alerts_html = client.get("/alerts/config").text

                expected_la_event = time_utils.format_display_event_dt(
                    future_iso, tz_name="America/Los_Angeles"
                )
                self.assertIn(expected_la_event, edges_html)
                self.assertIn(expected_la_event, pairs_html)
                self.assertIn("Dec 6, 7:00 PM PST", history_html)
                self.assertIn("Quiet Hours (PST, HH:MM-HH:MM)", alerts_html)

    def test_espn_scoreboard_parsing_matching_caching_and_fail_open(self) -> None:
        captured_urls: list[str] = []

        nba_payload = {
            "events": [
                _make_espn_event(
                    event_id="nba-1",
                    away_abbr="BOS",
                    away_name="Boston Celtics",
                    away_short="Celtics",
                    away_location="Boston",
                    away_score="84",
                    home_abbr="NY",
                    home_name="New York Knicks",
                    home_short="Knicks",
                    home_location="New York",
                    home_score="79",
                    state="in",
                    short_detail="4:32 - 3rd",
                    display_clock="4:32",
                    period=3,
                    date_iso="2026-12-07T00:00:00Z",
                )
            ]
        }
        nfl_payload = {
            "events": [
                _make_espn_event(
                    event_id="nfl-1",
                    away_abbr="BUF",
                    away_name="Buffalo Bills",
                    away_short="Bills",
                    away_location="Buffalo",
                    away_score="17",
                    home_abbr="KC",
                    home_name="Kansas City Chiefs",
                    home_short="Chiefs",
                    home_location="Kansas City",
                    home_score="20",
                    state="in",
                    short_detail="2:14 - 4th",
                    display_clock="2:14",
                    period=4,
                    date_iso="2026-12-07T01:20:00Z",
                    situation={"shortDownDistanceText": "3rd & 7 at KC 35"},
                )
            ]
        }
        nhl_payload = {
            "events": [
                _make_espn_event(
                    event_id="nhl-1",
                    away_abbr="VGK",
                    away_name="Vegas Golden Knights",
                    away_short="Golden Knights",
                    away_location="Vegas",
                    away_score="4",
                    home_abbr="EDM",
                    home_name="Edmonton Oilers",
                    home_short="Oilers",
                    home_location="Edmonton",
                    home_score="3",
                    state="post",
                    completed=True,
                    short_detail="Final/OT",
                    period=4,
                    date_iso="2026-12-07T02:00:00Z",
                )
            ]
        }
        ncaab_payload = {
            "events": [
                _make_espn_event(
                    event_id="ncaab-1",
                    away_abbr="DUKE",
                    away_name="Duke Blue Devils",
                    away_short="Duke",
                    away_location="Duke",
                    away_score="51",
                    home_abbr="UNC",
                    home_name="North Carolina Tar Heels",
                    home_short="North Carolina",
                    home_location="North Carolina",
                    home_score="48",
                    state="in",
                    short_detail="Halftime",
                    period=2,
                    date_iso="2026-12-07T00:30:00Z",
                ),
                _make_espn_event(
                    event_id="ncaab-pre",
                    away_abbr="KU",
                    away_name="Kansas Jayhawks",
                    away_short="Kansas",
                    away_location="Kansas",
                    away_score="0",
                    home_abbr="BAY",
                    home_name="Baylor Bears",
                    home_short="Baylor",
                    home_location="Baylor",
                    home_score="0",
                    state="pre",
                    short_detail="12/7 - 9:00 PM EST",
                    date_iso="2026-12-08T02:00:00Z",
                ),
            ]
        }

        def handler(request: httpx.Request) -> httpx.Response:
            captured_urls.append(str(request.url))
            path = request.url.path
            if "/basketball/nba/" in path:
                return httpx.Response(200, json=nba_payload)
            if "/football/nfl/" in path:
                return httpx.Response(200, json=nfl_payload)
            if "/hockey/nhl/" in path:
                return httpx.Response(200, json=nhl_payload)
            if "/basketball/mens-college-basketball/" in path:
                self.assertEqual(request.url.params.get("groups"), "50")
                self.assertEqual(request.url.params.get("limit"), "500")
                return httpx.Response(200, json=ncaab_payload)
            return httpx.Response(404)

        mock_http = httpx.Client(transport=httpx.MockTransport(handler))
        mgr = scores.LiveScoreManager()

        items = [
            {
                "ticker": "KXNBAGAME-26DEC06BOSNYK-BOS",
                "sport": "NBA",
                "matchup": "Boston Celtics @ New York Knicks",
            },
            {
                "ticker": "KXNBASPREAD-26DEC06BOSNYK-BOS4",
                "sport": "NBA",
                "matchup": "Boston Celtics @ New York Knicks",
            },
            {
                "ticker": "KXNFLGAME-26DEC06BUFKC-KC",
                "sport": "NFL",
                "matchup": "Buffalo Bills @ Kansas City Chiefs",
            },
            {
                "ticker": "KXNHLGAME-26DEC06VGKEDM-VGK",
                "sport": "NHL",
                "matchup": "Vegas Golden Knights @ Edmonton Oilers",
            },
            {
                "ticker": "KXNCAABGAME-26DEC06DUKUNC-DUK",
                "sport": "NCAAB",
                "matchup": "Duke Blue Devils @ North Carolina Tar Heels",
            },
            {
                "ticker": "KXNCAABGAME-26DEC07KUBAY-KU",
                "sport": "NCAAB",
                "matchup": "Kansas Jayhawks @ Baylor Bears",
                "commence_time": "2026-12-08T02:00:00Z",
            },
        ]

        res = mgr.get_scores_for_items(items, tz_name="UTC", http_client=mock_http, force_enabled=True)
        self.assertEqual(res["KXNBAGAME-26DEC06BOSNYK-BOS"]["score_line"], "BOS 84 - 79 NY")
        self.assertEqual(res["KXNBAGAME-26DEC06BOSNYK-BOS"]["status_label"], "● LIVE")
        self.assertEqual(res["KXNBAGAME-26DEC06BOSNYK-BOS"]["detail_display"], "4:32 - 3rd")
        self.assertEqual(res["KXNBAGAME-26DEC06BOSNYK-BOS"]["meta_display"], "BOS +5 · Tot 163")
        # Both NBA positions on same date share single scoreboard call
        self.assertEqual(res["KXNBASPREAD-26DEC06BOSNYK-BOS4"]["score_line"], "BOS 84 - 79 NY")
        # NFL situation included
        self.assertEqual(
            res["KXNFLGAME-26DEC06BUFKC-KC"]["meta_display"],
            "KC +3 · Tot 37 · 3rd & 7 at KC 35",
        )
        # NHL Final
        self.assertEqual(res["KXNHLGAME-26DEC06VGKEDM-VGK"]["status_label"], "FINAL")
        self.assertEqual(res["KXNHLGAME-26DEC06VGKEDM-VGK"]["detail_display"], "Final/OT")
        # NCAAB matchup-based match
        self.assertEqual(res["KXNCAABGAME-26DEC06DUKUNC-DUK"]["score_line"], "DUKE 51 - 48 UNC")
        # Pre-game ignores ESPN EST shortDetail and formats in configured display timezone
        pre_utc = res["KXNCAABGAME-26DEC07KUBAY-KU"]
        self.assertEqual(pre_utc["status_label"], "PRE")
        self.assertEqual(pre_utc["score_line"], "KU @ BAY")
        self.assertEqual(pre_utc["detail_display"], "Tue, Dec 8 · 2:00 AM UTC")
        self.assertNotIn("EST", pre_utc["detail_display"])

        # Re-querying immediately hits TTL cache (0 additional HTTP calls) and re-formats for Tokyo TZ
        calls_before = len(captured_urls)
        self.assertEqual(calls_before, 5)  # NBA, NFL, NHL, NCAAB Dec 06, NCAAB Dec 07
        res_tokyo = mgr.get_scores_for_items(
            items, tz_name="Asia/Tokyo", http_client=mock_http, force_enabled=True
        )
        self.assertEqual(len(captured_urls), calls_before)
        self.assertEqual(
            res_tokyo["KXNCAABGAME-26DEC07KUBAY-KU"]["detail_display"],
            "Tue, Dec 8 · 11:00 AM JST",
        )

        # Fail-open on HTTP 500
        err_http = httpx.Client(
            transport=httpx.MockTransport(lambda _r: httpx.Response(500, text="boom"))
        )
        mgr.clear_cache()
        res_err = mgr.get_scores_for_items(
            items[:1], tz_name="UTC", http_client=err_http, force_enabled=True
        )
        self.assertEqual(res_err, {})

    def test_positions_and_orders_render_and_poll_live_scores(self) -> None:
        future_iso = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
        with db.get_conn() as conn:
            # Multi-leg pin position (2 legs on BOS @ NYK) + standalone position (BUF @ KC) + resting order
            conn.execute(
                """
                INSERT INTO edges (
                    kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, status, updated_at
                ) VALUES
                    ('KXNBAGAME-26DEC06BOSNYK-BOS', 'YES', 'NBA', 'ML', 'Boston Celtics @ New York Knicks', ?, 'Boston Celtics',
                     0.55, 0.60, 0.02, 0.03, 'sharp (pinnacle)', 500, 'placed', ?),
                    ('KXNBASPREAD-26DEC06BOSNYK-BOS2', 'NO', 'NBA', 'SPREAD', 'Boston Celtics @ New York Knicks', ?, 'Boston Celtics -1.5',
                     0.46, 0.50, 0.02, 0.02, 'sharp (pinnacle)', 400, 'placed', ?),
                    ('KXNFLGAME-26DEC06BUFKC-KC', 'YES', 'NFL', 'ML', 'Buffalo Bills @ Kansas City Chiefs', ?, 'Kansas City Chiefs',
                     0.62, 0.65, 0.02, 0.01, 'sharp (pinnacle)', 900, 'placed', ?)
                """,
                (future_iso, future_iso, future_iso, future_iso, future_iso, future_iso),
            )
            conn.execute(
                """
                INSERT INTO kalshi_snapshots (ticker, sport_key, title, subtitle, last_bid, last_ask, updated_at)
                VALUES
                    ('KXNBAGAME-26DEC06BOSNYK-BOS', 'basketball_nba', 'Boston at New York', 'Boston Celtics', 0.58, 0.60, ?),
                    ('KXNBASPREAD-26DEC06BOSNYK-BOS2', 'basketball_nba', 'Boston at New York', 'Boston wins by over 1.5 points', 0.52, 0.54, ?),
                    ('KXNFLGAME-26DEC06BUFKC-KC', 'americanfootball_nfl', 'Buffalo at Kansas City', 'Kansas City Chiefs', 0.64, 0.66, ?)
                """,
                (future_iso, future_iso, future_iso),
            )
            conn.execute(
                """
                INSERT INTO paper_orders (
                    kalshi_ticker, strategy, order_style, side, team, sport, market_type, matchup,
                    commence_time, price_dollars, contracts, cost_dollars, fee_dollars,
                    fair_prob_at_bet, status, order_action, created_at
                ) VALUES
                    ('KXNBAGAME-26DEC06BOSNYK-BOS', 'maker_1c_2pct', 'maker', 'yes', 'Boston Celtics',
                     'NBA', 'ML', 'Boston Celtics @ New York Knicks', ?, '0.55', 5, '2.75', '0.03',
                     0.60, 'filled', 'buy', '2026-12-06T23:00:00+00:00'),
                    ('KXNBASPREAD-26DEC06BOSNYK-BOS2', 'maker_1c_2pct', 'maker', 'no', 'Boston Celtics wins by over 1.5 points',
                     'NBA', 'SPREAD', 'Boston Celtics @ New York Knicks', ?, '0.46', 5, '2.30', '0.03',
                     0.50, 'filled', 'buy', '2026-12-06T23:00:00+00:00'),
                    ('KXNFLGAME-26DEC06BUFKC-KC', 'maker_1c_2pct', 'maker', 'yes', 'Kansas City Chiefs',
                     'NFL', 'ML', 'Buffalo Bills @ Kansas City Chiefs', ?, '0.62', 3, '1.86', '0.03',
                     0.65, 'filled', 'buy', '2026-12-06T23:05:00+00:00'),
                    ('KXNFLGAME-26DEC06BUFKC-KC', 'maker_1c_2pct', 'maker', 'yes', 'Kansas City Chiefs',
                     'NFL', 'ML', 'Buffalo Bills @ Kansas City Chiefs', ?, '0.59', 2, '1.18', '0.02',
                     0.65, 'resting', 'buy', '2026-12-06T23:06:00+00:00')
                """,
                (future_iso, future_iso, future_iso, future_iso),
            )

        nba_live = {
            "source": "espn",
            "event_id": "nba-1",
            "sport": "NBA",
            "state": "in",
            "completed": False,
            "status_label": "● LIVE",
            "short_detail": "4:32 - 3rd",
            "detail_display": "4:32 - 3rd",
            "display_clock": "4:32",
            "period": 3,
            "away_abbr": "BOS",
            "away_name": "Boston Celtics",
            "away_score": 84,
            "home_abbr": "NYK",
            "home_name": "New York Knicks",
            "home_score": 79,
            "score_line": "BOS 84 - 79 NYK",
            "leader_margin": "BOS +5",
            "total_points": 163,
            "situation": "",
            "meta_display": "BOS +5 · Tot 163",
            "start_time_utc": future_iso,
            "start_time_display": "Sun, Dec 6 · 7:00 PM UTC",
            "fetched_at": "2026-12-07T01:00:00+00:00",
        }
        nfl_live = {
            "source": "espn",
            "event_id": "nfl-1",
            "sport": "NFL",
            "state": "in",
            "completed": False,
            "status_label": "● LIVE",
            "short_detail": "2:14 - 4th",
            "detail_display": "2:14 - 4th",
            "display_clock": "2:14",
            "period": 4,
            "away_abbr": "BUF",
            "away_name": "Buffalo Bills",
            "away_score": 17,
            "home_abbr": "KC",
            "home_name": "Kansas City Chiefs",
            "home_score": 20,
            "score_line": "BUF 17 - 20 KC",
            "leader_margin": "KC +3",
            "total_points": 37,
            "situation": "3rd & 7 at KC 35",
            "meta_display": "KC +3 · Tot 37 · 3rd & 7 at KC 35",
            "start_time_utc": future_iso,
            "start_time_display": "Sun, Dec 6 · 8:20 PM UTC",
            "fetched_at": "2026-12-07T01:00:00+00:00",
        }

        def fake_attach(items: list[dict], **_kwargs) -> list[dict]:
            for item in items:
                t = str(item.get("ticker") or "")
                if "BOSNYK" in t:
                    item["live_score"] = nba_live
                elif "BUFKC" in t:
                    item["live_score"] = nfl_live
                else:
                    item["live_score"] = None
                item["commence_display"] = "Sun, Dec 6 · 7:00 PM UTC"
            return items

        secret = "test-secret-key-phase11-orders-32b"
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
            patch.object(scores.live_score_manager, "attach_live_scores", side_effect=fake_attach),
        ):
            with TestClient(app) as client:
                self._auth_client_login(client, secret)

                pos_resp = client.get("/positions")
                self.assertEqual(pos_resp.status_code, 200)
                self.assertIn("● LIVE", pos_resp.text)
                self.assertIn("BOS 84 - 79 NYK", pos_resp.text)
                self.assertIn("4:32 - 3rd", pos_resp.text)
                self.assertIn("BOS +5 · Tot 163", pos_resp.text)
                self.assertIn("BUF 17 - 20 KC", pos_resp.text)
                self.assertIn("KC +3 · Tot 37 · 3rd &amp; 7 at KC 35", pos_resp.text)

                live_pos = client.get("/positions/live")
                self.assertEqual(live_pos.status_code, 200)
                lp_data = live_pos.json()
                self.assertEqual(
                    lp_data["positions"]["KXNFLGAME-26DEC06BUFKC-KC:YES"]["live_score"]["score_line"],
                    "BUF 17 - 20 KC",
                )
                strat_scores = [
                    v["live_score"]["score_line"]
                    for v in lp_data["strategies"].values()
                    if v.get("live_score")
                ]
                self.assertIn("BOS 84 - 79 NYK", strat_scores)
                self.assertIn("BUF 17 - 20 KC", strat_scores)

                orders_resp = client.get("/orders")
                self.assertEqual(orders_resp.status_code, 200)
                self.assertIn("BUF 17 - 20 KC", orders_resp.text)

                live_orders = client.get("/orders/live")
                self.assertEqual(live_orders.status_code, 200)
                lo_data = live_orders.json()
                self.assertEqual(len(lo_data["orders"]), 1)
                only_order = next(iter(lo_data["orders"].values()))
                self.assertEqual(only_order["live_score"]["score_line"], "BUF 17 - 20 KC")
                self.assertIn("strategies", lo_data)


if __name__ == "__main__":
    unittest.main()
