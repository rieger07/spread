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

from spread import alerts, analytics, config, db, kalshi, paper, scanner, security, strategy
from spread.app import _format_edges, _sizing_context, app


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
        self._orig_allow_frac_k = kalshi.ALLOW_FRACTIONAL_CONTRACTS
        self._orig_subcent_k = kalshi.SUBCENT_FEES
        self._orig_allow_frac_s = scanner.ALLOW_FRACTIONAL_CONTRACTS
        self._orig_subcent_s = scanner.SUBCENT_FEES
        self._orig_max_order_s = scanner.MAX_ORDER_DOLLARS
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
        kalshi.ALLOW_FRACTIONAL_CONTRACTS = True
        kalshi.SUBCENT_FEES = True
        scanner.ALLOW_FRACTIONAL_CONTRACTS = True
        scanner.SUBCENT_FEES = True
        scanner.MAX_ORDER_DOLLARS = Decimal("5.00")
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
        kalshi.ALLOW_FRACTIONAL_CONTRACTS = self._orig_allow_frac_k
        kalshi.SUBCENT_FEES = self._orig_subcent_k
        scanner.ALLOW_FRACTIONAL_CONTRACTS = self._orig_allow_frac_s
        scanner.SUBCENT_FEES = self._orig_subcent_s
        scanner.MAX_ORDER_DOLLARS = self._orig_max_order_s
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
            {"SPREAD_ALERT_COOLDOWN_MINUTES": "-1"},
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
                self.assertIn("Model Calibration", hist_resp.text)
                self.assertIn("By Lead Source", hist_resp.text)
                self.assertIn("Boston Celtics", hist_resp.text)
                self.assertIn("pinnacle", hist_resp.text)
                self.assertIn("<svg", hist_resp.text)
                self.assertIn("KX-HTTP-EDGE", hist_resp.text)
                self.assertIn("KX-HTTP-EDGE ↗", hist_resp.text)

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

    def test_history_provenance_backfill_amend_prod_sync_and_csv(self) -> None:
        # 1. Exact contributing bookmaker keys in _format_book_source & fetch_sportsbook_fair_probs
        self.assertEqual(scanner._format_book_source("sharp", []), "sharp")
        self.assertEqual(
            scanner._format_book_source("sharp", ["pinnacle", "lowvig", "pinnacle"]),
            "sharp (lowvig, pinnacle)",
        )
        self.assertEqual(
            scanner._format_book_source("consensus", ["fanduel", "draftkings", "betmgm", "caesars"]),
            "consensus (4: betmgm, caesars, draftkings, +1)",
        )

        future = (datetime.now(UTC) + timedelta(hours=6)).isoformat()
        now = datetime.now(UTC).isoformat()

        class DummyOddsResp:
            status_code = 200
            headers: dict[str, str] = {}

            def raise_for_status(self) -> None:
                return None

            def json(self) -> list[dict]:
                return [
                    {
                        "commence_time": future,
                        "home_team": "St Louis Blues",
                        "away_team": "Chicago Blackhawks",
                        "bookmakers": [
                            {
                                "key": "pinnacle",
                                "markets": [
                                    {
                                        "key": "h2h",
                                        "outcomes": [
                                            {"name": "St Louis Blues", "price": 1.65},
                                            {"name": "Chicago Blackhawks", "price": 2.35},
                                        ],
                                    }
                                ],
                            },
                            {
                                "key": "lowvig",
                                "markets": [
                                    {
                                        "key": "h2h",
                                        "outcomes": [
                                            {"name": "St Louis Blues", "price": 1.67},
                                            {"name": "Chicago Blackhawks", "price": 2.30},
                                        ],
                                    }
                                ],
                            },
                        ],
                    }
                ]

        class DummyClient:
            def get(self, *_args, **_kwargs) -> DummyOddsResp:
                return DummyOddsResp()

        with patch.object(scanner, "ODDS_API_KEY", "test-key"):
            games = scanner.fetch_sportsbook_fair_probs(DummyClient(), "icehockey_nhl")  # type: ignore[arg-type]
        self.assertEqual(len(games), 1)
        self.assertEqual(games[0]["source"], "sharp (lowvig, pinnacle)")

        # 2. Seed edges and test live provenance capture on guarded paper & prod bets + amend
        with db.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO edges (
                    kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, status, updated_at
                ) VALUES ('KX-HIST-SHARP', 'YES', 'NHL', 'ML', 'CHI @ STL', ?, 'Chicago Blackhawks', 0.29, 0.34, 0.015, 0.035, 'sharp (lowvig, pinnacle)', 100, 'open', ?)
                """,
                (future, now),
            )
            conn.execute(
                """
                INSERT INTO edges (
                    kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, status, updated_at
                ) VALUES ('KX-HIST-CONS', 'NO', 'NBA', 'SPREAD', '=BAD @ TEAM', ?, '+Evil Team', 0.41, 0.50, 0.018, 0.072, '=consensus (fanduel, draftkings)', 100, 'open', ?)
                """,
                (future, now),
            )

        with patch.object(
            kalshi.kalshi_client,
            "get_live_market_quote",
            return_value={
                "bid": 0.27,
                "ask": 0.29,
                "no_bid": 0.71,
                "no_ask": 0.73,
                "title": "CHI @ STL",
                "subtitle": "Blackhawks",
            },
        ):
            p_res = kalshi.kalshi_client.place_guarded_order(
                ticker="KX-HIST-SHARP",
                max_cost=Decimal("0.28"),
                strategy_name="maker_1c_2pct",
                side="YES",
            )
        self.assertTrue(p_res["ok"])
        p_id = int(str(p_res["order_id"]).split("-")[1])
        p_row = db.get_paper_order(p_id)
        assert p_row is not None
        self.assertEqual(p_row["team"], "Chicago Blackhawks")
        self.assertEqual(p_row["book_source"], "sharp (lowvig, pinnacle)")
        self.assertAlmostEqual(float(p_row["kalshi_ask_at_bet"]), 0.29, places=2)
        self.assertAlmostEqual(float(p_row["net_edge_at_bet"]), 0.0564, places=4)  # 0.34 - 0.28 - 0.0036
        self.assertEqual(p_row["fee_dollars"], "0.0036")
        self.assertEqual(p_row["expected_ev_dollars"], "0.06")

        # Amend paper order qty 1 -> 5 (sub-cent fee becomes 0.0177 for 5x @ 0.28)
        amend_res = kalshi.kalshi_client.amend_order(
            order_id=str(p_id),
            ticker="KX-HIST-SHARP",
            new_price_dollars=0.28,
            new_contracts=5,
        )
        self.assertTrue(amend_res["ok"])
        p_amended = db.get_paper_order(p_id)
        assert p_amended is not None
        self.assertEqual(p_amended["fee_dollars"], "0.0177")
        self.assertEqual(p_amended["expected_ev_dollars"], "0.28")  # 5*(0.34-0.28)-0.0177

        # 3. Legacy row without stored provenance gets team/book_source backfilled on init_db()
        with db.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO paper_orders (
                    kalshi_ticker, strategy, order_style, side, sport, market_type, matchup, commence_time,
                    price_dollars, contracts, cost_dollars, fee_dollars, fair_prob_at_bet, status, created_at
                ) VALUES ('KX-HIST-CONS', 'maker_1c_2pct', 'maker', 'no', 'NBA', 'SPREAD', '=BAD @ TEAM', ?, '0.40', 4, '1.60', '0.02', 0.50, 'filled', ?)
                """,
                (future, now),
            )
        db.init_db()
        hist_paper = db.get_trade_history("paper")
        cons_item = next(x for x in hist_paper if x["ticker"] == "KX-HIST-CONS")
        self.assertEqual(cons_item["team"], "+Evil Team")
        self.assertEqual(cons_item["book_source"], "=consensus (fanduel, draftkings)")
        self.assertAlmostEqual(cons_item["entry_net_edge_pct"], 9.5, places=1)
        self.assertEqual(cons_item["expected_ev"], "+0.38")  # 4*(0.50-0.40)-0.02

        # Sharp filter + CSV export checks (columns 0..21 preserved + trailing columns 22..26 neutralized)
        sharp_only = db.get_trade_history("paper", source="sharp")
        self.assertEqual([x["ticker"] for x in sharp_only], ["KX-HIST-SHARP"])

        csv_text = analytics.format_history_csv(hist_paper)
        parsed = list(csv.reader(io.StringIO(csv_text)))
        header = parsed[0]
        self.assertEqual(header[7], "ticker")
        self.assertEqual(
            header[22:],
            ["team", "book_source", "kalshi_ask_at_bet", "entry_net_edge_pct", "expected_ev"],
        )
        cons_csv_row = next(r for r in parsed[1:] if r[7] == "KX-HIST-CONS")
        self.assertEqual(cons_csv_row[22], "'+Evil Team")
        self.assertEqual(cons_csv_row[23], "'=consensus (fanduel, draftkings)")

        # 4. Analytics summary before/after settlement & open exposure
        perf_open = db.get_performance_analytics("paper")
        self.assertEqual(perf_open["open_count"], 2)
        self.assertEqual(perf_open["open_exposure"], "3.04")  # (1.40+0.0177) + (1.60+0.02)
        self.assertAlmostEqual(perf_open["all_avg_entry_edge_pct"], 7.58, places=2)

        db.settle_paper_order(
            next(x["id"] for x in hist_paper if x["ticker"] == "KX-HIST-SHARP"),
            pnl_dollars="+3.58",
            result="yes",
            closing_price=0.33,
        )
        perf_after = db.get_performance_analytics("paper")
        self.assertEqual(perf_after["by_source"][0]["label"], "sharp")
        self.assertAlmostEqual(perf_after["avg_entry_edge_pct"], 5.65, places=2)

        # 5. Prod order placement provenance + settlement fill verification safeguard
        kalshi.TRADING_MODE = "prod"
        kalshi.kalshi_client.configured = True
        with (
            patch.object(kalshi.kalshi_client, "_check_duplicate_ticker", return_value=None),
            patch.object(
                kalshi.kalshi_client,
                "get_live_market_quote",
                return_value={
                    "bid": 0.27,
                    "ask": 0.29,
                    "no_bid": 0.71,
                    "no_ask": 0.73,
                    "title": "CHI @ STL",
                    "subtitle": "Blackhawks",
                },
            ),
            patch.object(kalshi.kalshi_client, "get_daily_spend_dollars", return_value=Decimal("0.00")),
            patch.object(
                kalshi.kalshi_client,
                "get_balance",
                return_value={"cash": "46.16", "portfolio": "1.00", "configured": "true"},
            ),
            patch.object(
                kalshi.kalshi_client,
                "_post_order_with_shard_retry",
                return_value={"order": {"order_id": "ORD-FILLED-PARTIAL"}},
            ),
        ):
            prod_res = kalshi.kalshi_client.place_guarded_order(
                ticker="KX-HIST-SHARP",
                max_cost=Decimal("1.12"),
                strategy_name="maker_1c_2pct",
                side="YES",
            )
        self.assertTrue(prod_res["ok"])
        prod_row = db.get_order_by_kalshi_id("ORD-FILLED-PARTIAL")
        assert prod_row is not None
        self.assertEqual(prod_row["team"], "Chicago Blackhawks")
        self.assertEqual(prod_row["book_source"], "sharp (lowvig, pinnacle)")
        self.assertEqual(prod_row["fee_dollars"], "0.0142")
        self.assertEqual(prod_row["expected_ev_dollars"], "0.23")  # 4*(0.34-0.28)-0.0142

        # Add a second open prod order that canceled unfilled on Kalshi
        db.record_order(
            ticker="KX-HIST-CONS",
            env="prod",
            side="no",
            price="0.40",
            contracts=2,
            cost="0.80",
            fair_prob=0.50,
            order_id="ORD-EXPIRED-UNFILLED",
            strategy="maker_1c_2pct",
            order_style="maker",
            fee_dollars="0.02",
        )

        sync_out = analytics.sync_prod_settlements(
            batch_fetcher=lambda _t: {
                "KX-HIST-SHARP": {"ticker": "KX-HIST-SHARP", "status": "finalized", "result": "yes"},
                "KX-HIST-CONS": {"ticker": "KX-HIST-CONS", "status": "finalized", "result": "no"},
            },
            order_fetcher=lambda oid: (
                {"status": "canceled", "fill_count": 0, "remaining_count": 2}
                if oid == "ORD-EXPIRED-UNFILLED"
                else {"status": "executed", "fill_count": 2, "remaining_count": 2}
            ),
        )
        self.assertEqual(sync_out["canceled"], 1)
        self.assertEqual(sync_out["filled"], 1)
        self.assertEqual(sync_out["settled"], 1)

        expired_row = db.get_order_by_kalshi_id("ORD-EXPIRED-UNFILLED")
        assert expired_row is not None
        self.assertEqual(expired_row["status"], "canceled")
        self.assertIsNone(expired_row["settled_pnl_dollars"])

        settled_partial = db.get_order_by_kalshi_id("ORD-FILLED-PARTIAL")
        assert settled_partial is not None
        self.assertEqual(settled_partial["contracts"], 2)
        self.assertEqual(settled_partial["fee_dollars"], "0.0071")
        self.assertEqual(settled_partial["settled_pnl_dollars"], "1.43")  # 2 - 0.56 - 0.0071

        # Verify /history?source=sharp endpoint filters cleanly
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
                filt = client.get("/history?source=sharp")
                self.assertEqual(filt.status_code, 200)
                self.assertIn("KX-HIST-SHARP", filt.text)
                self.assertNotIn("ORD-EXPIRED-UNFILLED", filt.text)
                self.assertIn("By Lead Source", filt.text)

    def test_proof_diagnostics_svgs_adverse_selection_and_subtabs(self) -> None:
        now_dt = datetime(2026, 12, 3, 18, 0, tzinfo=UTC)
        near_game = (now_dt + timedelta(minutes=8)).isoformat()
        in_window = (now_dt + timedelta(hours=3)).isoformat()
        far_game = (now_dt + timedelta(hours=30)).isoformat()
        old_created = (now_dt - timedelta(days=45)).isoformat()
        old_settled = (now_dt - timedelta(days=44)).isoformat()
        old_game = (now_dt - timedelta(days=44, hours=-4)).isoformat()

        # 1. Verify prod orders.filled_at timestamp persistence
        db.record_order(
            ticker="KX-PROD-PROOF",
            env="prod",
            side="yes",
            price="0.50",
            contracts=10,
            cost="5.00",
            fair_prob=0.60,
            order_id="ORD-PROOF-1",
            strategy="maker_1c_2pct",
            order_style="maker",
            fee_dollars="0.09",
            sport="NBA",
            market_type="ML",
            matchup="BOS @ NYK",
            commence_time=far_game,
            team="Boston Celtics",
            book_source="sharp (pinnacle, lowvig)",
        )
        db.mark_order_filled("ORD-PROOF-1", filled_at=now_dt.isoformat())
        prod_ord = db.get_order_by_kalshi_id("ORD-PROOF-1")
        assert prod_ord is not None
        self.assertEqual(prod_ord["filled_at"], now_dt.isoformat())

        # 2. Build multi-month, multi-style paper dataset with canceled maker order for adverse selection
        p_maker_win = db.record_paper_order(
            ticker="KX-PROOF-WIN",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="yes",
            price="0.30",
            contracts=10,
            cost="3.00",
            fair_prob=0.40,
            status="filled",
            fee_dollars="0.04",
            sport="NHL",
            market_type="ML",
            matchup="CHI @ STL",
            commence_time=near_game,
            team="Chicago Blackhawks",
            book_source="sharp (pinnacle, lowvig)",
        )
        p_maker_canceled = db.record_paper_order(
            ticker="KX-PROOF-CANC",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="yes",
            price="0.45",
            contracts=10,
            cost="4.50",
            fair_prob=0.52,
            status="resting",
            fee_dollars="0.05",
            sport="NBA",
            market_type="SPREAD",
            matchup="MIA @ ORL",
            commence_time=near_game,
            team="Orlando Magic",
            book_source="sharp (pinnacle)",
        )
        db.cancel_paper_order(p_maker_canceled)

        # Capture pre-game CLV on both filled AND canceled maker orders (adverse selection tracking)
        cap_n = analytics.capture_pregame_closing_lines(
            "paper",
            now=now_dt,
            batch_fetcher=lambda _t: {
                "KX-PROOF-WIN": {
                    "ticker": "KX-PROOF-WIN",
                    "status": "active",
                    "yes_bid_dollars": "0.35",
                    "yes_ask_dollars": "0.37",  # mid=0.36 => +6.0% CLV
                },
                "KX-PROOF-CANC": {
                    "ticker": "KX-PROOF-CANC",
                    "status": "active",
                    "yes_bid_dollars": "0.55",
                    "yes_ask_dollars": "0.57",  # mid=0.56 => +11.0% CLV
                },
            },
        )
        self.assertEqual(cap_n, 2)

        db.settle_paper_order(
            p_maker_win,
            pnl_dollars="+6.96",
            result="yes",
            settled_at=(now_dt + timedelta(hours=2)).isoformat(),
        )

        # Settled losing taker order (same month)
        p_taker_loss = db.record_paper_order(
            ticker="KX-PROOF-LOSS",
            strategy="taker_3pct",
            order_style="taker",
            side="yes",
            price="0.55",
            contracts=10,
            cost="5.50",
            fair_prob=0.62,
            status="filled",
            fee_dollars="0.18",
            sport="NBA",
            market_type="ML",
            matchup="LAL @ DEN",
            commence_time=in_window,
            team="Denver Nuggets",
            book_source="sharp (pinnacle)",
        )
        analytics.capture_pregame_closing_lines(
            "paper",
            now=now_dt + timedelta(hours=2, minutes=52),
            batch_fetcher=lambda _t: {
                "KX-PROOF-LOSS": {
                    "ticker": "KX-PROOF-LOSS",
                    "status": "active",
                    "yes_bid_dollars": "0.57",
                    "yes_ask_dollars": "0.59",  # mid=0.58 => +3.0% CLV
                }
            },
        )
        db.settle_paper_order(
            p_taker_loss,
            pnl_dollars="-5.68",
            result="no",
            settled_at=(now_dt + timedelta(hours=5)).isoformat(),
        )

        # Prior-month order (> 30d ago) for monthly ledger + timeframe filtering test
        p_old = db.record_paper_order(
            ticker="KX-PROOF-OLD",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="yes",
            price="0.15",
            contracts=10,
            cost="1.50",
            fair_prob=0.22,
            status="filled",
            fee_dollars="0.02",
            sport="NFL",
            market_type="TOTAL",
            matchup="BUF @ KC",
            commence_time=old_game,
            team="Over 45.5",
            book_source="consensus (betmgm, draftkings, fanduel, +1)",
        )
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE paper_orders SET created_at = ?, filled_at = ? WHERE id = ?",
                (old_created, old_created, p_old),
            )
            conn.execute(
                "UPDATE paper_orders SET created_at = ?, filled_at = ? WHERE id = ?",
                ((now_dt - timedelta(minutes=10)).isoformat(), (now_dt - timedelta(minutes=5)).isoformat(), p_maker_win),
            )
        db.settle_paper_order(
            p_old,
            pnl_dollars="-1.52",
            result="no",
            closing_price=0.14,
            settled_at=old_settled,
        )

        proof = analytics.get_proof_diagnostics("paper", date_range="all")
        self.assertEqual(len(proof["equity_series"]), 3)
        self.assertIn("upper_2s", proof["equity_series"][-1])
        self.assertIn("drawdown", proof["equity_series"][-1])
        self.assertEqual(len(proof["monthly_ledger"]), 2)
        self.assertEqual(proof["monthly_totals"]["months_count"], 2)

        stats = proof["stats"]
        self.assertEqual(stats["pregame_clv_n"], 2)
        self.assertAlmostEqual(stats["clv_mean_pct"], 4.5, places=2)  # (6.0+3.0)/2 excluding canceled
        self.assertIsNotNone(stats["clv_t_stat"])
        self.assertIsNotNone(stats["clv_p_value"])
        self.assertAlmostEqual(stats["beat_close_pct"], 100.0, places=1)
        self.assertEqual(stats["brier_n"], 3)
        self.assertIsNotNone(stats["brier_model"])
        self.assertIsNotNone(stats["brier_kalshi"])
        self.assertEqual(stats["longest_losing_streak"], 1)
        self.assertEqual(stats["max_drawdown"], "-5.68")

        maker_exec = next(r for r in proof["execution_rows"] if r["label"] == "Maker")
        self.assertEqual(maker_exec["filled"], 2)
        self.assertEqual(maker_exec["canceled"], 1)
        self.assertAlmostEqual(maker_exec["filled_clv_pct"], 6.0, places=1)
        self.assertAlmostEqual(maker_exec["canceled_clv_pct"], 11.0, places=1)
        self.assertAlmostEqual(maker_exec["adverse_selection_gap_pct"], -5.0, places=1)
        self.assertAlmostEqual(maker_exec["avg_fill_minutes"], 2.5, places=1)

        depth_labels = {r["label"] for r in proof["source_depth_rows"]}
        self.assertEqual(depth_labels, {"sharp (2+)", "sharp (1)", "consensus"})
        self.assertEqual(len(proof["scale_projections"]), 4)
        self.assertEqual(proof["readiness"]["verdict"], "COLLECTING DATA")

        # Empty & populated checks for all 5 inline SVGs
        for empty_svg in (
            analytics.render_equity_svg([]),
            analytics.render_drawdown_svg([]),
            analytics.render_rolling_clv_svg([]),
            analytics.render_calibration_svg([]),
            analytics.render_monthly_bars_svg([]),
        ):
            self.assertIn("<svg", empty_svg)

        self.assertIn("<polygon", analytics.render_equity_svg(proof["equity_series"]))
        self.assertIn("<polygon", analytics.render_drawdown_svg(proof["equity_series"]))
        self.assertIn("<polyline", analytics.render_rolling_clv_svg(proof["rolling_clv_series"]))
        self.assertIn("<circle", analytics.render_calibration_svg(proof["calibration_buckets"]))
        self.assertIn("<rect", analytics.render_monthly_bars_svg(proof["monthly_ledger"]))

        # Date-range filtering & combined mode checks
        hist_30d = db.get_trade_history("paper", date_range="30d")
        self.assertNotIn("KX-PROOF-OLD", [x["ticker"] for x in hist_30d])
        hist_combined = db.get_trade_history("combined")
        self.assertIn("KX-PROD-PROOF", [x["ticker"] for x in hist_combined])
        self.assertIn("KX-PROOF-WIN", [x["ticker"] for x in hist_combined])

        # HTTP checks for all History sub-tabs & timeframe/mode params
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
                r_ov = client.get("/history?section=overview")
                self.assertEqual(r_ov.status_code, 200)
                self.assertIn("Drawdown (Underwater)", r_ov.text)
                self.assertIn("Automation Readiness", r_ov.text)

                r_diag = client.get("/history?section=diagnostics")
                self.assertEqual(r_diag.status_code, 200)
                self.assertIn("Execution Quality &amp; Adverse Selection", r_diag.text)
                self.assertIn("Edge-Bucket Monotonicity", r_diag.text)
                self.assertIn("Bankroll Scale vs. $30/mo API", r_diag.text)

                r_mon = client.get("/history?section=monthly")
                self.assertEqual(r_mon.status_code, 200)
                self.assertIn("Monthly Performance Ledger", r_mon.text)
                self.assertIn("Total (2m)", r_mon.text)

                r_comb = client.get("/history?section=journal&date_range=30d&history_mode=combined")
                self.assertEqual(r_comb.status_code, 200)
                self.assertIn("KX-PROD-PROOF", r_comb.text)
                self.assertNotIn("KX-PROOF-OLD", r_comb.text)

    def test_fractional_contracts_kelly_execution_settlement_and_reconciliation(
        self,
    ) -> None:
        # 1. Strategy sub-cent fee & fractional Kelly sizing math
        self.assertEqual(
            strategy.exact_kalshi_fee_dollars(
                Decimal("0.28"), Decimal("0.78"), 0.0175, subcent=True
            ),
            Decimal("0.0028"),
        )
        self.assertEqual(
            strategy.exact_kalshi_fee_dollars(
                Decimal("0.28"), Decimal("0.78"), 0.0175, subcent=False
            ),
            Decimal("0.01"),
        )

        frac_kelly = strategy.compute_kelly_sizing(
            fair_prob=0.312,
            price=Decimal("0.28"),
            bankroll=Decimal("22.16"),
            fee_coeff=0.0175,
            kelly_fraction=0.25,
            max_order=Decimal("5.00"),
            allow_fractional=True,
            subcent_fees=True,
        )
        self.assertEqual(frac_kelly["contracts"], 0.78)
        self.assertEqual(frac_kelly["contracts_str"], "0.78")
        self.assertEqual(frac_kelly["stake_dollars"], Decimal("0.22"))
        self.assertEqual(frac_kelly["fee_dollars"], Decimal("0.0028"))
        self.assertEqual(frac_kelly["expected_ev_dollars"], Decimal("0.02"))

        tiny_kelly = strategy.compute_kelly_sizing(
            fair_prob=0.312,
            price=Decimal("0.28"),
            bankroll=Decimal("0.50"),
            fee_coeff=0.0175,
            kelly_fraction=0.25,
            max_order=Decimal("5.00"),
            allow_fractional=True,
            subcent_fees=True,
        )
        self.assertEqual(tiny_kelly["contracts"], 0)
        self.assertEqual(tiny_kelly["capped_by"], "below_min_contract")
        self.assertEqual(
            strategy.format_kelly_label(
                tiny_kelly, Decimal("0.28"), allow_fractional=True
            ),
            "Pass ($0.00 < 1¢)",
        )

        int_kelly = strategy.compute_kelly_sizing(
            fair_prob=0.312,
            price=Decimal("0.28"),
            bankroll=Decimal("22.16"),
            fee_coeff=0.0175,
            kelly_fraction=0.25,
            max_order=Decimal("5.00"),
            allow_fractional=False,
            subcent_fees=False,
        )
        self.assertEqual(int_kelly["contracts"], 0)
        self.assertEqual(int_kelly["capped_by"], "below_min_contract")
        self.assertEqual(
            strategy.format_kelly_label(
                int_kelly, Decimal("0.28"), allow_fractional=False
            ),
            "Pass ($0.22 < 28¢)",
        )

        future = (datetime.now(UTC) + timedelta(hours=6)).isoformat()
        now = datetime.now(UTC).isoformat()

        with (
            patch.object(kalshi, "ALLOW_FRACTIONAL_CONTRACTS", True),
            patch.object(kalshi, "SUBCENT_FEES", True),
        ):
            # 2. Fractional paper lifecycle (place -> amend -> partial close -> settle)
            kalshi.TRADING_MODE = "paper"
            with db.get_conn() as conn:
                conn.execute(
                    """
                    INSERT INTO edges (
                        kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                        kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume,
                        fractional_enabled, status, updated_at
                    ) VALUES (
                        'KX-FRAC-PAPER', 'YES', 'NHL', 'ML', 'CHI @ STL', ?, 'Chicago Blackhawks',
                        0.29, 0.312, 0.0035, 0.0185, 'sharp (lowvig, pinnacle)', 100,
                        1, 'open', ?
                    )
                    """,
                    (future, now),
                )

            with patch.object(
                kalshi.kalshi_client,
                "get_live_market_quote",
                return_value={
                    "bid": 0.27,
                    "ask": 0.29,
                    "no_bid": 0.71,
                    "no_ask": 0.73,
                    "title": "CHI @ STL",
                    "subtitle": "Blackhawks",
                    "fractional_enabled": True,
                },
            ):
                p_res = kalshi.kalshi_client.place_guarded_order(
                    ticker="KX-FRAC-PAPER",
                    max_cost=Decimal("0.22"),
                    strategy_name="maker_1c_2pct",
                    side="YES",
                )
            self.assertTrue(p_res["ok"])
            self.assertEqual(p_res["contracts"], 0.78)
            self.assertEqual(p_res["cost"], "0.22")
            self.assertEqual(p_res["fee"], "0.0028")

            p_id = int(str(p_res["order_id"]).split("-")[1])
            amend_res = kalshi.kalshi_client.amend_order(
                order_id=str(p_id),
                ticker="KX-FRAC-PAPER",
                new_price_dollars=0.28,
                new_contracts=1.25,
            )
            self.assertTrue(amend_res["ok"])
            p_amended = db.get_paper_order(p_id)
            assert p_amended is not None
            self.assertEqual(p_amended["contracts"], 1.25)
            self.assertEqual(p_amended["cost_dollars"], "0.35")
            self.assertEqual(p_amended["fee_dollars"], "0.0045")

            db.mark_paper_order_filled(p_id)
            close_res = kalshi.kalshi_client.close_position(
                "KX-FRAC-PAPER", "YES", 0.50, 0.34
            )
            self.assertTrue(close_res["ok"])
            self.assertEqual(close_res["contracts"], "0.5")
            p_kept = db.get_paper_order(p_id)
            assert p_kept is not None
            self.assertEqual(p_kept["contracts"], 0.75)
            self.assertEqual(p_kept["cost_dollars"], "0.21")
            self.assertEqual(p_kept["fee_dollars"], "0.0027")

            settle_res = paper.settle_paper_markets(
                batch_fetcher=lambda _t: {
                    "KX-FRAC-PAPER": {
                        "ticker": "KX-FRAC-PAPER",
                        "status": "finalized",
                        "result": "yes",
                    }
                }
            )
            self.assertEqual(settle_res["settled"], 1)
            p_settled = db.get_paper_order(p_id)
            assert p_settled is not None
            self.assertEqual(p_settled["status"], "settled")
            self.assertEqual(p_settled["settled_pnl_dollars"], "0.54")

            # 3. Fractional prod order payload, get_order_status real fee extraction,
            # sync_prod_settlements reconciliation, and proof variance cone
            kalshi.TRADING_MODE = "prod"
            kalshi.kalshi_client.configured = True
            with db.get_conn() as conn:
                conn.execute(
                    """
                    INSERT INTO edges (
                        kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                        kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume,
                        fractional_enabled, status, updated_at
                    ) VALUES (
                        'KX-FRAC-PROD', 'YES', 'NHL', 'ML', 'CHI @ STL', ?, 'Chicago Blackhawks',
                        0.29, 0.312, 0.0035, 0.0185, 'sharp (lowvig, pinnacle)', 100,
                        1, 'open', ?
                    )
                    """,
                    (future, now),
                )

            captured_payload: dict = {}

            def _capture_post(
                _ticker: str, payload: dict, _required_dollars: Decimal
            ) -> dict:
                captured_payload.update(payload)
                return {"order": {"order_id": "ORD-FRAC-1"}}

            with (
                patch.object(
                    kalshi.kalshi_client, "_check_duplicate_ticker", return_value=None
                ),
                patch.object(
                    kalshi.kalshi_client,
                    "get_live_market_quote",
                    return_value={
                        "bid": 0.27,
                        "ask": 0.29,
                        "no_bid": 0.71,
                        "no_ask": 0.73,
                        "title": "CHI @ STL",
                        "subtitle": "Blackhawks",
                        "fractional_enabled": True,
                    },
                ),
                patch.object(
                    kalshi.kalshi_client,
                    "get_daily_spend_dollars",
                    return_value=Decimal("0.00"),
                ),
                patch.object(
                    kalshi.kalshi_client,
                    "get_balance",
                    return_value={
                        "cash": "22.16",
                        "portfolio": "0.00",
                        "configured": "true",
                    },
                ),
                patch.object(
                    kalshi.kalshi_client,
                    "_post_order_with_shard_retry",
                    side_effect=_capture_post,
                ),
            ):
                prod_res = kalshi.kalshi_client.place_guarded_order(
                    ticker="KX-FRAC-PROD",
                    max_cost=Decimal("0.22"),
                    strategy_name="maker_1c_2pct",
                    side="YES",
                )
            self.assertTrue(prod_res["ok"])
            self.assertEqual(captured_payload["count"], "0.78")
            self.assertEqual(prod_res["contracts"], 0.78)
            prod_before = db.get_order_by_kalshi_id("ORD-FRAC-1")
            assert prod_before is not None
            self.assertEqual(prod_before["fee_dollars"], "0.0028")

            with patch.object(
                kalshi.kalshi_client,
                "request",
                return_value={
                    "order": {
                        "status": "executed",
                        "initial_count_fp": "0.78",
                        "fill_count_fp": "0.50",
                        "remaining_count_fp": "0.28",
                        "maker_fees_dollars": "0.0018",
                    }
                },
            ):
                ord_status = kalshi.kalshi_client.get_order_status("ORD-FRAC-1")
            self.assertEqual(
                ord_status,
                {
                    "status": "executed",
                    "fill_count": 0.5,
                    "remaining_count": 0.28,
                    "fee_dollars": "0.0018",
                },
            )

            sync_out = analytics.sync_prod_settlements(
                batch_fetcher=lambda _t: {
                    "KX-FRAC-PROD": {
                        "ticker": "KX-FRAC-PROD",
                        "status": "finalized",
                        "result": "yes",
                    }
                },
                order_fetcher=lambda _oid: ord_status,
            )
            self.assertEqual(sync_out["settled"], 1)
            prod_after = db.get_order_by_kalshi_id("ORD-FRAC-1")
            assert prod_after is not None
            self.assertEqual(prod_after["contracts"], 0.5)
            self.assertEqual(prod_after["cost_dollars"], "0.14")
            self.assertEqual(prod_after["fee_dollars"], "0.0018")
            self.assertEqual(prod_after["settled_pnl_dollars"], "0.36")

            diag = analytics.get_proof_diagnostics("prod")
            self.assertEqual(len(diag["equity_series"]), 1)
            self.assertGreater(
                diag["equity_series"][0]["upper_1s"],
                diag["equity_series"][0]["cumulative_ev"],
            )

            # 4. Leads / and /edges/live HTTP rendering (fractional vs integer-only)
            kalshi.TRADING_MODE = "paper"
            db.PAPER_STARTING_CASH = Decimal("22.16")
            kalshi.MIN_CASH_RESERVE_DOLLARS = Decimal("0.00")
            with db.get_conn() as conn:
                conn.execute("DELETE FROM paper_orders")
                conn.execute(
                    """
                    INSERT INTO edges (
                        kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                        kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume,
                        fractional_enabled, status, updated_at
                    ) VALUES (
                        'KX-FRAC-UI', 'YES', 'NHL', 'ML', 'CHI @ STL', ?, 'Chicago Blackhawks',
                        0.29, 0.312, 0.0035, 0.0185, 'sharp (lowvig, pinnacle)', 100,
                        1, 'open', ?
                    )
                    """,
                    (future, now),
                )
                conn.execute(
                    """
                    INSERT INTO edges (
                        kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                        kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume,
                        fractional_enabled, status, updated_at
                    ) VALUES (
                        'KX-INT-UI', 'YES', 'NHL', 'ML', 'NYR @ BOS', ?, 'New York Rangers',
                        0.29, 0.312, 0.0035, 0.0185, 'sharp (lowvig, pinnacle)', 100,
                        0, 'open', ?
                    )
                    """,
                    (future, now),
                )

            with (
                patch.dict(
                    os.environ,
                    {
                        "SPREAD_DISABLE_STREAM": "true",
                        "SPREAD_AUTH_MODE": "disabled",
                        "SPREAD_ALLOW_INSECURE_LOCAL": "true",
                        "SPREAD_COOKIE_SECURE": "false",
                    },
                ),
                patch("spread.stream.hydrate_quotes_batch", return_value={}),
            ):
                with TestClient(app) as client:
                    r_home = client.get("/")
                    self.assertEqual(r_home.status_code, 200)
                    self.assertIn('data-fractional="true"', r_home.text)
                    self.assertIn('data-maker-contracts="0.78"', r_home.text)
                    self.assertIn("0.78x", r_home.text)
                    self.assertIn('value="0.22"', r_home.text)
                    self.assertIn('data-fractional="false"', r_home.text)
                    self.assertIn("Pass ($0.22 &lt; 28¢)", r_home.text)

                    r_live = client.get("/edges/live")
                    self.assertEqual(r_live.status_code, 200)
                    live_edges = r_live.json()["edges"]
                    self.assertIs(live_edges["KX-FRAC-UI-YES"]["fractional"], True)
                    self.assertEqual(
                        live_edges["KX-FRAC-UI-YES"]["maker_contracts"], "0.78"
                    )
                    self.assertEqual(
                        live_edges["KX-FRAC-UI-YES"]["maker_kelly"], "0.22"
                    )
                    self.assertIs(live_edges["KX-INT-UI-YES"]["fractional"], False)
                    self.assertEqual(
                        live_edges["KX-INT-UI-YES"]["maker_contracts"], ""
                    )
                    self.assertEqual(
                        live_edges["KX-INT-UI-YES"]["maker_kelly_label"],
                        "Pass ($0.22 < 28¢)",
                    )

    def test_maker_min_edge_scanner_sorting_and_alerts(self) -> None:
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
                "source": "sharp (lowvig, pinnacle)",
                "teams": {"Boston Celtics": 0.525, "Los Angeles Lakers": 0.475},
                "spreads": {},
                "totals": {},
            }
        ]
        frac_markets = [
            {
                "ticker": f"KXNBAGAME-{t_date}LALBOS-BOS",
                "title": "Boston wins",
                "yes_sub_title": "Boston",
                "yes_bid_dollars": "0.48",
                "yes_ask_dollars": "0.50",
                "fractional_trading_enabled": True,
            }
        ]
        int_markets = [
            {
                "ticker": f"KXNBAGAME-{t_date}LALBOS-BOS",
                "title": "Boston wins",
                "yes_sub_title": "Boston",
                "yes_bid_dollars": "0.48",
                "yes_ask_dollars": "0.50",
                "fractional_trading_enabled": False,
            }
        ]

        with (
            patch.object(scanner, "ALLOW_FRACTIONAL_CONTRACTS", True),
            patch.object(scanner, "SUBCENT_FEES", True),
            patch.object(scanner, "MAX_ORDER_DOLLARS", Decimal("5.00")),
            patch("spread.scanner.fetch_sportsbook_fair_probs", return_value=games),
        ):
            with patch(
                "spread.scanner.fetch_kalshi_markets",
                side_effect=lambda _c, s: frac_markets if s == "KXNBAGAME" else [],
            ):
                rep_maker_frac = scanner.scan_edges_with_report(
                    sports=["basketball_nba"],
                    market_types=["ML"],
                    min_edge=0.02,
                    respect_quota=False,
                )
            self.assertEqual(len(rep_maker_frac.opportunities), 1)
            opp_frac = rep_maker_frac.opportunities[0]
            self.assertAlmostEqual(
                opp_frac.maker_net_edge or 0.0, 0.030627, places=5
            )
            self.assertAlmostEqual(opp_frac.net_edge, 0.0075, places=4)

            with patch(
                "spread.scanner.fetch_kalshi_markets",
                side_effect=lambda _c, s: int_markets if s == "KXNBAGAME" else [],
            ):
                rep_maker_int = scanner.scan_edges_with_report(
                    sports=["basketball_nba"],
                    market_types=["ML"],
                    min_edge=0.02,
                    respect_quota=False,
                )
            self.assertEqual(len(rep_maker_int.opportunities), 1)
            opp_int = rep_maker_int.opportunities[0]
            self.assertAlmostEqual(opp_int.maker_net_edge or 0.0, 0.030627, places=5)

            with (
                patch.object(scanner, "SUBCENT_FEES", False),
                patch(
                    "spread.scanner.fetch_kalshi_markets",
                    side_effect=lambda _c, s: int_markets if s == "KXNBAGAME" else [],
                ),
            ):
                rep_maker_whole = scanner.scan_edges_with_report(
                    sports=["basketball_nba"],
                    market_types=["ML"],
                    min_edge=0.02,
                    respect_quota=False,
                )
            self.assertEqual(len(rep_maker_whole.opportunities), 1)
            opp_whole = rep_maker_whole.opportunities[0]
            self.assertAlmostEqual(opp_whole.maker_net_edge or 0.0, 0.030, places=5)
            self.assertAlmostEqual(opp_whole.net_edge, 0.007, places=4)

            with patch(
                "spread.scanner.fetch_kalshi_markets",
                side_effect=lambda _c, s: frac_markets if s == "KXNBAGAME" else [],
            ):
                rep_taker = scanner.scan_edges_with_report(
                    sports=["basketball_nba"],
                    market_types=["ML"],
                    min_edge=0.02,
                    respect_quota=False,
                    edge_basis="taker",
                )
            self.assertEqual(len(rep_taker.opportunities), 0)

        # Alerts evaluate maker_net_edge and format Maker price & edge
        captured_bodies: list[str] = []

        def _alert_handler(req: httpx.Request) -> httpx.Response:
            captured_bodies.append(req.content.decode("utf-8"))
            return httpx.Response(200, request=req, json={"ok": True})

        alerts.alert_manager.enabled = True
        alerts.ALERT_PROVIDER = "ntfy"
        alerts.ALERT_URL = "https://ntfy.sh/spread-maker-test"
        with patch.object(alerts, "ALERT_MIN_EDGE", 0.025):
            http_client = httpx.Client(transport=httpx.MockTransport(_alert_handler))
            sent = alerts.alert_manager.notify_edges([opp_frac], http_client=http_client)
        self.assertEqual(sent, 1)
        self.assertIn("Maker @ 49c", captured_bodies[0])
        self.assertIn("Ask 50c", captured_bodies[0])
        self.assertIn("Maker Net +3.1%", captured_bodies[0])

        # Leads sort uses maker_net_edge rather than taker net_edge, and UI renders Maker Min %
        now = datetime.now(UTC).isoformat()
        with db.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO edges (
                    kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume,
                    fractional_enabled, status, updated_at
                ) VALUES (
                    'KX-MAKER-TOP', 'YES', 'NBA', 'ML', 'LAL @ BOS', ?, 'Boston Celtics',
                    0.50, 0.530, 0.018, 0.005, 'sharp (lowvig, pinnacle)', 100,
                    1, 'open', ?
                )
                """,
                (future_iso, now),
            )
            conn.execute(
                """
                INSERT INTO edges (
                    kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume,
                    fractional_enabled, status, updated_at
                ) VALUES (
                    'KX-MAKER-SECOND', 'YES', 'NBA', 'ML', 'NYK @ MIA', ?, 'Miami Heat',
                    0.50, 0.528, 0.018, 0.015, 'sharp (lowvig, pinnacle)', 100,
                    0, 'open', ?
                )
                """,
                (future_iso, now),
            )

        with (
            patch.object(kalshi, "ALLOW_FRACTIONAL_CONTRACTS", True),
            patch.object(kalshi, "SUBCENT_FEES", True),
            patch.object(kalshi, "MAX_ORDER_DOLLARS", Decimal("5.00")),
            patch("spread.stream.hydrate_quotes_batch", return_value={}),
            patch.dict(
                os.environ,
                {
                    "SPREAD_DISABLE_STREAM": "true",
                    "SPREAD_AUTH_MODE": "disabled",
                    "SPREAD_ALLOW_INSECURE_LOCAL": "true",
                    "SPREAD_COOKIE_SECURE": "false",
                },
            ),
        ):
            sorted_edges = _format_edges(db.get_open_edges(), sort_by="edge")
            self.assertEqual(
                [e["kalshi_ticker"] for e in sorted_edges],
                ["KX-MAKER-TOP", "KX-MAKER-SECOND"],
            )
            with TestClient(app) as client:
                r_dash = client.get("/")
                self.assertEqual(r_dash.status_code, 200)
                self.assertIn("Maker Min %", r_dash.text)
                self.assertIn('value="2.0"', r_dash.text)

    def test_subcent_fees_decoupled_from_fractional_and_card_guard_parity(self) -> None:
        future = (datetime.now(UTC) + timedelta(days=5)).isoformat()
        now = datetime.now(UTC).isoformat()

        # 1. Whole-contract sports market (fractional_enabled=False) at 71c/72c with 73.85% fair prob:
        #    - Under SUBCENT_FEES=True, 1x fee is $0.0037 (0.37%), so maker net edge = +2.48% (>= 2.0%).
        #    - Card edge & guard edge match, and both YES and NO orders at $0.71 succeed.
        #    - Fractional contract quantities remain blocked when fractional_enabled=False.
        #    - Under SUBCENT_FEES=False, both card and guard see 1c ($0.01) fee -> +1.85% -> blocked.
        with db.get_conn() as conn:
            for side_val, ticker in (
                ("YES", "KXNFLGAME-26DEC13NYGSEA-SEA"),
                ("NO", "KXNFLGAME-26DEC13NYGSEA-NYG"),
            ):
                conn.execute(
                    """
                    INSERT INTO edges (
                        kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                        kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume,
                        fractional_enabled, status, updated_at
                    ) VALUES (?, ?, 'NFL', 'ML', 'New York Giants @ Seattle Seahawks', ?, 'Team',
                              0.72, 0.7385, 0.0139, 0.0046, 'consensus (betmgm, draftkings, fanduel)', 1000,
                              0, 'open', ?)
                    """,
                    (ticker, side_val, future, now),
                )

        db.PAPER_STARTING_CASH = Decimal("40.00")
        kalshi.TRADING_MODE = "paper"
        kalshi.MIN_CASH_RESERVE_DOLLARS = Decimal("10.00")
        kalshi.MAX_ORDER_DOLLARS = Decimal("5.00")
        kalshi.KELLY_FRACTION = 0.25

        with (
            patch.object(kalshi, "ALLOW_FRACTIONAL_CONTRACTS", True),
            patch.object(kalshi, "SUBCENT_FEES", True),
        ):
            formatted = _format_edges(db.get_open_edges(), sort_by="edge")
            self.assertEqual(len(formatted), 2)
            for item in formatted:
                self.assertIs(item["fractional_enabled"], False)
                self.assertEqual(item["maker_kelly_contracts"], "1")
                self.assertEqual(item["maker_kelly_stake"], "0.71")
                self.assertAlmostEqual(item["maker_fee"], 0.0037, places=4)
                self.assertAlmostEqual(item["maker_net_edge"], 0.0248, places=4)

            with patch.object(
                kalshi.kalshi_client,
                "get_live_market_quote",
                return_value={
                    "bid": 0.71,
                    "ask": 0.72,
                    "no_bid": 0.28,
                    "no_ask": 0.29,
                    "fractional_enabled": False,
                },
            ):
                frac_blocked = kalshi.kalshi_client.place_guarded_order(
                    ticker="KXNFLGAME-26DEC13NYGSEA-SEA",
                    max_cost=Decimal("0.71"),
                    strategy_name="maker_1c_2pct",
                    side="YES",
                    contracts=Decimal("0.50"),
                )
                self.assertFalse(frac_blocked["ok"])
                self.assertIn("Fractional contracts not enabled", frac_blocked["error"])

                yes_ok = kalshi.kalshi_client.place_guarded_order(
                    ticker="KXNFLGAME-26DEC13NYGSEA-SEA",
                    max_cost=Decimal("0.71"),
                    strategy_name="maker_1c_2pct",
                    side="YES",
                )
                self.assertTrue(yes_ok["ok"], yes_ok)
                self.assertEqual(yes_ok["contracts"], 1)
                self.assertEqual(yes_ok["price"], "0.71")
                self.assertEqual(yes_ok["fee"], "0.0037")

            with patch.object(
                kalshi.kalshi_client,
                "get_live_market_quote",
                return_value={
                    "bid": 0.28,
                    "ask": 0.29,
                    "no_bid": 0.71,
                    "no_ask": 0.72,
                    "fractional_enabled": False,
                },
            ):
                no_ok = kalshi.kalshi_client.place_guarded_order(
                    ticker="KXNFLGAME-26DEC13NYGSEA-NYG",
                    max_cost=Decimal("0.71"),
                    strategy_name="maker_1c_2pct",
                    side="NO",
                )
                self.assertTrue(no_ok["ok"], no_ok)
                self.assertEqual(no_ok["contracts"], 1)
                self.assertEqual(no_ok["price"], "0.71")
                self.assertEqual(no_ok["fee"], "0.0037")

        # Clear placed paper orders, re-open SEA YES, and check SUBCENT_FEES=False parity
        with db.get_conn() as conn:
            conn.execute("DELETE FROM paper_orders")
        db.set_edge_status("KXNFLGAME-26DEC13NYGSEA-SEA", "open", side="YES")
        with (
            patch.object(kalshi, "ALLOW_FRACTIONAL_CONTRACTS", True),
            patch.object(kalshi, "SUBCENT_FEES", False),
        ):
            whole_items = _format_edges(db.get_open_edges(), sort_by="edge")
            sea_item = next(
                x for x in whole_items if x["kalshi_ticker"] == "KXNFLGAME-26DEC13NYGSEA-SEA"
            )
            self.assertEqual(sea_item["maker_kelly_contracts"], "1")
            self.assertAlmostEqual(sea_item["maker_fee"], 0.01, places=4)
            self.assertAlmostEqual(sea_item["maker_net_edge"], 0.0185, places=4)

            with patch.object(
                kalshi.kalshi_client,
                "get_live_market_quote",
                return_value={
                    "bid": 0.71,
                    "ask": 0.72,
                    "no_bid": 0.28,
                    "no_ask": 0.29,
                    "fractional_enabled": False,
                },
            ):
                blocked = kalshi.kalshi_client.place_guarded_order(
                    ticker="KXNFLGAME-26DEC13NYGSEA-SEA",
                    max_cost=Decimal("0.71"),
                    strategy_name="maker_1c_2pct",
                    side="YES",
                )
                self.assertFalse(blocked["ok"])
                self.assertIn("+1.85%", blocked["error"])

        # 2. Prod fill parity on whole-contract sports markets & centicent shard transfer
        for price_str, qty, expected_fee in (
            ("0.28", 1, Decimal("0.0036")),
            ("0.47", 1, Decimal("0.0044")),
            ("0.39", 5, Decimal("0.0209")),
            ("0.62", 5, Decimal("0.0207")),
        ):
            self.assertEqual(
                strategy.exact_kalshi_fee_dollars(
                    Decimal(price_str), qty, 0.0175, subcent=True
                ),
                expected_fee,
            )

        with (
            patch.object(kalshi.kalshi_client, "get_market_exchange_index", return_value=1),
            patch.object(kalshi.kalshi_client, "_get_shard_cash_cents", return_value=71),
            patch.object(kalshi.kalshi_client, "transfer_to_shard") as mock_transfer,
        ):
            kalshi.kalshi_client._ensure_shard_funded(
                "KXNFLGAME-26DEC13NYGSEA-SEA", Decimal("0.7137")
            )
            mock_transfer.assert_called_once_with(1, Decimal("0.0037"))
