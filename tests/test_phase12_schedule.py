import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from spread import (
    alerts,
    config,
    db,
    kalshi,
    quota,
    scanner,
    schedule,
    security,
    watcher,
)
from spread.app import app


def _make_espn_event(
    *,
    event_id: str,
    away_abbr: str,
    away_name: str,
    away_short: str,
    away_location: str,
    home_abbr: str,
    home_name: str,
    home_short: str,
    home_location: str,
    date_iso: str,
    state: str = "pre",
    completed: bool = False,
    away_score: str = "0",
    home_score: str = "0",
    short_detail: str = "",
) -> dict:
    return {
        "id": event_id,
        "date": date_iso,
        "name": f"{away_name} at {home_name}",
        "competitions": [
            {
                "id": event_id,
                "date": date_iso,
                "competitors": [
                    {
                        "id": f"home-{home_abbr}",
                        "homeAway": "home",
                        "score": home_score,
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
                        "score": away_score,
                        "team": {
                            "abbreviation": away_abbr,
                            "displayName": away_name,
                            "shortDisplayName": away_short,
                            "location": away_location,
                        },
                    },
                ],
                "status": {
                    "displayClock": "",
                    "period": 0,
                    "type": {
                        "state": state,
                        "completed": completed,
                        "shortDetail": short_detail,
                    },
                },
            }
        ],
    }


