import asyncio
import json
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from spread import (
    alerts,
    analytics,
    config,
    db,
    kalshi,
    pairs,
    paper,
    quoter,
    security,
    stream,
    time_utils,
    watcher,
)
from spread.app import app


class Phase10NotificationsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.db_path = self.tmp / "test_phase10.db"

        self._orig_db_path = db.DB_PATH
        self._orig_paper_cash = db.PAPER_STARTING_CASH
        self._orig_mode = kalshi.TRADING_MODE
        self._orig_max_order = kalshi.MAX_ORDER_DOLLARS
        self._orig_max_daily = kalshi.MAX_DAILY_SPEND_DOLLARS
        self._orig_min_reserve = kalshi.MIN_CASH_RESERVE_DOLLARS
        self._orig_allow_frac = kalshi.ALLOW_FRACTIONAL_CONTRACTS
        self._orig_subcent = kalshi.SUBCENT_FEES
        self._orig_auto_scalp = kalshi.AUTO_SCALP_ENABLED
        self._orig_mm_enabled = kalshi.MM_ENABLED
        self._orig_mm_max_daily_loss = kalshi.MM_MAX_DAILY_LOSS
        self._orig_mm_min_rt = kalshi.MM_MIN_PAPER_ROUNDTRIPS
        self._orig_configured = kalshi.kalshi_client.configured

        self._orig_alerts_enabled = alerts.alert_manager.enabled
        self._orig_alert_provider = alerts.ALERT_PROVIDER
        self._orig_alert_url = alerts.ALERT_URL
        self._orig_public_url = alerts.PUBLIC_URL
        self._orig_alert_token = alerts.ALERT_TOKEN
        self._orig_tg_token = alerts.ALERT_TELEGRAM_TOKEN
        self._orig_tg_chat = alerts.ALERT_TELEGRAM_CHAT_ID
        self._orig_alert_min = alerts.ALERT_MIN_EDGE
        self._orig_alert_cooldown = alerts.ALERT_COOLDOWN_MINUTES
        self._orig_alert_rearm = alerts.ALERT_REARM_DELTA
        self._orig_edge_max_lock = alerts.ALERT_EDGE_MAX_LOCKUP_HOURS
        self._orig_ws_fair_age = alerts.ALERT_WS_MAX_FAIR_AGE_MINS
        self._orig_quiet_hours = alerts.ALERT_QUIET_HOURS
        self._orig_ws_outage = alerts.ALERT_WS_OUTAGE_SECONDS
        self._orig_loop_thresh = alerts.ALERT_LOOP_ERROR_THRESHOLD
        self._orig_login_thresh = alerts.ALERT_LOGIN_FAILURE_THRESHOLD
        self._orig_pair_min_ev = alerts.ALERT_PAIR_MIN_EV
        self._orig_pair_min_vol = alerts.ALERT_PAIR_MIN_VOLUME
        self._orig_pair_max_spd = alerts.ALERT_PAIR_MAX_SPREAD_CENTS
        self._orig_pair_max_lock = alerts.ALERT_PAIR_MAX_LOCKUP_HOURS
        self._orig_pair_cooldown = alerts.ALERT_PAIR_COOLDOWN_MINUTES
        self._orig_pair_rearm = alerts.ALERT_PAIR_REARM_DELTA
        self._orig_cat_flags = dict(alerts.DEFAULT_CATEGORY_FLAGS)

        self._orig_pw_enabled = watcher.pair_watcher_controller.enabled
        self._orig_pw_errors = watcher.pair_watcher_controller.consecutive_errors
        self._orig_w_errors = watcher.watcher_controller.consecutive_errors
        self._orig_ps_errors = paper.paper_sim_controller.consecutive_errors

        db.DB_PATH = self.db_path
        db.PAPER_STARTING_CASH = Decimal("100.00")
        db.init_db()
        kalshi.TRADING_MODE = "paper"
        kalshi.MAX_ORDER_DOLLARS = Decimal("5.00")
        kalshi.MAX_DAILY_SPEND_DOLLARS = Decimal("25.00")
        kalshi.MIN_CASH_RESERVE_DOLLARS = Decimal("10.00")
        kalshi.ALLOW_FRACTIONAL_CONTRACTS = True
        kalshi.SUBCENT_FEES = True
        kalshi.AUTO_SCALP_ENABLED = False
        kalshi.MM_ENABLED = False
        kalshi.kalshi_client.configured = False
        kalshi.kalshi_client.invalidate_balance_cache()
        kalshi.kalshi_client._orderbook_cache.clear()
        kalshi.kalshi_client._shard_cache.clear()
        quoter.mm_engine.reset_state()
        security.login_rate_limiter._attempts.clear()

        alerts.alert_manager.enabled = True
        alerts.ALERT_PROVIDER = "ntfy"
        alerts.ALERT_URL = "https://ntfy.example.com/spread"
        alerts.PUBLIC_URL = ""
        alerts.ALERT_TOKEN = ""
        alerts.ALERT_TELEGRAM_TOKEN = ""
        alerts.ALERT_TELEGRAM_CHAT_ID = ""
        alerts.ALERT_MIN_EDGE = 0.035
        alerts.ALERT_COOLDOWN_MINUTES = 60
        alerts.ALERT_REARM_DELTA = 0.02
        alerts.ALERT_EDGE_MAX_LOCKUP_HOURS = 48.0
        alerts.ALERT_WS_MAX_FAIR_AGE_MINS = 30
        alerts.ALERT_QUIET_HOURS = ""
        alerts.ALERT_WS_OUTAGE_SECONDS = 60
        alerts.ALERT_LOOP_ERROR_THRESHOLD = 3
        alerts.ALERT_LOGIN_FAILURE_THRESHOLD = 5
        alerts.ALERT_PAIR_MIN_EV = 0.03
        alerts.ALERT_PAIR_MIN_VOLUME = 50.0
        alerts.ALERT_PAIR_MAX_SPREAD_CENTS = 10.0
        alerts.ALERT_PAIR_MAX_LOCKUP_HOURS = 168.0
        alerts.ALERT_PAIR_COOLDOWN_MINUTES = 360
        alerts.ALERT_PAIR_REARM_DELTA = 0.02
        alerts.DEFAULT_CATEGORY_FLAGS.update({k: True for k in self._orig_cat_flags})

        watcher.pair_watcher_controller.enabled = False
        watcher.pair_watcher_controller.consecutive_errors = 0
        watcher.watcher_controller.consecutive_errors = 0
        paper.paper_sim_controller.consecutive_errors = 0
        stream.stream_controller._disconnected_since = None
        stream.stream_controller._outage_alerted = False
        stream.stream_controller._disconnect_count = 0

    def tearDown(self) -> None:
        db.DB_PATH = self._orig_db_path
        db.PAPER_STARTING_CASH = self._orig_paper_cash
        kalshi.TRADING_MODE = self._orig_mode
        kalshi.MAX_ORDER_DOLLARS = self._orig_max_order
        kalshi.MAX_DAILY_SPEND_DOLLARS = self._orig_max_daily
        kalshi.MIN_CASH_RESERVE_DOLLARS = self._orig_min_reserve
        kalshi.ALLOW_FRACTIONAL_CONTRACTS = self._orig_allow_frac
        kalshi.SUBCENT_FEES = self._orig_subcent
        kalshi.AUTO_SCALP_ENABLED = self._orig_auto_scalp
        kalshi.MM_ENABLED = self._orig_mm_enabled
        kalshi.MM_MAX_DAILY_LOSS = self._orig_mm_max_daily_loss
        kalshi.MM_MIN_PAPER_ROUNDTRIPS = self._orig_mm_min_rt
        kalshi.kalshi_client.configured = self._orig_configured
        kalshi.kalshi_client._orderbook_cache.clear()
        kalshi.kalshi_client._shard_cache.clear()
        quoter.mm_engine.reset_state()
        security.login_rate_limiter._attempts.clear()

        alerts.alert_manager.enabled = self._orig_alerts_enabled
        alerts.ALERT_PROVIDER = self._orig_alert_provider
        alerts.ALERT_URL = self._orig_alert_url
        alerts.PUBLIC_URL = self._orig_public_url
        alerts.ALERT_TOKEN = self._orig_alert_token
        alerts.ALERT_TELEGRAM_TOKEN = self._orig_tg_token
        alerts.ALERT_TELEGRAM_CHAT_ID = self._orig_tg_chat
        alerts.ALERT_MIN_EDGE = self._orig_alert_min
        alerts.ALERT_COOLDOWN_MINUTES = self._orig_alert_cooldown
        alerts.ALERT_REARM_DELTA = self._orig_alert_rearm
        alerts.ALERT_EDGE_MAX_LOCKUP_HOURS = self._orig_edge_max_lock
        alerts.ALERT_WS_MAX_FAIR_AGE_MINS = self._orig_ws_fair_age
        alerts.ALERT_QUIET_HOURS = self._orig_quiet_hours
        alerts.ALERT_WS_OUTAGE_SECONDS = self._orig_ws_outage
        alerts.ALERT_LOOP_ERROR_THRESHOLD = self._orig_loop_thresh
        alerts.ALERT_LOGIN_FAILURE_THRESHOLD = self._orig_login_thresh
        alerts.ALERT_PAIR_MIN_EV = self._orig_pair_min_ev
        alerts.ALERT_PAIR_MIN_VOLUME = self._orig_pair_min_vol
        alerts.ALERT_PAIR_MAX_SPREAD_CENTS = self._orig_pair_max_spd
        alerts.ALERT_PAIR_MAX_LOCKUP_HOURS = self._orig_pair_max_lock
        alerts.ALERT_PAIR_COOLDOWN_MINUTES = self._orig_pair_cooldown
        alerts.ALERT_PAIR_REARM_DELTA = self._orig_pair_rearm
        alerts.DEFAULT_CATEGORY_FLAGS.clear()
        alerts.DEFAULT_CATEGORY_FLAGS.update(self._orig_cat_flags)

        watcher.pair_watcher_controller.enabled = self._orig_pw_enabled
        watcher.pair_watcher_controller.consecutive_errors = self._orig_pw_errors
        watcher.watcher_controller.consecutive_errors = self._orig_w_errors
        paper.paper_sim_controller.consecutive_errors = self._orig_ps_errors
        stream.stream_controller._disconnected_since = None
        stream.stream_controller._outage_alerted = False
        stream.stream_controller._disconnect_count = 0
        self.tmpdir.cleanup()

    def _mock_transport(self, captured: list[tuple[str, dict[str, str], bytes]]) -> httpx.Client:
        def _handler(req: httpx.Request) -> httpx.Response:
            captured.append((str(req.url), dict(req.headers), req.content))
            return httpx.Response(200, json={"ok": True})

        return httpx.Client(transport=httpx.MockTransport(_handler))

    def test_config_quiet_hours_and_new_alert_settings(self) -> None:
        s = config.load_settings(
            env={
                "SPREAD_ALERT_QUIET_HOURS": "23:00-07:00",
                "SPREAD_ALERT_PAIRS_ENABLED": "false",
                "SPREAD_ALERT_WS_MAX_FAIR_AGE_MINS": "45",
                "SPREAD_PAIR_WATCHER_ENABLED": "true",
                "SPREAD_PAIR_WATCHER_INTERVAL_SECONDS": "120",
                "SPREAD_ALERT_PAIR_MIN_EV": "0.04",
                "SPREAD_ALERT_PAIR_MIN_VOLUME": "100",
                "SPREAD_ALERT_PAIR_MAX_SPREAD_CENTS": "5",
                "SPREAD_ALERT_PAIR_MAX_LOCKUP_HOURS": "48",
                "SPREAD_ALERT_WS_OUTAGE_SECONDS": "90",
                "SPREAD_ALERT_LOOP_ERROR_THRESHOLD": "4",
                "SPREAD_ALERT_LOGIN_FAILURE_THRESHOLD": "6",
            }
        )
        self.assertEqual(s.alert_quiet_hours, "23:00-07:00")
        self.assertFalse(s.alert_cat_pairs)
        self.assertEqual(s.alert_ws_max_fair_age_mins, 45)
        self.assertTrue(s.pair_watcher_enabled)
        self.assertEqual(s.pair_watcher_interval_seconds, 120)
        self.assertEqual(s.alert_pair_min_ev, 0.04)
        self.assertEqual(s.alert_pair_min_volume, 100.0)
        self.assertEqual(s.alert_pair_max_spread_cents, 5.0)
        self.assertEqual(s.alert_pair_max_lockup_hours, 48.0)
        self.assertEqual(s.alert_ws_outage_seconds, 90)
        self.assertEqual(s.alert_loop_error_threshold, 4)
        self.assertEqual(s.alert_login_failure_threshold, 6)

        for bad in (
            {"SPREAD_ALERT_QUIET_HOURS": "23-07"},
            {"SPREAD_ALERT_QUIET_HOURS": "25:00-07:00"},
            {"SPREAD_ALERT_QUIET_HOURS": "23:60-07:00"},
            {"SPREAD_ALERT_WS_MAX_FAIR_AGE_MINS": "0"},
            {"SPREAD_ALERT_WS_OUTAGE_SECONDS": "5"},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    config.load_settings(env=bad)

    def test_priority_mapping_across_providers_and_quiet_hours(self) -> None:
        captured: list[tuple[str, dict[str, str], bytes]] = []
        client = self._mock_transport(captured)

        # ntfy Priority & Tags
        alerts.ALERT_PROVIDER = "ntfy"
        alerts.alert_manager.notify_safety_event(
            "mm_daily_loss", "MM Halt", "Loss breached", priority="urgent", http_client=client
        )
        self.assertEqual(captured[-1][1]["priority"], "urgent")
        self.assertEqual(captured[-1][1]["tags"], "rotating_light")

        # Discord prefixes for urgent / high and backward-compatible default
        alerts.ALERT_PROVIDER = "discord"
        alerts.ALERT_URL = "https://discord.example.com/hook"
        alerts.alert_manager.notify_safety_event(
            "mm_daily_loss", "MM Halt", "Loss breached", priority="urgent", http_client=client
        )
        self.assertIn(b"**[URGENT] MM Halt**", captured[-1][2])
        alerts.alert_manager.notify_security_event(
            "new_ip_login", "New IP", "1.2.3.4", priority="high", http_client=client
        )
        self.assertIn(b"**New IP**", captured[-1][2])
        self.assertIn("⚠️".encode(), captured[-1][2])
        alerts.alert_manager.notify_fill(
            "paper", "P-1", "KX-1", "YES", "0.50", 2, http_client=client
        )
        self.assertIn(b"**[PAPER] Order Filled", captured[-1][2])

        # Telegram
        alerts.ALERT_PROVIDER = "telegram"
        alerts.ALERT_TELEGRAM_TOKEN = "bot"
        alerts.ALERT_TELEGRAM_CHAT_ID = "1"
        alerts.alert_manager.notify_safety_event(
            "mm_daily_loss", "MM Halt", "Body", priority="urgent", http_client=client
        )
        self.assertIn(b"[URGENT] MM Halt", captured[-1][2])

        # Webhook includes priority & category
        alerts.ALERT_PROVIDER = "webhook"
        alerts.ALERT_URL = "https://hooks.example.com/spread"
        alerts.alert_manager.notify_system_event(
            "ws_outage", "WS Down", "65s", priority="high", http_client=client
        )
        wh = json.loads(captured[-1][2].decode("utf-8"))
        self.assertEqual(wh["priority"], "high")
        self.assertEqual(wh["category"], "system")

        # Quiet hours default to UTC (23:00-07:00 UTC suppresses low/default, allows high/urgent)
        alerts.ALERT_QUIET_HOURS = "23:00-07:00"
        utc_night = datetime(2026, 6, 15, 1, 30, tzinfo=UTC)  # 01:30 UTC (21:30 EDT)
        utc_day = datetime(2026, 6, 15, 16, 30, tzinfo=UTC)  # 16:30 UTC (12:30 EDT)
        r_utc_low = alerts.alert_manager.send(
            "settlement", "Settled", "Won", priority="low", now=utc_night, http_client=client
        )
        self.assertFalse(r_utc_low["sent"])
        self.assertEqual(r_utc_low["reason"], "quiet_hours")
        self.assertTrue(
            alerts.alert_manager.send(
                "settlement", "Settled", "Won", priority="low", now=utc_day, http_client=client
            )["sent"]
        )

        # Quiet hours follow configured display_timezone (America/New_York: 04:30Z == 00:30 EDT)
        db.set_app_setting("display_timezone", "America/New_York")
        et_midnight_utc = datetime(2026, 6, 15, 4, 30, tzinfo=UTC)  # 00:30 EDT
        et_noon_utc = datetime(2026, 6, 15, 16, 30, tzinfo=UTC)  # 12:30 EDT
        r_low = alerts.alert_manager.send(
            "settlement", "Settled", "Won", priority="low", now=et_midnight_utc, http_client=client
        )
        self.assertFalse(r_low["sent"])
        self.assertEqual(r_low["reason"], "quiet_hours")

        r_high = alerts.alert_manager.send(
            "safety", "Halt", "Now", priority="high", now=et_midnight_utc, http_client=client
        )
        self.assertTrue(r_high["sent"])

        r_day = alerts.alert_manager.send(
            "settlement", "Settled", "Won", priority="low", now=et_noon_utc, http_client=client
        )
        self.assertTrue(r_day["sent"])

        # Same-day quiet window (09:00-17:00 ET)
        alerts.ALERT_QUIET_HOURS = "09:00-17:00"
        self.assertFalse(
            alerts.alert_manager.send(
                "edge", "Edge", "Body", priority="default", now=et_noon_utc, http_client=client
            )["sent"]
        )

        # Switching timezone shifts the quiet window (2026-06-15T16:30Z == 09:30 PDT, 2026-06-16T01:30 JST)
        db.set_app_setting("display_timezone", "America/Los_Angeles")
        self.assertTrue(alerts.alert_manager.is_quiet_hours(now=et_noon_utc))
        db.set_app_setting("display_timezone", "Asia/Tokyo")
        self.assertFalse(alerts.alert_manager.is_quiet_hours(now=et_noon_utc))
        db.set_app_setting("display_timezone", "UTC")

    def test_category_toggles_and_sqlite_preference_persistence(self) -> None:
        captured: list[tuple[str, dict[str, str], bytes]] = []
        client = self._mock_transport(captured)

        alerts.alert_manager.update_preferences(
            {
                "enabled": True,
                "pair_watcher_enabled": True,
                "cat_pairs": False,
                "min_edge_pct": "4.5",
                "quiet_hours": "23:30-06:30",
            }
        )
        self.assertTrue(watcher.pair_watcher_controller.enabled)
        self.assertFalse(alerts.alert_manager.category_enabled("pairs"))
        self.assertAlmostEqual(alerts.alert_manager.get_min_edge(), 0.045)
        self.assertEqual(alerts.alert_manager.get_quiet_hours(), "23:30-06:30")

        # Suppressed when category disabled
        arb = SimpleNamespace(
            pair_key="ml_parity:A:YES:B:YES",
            pair_type="ml_parity",
            sport="NBA",
            matchup="LAL vs BOS",
            leg1_label="LAL ML",
            leg1_side="YES",
            leg1_maker_price=0.45,
            leg1_ask=0.46,
            leg2_label="BOS ML",
            leg2_side="YES",
            leg2_maker_price=0.45,
            leg2_ask=0.46,
            middle_label="Parity",
            middle_prior_prob=0.0,
            maker_floor_pnl=0.10,
            maker_middle_ev=0.10,
            taker_floor_pnl=0.05,
            is_strict_taker_arb=True,
            is_strict_maker_arb=True,
            min_volume=100.0,
            max_spread_cents=2.0,
            lockup_hours=12.0,
        )
        self.assertEqual(alerts.alert_manager.notify_pairs([arb], http_client=client), 0)

        # Simulate restart reload
        alerts.alert_manager.enabled = False
        watcher.pair_watcher_controller.enabled = False
        alerts.alert_manager.load_preferences()
        self.assertTrue(alerts.alert_manager.enabled)
        self.assertTrue(watcher.pair_watcher_controller.enabled)

    def test_notify_pairs_filtering_and_pair_watcher_zero_odds_credits(self) -> None:
        captured: list[tuple[str, dict[str, str], bytes]] = []
        client = self._mock_transport(captured)

        strict_taker = SimpleNamespace(
            pair_key="ml_parity:A:YES:B:YES",
            pair_type="ml_parity",
            sport="NBA",
            matchup="LAL vs BOS",
            leg1_label="LAL",
            leg1_side="YES",
            leg1_maker_price=0.45,
            leg1_ask=0.46,
            leg2_label="BOS",
            leg2_side="YES",
            leg2_maker_price=0.45,
            leg2_ask=0.46,
            middle_label="ML Parity",
            middle_prior_prob=0.0,
            maker_floor_pnl=0.10,
            maker_middle_ev=0.10,
            taker_floor_pnl=0.05,
            is_strict_taker_arb=True,
            is_strict_maker_arb=True,
            min_volume=5.0,
            max_spread_cents=20.0,
            lockup_hours=300.0,
        )
        liquid_middle = SimpleNamespace(
            pair_key="spread_ladder_middle:A:YES:B:NO",
            pair_type="spread_ladder_middle",
            sport="NFL",
            matchup="BUF vs KC",
            leg1_label="BUF -2.5",
            leg1_side="YES",
            leg1_maker_price=0.49,
            leg1_ask=0.50,
            leg2_label="KC -3.5",
            leg2_side="NO",
            leg2_maker_price=0.49,
            leg2_ask=0.50,
            middle_label="Wins by exactly 3",
            middle_prior_prob=0.095,
            maker_floor_pnl=-0.01,
            maker_middle_ev=0.06,
            taker_floor_pnl=-0.04,
            is_strict_taker_arb=False,
            is_strict_maker_arb=False,
            min_volume=120.0,
            max_spread_cents=4.0,
            lockup_hours=24.0,
        )
        illiquid_middle = SimpleNamespace(
            **{**liquid_middle.__dict__, "pair_key": "illiquid:1", "min_volume": 10.0}
        )
        wide_spread_middle = SimpleNamespace(
            **{**liquid_middle.__dict__, "pair_key": "wide:1", "max_spread_cents": 15.0}
        )
        long_lockup_middle = SimpleNamespace(
            **{**liquid_middle.__dict__, "pair_key": "long:1", "lockup_hours": 240.0}
        )

        sent = alerts.alert_manager.notify_pairs(
            [strict_taker, liquid_middle, illiquid_middle, wide_spread_middle, long_lockup_middle],
            http_client=client,
        )
        self.assertEqual(sent, 2)
        self.assertEqual(captured[0][1]["priority"], "high")
        self.assertEqual(captured[0][1]["tags"], "moneybag")
        self.assertEqual(captured[1][1]["priority"], "default")
        self.assertEqual(captured[1][1]["tags"], "dart")

        # Duplicate suppressed, EV jump >= rearm_delta (0.02) re-arms
        self.assertEqual(alerts.alert_manager.notify_pairs([liquid_middle], http_client=client), 0)
        jumped = SimpleNamespace(**{**liquid_middle.__dict__, "maker_middle_ev": 0.09})
        self.assertEqual(alerts.alert_manager.notify_pairs([jumped], http_client=client), 1)

        # PairWatcherController.run_once never touches Odds API
        fake_report = pairs.PairScanReport(
            opportunities=[],
            scanned_sports=["basketball_nba"],
            markets_inspected=4,
        )
        with (
            patch("spread.pairs.scan_kalshi_pairs", return_value=fake_report) as scan_mock,
            patch("spread.scanner.fetch_sportsbook_fair_probs", side_effect=AssertionError("Must not call Odds API")),
        ):
            res = watcher.pair_watcher_controller.run_once()
        self.assertEqual(res["pairs"], 0)
        scan_mock.assert_called_once()

    def test_ws_edge_spike_freshness_and_shared_dedup(self) -> None:
        captured: list[tuple[str, dict[str, str], bytes]] = []
        client = self._mock_transport(captured)
        now = datetime.now(UTC)
        future = (now + timedelta(hours=3)).isoformat()
        fresh_ts = (now - timedelta(minutes=5)).isoformat()
        stale_ts = (now - timedelta(minutes=45)).isoformat()

        with db.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO edges (
                    kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, status, updated_at
                ) VALUES (?, 'YES', 'NBA', 'ML', 'LAL @ BOS', ?, 'Celtics', 0.55, 0.57, 0.02, 0.0, 'pinnacle', 100, 'open', ?)
                """,
                ("KX-WS-FRESH", future, fresh_ts),
            )
            conn.execute(
                """
                INSERT INTO edges (
                    kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, status, updated_at
                ) VALUES (?, 'YES', 'NBA', 'ML', 'NYK @ MIA', ?, 'Heat', 0.55, 0.60, 0.02, 0.03, 'pinnacle', 100, 'open', ?)
                """,
                ("KX-WS-STALE", future, stale_ts),
            )

        # Stale fair_prob is suppressed even if Kalshi price crashes to 0.40
        self.assertEqual(
            alerts.alert_manager.notify_ws_edge_spike(
                "KX-WS-STALE", 0.38, 0.40, now=now, http_client=client
            ),
            0,
        )

        # Fresh fair_prob triggers WS spike alert (ask 0.50 -> maker 0.49 vs fair 0.57 => >3.5%)
        self.assertEqual(
            alerts.alert_manager.notify_ws_edge_spike(
                "KX-WS-FRESH", 0.48, 0.50, now=now, http_client=client
            ),
            1,
        )
        self.assertIn(b"Fair 5m old", captured[-1][2])

        # Shared dedup key ("edge:KX-WS-FRESH:YES") blocks duplicate watcher alert
        opp_same = SimpleNamespace(
            kalshi_ticker="KX-WS-FRESH",
            side="YES",
            sport="NBA",
            market_type="ML",
            team="Celtics",
            matchup="LAL @ BOS",
            kalshi_ask=0.50,
            fair_prob=0.57,
            net_edge=0.05,
            maker_net_edge=0.07,
        )
        self.assertEqual(alerts.alert_manager.notify_edges([opp_same], http_client=client), 0)

        # Verify stream._process_ws_payload invokes notify_ws_edge_spike on ticker frames
        with patch.object(stream.alert_manager, "notify_ws_edge_spike", return_value=1) as ws_mock:
            asyncio.run(
                stream._process_ws_payload(
                    {
                        "type": "ticker",
                        "msg": {
                            "market_ticker": "KX-WS-FRESH",
                            "yes_bid_dollars": "0.48",
                            "yes_ask_dollars": "0.50",
                        },
                    },
                    1,
                )
            )
            ws_mock.assert_called_once_with("KX-WS-FRESH", 0.48, 0.50)

    def test_sync_prod_settlements_missed_fills_and_external_cancels(self) -> None:
        db.record_order(
            ticker="KX-BUY-FILL",
            env="prod",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="YES",
            price="0.48",
            contracts=3,
            cost="1.44",
            fair_prob=0.56,
            order_id="ORD-BUY-1",
        )
        db.record_order(
            ticker="KX-BUY-CANC",
            env="prod",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="NO",
            price="0.45",
            contracts=2,
            cost="0.90",
            fair_prob=0.52,
            order_id="ORD-BUY-2",
        )
        db.record_order(
            ticker="KX-SELL-PARENT",
            env="prod",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="YES",
            price="0.45",
            contracts=2,
            cost="0.90",
            fair_prob=0.55,
            order_id="ORD-BUY-DONE",
        )
        db.mark_order_filled("ORD-BUY-DONE")
        db.record_order(
            ticker="KX-SELL-PARENT",
            env="prod",
            strategy="auto_scalp",
            order_style="maker",
            side="YES",
            price="0.60",
            contracts=2,
            cost="1.20",
            fair_prob=0.55,
            order_id="ORD-SELL-FILL",
            order_action="sell",
            post_only=True,
        )
        db.record_order(
            ticker="KX-SELL-CANC",
            env="prod",
            strategy="auto_scalp",
            order_style="maker",
            side="YES",
            price="0.65",
            contracts=2,
            cost="1.30",
            fair_prob=0.56,
            order_id="ORD-SELL-1",
            order_action="sell",
        )

        def _order_fetcher(oid: str) -> dict | None:
            if oid == "ORD-BUY-1":
                return {"status": "executed", "fill_count": "3", "fee_dollars": "0.02"}
            if oid == "ORD-BUY-2":
                return {"status": "canceled", "fill_count": "0"}
            if oid == "ORD-SELL-FILL":
                return {"status": "executed", "fill_count": "2", "fee_dollars": "0.01"}
            if oid == "ORD-SELL-1":
                return {"status": "expired", "fill_count": "0"}
            return None

        with (
            patch.object(alerts.alert_manager, "notify_fill", return_value=True) as fill_mock,
            patch.object(alerts.alert_manager, "notify_external_cancel", return_value=True) as canc_mock,
        ):
            res = analytics.sync_prod_settlements(
                batch_fetcher=lambda _t: {},
                order_fetcher=_order_fetcher,
            )

        self.assertEqual(res["filled"], 2)
        self.assertEqual(res["canceled"], 2)
        self.assertEqual(fill_mock.call_count, 2)
        filled_ids = [c.args[1] for c in fill_mock.call_args_list]
        self.assertIn("ORD-BUY-1", filled_ids)
        self.assertIn("ORD-SELL-FILL", filled_ids)
        self.assertEqual(canc_mock.call_count, 2)

    def test_safety_alerts_mm_and_auto_scalp(self) -> None:
        kalshi.MM_ENABLED = True
        kalshi.MM_MAX_DAILY_LOSS = Decimal("5.00")

        # 1. MM daily loss kill switch -> urgent
        pid = db.record_paper_order(
            ticker="KX-MM-LOSS",
            strategy=db.MM_STRATEGY_NAME,
            order_style="maker",
            side="YES",
            price="0.60",
            contracts=10,
            cost="6.00",
            fair_prob=0.55,
            status="filled",
        )
        db.settle_paper_order(pid, pnl_dollars="-6.00", result="no")

        with patch.object(
            alerts.alert_manager,
            "send",
            wraps=alerts.alert_manager.send,
        ) as send_spy:
            with patch.object(alerts.alert_manager, "_dispatch_http") as disp_mock:
                tripped, _ = quoter.mm_engine.check_daily_loss_kill_switch("paper")
                self.assertTrue(tripped)
                disp_mock.assert_called_once()
            self.assertEqual(send_spy.call_args.kwargs["priority"], "urgent")

        # 2. MM WS disconnect: silent if 0 canceled, fires high if >0 canceled
        with patch.object(quoter.mm_engine, "cancel_all_mm_quotes", return_value=0):
            with patch.object(alerts.alert_manager, "notify_safety_event") as saf_mock:
                quoter.mm_engine.on_ws_disconnect("paper")
                saf_mock.assert_not_called()

        with patch.object(quoter.mm_engine, "cancel_all_mm_quotes", return_value=2):
            with patch.object(alerts.alert_manager, "notify_safety_event") as saf_mock:
                quoter.mm_engine.on_ws_disconnect("paper")
                saf_mock.assert_called_once()
                self.assertEqual(saf_mock.call_args.kwargs["priority"], "high")

        # 3. MM prod go-live gate block
        kalshi.TRADING_MODE = "prod"
        with patch.object(
            quoter.mm_engine, "check_prod_go_live_gate", return_value=(False, "Need 100 roundtrips")
        ):
            with patch.object(alerts.alert_manager, "notify_safety_event") as saf_mock:
                res_gate = quoter.mm_engine.on_ticker_update("KX-MM-PROD", 0.44, 0.56, mode="prod")
                self.assertEqual(res_gate["action"], "blocked_prod_gate")
                saf_mock.assert_called_once()

        # 4. MM order placement error
        kalshi.TRADING_MODE = "paper"
        kalshi.MM_MAX_DAILY_LOSS = Decimal("50.00")
        quoter.mm_engine.reset_state()
        future = (datetime.now(UTC) + timedelta(hours=4)).isoformat()
        fresh_ts = datetime.now(UTC).isoformat()
        with db.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO edges (
                    kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, status, updated_at
                ) VALUES ('KX-MM-ERR', 'YES', 'NBA', 'ML', 'A vs B', ?, 'A', 0.56, 0.50, 0.01, 0.02, 'pinnacle', 100, 'open', ?)
                """,
                (future, fresh_ts),
            )
        with (
            patch.object(
                kalshi.kalshi_client,
                "place_mm_quote_order",
                return_value={"ok": False, "error": "Reserve floor reached"},
            ),
            patch.object(alerts.alert_manager, "notify_safety_event") as saf_mock,
        ):
            quoter.mm_engine.on_ticker_update("KX-MM-ERR", 0.44, 0.56, mode="paper")
            self.assertGreaterEqual(saf_mock.call_count, 1)
            self.assertEqual(saf_mock.call_args.args[0], "mm_order_error")

        # 5. Auto-scalp placement failure
        kalshi.AUTO_SCALP_ENABLED = True
        sc_pid = db.record_paper_order(
            ticker="KX-SCALP-ERR",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="YES",
            price="0.45",
            contracts=2,
            cost="0.90",
            fair_prob=0.55,
            book_source="pinnacle",
            commence_time=future,
            status="filled",
        )
        with (
            patch.object(
                kalshi.kalshi_client,
                "close_position",
                return_value={"ok": False, "error": "Insufficient contracts"},
            ),
            patch.object(alerts.alert_manager, "notify_safety_event") as saf_mock,
        ):
            out = kalshi.kalshi_client.maybe_submit_auto_scalp(
                "paper",
                paper_order_id=sc_pid,
                live_quote_override={"bid": 0.52, "ask": 0.60, "fractional_enabled": False},
            )
            self.assertIsNone(out)
            saf_mock.assert_called_once()
            self.assertEqual(saf_mock.call_args.args[0], "auto_scalp_error")

    def test_system_health_ws_outage_loop_errors_and_startup(self) -> None:
        t0 = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        with patch.object(alerts.alert_manager, "notify_system_event", return_value=True) as sys_mock:
            # Brief disconnects (<60s) stay silent
            self.assertFalse(stream.stream_controller.record_disconnect("blip", now=t0))
            self.assertFalse(
                stream.stream_controller.record_disconnect("blip2", now=t0 + timedelta(seconds=30))
            )
            sys_mock.assert_not_called()

            # Disconnect crossing 60s fires high outage alert once
            self.assertTrue(
                stream.stream_controller.record_disconnect("down", now=t0 + timedelta(seconds=65))
            )
            sys_mock.assert_called_once()
            self.assertEqual(sys_mock.call_args.args[0], "ws_outage")
            self.assertEqual(sys_mock.call_args.kwargs["priority"], "high")

            # Reconnect fires low recovery alert once
            self.assertTrue(
                stream.stream_controller.record_connected(now=t0 + timedelta(seconds=90))
            )
            self.assertEqual(sys_mock.call_count, 2)
            self.assertEqual(sys_mock.call_args.args[0], "ws_recovery")
            self.assertEqual(sys_mock.call_args.kwargs["priority"], "low")
            self.assertFalse(
                stream.stream_controller.record_connected(now=t0 + timedelta(seconds=95))
            )

        # Repeated loop errors (<3 silent, 3rd fires)
        with patch.object(alerts.alert_manager, "notify_system_event", return_value=True) as sys_mock:
            self.assertFalse(watcher.watcher_controller.record_loop_error(RuntimeError("e1")))
            self.assertFalse(watcher.watcher_controller.record_loop_error(RuntimeError("e2")))
            self.assertTrue(watcher.watcher_controller.record_loop_error(RuntimeError("e3")))
            sys_mock.assert_called_once()
            self.assertEqual(sys_mock.call_args.args[0], "loop_error")

            self.assertFalse(paper.paper_sim_controller.record_loop_error(RuntimeError("p1")))

        # Startup notification
        captured: list[tuple[str, dict[str, str], bytes]] = []
        client = self._mock_transport(captured)
        self.assertTrue(
            alerts.alert_manager.notify_startup("prod", ["Guardrails active"], http_client=client)
        )
        self.assertEqual(captured[-1][1]["priority"], "low")
        self.assertIn(b"Guardrails active", captured[-1][2])

    def test_security_alerts_and_alerts_config_http_routes(self) -> None:
        secret = "s" * 48
        pw_hash = security.hash_password("owner-pass-123")
        env = {
            "SPREAD_AUTH_MODE": "password",
            "SPREAD_SECRET_KEY": secret,
            "SPREAD_ADMIN_PASSWORD_HASH": pw_hash,
            "SPREAD_COOKIE_SECURE": "false",
            "SPREAD_DISABLE_STREAM": "true",
        }
        alerts.ALERT_LOGIN_FAILURE_THRESHOLD = 3

        with (
            patch.dict(os.environ, env, clear=False),
            patch.object(alerts.alert_manager, "notify_security_event", return_value=True) as sec_mock,
        ):
            with TestClient(app, client=("127.0.0.1", 50000), follow_redirects=False) as client:
                login_page = client.get("/login")
                csrf = login_page.text.split('name="csrf_token" value="')[1].split('"')[0]

                # Trigger repeated login failures (threshold=3) and then rate-limit lockout (10 -> 429)
                for _ in range(10):
                    client.post(
                        "/login",
                        data={"password": "wrong", "csrf_token": csrf},
                        headers={"X-Forwarded-For": "198.51.100.42"},
                    )
                locked = client.post(
                    "/login",
                    data={"password": "wrong", "csrf_token": csrf},
                    headers={"X-Forwarded-For": "198.51.100.42"},
                )
                self.assertEqual(locked.status_code, 429)

                subtypes = [call.args[0] for call in sec_mock.call_args_list]
                self.assertIn("login_failures", subtypes)
                self.assertIn("login_lockout", subtypes)
                lock_calls = [c for c in sec_mock.call_args_list if c.args[0] == "login_lockout"]
                self.assertEqual(lock_calls[0].kwargs["priority"], "urgent")

                # Reset limiter and verify new-IP login fires once, silent on repeat login from same IP
                sec_mock.reset_mock()
                security.login_rate_limiter._attempts.clear()
                ok1 = client.post(
                    "/login",
                    data={"password": "owner-pass-123", "csrf_token": csrf},
                    headers={"X-Forwarded-For": "203.0.113.7"},
                )
                self.assertEqual(ok1.status_code, 303)
                self.assertEqual(sec_mock.call_count, 1)
                self.assertEqual(sec_mock.call_args.args[0], "new_ip_login")
                self.assertEqual(sec_mock.call_args.kwargs["priority"], "high")
                self.assertIn("203.0.113.7", sec_mock.call_args.args[2])

                sec_mock.reset_mock()
                client.cookies.clear()
                login_page2 = client.get("/login")
                csrf2 = login_page2.text.split('name="csrf_token" value="')[1].split('"')[0]
                ok2 = client.post(
                    "/login",
                    data={"password": "owner-pass-123", "csrf_token": csrf2},
                    headers={"X-Forwarded-For": "203.0.113.7"},
                )
                self.assertEqual(ok2.status_code, 303)
                sec_mock.assert_not_called()

                # Authenticated Alerts Config modal routes + CSRF check
                dash = client.get("/")
                self.assertEqual(dash.status_code, 200)
                self.assertIn("alerts-config-btn", dash.text)
                self.assertIn("alerts-config-modal", dash.text)
                page_csrf = dash.text.split('"X-CSRF-Token": "')[1].split('"')[0]

                # Missing CSRF rejected
                self.assertEqual(client.post("/alerts/config", data={}).status_code, 403)

                cfg_get = client.get("/alerts/config")
                self.assertEqual(cfg_get.status_code, 200)
                self.assertIn("Alert Preferences", cfg_get.text)
                self.assertIn("0-Cr Pair Watcher", cfg_get.text)

                # Invalid quiet hours returns inline error without crashing
                bad_save = client.post(
                    "/alerts/config",
                    data={"enabled": "true", "quiet_hours": "99:99-00:00"},
                    headers={"X-CSRF-Token": page_csrf},
                )
                self.assertEqual(bad_save.status_code, 200)
                self.assertIn("SPREAD_ALERT_QUIET_HOURS", bad_save.text)

                # Valid save persists to SQLite & returns OOB #alerts-control
                good_save = client.post(
                    "/alerts/config",
                    data={
                        "enabled": "true",
                        "pair_watcher_enabled": "true",
                        "cat_edges": "true",
                        "cat_safety": "true",
                        "min_edge_pct": "5.0",
                        "ws_max_fair_age_mins": "20",
                        "pair_min_ev_pct": "4.0",
                        "pair_min_volume": "100",
                        "pair_max_spread_cents": "6",
                        "pair_max_lockup_hours": "72",
                        "quiet_hours": "23:00-07:00",
                    },
                    headers={"X-CSRF-Token": page_csrf},
                )
                self.assertEqual(good_save.status_code, 200)
                self.assertIn("Saved!", good_save.text)
                self.assertIn('hx-swap-oob="outerHTML"', good_save.text)
                self.assertTrue(watcher.pair_watcher_controller.enabled)
                self.assertFalse(alerts.alert_manager.category_enabled("pairs"))
                self.assertAlmostEqual(alerts.alert_manager.get_min_edge(), 0.05)

    def test_countdown_formatting_and_config_defaults(self) -> None:
        self.assertEqual(time_utils.format_countdown_hours(None), "")
        self.assertEqual(time_utils.format_countdown_hours(0.0), "Live/Soon")
        self.assertEqual(time_utils.format_countdown_hours(-0.5), "Live/Soon")
        self.assertEqual(time_utils.format_countdown_hours(0.5), "30m")
        self.assertEqual(time_utils.format_countdown_hours(6.3333), "6h 20m")
        self.assertEqual(time_utils.format_countdown_hours(18.2), "18h")
        self.assertEqual(time_utils.format_countdown_hours(52.0), "2d 4h")
        self.assertEqual(time_utils.format_countdown_hours(144.0), "6d")

        ref_now = datetime(2026, 12, 7, 16, 30, tzinfo=UTC)
        db.set_app_setting("display_timezone", "America/New_York")
        future_start = (ref_now + timedelta(hours=6, minutes=20)).isoformat()
        timing = time_utils.resolve_event_timing(future_start, now=ref_now)
        self.assertFalse(timing["is_past"])
        self.assertEqual(timing["countdown"], "6h 20m")
        self.assertIn("Starts in 6h 20m", timing["summary"])
        self.assertIn("EST", timing["summary"])

        past_timing = time_utils.resolve_event_timing(
            (ref_now - timedelta(minutes=15)).isoformat(), now=ref_now
        )
        self.assertTrue(past_timing["is_past"])
        self.assertIn("Starts Live/Soon", past_timing["summary"])

        fb_timing = time_utils.resolve_event_timing(None, fallback_hours=12.0, now=ref_now)
        self.assertFalse(fb_timing["is_past"])
        self.assertEqual(fb_timing["countdown"], "12h")
        self.assertEqual(fb_timing["summary"], "Lockup ~12h")

        defaults = config.load_settings(env={})
        self.assertEqual(defaults.public_url, "")
        self.assertEqual(defaults.alert_pair_max_lockup_hours, 24.0)
        self.assertEqual(defaults.alert_edge_max_lockup_hours, 48.0)
        self.assertEqual(defaults.alert_pair_cooldown_minutes, 360)

        custom = config.load_settings(
            env={
                "SPREAD_PUBLIC_URL": "https://spread.example.com/",
                "SPREAD_ALERT_COOLDOWN_MINUTES": "0",
                "SPREAD_ALERT_PAIR_COOLDOWN_MINUTES": "180",
                "SPREAD_ALERT_EDGE_MAX_LOCKUP_HOURS": "36",
            }
        )
        self.assertEqual(custom.public_url, "https://spread.example.com")
        self.assertEqual(custom.alert_cooldown_minutes, 0)
        self.assertEqual(custom.alert_pair_cooldown_minutes, 180)
        self.assertEqual(custom.alert_edge_max_lockup_hours, 36.0)

        for bad_url in ("ftp://spread.example.com", "spread.example.com", "https://"):
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(ValueError):
                    config.load_settings(env={"SPREAD_PUBLIC_URL": bad_url})

    def test_pair_maker_arb_filtering_game_consolidation_cooldown_and_dismissed(self) -> None:
        captured: list[tuple[str, dict[str, str], bytes]] = []
        client = self._mock_transport(captured)
        now = datetime(2026, 12, 7, 16, 30, tzinfo=UTC)
        db.set_app_setting("display_timezone", "America/New_York")
        alerts.ALERT_PAIR_MAX_LOCKUP_HOURS = 24.0
        alerts.ALERT_PAIR_COOLDOWN_MINUTES = 360
        alerts.PUBLIC_URL = "https://spread.example.com"

        in_6h = (now + timedelta(hours=6, minutes=20)).isoformat()
        in_6d = (now + timedelta(days=6)).isoformat()

        # Illiquid strict maker arb (Vol 13, +1.0%) must be filtered out
        illiquid_maker_arb = SimpleNamespace(
            pair_key="ml_parity:KXNBAGAME-26DEC07ATLPOR-ATL:NO:KXNBAGAME-26DEC07ATLPOR-POR:NO",
            pair_type="ml_parity",
            sport="NBA",
            matchup="Atlanta vs Portland",
            commence_time=in_6h,
            leg1_ticker="KXNBAGAME-26DEC07ATLPOR-ATL",
            leg1_side="NO",
            leg1_label="Atlanta ML",
            leg1_maker_price=0.45,
            leg1_ask=0.46,
            leg2_ticker="KXNBAGAME-26DEC07ATLPOR-POR",
            leg2_side="NO",
            leg2_label="Portland ML",
            leg2_maker_price=0.52,
            leg2_ask=0.53,
            middle_label="Dual-ticker ML parity (NO+NO complementary $1.00 payout)",
            middle_prior_prob=0.0,
            maker_floor_pnl=0.01,
            maker_middle_ev=0.01,
            taker_floor_pnl=-0.01,
            is_strict_taker_arb=False,
            is_strict_maker_arb=True,
            min_volume=13.0,
            max_spread_cents=2.0,
            lockup_hours=6.3,
        )
        # Liquid high-EV strict maker arb alerts cleanly with (fill risk) and no (Prior 0.0%)
        liquid_maker_arb = SimpleNamespace(
            **{
                **illiquid_maker_arb.__dict__,
                "pair_key": "ml_parity:KXNBAGAME-26DEC07LALUTA-LAL:NO:KXNBAGAME-26DEC07LALUTA-UTA:NO",
                "matchup": "Los Angeles L vs Utah",
                "leg1_ticker": "KXNBAGAME-26DEC07LALUTA-LAL",
                "leg2_ticker": "KXNBAGAME-26DEC07LALUTA-UTA",
                "maker_floor_pnl": 0.04,
                "maker_middle_ev": 0.04,
                "min_volume": 250.0,
            }
        )
        # Far-future NFL game (+6d > 24h) is suppressed by default max_lockup=24h
        far_nfl = SimpleNamespace(
            pair_key="spread_condor:KXNFLSPREAD-26DEC13LARSF-SF2:YES:KXNFLSPREAD-26DEC13LARSF-SF4:NO",
            pair_type="spread_condor",
            sport="NFL",
            matchup="Los Angeles R vs San Francisco",
            commence_time=in_6d,
            leg1_ticker="KXNFLSPREAD-26DEC13LARSF-SF2",
            leg1_side="YES",
            leg1_label="San Francisco -2.5",
            leg1_maker_price=0.63,
            leg1_ask=0.64,
            leg2_ticker="KXNFLSPREAD-26DEC13LARSF-SF4",
            leg2_side="NO",
            leg2_label="San Francisco -4.5",
            leg2_maker_price=0.44,
            leg2_ask=0.45,
            middle_label="San Francisco wins by 3–4 (NFL key # window · Historical Margin Prior)",
            middle_prior_prob=0.13,
            maker_floor_pnl=-0.09,
            maker_middle_ev=0.04,
            taker_floor_pnl=-0.11,
            is_strict_taker_arb=False,
            is_strict_maker_arb=False,
            min_volume=1036.0,
            max_spread_cents=1.0,
            lockup_hours=144.0,
            rr_ratio=10.1,
        )

        # Two overlapping pairs on the SAME NBA game -> consolidate to highest EV (4% condor > 3% ladder)
        nba_ladder = SimpleNamespace(
            **{
                **far_nfl.__dict__,
                "pair_key": "spread_ladder_middle:KXNBASPREAD-26DEC07NYKCHA-NYK2:YES:KXNBASPREAD-26DEC07NYKCHA-NYK3:NO",
                "pair_type": "spread_ladder_middle",
                "sport": "NBA",
                "matchup": "New York vs Charlotte",
                "commence_time": in_6h,
                "leg1_ticker": "KXNBASPREAD-26DEC07NYKCHA-NYK2",
                "leg2_ticker": "KXNBASPREAD-26DEC07NYKCHA-NYK3",
                "middle_label": "New York wins by exactly 3 (NBA key margin · Historical Margin Prior)",
                "middle_prior_prob": 0.09,
                "maker_floor_pnl": -0.06,
                "maker_middle_ev": 0.032,
                "lockup_hours": 6.3,
                "rr_ratio": 15.6,
            }
        )
        nba_condor = SimpleNamespace(
            **{
                **nba_ladder.__dict__,
                "pair_key": "spread_condor:KXNBASPREAD-26DEC07NYKCHA-NYK2:YES:KXNBASPREAD-26DEC07NYKCHA-NYK4:NO",
                "pair_type": "spread_condor",
                "leg2_ticker": "KXNBASPREAD-26DEC07NYKCHA-NYK4",
                "middle_label": "New York wins by 3–4 (2-pt Condor · Historical Margin Prior)",
                "middle_prior_prob": 0.13,
                "maker_floor_pnl": -0.09,
                "maker_middle_ev": 0.045,
                "rr_ratio": 10.1,
            }
        )

        sent = alerts.alert_manager.notify_pairs(
            [illiquid_maker_arb, liquid_maker_arb, far_nfl, nba_ladder, nba_condor],
            http_client=client,
            now=now,
        )
        self.assertEqual(sent, 2)

        # Verify liquid_maker_arb formatting & deduplicated Kalshi action
        maker_hdrs = captured[0][1]
        maker_body = captured[0][2].decode("utf-8")
        self.assertIn("in 6h 20m", maker_hdrs["title"])
        self.assertIn("tab=leads", maker_hdrs["click"])
        self.assertIn("lead_mode=pairs", maker_hdrs["click"])
        self.assertIn("Open in Spread", maker_hdrs["actions"])
        self.assertEqual(maker_hdrs["actions"].count("Open on Kalshi"), 1)
        self.assertIn("Starts in 6h 20m", maker_body)
        self.assertIn("(fill risk)", maker_body)
        self.assertNotIn("Prior 0.0%", maker_body)

        # Verify consolidated NBA game alert
        condor_hdrs = captured[1][1]
        condor_body = captured[1][2].decode("utf-8")
        self.assertIn("CONDOR | in 6h 20m", condor_hdrs["title"])
        self.assertEqual(condor_hdrs["tags"], "dart")
        self.assertIn("Floor -$0.09 | EV +$0.04 | R:R 10.1:1 | Vol 1.0k | Spd 1c", condor_body)
        self.assertNotIn("$-0.09", condor_body)
        self.assertNotIn("Historical Margin Prior", condor_body)
        self.assertIn("(Prior 13.0%)", condor_body)
        self.assertIn("+1 other pair on this game in Spread", condor_body)

        # Different strike on same game is blocked by per-game dedup within cooldown (360m)
        self.assertEqual(
            alerts.alert_manager.notify_pairs(
                [nba_ladder], http_client=client, now=now + timedelta(minutes=65)
            ),
            0,
        )
        # Re-sends once pair_cooldown_minutes (360m) elapses
        self.assertEqual(
            alerts.alert_manager.notify_pairs(
                [nba_ladder], http_client=client, now=now + timedelta(minutes=365)
            ),
            1,
        )

        # pair_cooldown_minutes=0 suppresses forever unless EV jumps by >= rearm_delta
        alerts.ALERT_PAIR_COOLDOWN_MINUTES = 0
        later_pair = SimpleNamespace(
            **{
                **nba_ladder.__dict__,
                "pair_key": "spread_ladder_middle:KXNBASPREAD-26DEC08BOSMIA-BOS2:YES:KXNBASPREAD-26DEC08BOSMIA-BOS3:NO",
                "matchup": "Boston vs Miami",
                "commence_time": (now + timedelta(hours=20)).isoformat(),
                "leg1_ticker": "KXNBASPREAD-26DEC08BOSMIA-BOS2",
                "leg2_ticker": "KXNBASPREAD-26DEC08BOSMIA-BOS3",
                "maker_middle_ev": 0.04,
                "lockup_hours": 20.0,
            }
        )
        self.assertEqual(
            alerts.alert_manager.notify_pairs([later_pair], http_client=client, now=now),
            1,
        )
        self.assertEqual(
            alerts.alert_manager.notify_pairs(
                [later_pair], http_client=client, now=now + timedelta(hours=12)
            ),
            0,
        )
        jumped_later = SimpleNamespace(**{**later_pair.__dict__, "maker_middle_ev": 0.065})
        self.assertEqual(
            alerts.alert_manager.notify_pairs(
                [jumped_later], http_client=client, now=now + timedelta(hours=12)
            ),
            1,
        )

        # Dismissed pair is never alerted again (even when fresh and in the future)
        dism_pair = SimpleNamespace(
            **{
                **nba_condor.__dict__,
                "pair_key": "spread_condor:KXNBASPREAD-26DEC08CHICLE-CHI2:YES:KXNBASPREAD-26DEC08CHICLE-CHI4:NO",
                "matchup": "Chicago vs Cleveland",
                "commence_time": (now + timedelta(hours=10)).isoformat(),
                "leg1_ticker": "KXNBASPREAD-26DEC08CHICLE-CHI2",
                "leg2_ticker": "KXNBASPREAD-26DEC08CHICLE-CHI4",
                "maker_total_cost": 1.07,
                "maker_total_fee": 0.02,
                "taker_total_cost": 1.09,
                "taker_total_fee": 0.04,
                "taker_middle_ev": 0.02,
                "lockup_hours": 10.0,
            }
        )
        db.upsert_pair_opportunities([dism_pair])
        db.set_pair_status(dism_pair.pair_key, "dismissed")
        self.assertEqual(
            alerts.alert_manager.notify_pairs([dism_pair], http_client=client, now=now),
            0,
        )

    def test_directional_edges_timing_lockup_dismissed_and_deep_links(self) -> None:
        captured: list[tuple[str, dict[str, str], bytes]] = []
        client = self._mock_transport(captured)
        now = datetime(2026, 12, 7, 16, 30, tzinfo=UTC)
        db.set_app_setting("display_timezone", "America/New_York")
        alerts.PUBLIC_URL = "https://spread.example.com"
        alerts.ALERT_EDGE_MAX_LOCKUP_HOURS = 48.0

        soon_opp = SimpleNamespace(
            sport="NBA",
            market_type="ML",
            matchup="Hawks @ Trail Blazers",
            commence_time=(now + timedelta(hours=5)).isoformat(),
            team="Portland",
            kalshi_ticker="KXNBAGAME-26DEC07ATLPOR-POR",
            side="YES",
            kalshi_ask=0.48,
            fair_prob=0.55,
            net_edge=0.05,
            maker_net_edge=0.07,
            book_source="sharp (pinnacle)",
            volume=420.0,
        )
        far_opp = SimpleNamespace(
            **{
                **soon_opp.__dict__,
                "kalshi_ticker": "KXNFLGAME-26DEC14LARSF-SF",
                "commence_time": (now + timedelta(days=6)).isoformat(),
            }
        )
        past_opp = SimpleNamespace(
            **{
                **soon_opp.__dict__,
                "kalshi_ticker": "KXNBAGAME-26DEC07PAST-BOS",
                "commence_time": (now - timedelta(minutes=10)).isoformat(),
            }
        )
        dismissed_opp = SimpleNamespace(
            **{
                **soon_opp.__dict__,
                "kalshi_ticker": "KXNBAGAME-26DEC07DISM-BOS",
            }
        )
        with db.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO edges (
                    kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, status, updated_at
                ) VALUES (?, 'YES', 'NBA', 'ML', 'A @ B', ?, 'BOS', 0.48, 0.55, 0.02, 0.05, 'pinnacle', 100, 'dismissed', ?)
                """,
                (dismissed_opp.kalshi_ticker, soon_opp.commence_time, now.isoformat()),
            )

        sent = alerts.alert_manager.notify_edges(
            [soon_opp, far_opp, past_opp, dismissed_opp],
            now=now,
            http_client=client,
        )
        self.assertEqual(sent, 1)
        hdrs = captured[0][1]
        body = captured[0][2].decode("utf-8")
        self.assertIn("[NBA ML | in 5h]", hdrs["title"])
        self.assertEqual(
            hdrs["click"],
            "https://spread.example.com/?tab=leads&lead_mode=directional&focus=card-KXNBAGAME-26DEC07ATLPOR-POR-YES",
        )
        self.assertIn("Open in Spread", hdrs["actions"])
        self.assertIn("Open on Kalshi", hdrs["actions"])
        self.assertIn("Starts in 5h", body)
        self.assertIn("Source: sharp (pinnacle) · Vol 420", body)

        # Discord, Telegram, Webhook, and test alert all include click URL cleanly
        alerts.ALERT_PROVIDER = "discord"
        alerts.ALERT_URL = "https://discord.example.com/hook"
        self.assertTrue(alerts.alert_manager.send_test_alert(http_client=client)["sent"])
        self.assertIn(b"[Open in Spread](https://spread.example.com/)", captured[-1][2])

        alerts.ALERT_PROVIDER = "telegram"
        alerts.ALERT_TELEGRAM_TOKEN = "bot"
        alerts.ALERT_TELEGRAM_CHAT_ID = "1"
        self.assertTrue(alerts.alert_manager.send_test_alert(http_client=client)["sent"])
        self.assertIn(b"https://spread.example.com/", captured[-1][2])

        alerts.ALERT_PROVIDER = "webhook"
        alerts.ALERT_URL = "https://hooks.example.com/spread"
        self.assertTrue(alerts.alert_manager.send_test_alert(http_client=client)["sent"])
        wh = json.loads(captured[-1][2].decode("utf-8"))
        self.assertEqual(wh["url"], "https://spread.example.com/")

    def test_deep_link_next_redirect_and_alerts_config_new_fields(self) -> None:
        secret = "s" * 48
        pw_hash = security.hash_password("owner-pass-123")
        env = {
            "SPREAD_AUTH_MODE": "password",
            "SPREAD_SECRET_KEY": secret,
            "SPREAD_ADMIN_PASSWORD_HASH": pw_hash,
            "SPREAD_COOKIE_SECURE": "false",
            "SPREAD_DISABLE_STREAM": "true",
        }
        with patch.dict(os.environ, env, clear=False):
            with TestClient(app, client=("127.0.0.1", 50000), follow_redirects=False) as client:
                # Root still redirects strictly to /login
                r_root = client.get("/")
                self.assertEqual(r_root.status_code, 303)
                self.assertEqual(r_root.headers["location"], "/login")

                # Deep link preserves ?next= across /login
                deep_path = "/?tab=leads&lead_mode=pairs&focus=pair-card-abc"
                r_deep = client.get(deep_path)
                self.assertEqual(r_deep.status_code, 303)
                self.assertIn("/login?next=", r_deep.headers["location"])

                login_resp = client.get(r_deep.headers["location"])
                self.assertEqual(login_resp.status_code, 200)
                csrf = login_resp.text.split('name="csrf_token" value="')[1].split('"')[0]
                next_val = login_resp.text.split('name="next" value="')[1].split('"')[0]
                self.assertIn("focus=pair-card-abc", next_val)

                # Malicious open-redirect targets are sanitized back to "/"
                for bad_next in ("//evil.com", "https://evil.com", "/login", "foo\nbar"):
                    self.assertEqual(security.sanitize_next_path(bad_next), "")
                ok_bad = client.post(
                    "/login",
                    data={
                        "password": "owner-pass-123",
                        "csrf_token": csrf,
                        "next": "https://evil.com/phish",
                    },
                )
                self.assertEqual(ok_bad.status_code, 303)
                self.assertEqual(ok_bad.headers["location"], "/")

                # Valid deep-link redirect succeeds
                client.cookies.clear()
                login_resp2 = client.get(r_deep.headers["location"])
                csrf2 = login_resp2.text.split('name="csrf_token" value="')[1].split('"')[0]
                ok_deep = client.post(
                    "/login",
                    data={
                        "password": "owner-pass-123",
                        "csrf_token": csrf2,
                        "next": deep_path,
                    },
                )
                self.assertEqual(ok_deep.status_code, 303)
                self.assertEqual(ok_deep.headers["location"], deep_path)

                dash = client.get(deep_path)
                self.assertEqual(dash.status_code, 200)
                self.assertIn("focusAlertedCard", dash.text)
                page_csrf = dash.text.split('"X-CSRF-Token": "')[1].split('"')[0]

                # Invalid public_url rejected inline
                bad_cfg = client.post(
                    "/alerts/config",
                    data={"enabled": "true", "public_url": "ftp://bad.local"},
                    headers={"X-CSRF-Token": page_csrf},
                )
                self.assertEqual(bad_cfg.status_code, 200)
                self.assertIn("Spread App URL must be a valid http:// or https:// URL", bad_cfg.text)

                # Save new config fields
                good_cfg = client.post(
                    "/alerts/config",
                    data={
                        "enabled": "true",
                        "public_url": "https://spread.example.com/",
                        "min_edge_pct": "4.0",
                        "cooldown_minutes": "0",
                        "edge_max_lockup_hours": "36",
                        "ws_max_fair_age_mins": "20",
                        "pair_min_ev_pct": "3.5",
                        "pair_min_volume": "100",
                        "pair_max_spread_cents": "5",
                        "pair_max_lockup_hours": "24",
                        "pair_cooldown_minutes": "240",
                    },
                    headers={"X-CSRF-Token": page_csrf},
                )
                self.assertEqual(good_cfg.status_code, 200)
                self.assertIn("Saved!", good_cfg.text)
                self.assertEqual(alerts.alert_manager.get_public_url(), "https://spread.example.com")
                self.assertEqual(alerts.alert_manager.get_cooldown_minutes(), 0)
                self.assertEqual(alerts.alert_manager.get_edge_max_lockup_hours(), 36.0)
                self.assertEqual(alerts.alert_manager.get_pair_cooldown_minutes(), 240)
                self.assertEqual(
                    alerts.alert_manager.build_app_url("/?tab=positions"),
                    "https://spread.example.com/?tab=positions",
                )


if __name__ == "__main__":
    unittest.main()
