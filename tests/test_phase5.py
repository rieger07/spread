import csv
import io
import os
import pathlib
import re
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from spread import alerts, analytics, config, db, kalshi, paper, security, strategy
from spread.app import _sizing_context, app


class Phase5Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.db_path = self.tmp / "test_phase5.db"
        self._orig_db_path = db.DB_PATH
        self._orig_paper_cash = db.PAPER_STARTING_CASH
        self._orig_mode = kalshi.TRADING_MODE
        self._orig_max_order = kalshi.MAX_ORDER_DOLLARS
        self._orig_max_daily = kalshi.MAX_DAILY_SPEND_DOLLARS
        self._orig_min_reserve = kalshi.MIN_CASH_RESERVE_DOLLARS
        self._orig_kelly = kalshi.KELLY_FRACTION
        self._orig_enforce_depth = kalshi.ENFORCE_TAKER_DEPTH
        self._orig_configured = kalshi.kalshi_client.configured
        self._orig_alerts_enabled = alerts.alert_manager.enabled
        self._orig_alert_provider = alerts.ALERT_PROVIDER
        self._orig_alert_url = alerts.ALERT_URL
        self._orig_alert_token = alerts.ALERT_TOKEN
        self._orig_tg_token = alerts.ALERT_TELEGRAM_TOKEN
        self._orig_tg_chat = alerts.ALERT_TELEGRAM_CHAT_ID
        self._orig_alert_min = alerts.ALERT_MIN_EDGE
        self._orig_alert_cooldown = alerts.ALERT_COOLDOWN_MINUTES
        self._orig_alert_rearm = alerts.ALERT_REARM_DELTA

        db.DB_PATH = self.db_path
        db.PAPER_STARTING_CASH = Decimal("100.00")
        db.init_db()
        kalshi.TRADING_MODE = "paper"
        kalshi.MAX_ORDER_DOLLARS = Decimal("5.00")
        kalshi.MAX_DAILY_SPEND_DOLLARS = Decimal("15.00")
        kalshi.MIN_CASH_RESERVE_DOLLARS = Decimal("10.00")
        kalshi.KELLY_FRACTION = 0.25
        kalshi.ENFORCE_TAKER_DEPTH = False
        alerts.ALERT_TOKEN = ""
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
        kalshi.KELLY_FRACTION = self._orig_kelly
        kalshi.ENFORCE_TAKER_DEPTH = self._orig_enforce_depth
        kalshi.kalshi_client.configured = self._orig_configured
        kalshi.kalshi_client._orderbook_cache.clear()
        alerts.alert_manager.enabled = self._orig_alerts_enabled
        alerts.ALERT_PROVIDER = self._orig_alert_provider
        alerts.ALERT_URL = self._orig_alert_url
        alerts.ALERT_TOKEN = self._orig_alert_token
        alerts.ALERT_TELEGRAM_TOKEN = self._orig_tg_token
        alerts.ALERT_TELEGRAM_CHAT_ID = self._orig_tg_chat
        alerts.ALERT_MIN_EDGE = self._orig_alert_min
        alerts.ALERT_COOLDOWN_MINUTES = self._orig_alert_cooldown
        alerts.ALERT_REARM_DELTA = self._orig_alert_rearm
        security.login_rate_limiter._attempts.clear()
        self.tmpdir.cleanup()

    def test_phase5_config_validation_and_warnings(self) -> None:
        s = config.load_settings(
            env={
                "SPREAD_ALERTS_ENABLED": "true",
                "SPREAD_ALERT_PROVIDER": "ntfy",
                "SPREAD_ALERT_URL": "https://ntfy.sh/test-topic/",
                "SPREAD_ALERT_TOKEN": "  tk_example_123  ",
                "SPREAD_KELLY_FRACTION": "0.5",
                "SPREAD_ENFORCE_TAKER_DEPTH": "true",
            }
        )
        self.assertTrue(s.alerts_enabled)
        self.assertEqual(s.alert_provider, "ntfy")
        self.assertEqual(s.alert_url, "https://ntfy.sh/test-topic")
        self.assertEqual(s.alert_token, "tk_example_123")
        self.assertEqual(s.kelly_fraction, 0.5)
        self.assertTrue(s.enforce_taker_depth)

        # Enabled without provider/URL warns cleanly without crashing
        s_warn = config.load_settings(
            env={"SPREAD_ALERTS_ENABLED": "true", "SPREAD_ALERT_PROVIDER": "discord"}
        )
        warnings = s_warn.validate_startup()
        self.assertTrue(any("SPREAD_ALERT_URL" in w for w in warnings))

        for bad in (
            {"SPREAD_ALERT_PROVIDER": "sms"},
            {"SPREAD_ALERT_URL": "ftp://bad.host"},
            {"SPREAD_KELLY_FRACTION": "0"},
            {"SPREAD_KELLY_FRACTION": "1.5"},
            {"SPREAD_ALERT_COOLDOWN_MINUTES": "0"},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    config.load_settings(env=bad)

    def test_alert_providers_dedup_cooldown_rearm_and_fail_open(self) -> None:
        captured: list[tuple[str, dict, bytes]] = []

        def _handler(req: httpx.Request) -> httpx.Response:
            captured.append((str(req.url), dict(req.headers), req.content))
            return httpx.Response(200, json={"ok": True})

        client = httpx.Client(transport=httpx.MockTransport(_handler))

        alerts.alert_manager.enabled = True
        alerts.ALERT_PROVIDER = "ntfy"
        alerts.ALERT_URL = "https://ntfy.sh/spread-alerts"
        alerts.ALERT_MIN_EDGE = 0.035
        alerts.ALERT_COOLDOWN_MINUTES = 60
        alerts.ALERT_REARM_DELTA = 0.02

        opp_low = SimpleNamespace(
            sport="NBA",
            market_type="ML",
            matchup="LAL @ BOS",
            team="Boston Celtics",
            kalshi_ticker="KXNBAGAME-TEST-BOS",
            side="YES",
            kalshi_ask=0.50,
            fair_prob=0.525,
            net_edge=0.02,
        )
        opp_hi = SimpleNamespace(
            sport="NBA",
            market_type="ML",
            matchup="LAL @ BOS",
            team="Boston Celtics",
            kalshi_ticker="KXNBAGAME-TEST-BOS",
            side="YES",
            kalshi_ask=0.50,
            fair_prob=0.56,
            net_edge=0.045,
        )
        # Edge below ALERT_MIN_EDGE is skipped
        self.assertEqual(alerts.alert_manager.notify_edges([opp_low], http_client=client), 0)
        # Edge above threshold sends once
        self.assertEqual(alerts.alert_manager.notify_edges([opp_hi], http_client=client), 1)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0][0], "https://ntfy.sh/spread-alerts")

        # Repeat with slight edge move (+0.005 < 0.02 rearm) is suppressed
        opp_small_bump = SimpleNamespace(**{**opp_hi.__dict__, "net_edge": 0.050})
        self.assertEqual(alerts.alert_manager.notify_edges([opp_small_bump], http_client=client), 0)

        # Significant jump (+0.025 >= 0.02 rearm) re-arms immediately
        opp_big_jump = SimpleNamespace(**{**opp_hi.__dict__, "net_edge": 0.070})
        self.assertEqual(alerts.alert_manager.notify_edges([opp_big_jump], http_client=client), 1)
        self.assertEqual(len(captured), 2)

        # Test Discord, Telegram, and generic Webhook formatting + one-shot fill/settlement/quota
        alerts.ALERT_PROVIDER = "discord"
        alerts.ALERT_URL = "https://discord.com/api/webhooks/1/abc"
        self.assertTrue(
            alerts.alert_manager.notify_fill(
                "paper", "PAPER-1", "KXNBAGAME-TEST-BOS", "YES", "0.50", 4, http_client=client
            )
        )
        self.assertFalse(
            alerts.alert_manager.notify_fill(
                "paper", "PAPER-1", "KXNBAGAME-TEST-BOS", "YES", "0.50", 4, http_client=client
            )
        )
        self.assertIn(b"**[PAPER] Order Filled", captured[-1][2])

        alerts.ALERT_PROVIDER = "telegram"
        alerts.ALERT_TELEGRAM_TOKEN = "bot123"
        alerts.ALERT_TELEGRAM_CHAT_ID = "999"
        self.assertTrue(
            alerts.alert_manager.notify_settlement(
                "paper", "PAPER-1", "KXNBAGAME-TEST-BOS", "YES", "yes", "+2.00", http_client=client
            )
        )
        self.assertIn("api.telegram.org/botbot123/sendMessage", captured[-1][0])

        alerts.ALERT_PROVIDER = "webhook"
        alerts.ALERT_URL = "https://hooks.example.com/spread"
        sent_q = alerts.alert_manager.notify_quota_status(
            {"daily_used": 14, "daily_cap": 16, "remaining": 80},
            monthly_budget=500,
            http_client=client,
        )
        self.assertEqual(sent_q, 2)  # both daily (>=80%) and monthly (>=80%)
        self.assertEqual(
            alerts.alert_manager.notify_quota_status(
                {"daily_used": 15, "daily_cap": 16, "remaining": 75},
                monthly_budget=500,
                http_client=client,
            ),
            0,
        )

        # Fail-open HTTP failure returns sent=False cleanly without raising
        def _boom(_req: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("network down")

        bad_client = httpx.Client(transport=httpx.MockTransport(_boom))
        res = alerts.alert_manager.send_test_alert(http_client=bad_client)
        self.assertFalse(res["sent"])
        self.assertIn("network down", res["reason"])

    def test_alert_token_auth_headers_and_no_secret_leak(self) -> None:
        captured: list[dict[str, str]] = []

        def _ok_handler(req: httpx.Request) -> httpx.Response:
            captured.append(dict(req.headers))
            return httpx.Response(200, json={"ok": True})

        ok_client = httpx.Client(transport=httpx.MockTransport(_ok_handler))

        alerts.alert_manager.enabled = True
        alerts.ALERT_PROVIDER = "ntfy"
        alerts.ALERT_URL = "https://ntfy.ironcladsystems.dev/spread"
        alerts.ALERT_TOKEN = ""

        res_no_token = alerts.alert_manager.send_test_alert(http_client=ok_client)
        self.assertTrue(res_no_token["sent"])
        self.assertNotIn("authorization", captured[-1])

        alerts.ALERT_TOKEN = "tk_secret_abc"
        res_bearer = alerts.alert_manager.send_test_alert(http_client=ok_client)
        self.assertTrue(res_bearer["sent"])
        self.assertEqual(captured[-1].get("authorization"), "Bearer tk_secret_abc")
        self.assertNotIn("tk_secret_abc", str(alerts.alert_manager.status()))

        alerts.ALERT_PROVIDER = "webhook"
        alerts.ALERT_URL = "https://hooks.example.com/spread"
        alerts.ALERT_TOKEN = "Basic dXNlcjpwYXNz"
        res_basic = alerts.alert_manager.send_test_alert(http_client=ok_client)
        self.assertTrue(res_basic["sent"])
        self.assertEqual(captured[-1].get("authorization"), "Basic dXNlcjpwYXNz")

        alerts.ALERT_PROVIDER = "ntfy"
        alerts.ALERT_URL = "https://ntfy.ironcladsystems.dev/spread"
        alerts.ALERT_TOKEN = "tk_secret_abc"

        def _forbidden_handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(403, request=req, text="forbidden")

        forbidden_client = httpx.Client(transport=httpx.MockTransport(_forbidden_handler))
        res_err = alerts.alert_manager.send_test_alert(http_client=forbidden_client)
        self.assertFalse(res_err["sent"])
        self.assertNotIn("tk_secret_abc", alerts.alert_manager.last_error)

    def test_kelly_sizing_and_orderbook_depth_guard(self) -> None:
        # 58% fair @ $0.50 maker (0 fee): full Kelly = 0.08/0.50 = 16%, quarter Kelly = 4%
        # On $100 bankroll => $4.00 => 8 contracts @ $0.50, expected EV = 8*(0.58-0.50) = +$0.64
        m_size = strategy.compute_kelly_sizing(
            fair_prob=0.58,
            price=Decimal("0.50"),
            bankroll=Decimal("100.00"),
            fee_coeff=0.0,
            kelly_fraction=0.25,
            max_order=Decimal("5.00"),
        )
        self.assertEqual(m_size["contracts"], 8)
        self.assertEqual(m_size["stake_dollars"], Decimal("4.00"))
        self.assertEqual(m_size["expected_ev_dollars"], Decimal("0.64"))
        self.assertIsNone(m_size["capped_by"])

        # Daily cap clamping: $1.50 left caps 8x -> 3x ($1.50)
        capped = strategy.compute_kelly_sizing(
            fair_prob=0.58,
            price=Decimal("0.50"),
            bankroll=Decimal("100.00"),
            fee_coeff=0.0,
            kelly_fraction=0.25,
            max_order=Decimal("5.00"),
            remaining_daily=Decimal("1.50"),
        )
        self.assertEqual(capped["contracts"], 3)
        self.assertEqual(capped["capped_by"], "daily_cap")

        # Negative net edge returns 0 stake cleanly
        no_edge = strategy.compute_kelly_sizing(
            fair_prob=0.51,
            price=Decimal("0.50"),
            bankroll=Decimal("100.00"),
            fee_coeff=0.07,
            kelly_fraction=0.25,
        )
        self.assertEqual(no_edge["contracts"], 0)
        self.assertEqual(no_edge["stake_dollars"], Decimal("0.00"))

        # Orderbook normalization: Kalshi NO bids @ [40c x 4, 38c x 10] => YES asks @ [60c x 4, 62c x 10]
        def _book_handler(req: httpx.Request) -> httpx.Response:
            if req.url.path.endswith("/orderbook"):
                return httpx.Response(
                    200,
                    json={
                        "orderbook": {
                            "yes": [[57, 12], [56, 20]],
                            "no": [[40, 4], [38, 10]],
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "market": {
                        "ticker": "KXNBAGAME-BOOK-T",
                        "yes_bid_dollars": "0.57",
                        "yes_ask_dollars": "0.60",
                        "title": "Test Market",
                    }
                },
            )

        orig_http = kalshi.kalshi_client.http
        kalshi.kalshi_client.http = httpx.Client(transport=httpx.MockTransport(_book_handler))
        kalshi.kalshi_client.configured = False
        try:
            depth = kalshi.kalshi_client.get_orderbook_depth("KXNBAGAME-BOOK-T", levels=3)
            self.assertEqual(depth["yes_asks"][0]["price_cents"], 60)
            self.assertEqual(depth["yes_asks"][0]["contracts"], 4)
            self.assertEqual(depth["no_asks"][0]["price_cents"], 43)
            self.assertEqual(depth["no_asks"][0]["contracts"], 12)
            self.assertEqual(depth["top_yes_ask_contracts"], 4)

            future = (datetime.now(UTC) + timedelta(hours=3)).isoformat()
            now = datetime.now(UTC).isoformat()
            with db.get_conn() as conn:
                conn.execute(
                    """
                    INSERT INTO edges (
                        kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                        kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, status, updated_at
                    ) VALUES ('KXNBAGAME-BOOK-T', 'YES', 'NBA', 'ML', 'LAL @ BOS', ?, 'Boston Celtics', 0.60, 0.75, 0.02, 0.13, 'pinnacle', 100, 'open', ?)
                    """,
                    (future, now),
                )

            # Opt-in depth guard blocks 8-contract taker when only 4 contracts sit at <= 60c
            kalshi.ENFORCE_TAKER_DEPTH = True
            blocked = kalshi.kalshi_client.place_guarded_order(
                ticker="KXNBAGAME-BOOK-T",
                max_cost=Decimal("5.00"),
                strategy_name="taker_3pct",
                side="YES",
            )
            self.assertFalse(blocked["ok"])
            self.assertIn("Insufficient YES ask depth", blocked["error"])

            # Maker post-only order still succeeds even when ENFORCE_TAKER_DEPTH=True
            allowed = kalshi.kalshi_client.place_guarded_order(
                ticker="KXNBAGAME-BOOK-T",
                max_cost=Decimal("5.00"),
                strategy_name="maker_1c_2pct",
                side="YES",
            )
            self.assertTrue(allowed["ok"])
        finally:
            kalshi.kalshi_client.http = orig_http

    def test_pregame_clv_capture_prod_settlement_and_analytics_csv(self) -> None:
        now = datetime.now(UTC)
        in_window = (now + timedelta(minutes=8)).isoformat()
        far_future = (now + timedelta(hours=4)).isoformat()

        # Seed edge metadata so record_paper_order / record_order auto-enrich sport/market_type/commence_time
        with db.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO edges (
                    kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, status, updated_at
                ) VALUES ('KX-PRE-GAME', 'YES', 'NBA', 'ML', 'NYK @ BOS', ?, 'Boston Celtics', 0.50, 0.60, 0.02, 0.08, 'pinnacle', 100, 'open', ?)
                """,
                (in_window, now.isoformat()),
            )
            conn.execute(
                """
                INSERT INTO edges (
                    kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, status, updated_at
                ) VALUES ('=FORMULA-HACK', 'NO', 'NHL', 'SPREAD', '+BAD @ TEAM', ?, 'NYR', 0.45, 0.55, 0.02, 0.08, 'pinnacle', 100, 'open', ?)
                """,
                (far_future, now.isoformat()),
            )

        p1 = db.record_paper_order(
            ticker="KX-PRE-GAME",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="yes",
            price="0.50",
            contracts=10,
            cost="5.00",
            fair_prob=0.60,
            status="filled",
            fee_dollars="0.00",
        )
        db.record_paper_order(
            ticker="=FORMULA-HACK",
            strategy="taker_3pct",
            order_style="taker",
            side="no",
            price="0.45",
            contracts=10,
            cost="4.50",
            fair_prob=0.55,
            status="filled",
            fee_dollars="0.18",
        )

        # Capture true pre-game closing line for KX-PRE-GAME (mid = 0.56 => +6.0% CLV!)
        captured_n = analytics.capture_pregame_closing_lines(
            "paper",
            now=now,
            batch_fetcher=lambda _t: {
                "KX-PRE-GAME": {
                    "ticker": "KX-PRE-GAME",
                    "status": "active",
                    "yes_bid_dollars": "0.55",
                    "yes_ask_dollars": "0.57",
                }
            },
        )
        self.assertEqual(captured_n, 1)

        # Settle KX-PRE-GAME with post-game last_price=0.99; pre-game closing_price (0.56) MUST stay intact!
        res = paper.settle_paper_markets(
            batch_fetcher=lambda _t: {
                "KX-PRE-GAME": {
                    "ticker": "KX-PRE-GAME",
                    "status": "finalized",
                    "result": "yes",
                    "last_price_dollars": "0.99",
                },
                "=FORMULA-HACK": {
                    "ticker": "=FORMULA-HACK",
                    "status": "finalized",
                    "result": "yes",
                    "last_price_dollars": "0.99",
                },
            }
        )
        self.assertEqual(res["settled"], 2)
        r1 = db.get_paper_order(p1)
        self.assertAlmostEqual(float(r1["closing_price"]), 0.56, places=4)
        self.assertIsNotNone(r1["closing_captured_at"])

        # Prod order lifecycle + pregame CLV + settlement sync
        db.record_order(
            ticker="KX-PRE-GAME",
            env="prod",
            side="yes",
            price="0.50",
            contracts=10,
            cost="5.00",
            fair_prob=0.60,
            order_id="KALSHI-ORD-1",
            strategy="taker_3pct",
            order_style="taker",
            fee_dollars="0.18",
        )
        self.assertEqual(
            analytics.capture_pregame_closing_lines(
                "prod",
                now=now,
                batch_fetcher=lambda _t: {
                    "KX-PRE-GAME": {
                        "ticker": "KX-PRE-GAME",
                        "status": "active",
                        "yes_bid_dollars": "0.54",
                        "yes_ask_dollars": "0.56",
                    }
                },
            ),
            1,
        )
        prod_sync = analytics.sync_prod_settlements(
            batch_fetcher=lambda _t: {
                "KX-PRE-GAME": {
                    "ticker": "KX-PRE-GAME",
                    "status": "finalized",
                    "result": "yes",
                    "last_price_dollars": "0.99",
                }
            }
        )
        self.assertEqual(prod_sync["settled"], 1)
        prod_perf = db.get_performance_analytics("prod")
        self.assertEqual(prod_perf["wins"], 1)
        self.assertEqual(prod_perf["realized_pnl"], "+4.82")  # 10 - 5.00 - 0.18
        self.assertAlmostEqual(prod_perf["avg_clv_pct"], 5.0, places=1)

        # Paper analytics + SVG + CSV formula neutralization
        perf = db.get_performance_analytics("paper")
        self.assertEqual(perf["total_trades"], 2)
        self.assertEqual(perf["wins"], 1)
        self.assertEqual(perf["losses"], 1)
        self.assertEqual(perf["realized_pnl"], "+0.32")  # +5.00 + (-4.68)
        svg = analytics.render_equity_svg(perf["equity_curve"])
        self.assertIn("<svg", svg)
        self.assertIn("<polyline", svg)

        trades = db.get_trade_history("paper")
        csv_text = analytics.format_history_csv(trades)
        parsed = list(csv.reader(io.StringIO(csv_text)))
        tickers = [row[7] for row in parsed[1:]]
        self.assertIn("'=FORMULA-HACK", tickers)

    def test_http_alerts_book_depth_history_and_css_completeness(self) -> None:
        secret = "test-secret-key-with-plenty-of-entropy-123456"
        pw_hash = security.hash_password("owner-password")
        future = (datetime.now(UTC) + timedelta(hours=4)).isoformat()
        now = datetime.now(UTC).isoformat()

        with db.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO edges (
                    kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, status, updated_at
                ) VALUES ('KX-HTTP-EDGE', 'YES', 'NBA', 'ML', 'LAL @ BOS', ?, 'Boston Celtics', 0.50, 0.60, 0.02, 0.08, 'pinnacle', 100, 'open', ?)
                """,
                (future, now),
            )
        pid = db.record_paper_order(
            ticker="KX-HTTP-EDGE",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="yes",
            price="0.50",
            contracts=8,
            cost="4.00",
            fair_prob=0.60,
            status="filled",
        )
        db.settle_paper_order(pid, pnl_dollars="+4.00", result="yes", closing_price=0.55)

        alerts.alert_manager.enabled = False
        alerts.ALERT_PROVIDER = "webhook"
        alerts.ALERT_URL = "https://hooks.example.com/test"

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

                # Dashboard renders Kelly sizing + History tab + Alerts pill
                dash = client.get("/")
                self.assertEqual(dash.status_code, 200)
                self.assertIn("Kelly Size", dash.text)
                self.assertIn("Book Depth", dash.text)
                self.assertIn("tab-btn-history", dash.text)
                self.assertIn("alerts-toggle-btn", dash.text)
                self.assertEqual(dash.text.count("function updateEdgeCard("), 1)

                # Toggle alerts & send test alert (mocked outbound)
                tog = client.post("/alerts/toggle", headers=hdr)
                self.assertEqual(tog.status_code, 200)
                self.assertIn("Alerts: ON", tog.text)

                with patch.object(
                    alerts.alert_manager,
                    "send_test_alert",
                    return_value={"sent": True, "provider": "webhook"},
                ):
                    tst = client.post("/alerts/test", headers=hdr)
                    self.assertEqual(tst.status_code, 200)
                    self.assertIn("Sent!", tst.text)

                # On-demand orderbook depth partial
                with patch.object(
                    kalshi.kalshi_client,
                    "get_orderbook_depth",
                    return_value={
                        "ticker": "KX-HTTP-EDGE",
                        "yes_bids": [{"price": "0.49", "price_cents": 49, "contracts": 10, "dollars": "4.90"}],
                        "yes_asks": [{"price": "0.50", "price_cents": 50, "contracts": 7, "dollars": "3.50"}],
                        "no_bids": [],
                        "no_asks": [],
                        "top_yes_ask_contracts": 7,
                        "top_no_ask_contracts": 0,
                        "yes_ask_depth_dollars": "3.50",
                        "no_ask_depth_dollars": "0.00",
                    },
                ):
                    book_resp = client.get("/edges/KX-HTTP-EDGE/book?side=YES")
                    self.assertEqual(book_resp.status_code, 200)
                    self.assertIn("Top Ask Qty:", book_resp.text)
                    self.assertIn("50¢", book_resp.text)

                # History view, sync, and CSV export
                hist_resp = client.get("/views/history")
                self.assertEqual(hist_resp.status_code, 200)
                self.assertIn("Cumulative Realized", hist_resp.text)
                self.assertIn("<svg", hist_resp.text)
                self.assertIn("KX-HTTP-EDGE", hist_resp.text)

                with patch.object(
                    paper,
                    "settle_paper_markets",
                    return_value={"checked": 0, "filled": 0, "settled": 0, "canceled": 0},
                ):
                    sync_resp = client.post("/history/sync", headers=hdr)
                    self.assertEqual(sync_resp.status_code, 200)
                    self.assertIn("Synced 0 market(s)", sync_resp.text)

                csv_resp = client.get("/history/export.csv")
                self.assertEqual(csv_resp.status_code, 200)
                self.assertIn("text/csv", csv_resp.headers["content-type"])
                self.assertIn("KX-HTTP-EDGE", csv_resp.text)

        # Verify every utility class used in templates is styled in static/app.css
        root = pathlib.Path(__file__).resolve().parent.parent
        css = (root / "src" / "spread" / "static" / "app.css").read_text(encoding="utf-8")
        tpl_classes: set[str] = set()
        for p in (root / "src" / "spread" / "templates").rglob("*.html"):
            txt = p.read_text(encoding="utf-8")
            for m in re.finditer(r'class="([^"]+)"', txt):
                chunk = re.sub(r"\{\{.*?\}\}", " ", m.group(1))
                for tok in chunk.split():
                    tpl_classes.add(tok)
        missing = []
        for c in sorted(tpl_classes):
            esc = (
                c.replace("/", r"\/")
                .replace(":", r"\:")
                .replace("[", r"\[")
                .replace("]", r"\]")
                .replace(".", r"\.")
            )
            if f".{esc}" not in css and c not in ("dark",):
                missing.append(c)
        self.assertEqual(missing, [])
        for cls_name in (
            ".val-flash-up",
            ".val-flash-down",
            ".val-flash-neutral",
            ".card-flash-up",
            ".card-flash-down",
            ".card-flash-neutral",
            "@keyframes val-flash-up",
            "@keyframes card-flash-up",
        ):
            self.assertIn(cls_name, css)

    def test_github_actions_workflows_present_and_consistent(self) -> None:
        root = pathlib.Path(__file__).resolve().parent.parent
        rel_cfg = (root / ".github" / "release.yml").read_text(encoding="utf-8")
        self.assertIn("categories:", rel_cfg)

        ci_yml = (root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("ruff check", ci_yml)
        self.assertIn("pytest", ci_yml)
        self.assertIn("docker/build-push-action", ci_yml)

        rel_yml = (root / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        self.assertIn("workflow_call:", rel_yml)
        self.assertIn("ghcr.io", rel_yml)
        self.assertIn("uv build", rel_yml)
        self.assertIn("gh release create", rel_yml)

        bump_yml = (root / ".github" / "workflows" / "bump.yml").read_text(encoding="utf-8")
        self.assertIn("workflow_dispatch:", bump_yml)
        self.assertIn("uv lock", bump_yml)
        self.assertIn("./.github/workflows/release.yml", bump_yml)

        dep_yml = (root / ".github" / "dependabot.yml").read_text(encoding="utf-8")
        for eco in ('"uv"', '"github-actions"', '"docker"', '"docker-compose"'):
            self.assertIn(eco, dep_yml)

    def test_sports_maker_fee_bankroll_total_and_pass_reasons(self) -> None:
        self.assertEqual(strategy.STRATEGIES["maker_1c_2pct"].maker_fee_rate, 0.0175)
        self.assertEqual(
            strategy.exact_kalshi_fee_dollars(Decimal("0.49"), 10, 0.0175),
            Decimal("0.05"),
        )
        self.assertEqual(
            strategy.exact_kalshi_fee_dollars(Decimal("0.28"), 1, 0.0175),
            Decimal("0.01"),
        )

        # Below 1 contract explains raw stake vs contract price
        small = strategy.compute_kelly_sizing(
            fair_prob=0.312,
            price=Decimal("0.28"),
            bankroll=Decimal("22.16"),
            fee_coeff=0.0175,
            kelly_fraction=0.25,
            max_order=Decimal("5.00"),
        )
        self.assertEqual(small["contracts"], 0)
        self.assertEqual(small["capped_by"], "below_min_contract")
        self.assertEqual(small["raw_stake_dollars"], Decimal("0.22"))
        self.assertEqual(strategy.format_kelly_label(small, Decimal("0.28")), "Pass ($0.22 < 28¢)")

        # Negative net edge -> Pass (no edge)
        no_edge = strategy.compute_kelly_sizing(
            fair_prob=0.48,
            price=Decimal("0.49"),
            bankroll=Decimal("50.00"),
            fee_coeff=0.0175,
            kelly_fraction=0.25,
        )
        self.assertEqual(no_edge["capped_by"], "no_edge")
        self.assertEqual(strategy.format_kelly_label(no_edge, Decimal("0.49")), "Pass (no edge)")

        # Exact 1-contract ceil fee exceeds edge -> Pass (fee > edge)
        fee_blocks = strategy.compute_kelly_sizing(
            fair_prob=0.508,
            price=Decimal("0.50"),
            bankroll=Decimal("400.00"),
            fee_coeff=0.0175,
            kelly_fraction=0.25,
            max_order=Decimal("5.00"),
        )
        self.assertEqual(fee_blocks["contracts"], 0)
        self.assertEqual(fee_blocks["capped_by"], "fee_exceeds_edge")
        self.assertEqual(
            strategy.format_kelly_label(fee_blocks, Decimal("0.50")),
            "Pass (fee > edge)",
        )

        # Cash reserve / daily cap pass reasons
        reserve_cap = strategy.compute_kelly_sizing(
            fair_prob=0.60,
            price=Decimal("0.50"),
            bankroll=Decimal("50.00"),
            fee_coeff=0.0175,
            kelly_fraction=0.25,
            deployable_cash=Decimal("0.10"),
        )
        self.assertEqual(reserve_cap["capped_by"], "cash_reserve")
        self.assertEqual(
            strategy.format_kelly_label(reserve_cap, Decimal("0.50")),
            "Pass (cash reserve)",
        )
        daily_cap = strategy.compute_kelly_sizing(
            fair_prob=0.60,
            price=Decimal("0.50"),
            bankroll=Decimal("50.00"),
            fee_coeff=0.0175,
            kelly_fraction=0.25,
            remaining_daily=Decimal("0.10"),
        )
        self.assertEqual(daily_cap["capped_by"], "daily_cap")
        self.assertEqual(
            strategy.format_kelly_label(daily_cap, Decimal("0.50")),
            "Pass (daily cap)",
        )

        # _sizing_context() sums cash + portfolio for bankroll
        with (
            patch.object(
                kalshi.kalshi_client,
                "get_balance",
                return_value={"cash": "21.16", "portfolio": "15.00", "configured": "true"},
            ),
            patch.object(
                kalshi.kalshi_client,
                "get_daily_spend_status",
                return_value=(Decimal("0.00"), True),
            ),
        ):
            ctx = _sizing_context()
        self.assertEqual(ctx["bankroll"], Decimal("36.16"))
        self.assertEqual(ctx["deployable_cash"], Decimal("11.16"))

        # Live dashboard renders exact pass reason (0.25 Kelly) and sub-50c 1-contract stake (0.50 Kelly)
        future = (datetime.now(UTC) + timedelta(hours=5)).isoformat()
        now = datetime.now(UTC).isoformat()
        with db.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO edges (
                    kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, status, updated_at
                ) VALUES ('KX-KELLY-SUB50', 'YES', 'NHL', 'ML', 'CHI @ STL', ?, 'Chicago Blackhawks', 0.29, 0.312, 0.015, 0.007, 'sharp (2 books)', 100, 'open', ?)
                """,
                (future, now),
            )
        db.PAPER_STARTING_CASH = Decimal("22.16")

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
                kalshi.KELLY_FRACTION = 0.25
                dash_q = client.get("/")
                self.assertEqual(dash_q.status_code, 200)
                self.assertIn("Pass ($0.22 &lt; 28¢)", dash_q.text)

                kalshi.KELLY_FRACTION = 0.50
                dash_h = client.get("/")
                self.assertEqual(dash_h.status_code, 200)
                self.assertIn("$0.28", dash_h.text)
                self.assertIn('min="0.01"', dash_h.text)
                self.assertIn('value="0.28"', dash_h.text)

        # Execution guardrail enforces 0.0175 sports maker fee on 1-contract order
        db.PAPER_STARTING_CASH = Decimal("100.00")
        with db.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO edges (
                    kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, status, updated_at
                ) VALUES ('KX-MAKER-GUARD', 'YES', 'NBA', 'ML', 'PHI @ ATL', ?, 'Philadelphia 76ers', 0.50, 0.512, 0.018, -0.006, 'sharp', 100, 'open', ?)
                """,
                (future, now),
            )
        with patch.object(
            kalshi.kalshi_client,
            "get_live_market_quote",
            return_value={
                "bid": 0.48,
                "ask": 0.50,
                "no_bid": 0.50,
                "no_ask": 0.52,
                "title": "PHI @ ATL",
                "subtitle": "Philadelphia",
            },
        ):
            guard_res = kalshi.kalshi_client.place_guarded_order(
                ticker="KX-MAKER-GUARD",
                max_cost=Decimal("0.50"),
                strategy_name="maker_1c_2pct",
                side="YES",
            )
        self.assertFalse(guard_res["ok"])
        self.assertIn("below", guard_res["error"])
