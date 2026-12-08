import asyncio
import json
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from spread import db, kalshi, paper, scanner, security, stream
from spread.app import app


class Phase3Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_phase3.db"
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

        db.DB_PATH = self.db_path
        db.PAPER_STARTING_CASH = Decimal("30.00")
        db.init_db()
        kalshi.TRADING_MODE = "paper"
        kalshi.MAX_ORDER_DOLLARS = Decimal("5.00")
        kalshi.MAX_DAILY_SPEND_DOLLARS = Decimal("15.00")
        kalshi.MIN_CASH_RESERVE_DOLLARS = Decimal("10.00")
        kalshi.PREVENT_DUPLICATE_TICKER = True
        kalshi.SUBCENT_FEES = True
        scanner.SUBCENT_FEES = True
        kalshi.kalshi_client.invalidate_balance_cache()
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
        kalshi.SUBCENT_FEES = self._orig_subcent_k
        scanner.SUBCENT_FEES = self._orig_subcent_s
        kalshi.kalshi_client.configured = self._orig_configured
        security.login_rate_limiter._attempts.clear()
        self.tmpdir.cleanup()

    def _seed_edge(
        self,
        ticker: str,
        side: str = "YES",
        fair_prob: float = 0.62,
        ask: float = 0.50,
    ) -> None:
        future = (datetime.now(UTC) + timedelta(hours=5)).isoformat()
        now = datetime.now(UTC).isoformat()
        with db.get_conn() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO edges (
                    kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, status, updated_at
                ) VALUES (?, ?, 'NBA', 'ML', 'LAL @ BOS', ?, 'Boston Celtics', ?, ?, 0.018, 0.10, 'sharp (2 books)', 500, 'open', ?)
                """,
                (ticker, side, future, ask, fair_prob, now),
            )

    def test_paper_immediate_taker_fill_fee_and_portfolio_kpi(self) -> None:
        self._seed_edge("KXNBAGAME-TAKER", side="YES", fair_prob=0.62, ask=0.50)
        self._seed_edge("KXNBAGAME-MAKER", side="YES", fair_prob=0.62, ask=0.50)

        with patch.object(
            kalshi.kalshi_client,
            "get_live_market_quote",
            return_value={
                "bid": 0.49,
                "ask": 0.50,
                "no_bid": 0.50,
                "no_ask": 0.51,
                "title": "Boston wins",
                "subtitle": "Boston",
            },
        ):
            taker_res = kalshi.kalshi_client.place_guarded_order(
                "KXNBAGAME-TAKER",
                Decimal("5.00"),
                strategy_name="taker_3pct",
                side="YES",
            )
            maker_res = kalshi.kalshi_client.place_guarded_order(
                "KXNBAGAME-MAKER",
                Decimal("5.00"),
                strategy_name="maker_1c_2pct",
                side="YES",
            )

        self.assertTrue(taker_res["ok"])
        self.assertEqual(taker_res["status"], "filled")
        self.assertEqual(taker_res["fee"], "0.175")
        self.assertTrue(maker_res["ok"])
        self.assertEqual(maker_res["status"], "resting")
        self.assertEqual(maker_res["fee"], "0.0438")

        # Cash = 30.00 - (5.00 + 0.175 taker) - (4.90 + 0.0438 maker resting) = 19.8812 -> 19.88
        self.assertEqual(db.get_paper_cash(), Decimal("19.88"))

        # Update live snapshot bid to 0.60 -> portfolio value of filled taker (10x) = $6.00
        db.upsert_kalshi_snapshot(
            ticker="KXNBAGAME-TAKER",
            ask=0.62,
            bid=0.60,
            meta_hydrated_at=datetime.now(UTC).isoformat(),
            updated_at=datetime.now(UTC).isoformat(),
        )
        bal = kalshi.kalshi_client.get_balance()
        self.assertEqual(bal["cash"], "19.88")
        self.assertEqual(bal["portfolio"], "6.00")

    def test_paper_live_quote_maker_fill_yes_and_no(self) -> None:
        yes_id = db.record_paper_order(
            ticker="KX-YES",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="yes",
            price="0.45",
            contracts=10,
            cost="4.50",
            fair_prob=0.55,
        )
        no_id = db.record_paper_order(
            ticker="KX-NO",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="no",
            price="0.40",
            contracts=10,
            cost="4.00",
            fair_prob=0.55,
        )

        # Quotes haven't crossed yet
        self.assertEqual(
            paper.try_fill_resting_paper_orders_for_quote("KX-YES", 0.44, 0.46), 0
        )
        self.assertEqual(
            paper.try_fill_resting_paper_orders_for_quote("KX-NO", 0.58, 0.60), 0
        )

        # YES ask drops to 0.45 -> fills YES; YES bid rises to 0.60 (NO ask = 0.40) -> fills NO
        self.assertEqual(
            paper.try_fill_resting_paper_orders_for_quote("KX-YES", 0.43, 0.45), 1
        )
        self.assertEqual(
            paper.try_fill_resting_paper_orders_for_quote("KX-NO", 0.60, 0.62), 1
        )
        self.assertEqual(db.get_paper_order(yes_id)["status"], "filled")
        self.assertEqual(db.get_paper_order(no_id)["status"], "filled")

    def test_paper_automated_settlement_void_and_stats_clv(self) -> None:
        win_id = db.record_paper_order(
            ticker="MKT-WIN",
            strategy="taker_3pct",
            order_style="taker",
            side="yes",
            price="0.50",
            contracts=10,
            cost="5.00",
            fair_prob=0.60,
            status="filled",
            fee_dollars="0.18",
        )
        loss_id = db.record_paper_order(
            ticker="MKT-LOSS",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="no",
            price="0.40",
            contracts=5,
            cost="2.00",
            fair_prob=0.55,
            status="filled",
        )
        void_id = db.record_paper_order(
            ticker="MKT-VOID",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="yes",
            price="0.50",
            contracts=4,
            cost="2.00",
            fair_prob=0.55,
            status="filled",
        )
        unfilled_id = db.record_paper_order(
            ticker="MKT-WIN",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="yes",
            price="0.35",
            contracts=5,
            cost="1.75",
            fair_prob=0.55,
            status="resting",
        )

        fake_markets = {
            "MKT-WIN": {
                "ticker": "MKT-WIN",
                "status": "finalized",
                "result": "yes",
                "yes_bid_dollars": "0.99",
                "yes_ask_dollars": "1.00",
                "last_price_dollars": "0.60",
            },
            "MKT-LOSS": {
                "ticker": "MKT-LOSS",
                "status": "settled",
                "result": "yes",
                "yes_bid_dollars": "0.99",
                "yes_ask_dollars": "1.00",
                "last_price_dollars": "0.70",  # NO closing price = 0.30 vs entry 0.40 -> -10% CLV
            },
            "MKT-VOID": {
                "ticker": "MKT-VOID",
                "status": "finalized",
                "result": "void",
                "yes_bid_dollars": "0.50",
                "yes_ask_dollars": "0.52",
            },
        }

        summary = paper.settle_paper_markets(batch_fetcher=lambda tickers: fake_markets)
        self.assertEqual(summary["checked"], 3)
        self.assertEqual(summary["settled"], 3)
        self.assertEqual(summary["canceled"], 1)

        self.assertEqual(db.get_paper_order(win_id)["status"], "settled")
        self.assertEqual(db.get_paper_order(win_id)["settled_pnl_dollars"], "4.82")
        self.assertEqual(db.get_paper_order(loss_id)["settled_pnl_dollars"], "-2.00")
        self.assertEqual(db.get_paper_order(void_id)["settled_pnl_dollars"], "0.00")
        self.assertEqual(db.get_paper_order(unfilled_id)["status"], "canceled")

        # Cash = 30.00 + 4.82 - 2.00 + 0.00 = 32.82
        self.assertEqual(db.get_paper_cash(), Decimal("32.82"))

        stats = db.get_paper_stats()
        self.assertEqual(stats["realized_pnl"], "+2.82")
        self.assertEqual(stats["wins"], 1)
        self.assertEqual(stats["losses"], 1)
        self.assertEqual(stats["win_rate_pct"], 50.0)
        self.assertEqual(stats["avg_clv_pct"], 0.0)

    def test_batch_hydrate_quotes_eliminates_n_plus_1_and_caches_empty_meta(self) -> None:
        batch_payload = {
            "T1": {"ticker": "T1", "yes_bid_dollars": "0.40", "yes_ask_dollars": "0.42", "title": "", "subtitle": ""},
            "T2": {"ticker": "T2", "yes_bid_dollars": "0.55", "yes_ask_dollars": "0.57", "title": "Game 2", "yes_sub_title": "Home"},
        }
        with patch.object(
            kalshi.kalshi_client, "fetch_markets_batch", return_value=batch_payload
        ) as mock_batch:
            q1 = stream.hydrate_quotes_batch(["T1", "T2", "T1"])
            self.assertEqual(mock_batch.call_count, 1)
            self.assertEqual(q1["T1"]["ask"], 0.42)
            self.assertEqual(q1["T2"]["subtitle"], "Home")

            # Second call hits SQLite cache without REST (even though T1 had empty title/subtitle)
            q2 = stream.hydrate_quotes_batch(["T1", "T2"])
            self.assertEqual(mock_batch.call_count, 1)
            self.assertEqual(q2["T1"]["bid"], 0.40)

            # list_resting_orders uses one batch check (0 new REST calls since cached)
            db.record_paper_order(
                ticker="T1",
                strategy="maker_1c_2pct",
                order_style="maker",
                side="yes",
                price="0.40",
                contracts=5,
                cost="2.00",
                fair_prob=0.50,
            )
            db.record_paper_order(
                ticker="T2",
                strategy="maker_1c_2pct",
                order_style="maker",
                side="no",
                price="0.40",
                contracts=5,
                cost="2.00",
                fair_prob=0.50,
            )
            orders = kalshi.kalshi_client.list_resting_orders()
            self.assertEqual(len(orders), 2)
            self.assertEqual(mock_batch.call_count, 1)

    def test_stream_async_subscribe_unsubscribe_and_fill_handling(self) -> None:
        async def _run() -> None:
            fake_ws = AsyncMock()
            subscribed: set[str] = set()
            with patch("spread.stream.hydrate_quotes_batch", return_value={}):
                msg_id = await stream._sync_ws_subscriptions(
                    fake_ws, subscribed, {"T1", "T2"}, None, 1
                )
                self.assertEqual(subscribed, {"T1", "T2"})
                self.assertEqual(msg_id, 2)
                sub_cmd = json.loads(fake_ws.send.call_args[0][0])
                self.assertEqual(sub_cmd["cmd"], "subscribe")
                self.assertEqual(sub_cmd["params"]["market_tickers"], ["T1", "T2"])

                # Unsubscribe stale T1 and add T3 using update_subscription when sid=7
                msg_id = await stream._sync_ws_subscriptions(
                    fake_ws, subscribed, {"T2", "T3"}, 7, msg_id
                )
                self.assertEqual(subscribed, {"T2", "T3"})
                sent_cmds = [json.loads(c[0][0]) for c in fake_ws.send.call_args_list[-2:]]
                self.assertEqual(sent_cmds[0]["cmd"], "update_subscription")
                self.assertEqual(sent_cmds[0]["params"]["action"], "add_markets")
                self.assertEqual(sent_cmds[0]["params"]["market_tickers"], ["T3"])
                self.assertEqual(sent_cmds[1]["cmd"], "update_subscription")
                self.assertEqual(sent_cmds[1]["params"]["action"], "remove_markets")
                self.assertEqual(sent_cmds[1]["params"]["market_tickers"], ["T1"])

            # Subscribed ack captures ticker_sid
            sid = await stream._process_ws_payload(
                {"type": "subscribed", "msg": {"channel": "ticker", "sid": 42}}, None
            )
            self.assertEqual(sid, 42)

            # Paper ticker frame updates snapshot and fills resting maker paper order
            kalshi.TRADING_MODE = "paper"
            oid = db.record_paper_order(
                ticker="WS-MKT",
                strategy="maker_1c_2pct",
                order_style="maker",
                side="yes",
                price="0.48",
                contracts=5,
                cost="2.40",
                fair_prob=0.58,
            )
            await stream._process_ws_payload(
                {
                    "type": "ticker",
                    "msg": {
                        "market_ticker": "WS-MKT",
                        "yes_bid_dollars": "0.46",
                        "yes_ask_dollars": "0.48",
                    },
                },
                sid,
            )
            self.assertEqual(db.get_paper_order(oid)["status"], "filled")

            # Prod fill frame marks order filled and invalidates balance cache
            kalshi.TRADING_MODE = "prod"
            db.record_order(
                ticker="WS-PROD",
                env="prod",
                side="yes",
                price="0.50",
                contracts=5,
                cost="2.50",
                fair_prob=0.60,
                order_id="KAL-FILL-1",
            )
            kalshi.kalshi_client._balance_raw_cache = (999999.0, {"balance": 1000})
            await stream._process_ws_payload(
                {
                    "type": "fill",
                    "msg": {"order_id": "KAL-FILL-1", "remaining_count_fp": "0.00"},
                },
                sid,
            )
            self.assertIsNone(kalshi.kalshi_client._balance_raw_cache)
            self.assertEqual(
                db.get_order_by_kalshi_id("KAL-FILL-1")["status"], "filled"
            )

        asyncio.run(_run())

    def test_http_phase3_ux_cross_tab_scan_dismiss_oob_and_paper_sync(self) -> None:
        self._seed_edge("KX-UX-1", side="YES", fair_prob=0.62, ask=0.50)
        self._seed_edge("KX-UX-2", side="NO", fair_prob=0.60, ask=0.45)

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
                self.assertIn('data-trading-mode="PAPER"', dash.text)
                self.assertIn('id="prod-confirm-modal"', dash.text)
                self.assertIn('hx-target="#view-content"', dash.text)
                self.assertIn("function isEditingContainer", dash.text)
                self.assertIn("function updateEdgeCard", dash.text)
                # updateEdgeCard was moved out of edges.html into index.html (only 1 definition)
                self.assertEqual(dash.text.count("function updateEdgeCard("), 1)
                self.assertIn('data-live-poll="edges"', dash.text)
                self.assertNotIn("every 15s", dash.text)
                self.assertIn("function pollEdgesLive(", dash.text)
                self.assertIn("function flashElement(", dash.text)
                self.assertIn("function flashCardDiff(", dash.text)
                self.assertIn("updateEdgeCard(selectEl, true)", dash.text)
                self.assertIn("function toggleBookDepth(", dash.text)
                csrf = dash.text.split('"X-CSRF-Token": "')[1].split('"')[0]

                # Positions and Orders views use non-destructive live polling & have Paper Sync button
                pos_view = client.get("/views/positions")
                self.assertEqual(pos_view.status_code, 200)
                self.assertIn('data-live-poll="positions"', pos_view.text)
                self.assertNotIn("every 10s", pos_view.text)
                self.assertIn("Sync Fills / Settle", pos_view.text)

                ord_view = client.get("/views/orders")
                self.assertEqual(ord_view.status_code, 200)
                self.assertIn('data-live-poll="orders"', ord_view.text)
                self.assertNotIn("every 10s", ord_view.text)

                # Dismiss returns OOB #toggle-dismissed-btn updating dismissed count to 1
                dis = client.post(
                    "/edges/KX-UX-1/dismiss",
                    data={"side": "YES", "edge_view": "open"},
                    headers={"X-CSRF-Token": csrf},
                )
                self.assertEqual(dis.status_code, 200)
                self.assertIn('hx-swap-oob="outerHTML"', dis.text)
                self.assertIn("View Dismissed (1)", dis.text)

                # Restore decrements dismissed count back to 0
                res = client.post(
                    "/edges/KX-UX-1/restore",
                    data={"side": "YES", "edge_view": "dismissed"},
                    headers={"X-CSRF-Token": csrf},
                )
                self.assertEqual(res.status_code, 200)
                self.assertIn('data-dismissed-count="0"', res.text)

                # POST /scan renders full Leads view_panel (works from Positions/Orders tabs)
                fake_report = scanner.ScanReport(
                    opportunities=[],
                    scanned_sports=[],
                    skipped_sports={"basketball_nba": "no open Kalshi markets"},
                    credits_used=0,
                )
                with patch(
                    "spread.app.scan_edges_with_report", return_value=fake_report
                ):
                    scan_resp = client.post(
                        "/scan",
                        data={"sports": ["basketball_nba"], "markets": ["ML"]},
                        headers={"X-CSRF-Token": csrf},
                    )
                self.assertEqual(scan_resp.status_code, 200)
                self.assertIn('id="edge-list"', scan_resp.text)
                self.assertIn('hx-swap-oob="outerHTML"', scan_resp.text)

                # POST /paper/sync triggers settlement and sets HX-Trigger: statsUpdated
                with patch(
                    "spread.paper.settle_paper_markets",
                    return_value={"checked": 2, "filled": 1, "settled": 1, "canceled": 0},
                ):
                    sync_resp = client.post(
                        "/paper/sync", headers={"X-CSRF-Token": csrf}
                    )
                self.assertEqual(sync_resp.status_code, 200)
                self.assertEqual(sync_resp.headers.get("hx-trigger"), "statsUpdated")
                self.assertIn(
                    "Synced 2 market(s): 1 filled, 1 settled, 0 canceled",
                    sync_resp.text,
                )

    def test_live_json_endpoints_for_in_place_updates(self) -> None:
        self._seed_edge("KX-LIVE-1", side="YES", fair_prob=0.62, ask=0.50)
        now_iso = datetime.now(UTC).isoformat()
        db.upsert_kalshi_snapshot(
            ticker="KX-LIVE-1",
            ask=0.50,
            bid=0.48,
            meta_hydrated_at=now_iso,
            updated_at=now_iso,
        )
        db.record_paper_order(
            ticker="KX-POS-1",
            strategy="taker_3pct",
            order_style="taker",
            side="yes",
            price="0.50",
            contracts=4,
            cost="2.00",
            fair_prob=0.60,
            status="filled",
            fee_dollars="0.08",
        )
        db.upsert_kalshi_snapshot(
            ticker="KX-POS-1",
            ask=0.56,
            bid=0.54,
            meta_hydrated_at=now_iso,
            updated_at=now_iso,
        )
        ord_id = db.record_paper_order(
            ticker="KX-ORD-1",
            strategy="maker_1c_2pct",
            order_style="maker",
            side="yes",
            price="0.45",
            contracts=3,
            cost="1.35",
            fair_prob=0.55,
            status="resting",
        )
        db.upsert_kalshi_snapshot(
            ticker="KX-ORD-1",
            ask=0.47,
            bid=0.45,
            meta_hydrated_at=now_iso,
            updated_at=now_iso,
        )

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
                e1 = client.get("/edges/live?edge_view=open")
                self.assertEqual(e1.status_code, 200)
                d1 = e1.json()
                self.assertEqual(d1["edge_view"], "open")
                item1 = d1["edges"]["KX-LIVE-1-YES"]
                self.assertEqual(item1["bid"], "0.48")
                self.assertEqual(item1["ask"], "0.50")
                self.assertEqual(item1["fair_pct"], "62.0%")
                self.assertEqual(item1["maker_price"], "0.49")
                self.assertEqual(item1["maker_edge"], "+12.6")
                self.assertTrue(item1["maker_kelly_label"].startswith("$"))
                self.assertTrue(bool(item1["taker_kelly_label"]))

                # Update live snapshot ask/bid and verify /edges/live reflects new maker/taker math
                db.upsert_kalshi_snapshot(
                    ticker="KX-LIVE-1",
                    ask=0.54,
                    bid=0.52,
                    meta_hydrated_at=datetime.now(UTC).isoformat(),
                    updated_at=datetime.now(UTC).isoformat(),
                )
                e2 = client.get("/edges/live?edge_view=open")
                self.assertEqual(e2.status_code, 200)
                item2 = e2.json()["edges"]["KX-LIVE-1-YES"]
                self.assertEqual(item2["bid"], "0.52")
                self.assertEqual(item2["ask"], "0.54")
                self.assertEqual(item2["maker_price"], "0.53")
                self.assertEqual(item2["maker_edge"], "+8.6")
                self.assertNotEqual(item2["taker_edge"], item1["taker_edge"])

                p1 = client.get("/positions/live")
                self.assertEqual(p1.status_code, 200)
                pos = p1.json()["positions"]["KX-POS-1:YES"]
                self.assertEqual(pos["bid_cents"], "54¢")
                self.assertEqual(pos["ask_cents"], "56¢")
                self.assertEqual(pos["value"], "2.16")
                self.assertEqual(pos["pnl"], "+0.08")

                db.upsert_kalshi_snapshot(
                    ticker="KX-POS-1",
                    ask=0.61,
                    bid=0.60,
                    meta_hydrated_at=datetime.now(UTC).isoformat(),
                    updated_at=datetime.now(UTC).isoformat(),
                )
                p2 = client.get("/positions/live")
                pos2 = p2.json()["positions"]["KX-POS-1:YES"]
                self.assertEqual(pos2["bid_cents"], "60¢")
                self.assertEqual(pos2["value"], "2.40")
                self.assertEqual(pos2["pnl"], "+0.32")

                o1 = client.get("/orders/live")
                self.assertEqual(o1.status_code, 200)
                ord_data = o1.json()["orders"][str(ord_id)]
                self.assertEqual(ord_data["price"], "0.45")
                self.assertEqual(ord_data["contracts"], "3")
                self.assertEqual(ord_data["cost"], "1.35")
                self.assertEqual(ord_data["bid_cents"], "45¢")
                self.assertEqual(ord_data["ask_cents"], "47¢")


if __name__ == "__main__":
    unittest.main()
