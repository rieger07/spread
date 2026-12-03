import io
import logging
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from spread import backup, config, db, security
from spread.app import app


class Phase4Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.db_path = self.tmp / "test_phase4.db"
        self._orig_db_path = db.DB_PATH
        db.DB_PATH = self.db_path
        db.init_db()
        security.login_rate_limiter._attempts.clear()

    def tearDown(self) -> None:
        db.DB_PATH = self._orig_db_path
        security.login_rate_limiter._attempts.clear()
        self.tmpdir.cleanup()

    def test_load_settings_defaults_and_bounds_validation(self) -> None:
        s = config.load_settings(env={})
        self.assertEqual(s.trading_mode, "paper")
        self.assertEqual(s.max_order_dollars, Decimal("5.00"))
        self.assertEqual(s.odds_monthly_budget, 500)
        self.assertEqual(s.odds_daily_max_credits, 16)
        self.assertEqual(s.host, "127.0.0.1")
        self.assertEqual(s.port, 8000)
        self.assertEqual(s.backup_retain, 14)

        bad_cases = [
            {"TRADING_MODE": "sandbox"},
            {"MAX_ORDER_DOLLARS": "0"},
            {"MAX_DAILY_SPEND_DOLLARS": "-5"},
            {"MIN_CASH_RESERVE_DOLLARS": "not-a-number"},
            {"SPREAD_PORT": "99999"},
            {"LOG_LEVEL": "VERBOSE"},
            {"KALSHI_API_BASE": "ftp://invalid.host"},
            {"PREVENT_DUPLICATE_TICKER": "maybe"},
            {"SPREAD_WATCHER_MIN_EDGE": "1.2"},
            {"SPREAD_BACKUP_RETAIN": "0"},
        ]
        for env in bad_cases:
            with self.subTest(env=env):
                with self.assertRaises(ValueError):
                    config.load_settings(env=env)

    def test_validate_startup_and_configure_logging(self) -> None:
        # Missing Kalshi creds in prod must fail closed
        prod_no_creds = config.load_settings(env={"TRADING_MODE": "prod"})
        with self.assertRaises(ValueError):
            prod_no_creds.validate_startup()

        # Missing PEM file on disk in prod must fail closed
        prod_missing_file = config.load_settings(
            env={
                "TRADING_MODE": "prod",
                "KALSHI_API_KEY_ID": "key-id",
                "KALSHI_PRIVATE_KEY_PATH": str(self.tmp / "nonexistent.pem"),
            }
        )
        with self.assertRaises(ValueError):
            prod_missing_file.validate_startup()

        # Valid PEM file passes startup check with prod/odds advisory warnings
        pem_file = self.tmp / "kalshi.pem"
        pem_file.write_text("dummy", encoding="utf-8")
        prod_ok = config.load_settings(
            env={
                "TRADING_MODE": "prod",
                "KALSHI_API_KEY_ID": "key-id",
                "KALSHI_PRIVATE_KEY_PATH": str(pem_file),
            }
        )
        warnings = prod_ok.validate_startup()
        self.assertTrue(any("TRADING_MODE=prod" in w for w in warnings))
        self.assertTrue(any("THE_ODDS_API_KEY" in w for w in warnings))

        spread_log = config.configure_logging("INFO")
        self.assertEqual(spread_log.level, logging.INFO)
        self.assertEqual(logging.getLogger("httpx").level, logging.WARNING)

    def test_online_sqlite_backup_and_retention(self) -> None:
        with db.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO odds_credit_usage (usage_date, credits_used, updated_at)
                VALUES ('2026-12-02', 4, '2026-12-02T00:00:00+00:00')
                """
            )
            conn.commit()

        bdir = self.tmp / "backups"
        created: list[Path] = []
        for _ in range(4):
            created.append(backup.create_backup(db_path=self.db_path, backup_dir=bdir, retain=2))

        remaining = sorted(bdir.glob("spread-*.db"))
        self.assertEqual(len(remaining), 2)
        self.assertEqual([p.name for p in remaining], [p.name for p in created[-2:]])

        with sqlite3.connect(remaining[-1]) as bconn:
            integrity = bconn.execute("PRAGMA integrity_check").fetchone()[0]
            self.assertEqual(integrity, "ok")
            credits_row = bconn.execute(
                "SELECT credits_used FROM odds_credit_usage WHERE usage_date = '2026-12-02'"
            ).fetchone()
            self.assertEqual(credits_row[0], 4)

        # CLI entrypoint also succeeds and honors --retain
        out = io.StringIO()
        with redirect_stdout(out):
            rc = backup.main(
                ["--db", str(self.db_path), "--dir", str(bdir), "--retain", "2"]
            )
        self.assertEqual(rc, 0)
        cli_path = Path(out.getvalue().strip())
        self.assertTrue(cli_path.is_file())
        self.assertEqual(len(list(bdir.glob("spread-*.db"))), 2)

        with self.assertRaises(FileNotFoundError):
            backup.create_backup(db_path=self.tmp / "missing.db", backup_dir=bdir, retain=2)

    def test_static_css_without_cdn_and_unauthenticated_login(self) -> None:
        secret = "test-secret-key-with-plenty-of-entropy-123456"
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
                css_resp = client.get("/static/app.css")
                self.assertEqual(css_resp.status_code, 200)
                self.assertIn("bg-zinc-950", css_resp.text)
                self.assertEqual(css_resp.headers.get("x-content-type-options"), "nosniff")
                self.assertIn("public", css_resp.headers.get("cache-control", ""))

                head_resp = client.head("/static/app.css")
                self.assertEqual(head_resp.status_code, 200)

                login_resp = client.get("/login")
                self.assertEqual(login_resp.status_code, 200)
                self.assertIn('/static/app.css', login_resp.text)
                self.assertNotIn("cdn.tailwindcss.com", login_resp.text)

                csrf_val = security.verify_payload(
                    client.cookies[security.CSRF_COOKIE_NAME],
                    security.get_auth_settings().csrf_signing_secret(),
                )["csrf"]
                post_login = client.post(
                    "/login",
                    data={"password": "owner-password", "csrf_token": csrf_val},
                    follow_redirects=False,
                )
                self.assertEqual(post_login.status_code, 303)

                dash_resp = client.get("/")
                self.assertEqual(dash_resp.status_code, 200)
                self.assertIn('/static/app.css', dash_resp.text)
                self.assertNotIn("cdn.tailwindcss.com", dash_resp.text)

        template_dir = Path(__file__).resolve().parent.parent / "src" / "spread" / "templates"
        for tpl in template_dir.rglob("*.html"):
            self.assertNotIn("cdn.tailwindcss.com", tpl.read_text(encoding="utf-8"))

    def test_deployment_and_docs_artifacts_present(self) -> None:
        root = Path(__file__).resolve().parent.parent
        caddy = (root / "deploy" / "Caddyfile").read_text(encoding="utf-8")
        self.assertIn("Strict-Transport-Security", caddy)
        self.assertIn("Content-Security-Policy", caddy)
        self.assertIn("reverse_proxy", caddy)

        service = (root / "deploy" / "spread.service").read_text(encoding="utf-8")
        self.assertIn("--workers 1", service)
        self.assertIn("NoNewPrivileges=true", service)

        backup_svc = (root / "deploy" / "spread-backup.service").read_text(encoding="utf-8")
        self.assertIn("spread.backup", backup_svc)
        backup_timer = (root / "deploy" / "spread-backup.timer").read_text(encoding="utf-8")
        self.assertIn("OnCalendar=", backup_timer)

        dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn('"--workers", "1"', dockerfile)
        compose = (root / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("caddy:2-alpine", compose)

        readme = (root / "README.md").read_text(encoding="utf-8")
        self.assertIn("--workers 1", readme)
        self.assertIn("spread.backup", readme)
        self.assertIn("MAX_ORDER_DOLLARS", readme)