class Phase12ScheduleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.db_path = self.tmp / "test_phase12.db"

        self._orig_db_path = db.DB_PATH
        self._orig_paper_cash = db.PAPER_STARTING_CASH
        self._orig_mode = kalshi.TRADING_MODE
        self._orig_configured = kalshi.kalshi_client.configured
        self._orig_daily_cap = quota.DAILY_MAX_CREDITS
        self._orig_alerts_enabled = alerts.alert_manager.enabled
        self._orig_alert_provider = alerts.ALERT_PROVIDER
        self._orig_alert_url = alerts.ALERT_URL
        self._orig_public_url = alerts.PUBLIC_URL
        self._orig_quiet_hours = alerts.ALERT_QUIET_HOURS
        self._orig_daily_time = alerts.ALERT_DAILY_SUMMARY_TIME
        self._orig_tipoff_lead = alerts.ALERT_TIPOFF_LEAD_MINS
        self._orig_tipoff_kalshi = alerts.ALERT_TIPOFF_KALSHI_ONLY
        self._orig_cat_flags = dict(alerts.DEFAULT_CATEGORY_FLAGS)
        self._orig_w_enabled = watcher.watcher_controller.enabled
        self._orig_w_summary = watcher.watcher_controller.last_summary
        self._orig_w_window = dict(watcher.watcher_controller.last_window_status)
        self._orig_sa_summary = watcher.schedule_alert_controller.last_summary

        db.DB_PATH = self.db_path
        db.PAPER_STARTING_CASH = Decimal("100.00")
        db.init_db()
        kalshi.TRADING_MODE = "paper"
        kalshi.kalshi_client.configured = False
        kalshi.kalshi_client.invalidate_balance_cache()
        quota.DAILY_MAX_CREDITS = 16
        schedule.schedule_manager.clear_cache()
        security.login_rate_limiter._attempts.clear()

        alerts.alert_manager.enabled = True
        alerts.ALERT_PROVIDER = "ntfy"
        alerts.ALERT_URL = "https://ntfy.example.com/spread"
        alerts.PUBLIC_URL = "https://spread.example.com"
        alerts.ALERT_QUIET_HOURS = ""
        alerts.ALERT_DAILY_SUMMARY_TIME = "09:00"
        alerts.ALERT_TIPOFF_LEAD_MINS = 90
        alerts.ALERT_TIPOFF_KALSHI_ONLY = True
        alerts.DEFAULT_CATEGORY_FLAGS.update({k: True for k in self._orig_cat_flags})
        watcher.watcher_controller.enabled = False
        watcher.watcher_controller.last_summary = ""
        watcher.watcher_controller.last_window_status = {}
        watcher.schedule_alert_controller.last_summary = ""

    def tearDown(self) -> None:
        db.DB_PATH = self._orig_db_path
        db.PAPER_STARTING_CASH = self._orig_paper_cash
        kalshi.TRADING_MODE = self._orig_mode
        kalshi.kalshi_client.configured = self._orig_configured
        quota.DAILY_MAX_CREDITS = self._orig_daily_cap
        alerts.alert_manager.enabled = self._orig_alerts_enabled
        alerts.ALERT_PROVIDER = self._orig_alert_provider
        alerts.ALERT_URL = self._orig_alert_url
        alerts.PUBLIC_URL = self._orig_public_url
        alerts.ALERT_QUIET_HOURS = self._orig_quiet_hours
        alerts.ALERT_DAILY_SUMMARY_TIME = self._orig_daily_time
        alerts.ALERT_TIPOFF_LEAD_MINS = self._orig_tipoff_lead
        alerts.ALERT_TIPOFF_KALSHI_ONLY = self._orig_tipoff_kalshi
        alerts.DEFAULT_CATEGORY_FLAGS.clear()
        alerts.DEFAULT_CATEGORY_FLAGS.update(self._orig_cat_flags)
        watcher.watcher_controller.enabled = self._orig_w_enabled
        watcher.watcher_controller.last_summary = self._orig_w_summary
        watcher.watcher_controller.last_window_status = self._orig_w_window
        watcher.schedule_alert_controller.last_summary = self._orig_sa_summary
        schedule.schedule_manager.clear_cache()
        security.login_rate_limiter._attempts.clear()
        self.tmpdir.cleanup()

    def _auth_client_login(self, client: TestClient, password: str) -> dict[str, str]:
        login_page = client.get("/login")
        csrf_login = login_page.text.split('name="csrf_token" value="')[1].split('"')[0]
        res = client.post(
            "/login",
            data={"password": password, "csrf_token": csrf_login},
            follow_redirects=False,
        )
        self.assertEqual(res.status_code, 303)
        dash = client.get("/")
        page_csrf = dash.text.split('"X-CSRF-Token": "')[1].split('"')[0]
        return {"X-CSRF-Token": page_csrf}

    def test_config_defaults_and_validation(self) -> None:
        defaults = config.load_settings(env={})
        self.assertTrue(defaults.schedule_enabled)
        self.assertTrue(defaults.watcher_window_gate_enabled)
        self.assertAlmostEqual(defaults.watcher_pre_tip_max_hours, 4.0)
        self.assertEqual(defaults.watcher_pre_tip_min_mins, 15)
        self.assertTrue(defaults.alert_cat_schedule)
        self.assertEqual(defaults.alert_daily_summary_time, "09:00")
        self.assertEqual(defaults.alert_tipoff_lead_mins, 90)
        self.assertTrue(defaults.alert_tipoff_kalshi_only)
        self.assertEqual(defaults.schedule_alert_poll_seconds, 300)

        disabled_summary = config.load_settings(
            env={"SPREAD_ALERT_DAILY_SUMMARY_TIME": ""}
        )
        self.assertEqual(disabled_summary.alert_daily_summary_time, "")

        custom = config.load_settings(
            env={
                "SPREAD_SCHEDULE_ENABLED": "false",
                "SPREAD_WATCHER_WINDOW_GATE_ENABLED": "false",
                "SPREAD_WATCHER_PRE_TIP_MAX_HOURS": "6.5",
                "SPREAD_WATCHER_PRE_TIP_MIN_MINS": "30",
                "SPREAD_ALERT_SCHEDULE_ENABLED": "false",
                "SPREAD_ALERT_DAILY_SUMMARY_TIME": "08:15",
                "SPREAD_ALERT_TIPOFF_LEAD_MINS": "120",
                "SPREAD_ALERT_TIPOFF_KALSHI_ONLY": "false",
                "SPREAD_SCHEDULE_ALERT_POLL_SECONDS": "120",
            }
        )
        self.assertFalse(custom.schedule_enabled)
        self.assertFalse(custom.watcher_window_gate_enabled)
        self.assertAlmostEqual(custom.watcher_pre_tip_max_hours, 6.5)
        self.assertEqual(custom.watcher_pre_tip_min_mins, 30)
        self.assertFalse(custom.alert_cat_schedule)
        self.assertEqual(custom.alert_daily_summary_time, "08:15")
        self.assertEqual(custom.alert_tipoff_lead_mins, 120)
        self.assertFalse(custom.alert_tipoff_kalshi_only)
        self.assertEqual(custom.schedule_alert_poll_seconds, 120)

        for bad_time in ("25:00", "9:00", "12:60", "abc"):
            with self.subTest(bad_time=bad_time):
                with self.assertRaises(ValueError):
                    config.load_settings(
                        env={"SPREAD_ALERT_DAILY_SUMMARY_TIME": bad_time}
                    )

        with self.assertRaises(ValueError):
            config.load_settings(
                env={
                    "SPREAD_WATCHER_PRE_TIP_MAX_HOURS": "1.0",
                    "SPREAD_WATCHER_PRE_TIP_MIN_MINS": "60",
                }
            )

    def test_weekly_schedule_tz_kalshi_overlay_caching_and_hints(self) -> None:
        # 2026-12-07 20:00 UTC (3:00 PM EST)
        ref_now = datetime(2026, 12, 7, 20, 0, tzinfo=UTC)
        # NBA game at Dec 7 22:00 EST -> Dec 8 03:00 UTC (tests TZ date boundary)
        nba_ev = _make_espn_event(
            event_id="nba-1",
            away_abbr="LAL",
            away_name="Los Angeles Lakers",
            away_short="Lakers",
            away_location="Los Angeles",
            home_abbr="BOS",
            home_name="Boston Celtics",
            home_short="Celtics",
            home_location="Boston",
            date_iso="2026-12-08T03:00:00Z",
        )
        # NCAAB game at Dec 7 19:00 EST -> Dec 8 00:00 UTC (matches via title fallback)
        ncaab_ev = _make_espn_event(
            event_id="ncaab-1",
            away_abbr="DUKE",
            away_name="Duke Blue Devils",
            away_short="Duke",
            away_location="Duke",
            home_abbr="UNC",
            home_name="North Carolina Tar Heels",
            home_short="North Carolina",
            home_location="North Carolina",
            date_iso="2026-12-08T00:00:00Z",
        )
        # NHL game on Dec 8 19:30 EST -> Dec 9 00:30 UTC (unlisted on Kalshi)
        nhl_ev = _make_espn_event(
            event_id="nhl-1",
            away_abbr="NYR",
            away_name="New York Rangers",
            away_short="Rangers",
            away_location="New York",
            home_abbr="TOR",
            home_name="Toronto Maple Leafs",
            home_short="Maple Leafs",
            home_location="Toronto",
            date_iso="2026-12-09T00:30:00Z",
        )

        kalshi_nba_ml = [
            {
                "ticker": "KXNBAGAME-26DEC07LALBOS-BOS",
                "title": "Los Angeles Lakers at Boston Celtics",
                "yes_bid_dollars": "0.52",
                "yes_ask_dollars": "0.54",
                "volume_fp": "1250",
            }
        ]
        kalshi_nba_spread = [
            {
                "ticker": "KXNBASPREAD-26DEC07LALBOS-BOS3",
                "title": "Los Angeles Lakers at Boston Celtics",
                "yes_bid_dollars": "0.48",
                "yes_ask_dollars": "0.50",
                "volume_fp": "300",
            }
        ]
        kalshi_ncaab_ml = [
            {
                "ticker": "KXNCAABGAME-26DEC07DUKUNC-DUK",
                "title": "Duke vs. North Carolina",
                "yes_bid_dollars": "0.44",
                "yes_ask_dollars": "0.46",
                "volume_fp": "850",
            }
        ]

        requests_seen: list[str] = []

        def handler(req: httpx.Request) -> httpx.Response:
            url = str(req.url)
            if "the-odds-api.com" in url:
                raise AssertionError("Schedule must never call The Odds API!")
            requests_seen.append(url)
            if "site.api.espn.com" in url:
                d = req.url.params.get("dates", "")
                if "/basketball/nba/" in url and d == "20261207":
                    return httpx.Response(200, json={"events": [nba_ev]}, request=req)
                if "/basketball/mens-college-basketball/" in url and d == "20261207":
                    return httpx.Response(200, json={"events": [ncaab_ev]}, request=req)
                if "/hockey/nhl/" in url and d == "20261208":
                    return httpx.Response(200, json={"events": [nhl_ev]}, request=req)
                return httpx.Response(200, json={"events": []}, request=req)
            if "api.elections.kalshi.com" in url:
                series = req.url.params.get("series_ticker", "")
                if series == "KXNBAGAME":
                    return httpx.Response(200, json={"markets": kalshi_nba_ml}, request=req)
                if series == "KXNBASPREAD":
                    return httpx.Response(200, json={"markets": kalshi_nba_spread}, request=req)
                if series == "KXNCAABGAME":
                    return httpx.Response(200, json={"markets": kalshi_ncaab_ml}, request=req)
                return httpx.Response(200, json={"markets": []}, request=req)
            raise AssertionError(f"Unexpected URL: {url}")

        # Hints before cache warm -> 0 network calls, today_games is None
        empty_hints = schedule.schedule_manager.get_cached_sport_hints(
            tz_name="America/New_York", now=ref_now
        )
        self.assertIsNone(empty_hints["basketball_nba"]["today_games"])

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            et_sched = schedule.schedule_manager.get_weekly_schedule(
                days=7, tz_name="America/New_York", now=ref_now, http_client=client
            )
            self.assertGreater(len(requests_seen), 0)
            self.assertEqual(len(et_sched["days"]), 7)

            # In ET, Dec 7 has NBA + NCAAB; Dec 8 has NHL
            day0 = et_sched["days"][0]
            self.assertEqual(day0["date_iso"], "2026-12-07")
            self.assertEqual(day0["total_games"], 2)
            self.assertEqual(day0["kalshi_listed_games"], 2)
            self.assertEqual(day0["sport_counts"], {"NBA": 1, "NCAAB": 1})

            nba_game = next(g for g in day0["games"] if g["sport"] == "NBA")
            self.assertTrue(nba_game["kalshi_listed"])
            self.assertEqual(nba_game["kalshi_markets"], ["ML", "SPREAD"])
            self.assertEqual(nba_game["kalshi_volume_display"], "1.6k")
            self.assertIn("kxnbagame-26dec07lalbos", nba_game["kalshi_url"])

            ncaab_game = next(g for g in day0["games"] if g["sport"] == "NCAAB")
            self.assertTrue(ncaab_game["kalshi_listed"])
            self.assertEqual(ncaab_game["kalshi_markets"], ["ML"])

            day1 = et_sched["days"][1]
            self.assertEqual(day1["date_iso"], "2026-12-08")
            self.assertEqual(day1["total_games"], 1)
            self.assertEqual(day1["kalshi_listed_games"], 0)
            self.assertFalse(day1["games"][0]["kalshi_listed"])

            # In UTC, Dec 7 is 20:00 UTC so Dec 8 00:00Z & 03:00Z fall on Dec 8!
            before_count = len(requests_seen)
            utc_sched = schedule.schedule_manager.get_weekly_schedule(
                days=7, tz_name="UTC", now=ref_now, http_client=client
            )
            utc_day0 = utc_sched["days"][0]
            utc_day1 = utc_sched["days"][1]
            self.assertEqual(utc_day0["date_iso"], "2026-12-07")
            self.assertEqual(utc_day0["total_games"], 0)
            self.assertEqual(utc_day1["date_iso"], "2026-12-08")
            self.assertEqual(utc_day1["total_games"], 2)

            # Subsequent call inside TTL makes 0 HTTP requests
            after_count = len(requests_seen)
            schedule.schedule_manager.get_weekly_schedule(
                days=7, tz_name="UTC", now=ref_now, http_client=client
            )
            self.assertEqual(len(requests_seen), after_count)
            self.assertGreater(after_count, before_count)

            # force_refresh=True re-fetches
            schedule.schedule_manager.get_weekly_schedule(
                days=7,
                tz_name="America/New_York",
                now=ref_now,
                http_client=client,
                force_refresh=True,
            )
            self.assertGreater(len(requests_seen), after_count)

        # Cached sport hints require 0 network calls and show populated counts + cooldown
        hints = schedule.schedule_manager.get_cached_sport_hints(
            tz_name="America/New_York", now=ref_now
        )
        self.assertEqual(hints["basketball_nba"]["today_games"], 1)
        self.assertEqual(hints["basketball_nba"]["today_kalshi_games"], 1)
        self.assertEqual(hints["basketball_nba"]["badge"], "1g")
        self.assertTrue(hints["basketball_nba"]["has_kalshi_today"])

        db.mark_sport_scanned("basketball_nba", datetime.now(UTC).isoformat())
        cd_hints = schedule.schedule_manager.get_cached_sport_hints(
            tz_name="America/New_York", now=ref_now
        )
        self.assertTrue(cd_hints["basketball_nba"]["in_cooldown"])
        self.assertTrue(cd_hints["basketball_nba"]["badge"].endswith("m"))

        # is_schedule_fetching_enabled respects SPREAD_DISABLE_STREAM unless overridden
        with patch.dict(
            os.environ,
            {"SPREAD_DISABLE_STREAM": "true", "SPREAD_SCHEDULE_ENABLED": ""},
            clear=False,
        ):
            self.assertFalse(schedule.is_schedule_fetching_enabled())
        with patch.dict(
            os.environ,
            {"SPREAD_DISABLE_STREAM": "true", "SPREAD_SCHEDULE_ENABLED": "true"},
            clear=False,
        ):
            self.assertTrue(schedule.is_schedule_fetching_enabled())

    def test_wave_clustering_and_scan_windows(self) -> None:
        games = [
            {
                "sport": "NBA",
                "sport_key": "basketball_nba",
                "matchup": "A @ B",
                "start_time_utc": "2026-12-08T00:00:00+00:00",  # 7:00 PM EST
                "state": "pre",
                "kalshi_listed": True,
                "kalshi_markets": ["ML", "SPREAD"],
            },
            {
                "sport": "NBA",
                "sport_key": "basketball_nba",
                "matchup": "C @ D",
                "start_time_utc": "2026-12-08T00:30:00+00:00",  # 7:30 PM EST
                "state": "pre",
                "kalshi_listed": True,
                "kalshi_markets": ["ML"],
            },
            {
                "sport": "NHL",
                "sport_key": "icehockey_nhl",
                "matchup": "E @ F",
                "start_time_utc": "2026-12-08T01:00:00+00:00",  # 8:00 PM EST
                "state": "pre",
                "kalshi_listed": False,
                "kalshi_markets": [],
            },
            {
                "sport": "NBA",
                "sport_key": "basketball_nba",
                "matchup": "G @ H",
                "start_time_utc": "2026-12-08T03:30:00+00:00",  # 10:30 PM EST (>75m gap)
                "state": "pre",
                "kalshi_listed": True,
                "kalshi_markets": ["ML"],
            },
        ]

        # At 6:00 PM EST (60m before 7:00 PM EST): first wave is "scan_now", second is "upcoming"
        now_scan = datetime(2026, 12, 7, 23, 0, tzinfo=UTC)
        waves = schedule.cluster_games_into_waves(
            games,
            display_date_iso="2026-12-07",
            tz_name="America/New_York",
            lead_minutes=90,
            now=now_scan,
            open_mtypes_by_sport={"basketball_nba": ["ML", "SPREAD"], "icehockey_nhl": []},
        )
        self.assertEqual(len(waves), 2)
        self.assertEqual(waves[0]["label"], "Evening Wave")
        self.assertEqual(waves[0]["game_count"], 3)
        self.assertEqual(waves[0]["kalshi_listed_count"], 2)
        self.assertEqual(waves[0]["wave_status"], "scan_now")
        self.assertEqual(waves[0]["est_credits"], 2)
        self.assertEqual(waves[1]["label"], "Single Game")
        self.assertEqual(waves[1]["wave_status"], "upcoming")

        # At 7:30 PM EST (middle of wave 1): wave 1 is "live"
        now_live = datetime(2026, 12, 8, 0, 30, tzinfo=UTC)
        waves_live = schedule.cluster_games_into_waves(
            games,
            display_date_iso="2026-12-07",
            tz_name="America/New_York",
            lead_minutes=90,
            now=now_live,
        )
        self.assertEqual(waves_live[0]["wave_status"], "live")
        self.assertEqual(waves_live[1]["wave_status"], "upcoming")

        # Past wave
        past_games = [{**games[0], "state": "post"}]
        waves_past = schedule.cluster_games_into_waves(
            past_games,
            display_date_iso="2026-12-07",
            tz_name="America/New_York",
            now=now_live,
        )
        self.assertEqual(waves_past[0]["wave_status"], "past")

    def test_watcher_pre_tip_window_gate_and_fail_closed(self) -> None:
        ref_now = datetime(2026, 12, 7, 21, 0, tzinfo=UTC)  # 4:00 PM EST

        # 1. All games outside 4h window (next NBA game is 18h away) -> 0 Kalshi & 0 Odds calls
        far_nba = _make_espn_event(
            event_id="nba-far",
            away_abbr="LAL",
            away_name="Los Angeles Lakers",
            away_short="Lakers",
            away_location="Los Angeles",
            home_abbr="BOS",
            home_name="Boston Celtics",
            home_short="Celtics",
            home_location="Boston",
            date_iso=(ref_now + timedelta(hours=18)).isoformat(),
        )

        def far_handler(req: httpx.Request) -> httpx.Response:
            if "/basketball/nba/" in str(req.url):
                return httpx.Response(200, json={"events": [far_nba]}, request=req)
            return httpx.Response(200, json={"events": []}, request=req)

        with (
            httpx.Client(transport=httpx.MockTransport(far_handler)) as client,
            patch("spread.watcher.detect_kalshi_triggers") as mock_triggers,
            patch("spread.watcher.scan_edges_with_report") as mock_scan,
        ):
            res = watcher.watcher_controller.run_once(now=ref_now, http_client=client)
            self.assertTrue(res["window_gated"])
            self.assertEqual(res["credits_used"], 0)
            self.assertEqual(res["eligible_sports"], [])
            mock_triggers.assert_not_called()
            mock_scan.assert_not_called()

        # 2. ESPN error with empty cache -> fail closed (window_gated=True, 0 Kalshi/Odds calls)
        schedule.schedule_manager.clear_cache()

        def err_handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(503, json={"error": "down"}, request=req)

        with (
            httpx.Client(transport=httpx.MockTransport(err_handler)) as client,
            patch("spread.watcher.detect_kalshi_triggers") as mock_triggers,
            patch("spread.watcher.scan_edges_with_report") as mock_scan,
        ):
            res = watcher.watcher_controller.run_once(now=ref_now, http_client=client)
            self.assertTrue(res["window_gated"])
            self.assertEqual(res["credits_used"], 0)
            self.assertIn("fail-closed", watcher.watcher_controller.last_summary)
            self.assertEqual(
                len(watcher.watcher_controller.last_window_status["error_sports"]), 4
            )
            mock_triggers.assert_not_called()
            mock_scan.assert_not_called()

        # 3. Game inside 15m-4h window (2h away) allows only NBA and filters ticker dates
        schedule.schedule_manager.clear_cache()
        near_time = ref_now + timedelta(hours=2)
        near_slug = near_time.astimezone(schedule.KALSHI_TICKER_TZ).strftime("%y%b%d").upper()
        far_slug = (near_time + timedelta(days=3)).astimezone(schedule.KALSHI_TICKER_TZ).strftime("%y%b%d").upper()
        near_nba = _make_espn_event(
            event_id="nba-near",
            away_abbr="LAL",
            away_name="Los Angeles Lakers",
            away_short="Lakers",
            away_location="Los Angeles",
            home_abbr="BOS",
            home_name="Boston Celtics",
            home_short="Celtics",
            home_location="Boston",
            date_iso=near_time.isoformat(),
        )

        def near_handler(req: httpx.Request) -> httpx.Response:
            d = req.url.params.get("dates", "")
            if "/basketball/nba/" in str(req.url) and d == near_time.astimezone(schedule.KALSHI_TICKER_TZ).strftime("%Y%m%d"):
                return httpx.Response(200, json={"events": [near_nba]}, request=req)
            return httpx.Response(200, json={"events": []}, request=req)

        # Seed prior snapshots: one in-window date, one out-of-window future date
        db.upsert_kalshi_snapshot(
            ticker=f"KXNBAGAME-{near_slug}LALBOS-BOS",
            ask=0.45,
            bid=0.43,
            sport_key="basketball_nba",
            updated_at=ref_now.isoformat(),
        )
        db.upsert_kalshi_snapshot(
            ticker=f"KXNBAGAME-{far_slug}NYKMI-NYK",
            ask=0.50,
            bid=0.48,
            sport_key="basketball_nba",
            updated_at=ref_now.isoformat(),
        )

        # Price moves only on future-date ticker -> ignored by allowed_ticker_dates_by_sport
        fut_only_markets = [
            {
                "ticker": f"KXNBAGAME-{near_slug}LALBOS-BOS",
                "yes_bid_dollars": "0.43",
                "yes_ask_dollars": "0.45",
            },
            {
                "ticker": f"KXNBAGAME-{far_slug}NYKMI-NYK",
                "yes_bid_dollars": "0.53",
                "yes_ask_dollars": "0.55",
            },
        ]
        with (
            httpx.Client(transport=httpx.MockTransport(near_handler)) as client,
            patch(
                "spread.watcher.fetch_kalshi_markets",
                side_effect=lambda c, series: fut_only_markets if series == "KXNBAGAME" else [],
            ),
            patch("spread.watcher.scan_edges_with_report") as mock_scan,
        ):
            res = watcher.watcher_controller.run_once(now=ref_now, http_client=client)
            self.assertFalse(res["window_gated"])
            self.assertEqual(res["triggered"], [])
            mock_scan.assert_not_called()

        # Price moves on in-window ticker -> triggers NBA scan
        near_move_markets = [
            {
                "ticker": f"KXNBAGAME-{near_slug}LALBOS-BOS",
                "yes_bid_dollars": "0.48",
                "yes_ask_dollars": "0.50",
            },
        ]
        with (
            httpx.Client(transport=httpx.MockTransport(near_handler)) as client,
            patch(
                "spread.watcher.fetch_kalshi_markets",
                side_effect=lambda c, series: near_move_markets if series == "KXNBAGAME" else [],
            ),
            patch(
                "spread.watcher.scan_edges_with_report",
                return_value=scanner.ScanReport(
                    opportunities=[],
                    scanned_sports=["basketball_nba"],
                    credits_used=1,
                ),
            ) as mock_scan,
        ):
            res = watcher.watcher_controller.run_once(now=ref_now, http_client=client)
            self.assertEqual(res["triggered"], ["basketball_nba"])
            mock_scan.assert_called_once()

        # 4. Disabling window gate via app_settings bypasses ESPN gate
        db.set_app_setting("watcher_window_gate_enabled", "false")
        with (
            patch("spread.watcher.detect_kalshi_triggers", return_value=[]) as mock_triggers,
            patch.object(
                schedule.schedule_manager, "get_watcher_window_eligibility"
            ) as mock_elig,
        ):
            res = watcher.watcher_controller.run_once(now=ref_now)
            self.assertFalse(res["window_gated"])
            mock_elig.assert_not_called()
            mock_triggers.assert_called_once_with()

    def test_schedule_daily_summary_and_tipoff_alerts(self) -> None:
        captured: list[tuple[str, dict[str, str], bytes]] = []

        def _alert_handler(req: httpx.Request) -> httpx.Response:
            captured.append((str(req.url), dict(req.headers), req.content))
            return httpx.Response(200, json={"ok": True}, request=req)

        alert_client = httpx.Client(transport=httpx.MockTransport(_alert_handler))
        db.set_app_setting("display_timezone", "America/New_York")

        # 0-game day skipped
        zero_day = {
            "date_iso": "2026-12-07",
            "short_day": "Mon",
            "short_date": "Dec 7",
            "total_games": 0,
            "upcoming_games": 0,
            "kalshi_listed_games": 0,
            "sport_counts": {},
            "waves": [],
        }
        self.assertFalse(
            alerts.alert_manager.notify_daily_slate_summary(
                zero_day, http_client=alert_client
            )
        )
        self.assertEqual(len(captured), 0)

        # Daily digest & tipoff wave formatting + dedup
        wave = {
            "wave_id": "2026-12-07:20261208T0000",
            "label": "Evening Wave",
            "time_range_display": "7:00 PM EST",
            "scan_window_display": "5:30 PM – 6:30 PM EST",
            "mins_until_first": 75.0,
            "sports": ["NBA"],
            "sport_counts": {"NBA": 2},
            "game_count": 2,
            "kalshi_listed_count": 1,
            "est_credits": 2,
            "games": [
                {
                    "short_matchup": "LAL @ BOS",
                    "start_time_short": "7:00 PM EST",
                    "kalshi_listed": True,
                    "start_time_utc": "2026-12-08T00:00:00+00:00",
                },
                {
                    "short_matchup": "MIA @ NYK",
                    "start_time_short": "7:00 PM EST",
                    "kalshi_listed": False,
                    "start_time_utc": "2026-12-08T00:00:00+00:00",
                },
            ],
        }
        day = {
            "date_iso": "2026-12-07",
            "short_day": "Mon",
            "short_date": "Dec 7",
            "total_games": 2,
            "upcoming_games": 2,
            "kalshi_listed_games": 1,
            "sport_counts": {"NBA": 2},
            "kalshi_sport_keys": ["basketball_nba"],
            "active_sport_keys": ["basketball_nba"],
            "est_credits": 2,
            "waves": [wave],
        }
        q_stat = {"remaining": 480, "daily_used": 1, "daily_cap": 16, "throttle_mode": "NORMAL"}
        self.assertTrue(
            alerts.alert_manager.notify_daily_slate_summary(
                day, quota_status=q_stat, http_client=alert_client
            )
        )
        self.assertFalse(
            alerts.alert_manager.notify_daily_slate_summary(
                day, quota_status=q_stat, http_client=alert_client
            )
        )
        self.assertEqual(len(captured), 1)
        self.assertIn("Daily Slate (Mon, Dec 7): 2 games", captured[0][1]["title"])
        self.assertIn("tab=schedule", captured[0][1]["click"])

        self.assertTrue(
            alerts.alert_manager.notify_tipoff_wave(
                wave, quota_status=q_stat, http_client=alert_client
            )
        )
        self.assertFalse(
            alerts.alert_manager.notify_tipoff_wave(
                wave, quota_status=q_stat, http_client=alert_client
            )
        )
        self.assertEqual(len(captured), 2)
        self.assertIn("Scan Window: Evening Wave", captured[1][1]["title"])
        self.assertIn("LAL @ BOS", captured[1][2].decode("utf-8"))

        # Quiet hours suppresses schedule alerts
        captured.clear()
        alerts.ALERT_QUIET_HOURS = "00:00-23:59"
        self.assertFalse(
            alerts.alert_manager.notify_daily_slate_summary(
                {**day, "date_iso": "2026-12-08"}, http_client=alert_client
            )
        )
        self.assertEqual(len(captured), 0)
        alerts.ALERT_QUIET_HOURS = ""

        # ScheduleAlertController lifecycle & tipoff_kalshi_only
        db.set_alert_preferences(
            {
                "daily_summary_time": "09:00",
                "tipoff_lead_mins": "90",
                "tipoff_kalshi_only": "true",
            }
        )
        # Disabled category -> 0 calls
        db.set_alert_preferences({"cat_schedule": "false"})
        with patch.object(schedule.schedule_manager, "get_weekly_schedule") as mock_sched:
            res = watcher.schedule_alert_controller.run_once(http_client=alert_client)
            self.assertEqual(res, {"daily_sent": 0, "tipoff_sent": 0, "checked_waves": 0})
            mock_sched.assert_not_called()

        db.set_alert_preferences({"cat_schedule": "true"})
        # 8:30 AM EST -> before 09:00 summary, wave 1 in 60m has 0 Kalshi -> skipped!
        early_now = datetime(2026, 12, 9, 13, 30, tzinfo=UTC)  # 8:30 AM EST
        sched_payload = {
            "display_timezone": "America/New_York",
            "kalshi_errors": [],
            "quota_pacing": q_stat,
            "days": [
                {
                    "date_iso": "2026-12-09",
                    "short_day": "Wed",
                    "short_date": "Dec 9",
                    "total_games": 2,
                    "upcoming_games": 2,
                    "kalshi_listed_games": 1,
                    "sport_counts": {"NBA": 2},
                    "kalshi_sport_keys": ["basketball_nba"],
                    "active_sport_keys": ["basketball_nba"],
                    "est_credits": 2,
                    "waves": [
                        {
                            **wave,
                            "wave_id": "2026-12-09:unlisted",
                            "mins_until_first": 60.0,
                            "kalshi_listed_count": 0,
                        },
                        {
                            **wave,
                            "wave_id": "2026-12-09:listed",
                            "mins_until_first": 75.0,
                            "kalshi_listed_count": 1,
                        },
                    ],
                }
            ],
        }
        with patch.object(
            schedule.schedule_manager, "get_weekly_schedule", return_value=sched_payload
        ):
            r1 = watcher.schedule_alert_controller.run_once(
                now=early_now, http_client=alert_client
            )
            self.assertEqual(r1["daily_sent"], 0)
            self.assertEqual(r1["tipoff_sent"], 1)

            # At 9:15 AM EST -> daily digest fires once, listed wave already deduped
            mid_now = datetime(2026, 12, 9, 14, 15, tzinfo=UTC)  # 9:15 AM EST
            r2 = watcher.schedule_alert_controller.run_once(
                now=mid_now, http_client=alert_client
            )
            self.assertEqual(r2["daily_sent"], 1)
            self.assertEqual(r2["tipoff_sent"], 0)

            # Turning off tipoff_kalshi_only fires the unlisted wave too
            db.set_alert_preferences({"tipoff_kalshi_only": "false"})
            r3 = watcher.schedule_alert_controller.run_once(
                now=mid_now, http_client=alert_client
            )
            self.assertEqual(r3["daily_sent"], 0)
            self.assertEqual(r3["tipoff_sent"], 1)

        alert_client.close()

    def test_http_schedule_tab_filters_refresh_settings_and_alerts_config(self) -> None:
        secret = "owner-pass-123"
        pw_hash = security.hash_password(secret)
        env = {
            "SPREAD_AUTH_MODE": "password",
            "SPREAD_SECRET_KEY": "s" * 48,
            "SPREAD_ADMIN_PASSWORD_HASH": pw_hash,
            "SPREAD_COOKIE_SECURE": "false",
            "SPREAD_DISABLE_STREAM": "true",
        }
        fake_sched = {
            "days": [
                {
                    "date_iso": "2026-12-07",
                    "day_label": "Today · Mon, Dec 7",
                    "short_day": "Mon",
                    "short_date": "Dec 7",
                    "is_today": True,
                    "is_tomorrow": False,
                    "total_games": 2,
                    "kalshi_listed_games": 1,
                    "upcoming_games": 2,
                    "live_games": 0,
                    "sport_counts": {"NBA": 1, "NHL": 1},
                    "kalshi_sport_counts": {"NBA": 1},
                    "active_sport_keys": ["basketball_nba", "icehockey_nhl"],
                    "kalshi_sport_keys": ["basketball_nba"],
                    "time_window_display": "7:00 PM – 8:00 PM EST",
                    "est_credits": 2,
                    "waves": [
                        {
                            "wave_id": "2026-12-07:20261208T0000",
                            "display_date_iso": "2026-12-07",
                            "label": "Evening Wave",
                            "first_start_utc": "2026-12-08T00:00:00+00:00",
                            "last_start_utc": "2026-12-08T01:00:00+00:00",
                            "time_range_display": "7:00 PM – 8:00 PM EST",
                            "recommended_scan_start_utc": "2026-12-07T22:30:00+00:00",
                            "recommended_scan_end_utc": "2026-12-07T23:30:00+00:00",
                            "scan_window_display": "5:30 PM – 6:30 PM EST",
                            "wave_status": "scan_now",
                            "mins_until_first": 60.0,
                            "countdown_display": "Scan open · tips in 1h",
                            "sports": ["NBA", "NHL"],
                            "sport_keys": ["basketball_nba", "icehockey_nhl"],
                            "kalshi_sport_keys": ["basketball_nba"],
                            "sport_counts": {"NBA": 1, "NHL": 1},
                            "kalshi_sport_counts": {"NBA": 1},
                            "game_count": 2,
                            "kalshi_listed_count": 1,
                            "est_credits": 2,
                            "recommended_market_types": ["ML", "SPREAD"],
                            "games": [
                                {
                                    "sport": "NBA",
                                    "sport_key": "basketball_nba",
                                    "matchup": "Los Angeles Lakers @ Boston Celtics",
                                    "short_matchup": "LAL @ BOS",
                                    "state": "pre",
                                    "start_time_short": "7:00 PM EST",
                                    "score_line": "LAL @ BOS",
                                    "detail_display": "7:00 PM EST",
                                    "kalshi_listed": True,
                                    "kalshi_markets": ["ML", "SPREAD"],
                                    "kalshi_quotable_markets": ["ML", "SPREAD"],
                                    "kalshi_volume_display": "1.2k",
                                    "kalshi_url": "https://kalshi.com/markets/kxnbagame/nba-game/kxnbagame-26dec07lalbos",
                                },
                                {
                                    "sport": "NHL",
                                    "sport_key": "icehockey_nhl",
                                    "matchup": "New York Rangers @ Toronto Maple Leafs",
                                    "short_matchup": "NYR @ TOR",
                                    "state": "pre",
                                    "start_time_short": "8:00 PM EST",
                                    "score_line": "NYR @ TOR",
                                    "detail_display": "8:00 PM EST",
                                    "kalshi_listed": False,
                                    "kalshi_markets": [],
                                    "kalshi_quotable_markets": [],
                                    "kalshi_volume_display": "",
                                    "kalshi_url": None,
                                },
                            ],
                        }
                    ],
                    "games": [],
                }
            ],
            "sport_readiness": [
                {
                    "sport": "NBA",
                    "sport_key": "basketball_nba",
                    "today_games": 1,
                    "today_kalshi_games": 1,
                    "week_games": 1,
                    "week_kalshi_games": 1,
                    "next_game_utc": "2026-12-08T00:00:00+00:00",
                    "next_game_display": "Mon, Dec 7 · 7:00 PM EST",
                    "next_game_countdown": "1h",
                    "open_market_types": ["ML", "SPREAD"],
                    "est_credits": 2,
                    "in_cooldown": False,
                    "cooldown_mins": 0,
                    "in_watcher_window": True,
                }
            ],
            "next_wave": None,
            "quota_pacing": {
                "remaining": 495,
                "daily_used": 0,
                "daily_cap": 16,
                "throttle_mode": "NORMAL",
                "active_today_sports": ["basketball_nba"],
                "active_today_market_types": ["ML", "SPREAD"],
                "active_today_credits": 2,
                "recommended_sports_today": ["basketball_nba"],
            },
            "fetch_errors": [],
            "kalshi_errors": [],
            "fetching_disabled": False,
            "display_timezone": "America/New_York",
            "display_timezone_abbr": "EST",
            "generated_at": "2026-12-07T23:00:00+00:00",
        }
        fake_sched["days"][0]["games"] = list(fake_sched["days"][0]["waves"][0]["games"])
        fake_sched["next_wave"] = {
            **fake_sched["days"][0]["waves"][0],
            "day_label": "Today · Mon, Dec 7",
            "short_day": "Mon",
            "short_date": "Dec 7",
        }

        with patch.dict(os.environ, env, clear=False):
            with TestClient(app) as client:
                hdr = self._auth_client_login(client, secret)

                dash = client.get("/")
                self.assertEqual(dash.status_code, 200)
                self.assertIn("grid-cols-5", dash.text)
                self.assertIn("tab-btn-schedule", dash.text)
                self.assertIn("scan-hint-basketball_nba", dash.text)

                with patch.object(
                    schedule.schedule_manager, "get_weekly_schedule", return_value=fake_sched
                ):
                    tab_resp = client.get("/?tab=schedule")
                    self.assertEqual(tab_resp.status_code, 200)
                    self.assertIn("Weekly Schedule (0 Odds Cr)", tab_resp.text)
                    self.assertIn("Los Angeles Lakers @ Boston Celtics", tab_resp.text)
                    self.assertIn("New York Rangers @ Toronto Maple Leafs", tab_resp.text)
                    self.assertIn("Load Today's Active", tab_resp.text)

                    view_resp = client.get("/views/schedule")
                    self.assertEqual(view_resp.status_code, 200)
                    self.assertIn("Evening Wave", view_resp.text)

                    # Filtering by kalshi_only hides unlisted NHL game
                    filt_resp = client.get("/schedule?sched_kalshi_only=true")
                    self.assertEqual(filt_resp.status_code, 200)
                    self.assertIn("Los Angeles Lakers @ Boston Celtics", filt_resp.text)
                    self.assertNotIn("New York Rangers @ Toronto Maple Leafs", filt_resp.text)

                    # Filtering by sport=NHL shows NHL only
                    nhl_resp = client.get("/schedule?sched_sport=NHL")
                    self.assertEqual(nhl_resp.status_code, 200)
                    self.assertNotIn("Los Angeles Lakers @ Boston Celtics", nhl_resp.text)
                    self.assertIn("New York Rangers @ Toronto Maple Leafs", nhl_resp.text)

                    # POST /schedule/refresh requires CSRF and forwards force_refresh/force_enabled
                    self.assertEqual(client.post("/schedule/refresh").status_code, 403)
                    refresh_resp = client.post("/schedule/refresh", headers=hdr)
                    self.assertEqual(refresh_resp.status_code, 200)
                    self.assertIn('hx-swap-oob="outerHTML"', refresh_resp.text)

                # /settings validation + persistence + partial POST compatibility
                bad_gate = client.post(
                    "/settings",
                    data={
                        "display_timezone": "UTC",
                        "watcher_gate_present": "1",
                        "watcher_window_gate_enabled": "true",
                        "watcher_pre_tip_max_hours": "1.0",
                        "watcher_pre_tip_min_mins": "60",
                    },
                    headers=hdr,
                )
                self.assertEqual(bad_gate.status_code, 200)
                self.assertIn("must be less than Open Window", bad_gate.text)
                self.assertIsNone(db.get_app_setting("watcher_pre_tip_max_hours"))

                good_gate = client.post(
                    "/settings",
                    data={
                        "display_timezone": "America/New_York",
                        "watcher_gate_present": "1",
                        "watcher_window_gate_enabled": "true",
                        "watcher_pre_tip_max_hours": "6",
                        "watcher_pre_tip_min_mins": "20",
                    },
                    headers=hdr,
                )
                self.assertEqual(good_gate.status_code, 200)
                self.assertIn("Saved!", good_gate.text)
                self.assertIn('id="watcher-toggle-btn"', good_gate.text)
                self.assertEqual(db.get_app_setting("watcher_pre_tip_max_hours"), "6")
                self.assertEqual(db.get_app_setting("watcher_pre_tip_min_mins"), "20")

                # Partial POST without watcher_gate_present preserves gate settings
                tz_only = client.post(
                    "/settings",
                    data={"display_timezone": "UTC", "custom_timezone": ""},
                    headers=hdr,
                )
                self.assertEqual(tz_only.status_code, 200)
                self.assertEqual(db.get_app_setting("watcher_pre_tip_max_hours"), "6")

                # /alerts/config schedule validation + persistence + partial POST compatibility
                bad_alert = client.post(
                    "/alerts/config",
                    data={
                        "enabled": "true",
                        "schedule_prefs_present": "1",
                        "daily_summary_time": "99:99",
                    },
                    headers=hdr,
                )
                self.assertEqual(bad_alert.status_code, 200)
                self.assertIn("Daily Summary Time", bad_alert.text)

                good_alert = client.post(
                    "/alerts/config",
                    data={
                        "enabled": "true",
                        "schedule_prefs_present": "1",
                        "cat_schedule": "true",
                        "daily_summary_time": "08:30",
                        "tipoff_lead_mins": "60",
                    },
                    headers=hdr,
                )
                self.assertEqual(good_alert.status_code, 200)
                self.assertIn("Saved!", good_alert.text)
                self.assertEqual(alerts.alert_manager.get_daily_summary_time(), "08:30")
                self.assertEqual(alerts.alert_manager.get_tipoff_lead_mins(), 60)
                self.assertFalse(alerts.alert_manager.get_tipoff_kalshi_only())

                # Partial POST without schedule_prefs_present leaves tipoff_kalshi_only intact
                db.set_alert_preferences({"tipoff_kalshi_only": "true"})
                partial_alert = client.post(
                    "/alerts/config",
                    data={"enabled": "true", "cat_edges": "true"},
                    headers=hdr,
                )
                self.assertEqual(partial_alert.status_code, 200)
                self.assertTrue(alerts.alert_manager.get_tipoff_kalshi_only())


if __name__ == "__main__":
    unittest.main()
