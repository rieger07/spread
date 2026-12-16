import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from spread.config import settings
from spread.strategy import format_contracts, format_fee_dollars
from spread.time_utils import to_utc_iso, utc_today_str

DB_PATH = settings.db_path
PAPER_STARTING_CASH = settings.paper_starting_cash


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    """Yield an auto-committed/closed SQLite connection with busy timeout."""
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA foreign_keys = ON")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    """Create tables, enable WAL mode, migrate legacy schemas, and add indexes."""
    with get_conn() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS edges (
                kalshi_ticker TEXT NOT NULL,
                side TEXT NOT NULL DEFAULT 'YES',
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
                fractional_enabled INTEGER,
                status TEXT NOT NULL DEFAULT 'open',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (kalshi_ticker, side)
            );

            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kalshi_ticker TEXT NOT NULL,
                env TEXT NOT NULL,
                strategy TEXT NOT NULL DEFAULT 'taker_3pct',
                order_style TEXT NOT NULL DEFAULT 'taker',
                side TEXT NOT NULL,
                team TEXT NOT NULL DEFAULT '',
                sport TEXT NOT NULL DEFAULT '',
                market_type TEXT NOT NULL DEFAULT '',
                matchup TEXT NOT NULL DEFAULT '',
                commence_time TEXT,
                book_source TEXT NOT NULL DEFAULT '',
                price_dollars TEXT NOT NULL,
                kalshi_ask_at_bet REAL,
                contracts REAL NOT NULL,
                cost_dollars TEXT NOT NULL,
                fee_dollars TEXT NOT NULL DEFAULT '0.00',
                fair_prob_at_bet REAL NOT NULL,
                net_edge_at_bet REAL,
                expected_ev_dollars TEXT,
                kalshi_order_id TEXT,
                status TEXT NOT NULL DEFAULT 'open',
                closing_price REAL,
                closing_captured_at TEXT,
                settled_pnl_dollars TEXT,
                settlement_result TEXT,
                order_action TEXT NOT NULL DEFAULT 'buy',
                parent_order_id INTEGER,
                exit_price_dollars TEXT,
                exit_fee_dollars TEXT NOT NULL DEFAULT '0.00',
                post_only INTEGER NOT NULL DEFAULT 0,
                filled_at TEXT,
                settled_at TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS paper_orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kalshi_ticker TEXT NOT NULL,
                strategy TEXT NOT NULL,
                order_style TEXT NOT NULL,
                side TEXT NOT NULL,
                team TEXT NOT NULL DEFAULT '',
                sport TEXT NOT NULL DEFAULT '',
                market_type TEXT NOT NULL DEFAULT '',
                matchup TEXT NOT NULL DEFAULT '',
                commence_time TEXT,
                book_source TEXT NOT NULL DEFAULT '',
                price_dollars TEXT NOT NULL,
                kalshi_ask_at_bet REAL,
                contracts REAL NOT NULL,
                cost_dollars TEXT NOT NULL,
                fee_dollars TEXT NOT NULL DEFAULT '0.00',
                fair_prob_at_bet REAL NOT NULL,
                net_edge_at_bet REAL,
                expected_ev_dollars TEXT,
                status TEXT NOT NULL DEFAULT 'resting',
                settled_pnl_dollars TEXT,
                settlement_result TEXT,
                closing_price REAL,
                closing_captured_at TEXT,
                order_action TEXT NOT NULL DEFAULT 'buy',
                parent_order_id INTEGER,
                exit_price_dollars TEXT,
                exit_fee_dollars TEXT NOT NULL DEFAULT '0.00',
                post_only INTEGER NOT NULL DEFAULT 0,
                filled_at TEXT,
                settled_at TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS kalshi_snapshots (
                ticker TEXT PRIMARY KEY,
                sport_key TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                subtitle TEXT NOT NULL DEFAULT '',
                last_bid REAL,
                last_ask REAL,
                fractional_enabled INTEGER,
                meta_hydrated_at TEXT,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sport_scans (
                sport_key TEXT PRIMARY KEY,
                last_scanned_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS odds_quota (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                requests_remaining INTEGER,
                requests_used INTEGER,
                updated_at TEXT
            );

            CREATE TABLE IF NOT EXISTS odds_credit_usage (
                usage_date TEXT PRIMARY KEY,
                credits_used INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS alert_log (
                dedup_key TEXT PRIMARY KEY,
                event_type TEXT NOT NULL,
                last_edge REAL,
                sent_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS alert_preferences (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS known_login_ips (
                ip TEXT PRIMARY KEY,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS pair_opportunities (
                pair_key TEXT PRIMARY KEY,
                pair_type TEXT NOT NULL,
                sport TEXT NOT NULL,
                matchup TEXT NOT NULL,
                commence_time TEXT NOT NULL,
                leg1_ticker TEXT NOT NULL,
                leg1_side TEXT NOT NULL,
                leg1_label TEXT NOT NULL,
                leg1_ask REAL NOT NULL,
                leg1_maker_price REAL NOT NULL,
                leg1_fractional INTEGER NOT NULL DEFAULT 0,
                leg2_ticker TEXT NOT NULL,
                leg2_side TEXT NOT NULL,
                leg2_label TEXT NOT NULL,
                leg2_ask REAL NOT NULL,
                leg2_maker_price REAL NOT NULL,
                leg2_fractional INTEGER NOT NULL DEFAULT 0,
                middle_label TEXT NOT NULL DEFAULT '',
                middle_prior_prob REAL NOT NULL DEFAULT 0.0,
                maker_total_cost REAL NOT NULL,
                maker_total_fee REAL NOT NULL,
                maker_floor_pnl REAL NOT NULL,
                maker_middle_ev REAL NOT NULL,
                taker_total_cost REAL NOT NULL,
                taker_total_fee REAL NOT NULL,
                taker_floor_pnl REAL NOT NULL,
                taker_middle_ev REAL NOT NULL,
                is_strict_arb INTEGER NOT NULL DEFAULT 0,
                is_strict_maker_arb INTEGER NOT NULL DEFAULT 0,
                is_strict_taker_arb INTEGER NOT NULL DEFAULT 0,
                mirror_note TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'open',
                updated_at TEXT NOT NULL
            );
            """
        )

        edge_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(edges)").fetchall()
        }
        if "market_type" not in edge_cols:
            conn.execute(
                "ALTER TABLE edges ADD COLUMN market_type TEXT NOT NULL DEFAULT 'ML'"
            )
        if "side" not in edge_cols:
            conn.executescript(
                """
                BEGIN;
                CREATE TABLE edges_new (
                    kalshi_ticker TEXT NOT NULL,
                    side TEXT NOT NULL DEFAULT 'YES',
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
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (kalshi_ticker, side)
                );
                INSERT INTO edges_new (
                    kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, status, updated_at
                )
                SELECT
                    kalshi_ticker, 'YES', sport, COALESCE(market_type, 'ML'), matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, status, updated_at
                FROM edges;
                DROP TABLE edges;
                ALTER TABLE edges_new RENAME TO edges;
                COMMIT;
                """
            )
            edge_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(edges)").fetchall()
            }
        if "fractional_enabled" not in edge_cols:
            conn.execute("ALTER TABLE edges ADD COLUMN fractional_enabled INTEGER")

        order_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(orders)").fetchall()
        }
        order_migrations = [
            ("strategy", "TEXT NOT NULL DEFAULT 'taker_3pct'"),
            ("order_style", "TEXT NOT NULL DEFAULT 'taker'"),
            ("status", "TEXT NOT NULL DEFAULT 'open'"),
            ("team", "TEXT NOT NULL DEFAULT ''"),
            ("sport", "TEXT NOT NULL DEFAULT ''"),
            ("market_type", "TEXT NOT NULL DEFAULT ''"),
            ("matchup", "TEXT NOT NULL DEFAULT ''"),
            ("commence_time", "TEXT"),
            ("book_source", "TEXT NOT NULL DEFAULT ''"),
            ("kalshi_ask_at_bet", "REAL"),
            ("fee_dollars", "TEXT NOT NULL DEFAULT '0.00'"),
            ("net_edge_at_bet", "REAL"),
            ("expected_ev_dollars", "TEXT"),
            ("closing_price", "REAL"),
            ("closing_captured_at", "TEXT"),
            ("settled_pnl_dollars", "TEXT"),
            ("settlement_result", "TEXT"),
            ("order_action", "TEXT NOT NULL DEFAULT 'buy'"),
            ("parent_order_id", "INTEGER"),
            ("exit_price_dollars", "TEXT"),
            ("exit_fee_dollars", "TEXT NOT NULL DEFAULT '0.00'"),
            ("post_only", "INTEGER NOT NULL DEFAULT 0"),
            ("filled_at", "TEXT"),
            ("settled_at", "TEXT"),
            ("strategy_group_id", "TEXT"),
        ]
        for col_name, col_def in order_migrations:
            if col_name not in order_cols:
                conn.execute(f"ALTER TABLE orders ADD COLUMN {col_name} {col_def}")

        paper_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(paper_orders)").fetchall()
        }
        paper_migrations = [
            ("team", "TEXT NOT NULL DEFAULT ''"),
            ("fee_dollars", "TEXT NOT NULL DEFAULT '0.00'"),
            ("settlement_result", "TEXT"),
            ("closing_price", "REAL"),
            ("filled_at", "TEXT"),
            ("settled_at", "TEXT"),
            ("sport", "TEXT NOT NULL DEFAULT ''"),
            ("market_type", "TEXT NOT NULL DEFAULT ''"),
            ("matchup", "TEXT NOT NULL DEFAULT ''"),
            ("commence_time", "TEXT"),
            ("book_source", "TEXT NOT NULL DEFAULT ''"),
            ("kalshi_ask_at_bet", "REAL"),
            ("net_edge_at_bet", "REAL"),
            ("expected_ev_dollars", "TEXT"),
            ("closing_captured_at", "TEXT"),
            ("order_action", "TEXT NOT NULL DEFAULT 'buy'"),
            ("parent_order_id", "INTEGER"),
            ("exit_price_dollars", "TEXT"),
            ("exit_fee_dollars", "TEXT NOT NULL DEFAULT '0.00'"),
            ("post_only", "INTEGER NOT NULL DEFAULT 0"),
            ("strategy_group_id", "TEXT"),
        ]
        for col_name, col_def in paper_migrations:
            if col_name not in paper_cols:
                conn.execute(f"ALTER TABLE paper_orders ADD COLUMN {col_name} {col_def}")

        _backfill_order_provenance(conn, "orders")
        _backfill_order_provenance(conn, "paper_orders")

        snap_info = conn.execute("PRAGMA table_info(kalshi_snapshots)").fetchall()
        snap_cols = {row["name"] for row in snap_info}
        if "last_bid" not in snap_cols:
            conn.execute("ALTER TABLE kalshi_snapshots ADD COLUMN last_bid REAL")
        if "title" not in snap_cols:
            conn.execute(
                "ALTER TABLE kalshi_snapshots ADD COLUMN title TEXT NOT NULL DEFAULT ''"
            )
        if "subtitle" not in snap_cols:
            conn.execute(
                "ALTER TABLE kalshi_snapshots ADD COLUMN subtitle TEXT NOT NULL DEFAULT ''"
            )

        last_ask_info = next(
            (row for row in snap_info if row["name"] == "last_ask"), None
        )
        if last_ask_info is not None and int(last_ask_info["notnull"]) == 1:
            conn.executescript(
                """
                BEGIN;
                CREATE TABLE kalshi_snapshots_new (
                    ticker TEXT PRIMARY KEY,
                    sport_key TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    subtitle TEXT NOT NULL DEFAULT '',
                    last_bid REAL,
                    last_ask REAL,
                    meta_hydrated_at TEXT,
                    updated_at TEXT NOT NULL
                );
                INSERT INTO kalshi_snapshots_new (
                    ticker, sport_key, title, subtitle, last_bid, last_ask, updated_at
                )
                SELECT
                    ticker,
                    COALESCE(sport_key, ''),
                    COALESCE(title, ''),
                    COALESCE(subtitle, ''),
                    last_bid,
                    last_ask,
                    updated_at
                FROM kalshi_snapshots;
                DROP TABLE kalshi_snapshots;
                ALTER TABLE kalshi_snapshots_new RENAME TO kalshi_snapshots;
                COMMIT;
                """
            )

        snap_cols_after = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(kalshi_snapshots)").fetchall()
        }
        if "meta_hydrated_at" not in snap_cols_after:
            conn.execute(
                "ALTER TABLE kalshi_snapshots ADD COLUMN meta_hydrated_at TEXT"
            )
        if "fractional_enabled" not in snap_cols_after:
            conn.execute(
                "ALTER TABLE kalshi_snapshots ADD COLUMN fractional_enabled INTEGER"
            )
        for snap_col, snap_def in (
            ("volume", "REAL"),
            ("volume_24h", "REAL"),
            ("open_interest", "REAL"),
            ("commence_time", "TEXT"),
        ):
            if snap_col not in snap_cols_after:
                conn.execute(
                    f"ALTER TABLE kalshi_snapshots ADD COLUMN {snap_col} {snap_def}"
                )

        pair_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(pair_opportunities)").fetchall()
        }
        for pcol, pdef in (
            ("leg1_bid", "REAL"),
            ("leg1_volume", "REAL NOT NULL DEFAULT 0.0"),
            ("leg1_volume_24h", "REAL NOT NULL DEFAULT 0.0"),
            ("leg1_open_interest", "REAL NOT NULL DEFAULT 0.0"),
            ("leg2_bid", "REAL"),
            ("leg2_volume", "REAL NOT NULL DEFAULT 0.0"),
            ("leg2_volume_24h", "REAL NOT NULL DEFAULT 0.0"),
            ("leg2_open_interest", "REAL NOT NULL DEFAULT 0.0"),
            ("min_volume", "REAL NOT NULL DEFAULT 0.0"),
            ("max_spread_cents", "REAL NOT NULL DEFAULT 0.0"),
            ("strategy_delta", "REAL NOT NULL DEFAULT 0.0"),
            ("strategy_gamma", "REAL NOT NULL DEFAULT 0.0"),
            ("lockup_hours", "REAL NOT NULL DEFAULT 0.0"),
            ("annualized_roc", "REAL"),
            ("rr_ratio", "REAL"),
        ):
            if pcol not in pair_cols:
                conn.execute(
                    f"ALTER TABLE pair_opportunities ADD COLUMN {pcol} {pdef}"
                )

        conn.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_edges_status_commence
                ON edges(status, commence_time);
            CREATE INDEX IF NOT EXISTS idx_orders_env_status_created
                ON orders(env, status, created_at);
            CREATE INDEX IF NOT EXISTS idx_orders_action_status
                ON orders(env, order_action, status);
            CREATE INDEX IF NOT EXISTS idx_orders_kalshi_order_id
                ON orders(kalshi_order_id);
            CREATE INDEX IF NOT EXISTS idx_paper_orders_status_created
                ON paper_orders(status, created_at);
            CREATE INDEX IF NOT EXISTS idx_paper_orders_action_status
                ON paper_orders(order_action, status);
            CREATE INDEX IF NOT EXISTS idx_paper_orders_ticker_status
                ON paper_orders(kalshi_ticker, status);
            CREATE INDEX IF NOT EXISTS idx_pair_opportunities_status_commence
                ON pair_opportunities(status, commence_time);
            """
        )


def _normalize_sport_label(sport: str) -> str:
    return sport.strip().split("_")[-1].upper()


def upsert_edges(
    opportunities: list,
    scanned_sports: list[str] | None = None,
    scanned_market_types: list[str] | None = None,
) -> int:
    """Upsert scanned edges and optionally expire open edges missing from rescanned sports."""
    now = datetime.now(UTC).isoformat()
    active_keys: set[tuple[str, str]] = set()
    expired_count = 0

    with get_conn() as conn:
        for e in opportunities:
            mtype = getattr(e, "market_type", "ML")
            side = str(getattr(e, "side", "YES")).strip().upper()
            frac_val = 1 if bool(getattr(e, "fractional_enabled", False)) else 0
            active_keys.add((e.kalshi_ticker, side))
            conn.execute(
                """
                INSERT INTO edges (
                    kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, fractional_enabled, status, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)
                ON CONFLICT(kalshi_ticker, side) DO UPDATE SET
                    market_type=excluded.market_type,
                    team=excluded.team,
                    kalshi_ask=excluded.kalshi_ask,
                    fair_prob=excluded.fair_prob,
                    est_fee=excluded.est_fee,
                    net_edge=excluded.net_edge,
                    book_source=excluded.book_source,
                    volume=excluded.volume,
                    fractional_enabled=excluded.fractional_enabled,
                    status=CASE WHEN edges.status = 'expired' THEN 'open' ELSE edges.status END,
                    updated_at=excluded.updated_at
                """,
                (
                    e.kalshi_ticker,
                    side,
                    e.sport,
                    mtype,
                    e.matchup,
                    to_utc_iso(e.commence_time) or e.commence_time,
                    e.team,
                    e.kalshi_ask,
                    e.fair_prob,
                    e.est_fee,
                    e.net_edge,
                    e.book_source,
                    e.volume,
                    frac_val,
                    now,
                ),
            )

        if scanned_sports:
            sport_labels = sorted(
                {_normalize_sport_label(s) for s in scanned_sports if s and s.strip()}
            )
            if sport_labels:
                s_placeholders = ",".join("?" for _ in sport_labels)
                query = (
                    f"SELECT kalshi_ticker, side FROM edges "
                    f"WHERE status = 'open' AND sport IN ({s_placeholders})"
                )
                params: list[str] = list(sport_labels)
                if scanned_market_types:
                    mtypes = sorted(
                        {m.strip().upper() for m in scanned_market_types if m and m.strip()}
                    )
                    if mtypes:
                        m_placeholders = ",".join("?" for _ in mtypes)
                        query += f" AND market_type IN ({m_placeholders})"
                        params.extend(mtypes)

                existing_open = conn.execute(query, params).fetchall()
                for row in existing_open:
                    key = (row["kalshi_ticker"], str(row["side"]).upper())
                    if key not in active_keys:
                        conn.execute(
                            """
                            UPDATE edges
                            SET status = 'expired', updated_at = ?
                            WHERE kalshi_ticker = ? AND side = ? AND status = 'open'
                            """,
                            (now, row["kalshi_ticker"], row["side"]),
                        )
                        expired_count += 1

    return expired_count


def get_edge(ticker: str, side: str = "YES") -> sqlite3.Row | None:
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM edges WHERE kalshi_ticker = ? AND UPPER(side) = ?",
            (ticker, side.strip().upper()),
        ).fetchone()


def get_edge_meta(ticker: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT team, matchup, market_type, commence_time, sport FROM edges
            WHERE kalshi_ticker = ?
            ORDER BY CASE WHEN UPPER(side) = 'YES' THEN 0 ELSE 1 END
            LIMIT 1
            """,
            (ticker,),
        ).fetchone()
    if not row:
        return None
    return {
        "team": row["team"],
        "matchup": row["matchup"],
        "market_type": row["market_type"],
        "commence_time": row["commence_time"],
        "sport": row["sport"] or "",
    }


def get_open_edges(status: str = "open") -> list[sqlite3.Row]:
    now = datetime.now(UTC).isoformat()
    target_status = "dismissed" if status == "dismissed" else "open"
    with get_conn() as conn:
        return conn.execute(
            """
            SELECT * FROM edges
            WHERE status = ? AND commence_time > ?
            ORDER BY net_edge DESC
            """,
            (target_status, now),
        ).fetchall()


def get_open_edges_for_ticker(
    ticker: str, now_iso: str | None = None
) -> list[sqlite3.Row]:
    ref_now = now_iso or datetime.now(UTC).isoformat()
    with get_conn() as conn:
        return conn.execute(
            """
            SELECT * FROM edges
            WHERE kalshi_ticker = ? AND status = 'open' AND commence_time > ?
            ORDER BY side ASC
            """,
            (ticker, ref_now),
        ).fetchall()


def count_active_dismissed_edges() -> int:
    now = datetime.now(UTC).isoformat()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM edges WHERE status = 'dismissed' AND commence_time > ?",
            (now,),
        ).fetchone()
    return int(row["cnt"]) if row else 0


def set_edge_status(ticker: str, status: str, side: str | None = None) -> None:
    with get_conn() as conn:
        if side is not None:
            conn.execute(
                "UPDATE edges SET status = ? WHERE kalshi_ticker = ? AND UPPER(side) = ?",
                (status, ticker, side.strip().upper()),
            )
        else:
            conn.execute(
                "UPDATE edges SET status = ? WHERE kalshi_ticker = ?", (status, ticker)
            )


def get_dismissed_edge_keys() -> set[tuple[str, str]]:
    """Return (kalshi_ticker, SIDE) tuples currently marked dismissed."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT kalshi_ticker, UPPER(side) AS side FROM edges WHERE status = 'dismissed'"
        ).fetchall()
    return {(str(r["kalshi_ticker"]), str(r["side"])) for r in rows}


def _pair_field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def upsert_pair_opportunities(
    opps: list[Any],
    scanned_sports: list[str] | None = None,
) -> int:
    """Upsert scanned cross-market pairs and expire missing/past-start open rows."""
    now = datetime.now(UTC).isoformat()
    active_keys: set[str] = set()
    expired_count = 0

    with get_conn() as conn:
        for p in opps:
            pair_key = str(_pair_field(p, "pair_key"))
            active_keys.add(pair_key)
            strict_maker = 1 if bool(_pair_field(p, "is_strict_maker_arb", False)) else 0
            strict_taker = 1 if bool(_pair_field(p, "is_strict_taker_arb", False)) else 0
            strict_any = (
                1
                if (strict_maker or strict_taker or bool(_pair_field(p, "is_strict_arb", False)))
                else 0
            )
            conn.execute(
                """
                INSERT INTO pair_opportunities (
                    pair_key, pair_type, sport, matchup, commence_time,
                    leg1_ticker, leg1_side, leg1_label, leg1_ask, leg1_maker_price, leg1_fractional,
                    leg1_bid, leg1_volume, leg1_volume_24h, leg1_open_interest,
                    leg2_ticker, leg2_side, leg2_label, leg2_ask, leg2_maker_price, leg2_fractional,
                    leg2_bid, leg2_volume, leg2_volume_24h, leg2_open_interest,
                    middle_label, middle_prior_prob,
                    maker_total_cost, maker_total_fee, maker_floor_pnl, maker_middle_ev,
                    taker_total_cost, taker_total_fee, taker_floor_pnl, taker_middle_ev,
                    is_strict_arb, is_strict_maker_arb, is_strict_taker_arb,
                    mirror_note,
                    min_volume, max_spread_cents, strategy_delta, strategy_gamma,
                    lockup_hours, annualized_roc, rr_ratio,
                    status, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?,
                    ?,
                    ?, ?, ?, ?,
                    ?, ?, ?,
                    'open', ?
                )
                ON CONFLICT(pair_key) DO UPDATE SET
                    pair_type=excluded.pair_type,
                    sport=excluded.sport,
                    matchup=excluded.matchup,
                    commence_time=excluded.commence_time,
                    leg1_label=excluded.leg1_label,
                    leg1_ask=excluded.leg1_ask,
                    leg1_maker_price=excluded.leg1_maker_price,
                    leg1_fractional=excluded.leg1_fractional,
                    leg1_bid=excluded.leg1_bid,
                    leg1_volume=excluded.leg1_volume,
                    leg1_volume_24h=excluded.leg1_volume_24h,
                    leg1_open_interest=excluded.leg1_open_interest,
                    leg2_label=excluded.leg2_label,
                    leg2_ask=excluded.leg2_ask,
                    leg2_maker_price=excluded.leg2_maker_price,
                    leg2_fractional=excluded.leg2_fractional,
                    leg2_bid=excluded.leg2_bid,
                    leg2_volume=excluded.leg2_volume,
                    leg2_volume_24h=excluded.leg2_volume_24h,
                    leg2_open_interest=excluded.leg2_open_interest,
                    middle_label=excluded.middle_label,
                    middle_prior_prob=excluded.middle_prior_prob,
                    maker_total_cost=excluded.maker_total_cost,
                    maker_total_fee=excluded.maker_total_fee,
                    maker_floor_pnl=excluded.maker_floor_pnl,
                    maker_middle_ev=excluded.maker_middle_ev,
                    taker_total_cost=excluded.taker_total_cost,
                    taker_total_fee=excluded.taker_total_fee,
                    taker_floor_pnl=excluded.taker_floor_pnl,
                    taker_middle_ev=excluded.taker_middle_ev,
                    is_strict_arb=excluded.is_strict_arb,
                    is_strict_maker_arb=excluded.is_strict_maker_arb,
                    is_strict_taker_arb=excluded.is_strict_taker_arb,
                    mirror_note=excluded.mirror_note,
                    min_volume=excluded.min_volume,
                    max_spread_cents=excluded.max_spread_cents,
                    strategy_delta=excluded.strategy_delta,
                    strategy_gamma=excluded.strategy_gamma,
                    lockup_hours=excluded.lockup_hours,
                    annualized_roc=excluded.annualized_roc,
                    rr_ratio=excluded.rr_ratio,
                    status=CASE
                        WHEN pair_opportunities.status = 'expired' THEN 'open'
                        ELSE pair_opportunities.status
                    END,
                    updated_at=excluded.updated_at
                """,
                (
                    pair_key,
                    str(_pair_field(p, "pair_type")),
                    str(_pair_field(p, "sport")),
                    str(_pair_field(p, "matchup")),
                    to_utc_iso(_pair_field(p, "commence_time"))
                    or str(_pair_field(p, "commence_time")),
                    str(_pair_field(p, "leg1_ticker")),
                    str(_pair_field(p, "leg1_side")).upper(),
                    str(_pair_field(p, "leg1_label")),
                    float(_pair_field(p, "leg1_ask")),
                    float(_pair_field(p, "leg1_maker_price")),
                    1 if bool(_pair_field(p, "leg1_fractional", False)) else 0,
                    _pair_field(p, "leg1_bid", None),
                    float(_pair_field(p, "leg1_volume", 0.0) or 0.0),
                    float(_pair_field(p, "leg1_volume_24h", 0.0) or 0.0),
                    float(_pair_field(p, "leg1_open_interest", 0.0) or 0.0),
                    str(_pair_field(p, "leg2_ticker")),
                    str(_pair_field(p, "leg2_side")).upper(),
                    str(_pair_field(p, "leg2_label")),
                    float(_pair_field(p, "leg2_ask")),
                    float(_pair_field(p, "leg2_maker_price")),
                    1 if bool(_pair_field(p, "leg2_fractional", False)) else 0,
                    _pair_field(p, "leg2_bid", None),
                    float(_pair_field(p, "leg2_volume", 0.0) or 0.0),
                    float(_pair_field(p, "leg2_volume_24h", 0.0) or 0.0),
                    float(_pair_field(p, "leg2_open_interest", 0.0) or 0.0),
                    str(_pair_field(p, "middle_label", "")),
                    float(_pair_field(p, "middle_prior_prob", 0.0)),
                    float(_pair_field(p, "maker_total_cost")),
                    float(_pair_field(p, "maker_total_fee")),
                    float(_pair_field(p, "maker_floor_pnl")),
                    float(_pair_field(p, "maker_middle_ev")),
                    float(_pair_field(p, "taker_total_cost")),
                    float(_pair_field(p, "taker_total_fee")),
                    float(_pair_field(p, "taker_floor_pnl")),
                    float(_pair_field(p, "taker_middle_ev")),
                    strict_any,
                    strict_maker,
                    strict_taker,
                    str(_pair_field(p, "mirror_note", "")),
                    float(_pair_field(p, "min_volume", 0.0) or 0.0),
                    float(_pair_field(p, "max_spread_cents", 0.0) or 0.0),
                    float(_pair_field(p, "strategy_delta", 0.0) or 0.0),
                    float(_pair_field(p, "strategy_gamma", 0.0) or 0.0),
                    float(_pair_field(p, "lockup_hours", 0.0) or 0.0),
                    _pair_field(p, "annualized_roc", None),
                    _pair_field(p, "rr_ratio", None),
                    now,
                ),
            )

        if scanned_sports:
            sport_labels = sorted(
                {_normalize_sport_label(s) for s in scanned_sports if s and s.strip()}
            )
            if sport_labels:
                placeholders = ",".join("?" for _ in sport_labels)
                rows = conn.execute(
                    f"""
                    SELECT pair_key FROM pair_opportunities
                    WHERE status = 'open' AND sport IN ({placeholders})
                    """,
                    sport_labels,
                ).fetchall()
                for row in rows:
                    pk = str(row["pair_key"])
                    if pk not in active_keys:
                        conn.execute(
                            """
                            UPDATE pair_opportunities
                            SET status = 'expired', updated_at = ?
                            WHERE pair_key = ? AND status = 'open'
                            """,
                            (now, pk),
                        )
                        expired_count += 1

        cur = conn.execute(
            """
            UPDATE pair_opportunities
            SET status = 'expired', updated_at = ?
            WHERE status = 'open' AND commence_time <= ?
            """,
            (now, now),
        )
        expired_count += max(0, int(cur.rowcount or 0))

    return expired_count


def get_open_pairs(status: str = "open") -> list[sqlite3.Row]:
    now = datetime.now(UTC).isoformat()
    target_status = "dismissed" if status == "dismissed" else "open"
    with get_conn() as conn:
        return conn.execute(
            """
            SELECT * FROM pair_opportunities
            WHERE status = ? AND commence_time > ?
            ORDER BY is_strict_arb DESC, maker_middle_ev DESC, commence_time ASC
            """,
            (target_status, now),
        ).fetchall()


def count_active_dismissed_pairs() -> int:
    now = datetime.now(UTC).isoformat()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM pair_opportunities WHERE status = 'dismissed' AND commence_time > ?",
            (now,),
        ).fetchone()
    return int(row["cnt"]) if row else 0


def get_pair(pair_key: str) -> sqlite3.Row | None:
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM pair_opportunities WHERE pair_key = ?",
            (pair_key,),
        ).fetchone()


def set_pair_status(pair_key: str, status: str) -> None:
    now = datetime.now(UTC).isoformat()
    with get_conn() as conn:
        conn.execute(
            "UPDATE pair_opportunities SET status = ?, updated_at = ? WHERE pair_key = ?",
            (status, now, pair_key),
        )


def get_dismissed_pair_keys() -> set[str]:
    """Return pair_keys currently marked dismissed."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT pair_key FROM pair_opportunities WHERE status = 'dismissed'"
        ).fetchall()
    return {str(r["pair_key"]) for r in rows}


def get_active_ticker_contracts(mode: str, tickers: list[str]) -> dict[str, Decimal]:
    """Return active resting/filled contract quantity keyed by Kalshi ticker."""
    unique = sorted({str(t).strip() for t in tickers if t and str(t).strip()})
    if not unique:
        return {}
    placeholders = ",".join("?" for _ in unique)
    totals: dict[str, Decimal] = {}
    with get_conn() as conn:
        if mode == "paper":
            rows = conn.execute(
                f"""
                SELECT kalshi_ticker, contracts FROM paper_orders
                WHERE kalshi_ticker IN ({placeholders})
                  AND COALESCE(order_action, 'buy') = 'buy'
                  AND status IN ('resting', 'filled')
                """,
                unique,
            ).fetchall()
        else:
            rows = conn.execute(
                f"""
                SELECT kalshi_ticker, contracts FROM orders
                WHERE env = 'prod'
                  AND kalshi_ticker IN ({placeholders})
                  AND COALESCE(order_action, 'buy') = 'buy'
                  AND COALESCE(status, 'open') IN ('open', 'filled')
                """,
                unique,
            ).fetchall()
    for row in rows:
        t = str(row["kalshi_ticker"])
        qty = _parse_contracts(row["contracts"])
        if qty > Decimal("0"):
            totals[t] = totals.get(t, Decimal("0.00")) + qty
    return totals


def record_odds_credits(credits: int, *, utc_date: str | None = None) -> int:
    if credits <= 0:
        return get_today_odds_credits(utc_date=utc_date)
    today_utc = utc_date or utc_today_str()
    now = datetime.now(UTC).isoformat()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO odds_credit_usage (usage_date, credits_used, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(usage_date) DO UPDATE SET
                credits_used = odds_credit_usage.credits_used + excluded.credits_used,
                updated_at = excluded.updated_at
            """,
            (today_utc, credits, now),
        )
        row = conn.execute(
            "SELECT credits_used FROM odds_credit_usage WHERE usage_date = ?",
            (today_utc,),
        ).fetchone()
    return int(row["credits_used"]) if row else credits


def get_today_odds_credits(*, utc_date: str | None = None) -> int:
    today_utc = utc_date or utc_today_str()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT credits_used FROM odds_credit_usage WHERE usage_date = ?",
            (today_utc,),
        ).fetchone()
    return int(row["credits_used"]) if row else 0


def get_local_daily_spend(mode: str, *, utc_date: str | None = None) -> Decimal:
    """Return today's UTC recorded non-canceled buy cost in USD for the active mode."""
    today_utc = utc_date or utc_today_str()
    with get_conn() as conn:
        if mode == "paper":
            rows = conn.execute(
                """
                SELECT cost_dollars, fee_dollars FROM paper_orders
                WHERE status != 'canceled'
                  AND COALESCE(order_action, 'buy') = 'buy'
                  AND date(created_at) = ?
                """,
                (today_utc,),
            ).fetchall()
            return sum(
                (
                    Decimal(r["cost_dollars"]) + Decimal(r["fee_dollars"] or "0.00")
                    for r in rows
                ),
                Decimal("0.00"),
            ).quantize(Decimal("0.01"))
        else:
            rows = conn.execute(
                """
                SELECT cost_dollars FROM orders
                WHERE env = 'prod'
                  AND COALESCE(status, 'open') != 'canceled'
                  AND COALESCE(order_action, 'buy') = 'buy'
                  AND date(created_at) = ?
                """,
                (today_utc,),
            ).fetchall()
            return sum(
                (Decimal(r["cost_dollars"]) for r in rows), Decimal("0.00")
            ).quantize(Decimal("0.01"))


def has_active_paper_exposure(ticker: str) -> bool:
    """Return True if a resting or filled paper buy order exists for ticker."""
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT 1 FROM paper_orders
            WHERE kalshi_ticker = ?
              AND COALESCE(order_action, 'buy') = 'buy'
              AND status IN ('resting', 'filled')
            LIMIT 1
            """,
            (ticker,),
        ).fetchone()
    return row is not None


def get_paper_cash() -> Decimal:
    """Compute paper cash: starting bankroll minus open/filled buy cost+fees plus realized PnL."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT cost_dollars, fee_dollars, settled_pnl_dollars, status,
                   COALESCE(order_action, 'buy') AS order_action
            FROM paper_orders
            """
        ).fetchall()
    locked_cost = sum(
        (
            Decimal(r["cost_dollars"]) + Decimal(r["fee_dollars"] or "0.00")
            for r in rows
            if r["order_action"] == "buy" and r["status"] in ("resting", "filled")
        ),
        Decimal("0.00"),
    )
    realized_pnl = sum(
        (
            Decimal(r["settled_pnl_dollars"])
            for r in rows
            if r["order_action"] == "buy"
            and r["status"] in ("closed", "settled")
            and r["settled_pnl_dollars"] is not None
        ),
        Decimal("0.00"),
    )
    return (PAPER_STARTING_CASH - locked_cost + realized_pnl).quantize(Decimal("0.01"))


def _lookup_edge_metadata(
    conn: sqlite3.Connection, ticker: str, side: str
) -> dict[str, Any]:
    """Fetch sport, market_type, matchup, commence_time, team, and lead metadata from edges."""
    row = conn.execute(
        """
        SELECT sport, market_type, matchup, commence_time, team, book_source, kalshi_ask, net_edge
        FROM edges
        WHERE kalshi_ticker = ? AND UPPER(side) = ?
        LIMIT 1
        """,
        (ticker, side.strip().upper()),
    ).fetchone()
    if row is None:
        row = conn.execute(
            """
            SELECT sport, market_type, matchup, commence_time, team, book_source, kalshi_ask, net_edge
            FROM edges
            WHERE kalshi_ticker = ?
            LIMIT 1
            """,
            (ticker,),
        ).fetchone()
    if row is None:
        return {
            "sport": "",
            "market_type": "",
            "matchup": "",
            "commence_time": None,
            "team": "",
            "book_source": "",
            "kalshi_ask": None,
            "net_edge": None,
        }
    return {
        "sport": row["sport"] or "",
        "market_type": row["market_type"] or "",
        "matchup": row["matchup"] or "",
        "commence_time": row["commence_time"],
        "team": row["team"] or "",
        "book_source": row["book_source"] or "",
        "kalshi_ask": float(row["kalshi_ask"]) if row["kalshi_ask"] is not None else None,
        "net_edge": float(row["net_edge"]) if row["net_edge"] is not None else None,
    }


def _backfill_order_provenance(conn: sqlite3.Connection, table: str) -> None:
    """Populate empty team and book_source on existing order rows from edges."""
    rows = conn.execute(
        f"""
        SELECT id, kalshi_ticker, side, team, book_source
        FROM {table}
        WHERE COALESCE(team, '') = '' OR COALESCE(book_source, '') = ''
        """
    ).fetchall()
    for row in rows:
        meta = _lookup_edge_metadata(
            conn, str(row["kalshi_ticker"]), str(row["side"] or "YES")
        )
        cur_team = str(row["team"] or "").strip()
        cur_source = str(row["book_source"] or "").strip()
        next_team = cur_team or str(meta["team"] or "")
        next_source = cur_source or str(meta["book_source"] or "")
        if next_team != (row["team"] or "") or next_source != (row["book_source"] or ""):
            conn.execute(
                f"UPDATE {table} SET team = ?, book_source = ? WHERE id = ?",
                (next_team, next_source, row["id"]),
            )


def _source_tier(book_source: str) -> str:
    """Normalize detailed book_source strings into sharp/consensus tier labels."""
    clean = (book_source or "").strip()
    if not clean:
        return "Unknown"
    low = clean.lower()
    if low.startswith("sharp"):
        return "sharp"
    if low.startswith("consensus"):
        return "consensus"
    return clean


def _source_depth_bucket(book_source: str) -> str:
    """Classify lead source depth into sharp (2+), sharp (1), or consensus."""
    clean = (book_source or "").strip()
    if not clean:
        return "Unknown"
    low = clean.lower()
    if low.startswith("consensus"):
        return "consensus"
    if low.startswith("sharp"):
        m_cnt = re.search(r"sharp\s*\(\s*(\d+)\s*book", low)
        if m_cnt:
            return "sharp (2+)" if int(m_cnt.group(1)) >= 2 else "sharp (1)"
        if "(" in clean and ")" in clean:
            inner = clean.split("(", 1)[1].rsplit(")", 1)[0].strip()
            parts = [p.strip() for p in inner.split(",") if p.strip()]
            if len(parts) >= 2 or "+" in inner:
                return "sharp (2+)"
        return "sharp (1)"
    return clean


def _parse_contracts(val: Any) -> Decimal:
    return Decimal(str(val or 0)).quantize(Decimal("0.01"))


def _db_contracts_value(qty: Decimal) -> int | float:
    return int(qty) if qty == qty.to_integral_value() else float(qty)


def _derive_entry_metrics(
    price: str,
    contracts: int | float | Decimal,
    fee_dollars: str,
    fair_prob: float,
    net_edge: float | None = None,
    expected_ev_dollars: str | None = None,
) -> tuple[float | None, str]:
    """Compute fallback entry net edge and expected EV ($) from order parameters."""
    price_dec = Decimal(str(price))
    contracts_dec = _parse_contracts(contracts)
    fee_dec = Decimal(str(fee_dollars or "0.00"))
    if net_edge is not None:
        eff_net_edge: float | None = round(float(net_edge), 6)
    elif contracts_dec > Decimal("0"):
        eff_net_edge = round(
            float(fair_prob) - float(price_dec) - (float(fee_dec) / float(contracts_dec)),
            6,
        )
    else:
        eff_net_edge = None

    if expected_ev_dollars is not None:
        eff_ev = f"{Decimal(str(expected_ev_dollars)):.2f}"
    else:
        ev_dec = (
            contracts_dec * (Decimal(str(fair_prob)) - price_dec) - fee_dec
        ).quantize(Decimal("0.01"))
        eff_ev = f"{ev_dec:.2f}"
    return eff_net_edge, eff_ev


def record_order(
    ticker: str,
    env: str,
    side: str,
    price: str,
    contracts: int | float | Decimal,
    cost: str,
    fair_prob: float,
    order_id: str | None,
    strategy: str = "taker_3pct",
    order_style: str = "taker",
    *,
    fee_dollars: str = "0.00",
    sport: str = "",
    market_type: str = "",
    matchup: str = "",
    commence_time: str | None = None,
    team: str = "",
    book_source: str = "",
    kalshi_ask: float | None = None,
    net_edge: float | None = None,
    expected_ev_dollars: str | None = None,
    order_action: str = "buy",
    parent_order_id: int | None = None,
    post_only: bool = False,
    strategy_group_id: str | None = None,
) -> None:
    now = datetime.now(UTC).isoformat()
    norm_action = "sell" if str(order_action).strip().lower() == "sell" else "buy"
    contracts_dec = _parse_contracts(contracts)
    contracts_val = _db_contracts_value(contracts_dec)
    with get_conn() as conn:
        meta = _lookup_edge_metadata(conn, ticker, side)
        eff_net_edge, eff_ev = _derive_entry_metrics(
            price,
            contracts_dec,
            fee_dollars,
            fair_prob,
            net_edge=net_edge,
            expected_ev_dollars=expected_ev_dollars,
        )
        eff_ask = kalshi_ask if kalshi_ask is not None else meta["kalshi_ask"]
        conn.execute(
            """
            INSERT INTO orders (
                kalshi_ticker, env, strategy, order_style, side, team,
                sport, market_type, matchup, commence_time, book_source,
                price_dollars, kalshi_ask_at_bet, contracts, cost_dollars, fee_dollars,
                fair_prob_at_bet, net_edge_at_bet, expected_ev_dollars,
                kalshi_order_id, status, order_action, parent_order_id, post_only,
                strategy_group_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?)
            """,
            (
                ticker,
                env,
                strategy,
                order_style,
                side,
                team or str(meta["team"] or ""),
                sport or str(meta["sport"] or ""),
                market_type or str(meta["market_type"] or ""),
                matchup or str(meta["matchup"] or ""),
                commence_time if commence_time is not None else meta["commence_time"],
                book_source or str(meta["book_source"] or ""),
                price,
                eff_ask,
                contracts_val,
                cost,
                fee_dollars,
                fair_prob,
                eff_net_edge,
                eff_ev,
                order_id,
                norm_action,
                parent_order_id,
                1 if post_only else 0,
                strategy_group_id,
                now,
            ),
        )


def get_order_by_kalshi_id(order_id: str) -> sqlite3.Row | None:
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM orders WHERE kalshi_order_id = ? ORDER BY id DESC LIMIT 1",
            (order_id,),
        ).fetchone()


def update_order_amended(
    order_id: str,
    price: str,
    contracts: int | float | Decimal,
    cost: str,
    *,
    fee_dollars: str | None = None,
    net_edge: float | None = None,
    expected_ev_dollars: str | None = None,
) -> None:
    contracts_val = _db_contracts_value(_parse_contracts(contracts))
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE orders
            SET price_dollars = ?,
                contracts = ?,
                cost_dollars = ?,
                fee_dollars = COALESCE(?, fee_dollars),
                net_edge_at_bet = COALESCE(?, net_edge_at_bet),
                expected_ev_dollars = COALESCE(?, expected_ev_dollars)
            WHERE kalshi_order_id = ?
            """,
            (
                price,
                contracts_val,
                cost,
                fee_dollars,
                net_edge,
                expected_ev_dollars,
                order_id,
            ),
        )


def mark_order_canceled(order_id: str) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE orders SET status = 'canceled' WHERE kalshi_order_id = ?",
            (order_id,),
        )


def mark_order_filled(order_id: str, filled_at: str | None = None) -> None:
    now = filled_at or datetime.now(UTC).isoformat()
    with get_conn() as conn:
        conn.execute(
            "UPDATE orders SET status = 'filled', filled_at = COALESCE(filled_at, ?) WHERE kalshi_order_id = ?",
            (now, order_id),
        )


def mark_order_executed(
    order_id: str,
    pnl_dollars: str | None = None,
    executed_at: str | None = None,
    fee_dollars: str | None = None,
) -> None:
    now = executed_at or datetime.now(UTC).isoformat()
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE orders
            SET status = 'executed',
                filled_at = COALESCE(filled_at, ?),
                settled_at = COALESCE(settled_at, ?),
                settled_pnl_dollars = COALESCE(?, settled_pnl_dollars),
                fee_dollars = COALESCE(?, fee_dollars)
            WHERE kalshi_order_id = ?
            """,
            (now, now, pnl_dollars, fee_dollars, order_id),
        )


def record_paper_order(
    ticker: str,
    strategy: str,
    order_style: str,
    side: str,
    price: str,
    contracts: int | float | Decimal,
    cost: str,
    fair_prob: float,
    status: str = "resting",
    fee_dollars: str = "0.00",
    filled_at: str | None = None,
    *,
    sport: str = "",
    market_type: str = "",
    matchup: str = "",
    commence_time: str | None = None,
    team: str = "",
    book_source: str = "",
    kalshi_ask: float | None = None,
    net_edge: float | None = None,
    expected_ev_dollars: str | None = None,
    order_action: str = "buy",
    parent_order_id: int | None = None,
    post_only: bool = False,
    strategy_group_id: str | None = None,
) -> int:
    now = datetime.now(UTC).isoformat()
    norm_action = "sell" if str(order_action).strip().lower() == "sell" else "buy"
    eff_filled_at = (now if status == "filled" else None) if filled_at is None else filled_at
    contracts_dec = _parse_contracts(contracts)
    contracts_val = _db_contracts_value(contracts_dec)
    with get_conn() as conn:
        meta = _lookup_edge_metadata(conn, ticker, side)
        eff_net_edge, eff_ev = _derive_entry_metrics(
            price,
            contracts_dec,
            fee_dollars,
            fair_prob,
            net_edge=net_edge,
            expected_ev_dollars=expected_ev_dollars,
        )
        eff_ask = kalshi_ask if kalshi_ask is not None else meta["kalshi_ask"]
        cur = conn.execute(
            """
            INSERT INTO paper_orders (
                kalshi_ticker, strategy, order_style, side, team,
                sport, market_type, matchup, commence_time, book_source,
                price_dollars, kalshi_ask_at_bet, contracts, cost_dollars, fee_dollars,
                fair_prob_at_bet, net_edge_at_bet, expected_ev_dollars,
                status, order_action, parent_order_id, post_only, strategy_group_id,
                filled_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ticker,
                strategy,
                order_style,
                side,
                team or str(meta["team"] or ""),
                sport or str(meta["sport"] or ""),
                market_type or str(meta["market_type"] or ""),
                matchup or str(meta["matchup"] or ""),
                commence_time if commence_time is not None else meta["commence_time"],
                book_source or str(meta["book_source"] or ""),
                price,
                eff_ask,
                contracts_val,
                cost,
                fee_dollars,
                fair_prob,
                eff_net_edge,
                eff_ev,
                status,
                norm_action,
                parent_order_id,
                1 if post_only else 0,
                strategy_group_id,
                eff_filled_at,
                now,
            ),
        )
        if cur.lastrowid is None:
            raise RuntimeError("Failed to retrieve paper order row ID")
        return int(cur.lastrowid)


def mark_paper_order_filled(order_id: int, filled_at: str | None = None) -> None:
    now = filled_at or datetime.now(UTC).isoformat()
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE paper_orders
            SET status = 'filled', filled_at = COALESCE(filled_at, ?)
            WHERE id = ? AND status = 'resting'
            """,
            (now, order_id),
        )


def mark_paper_order_executed(
    order_id: int,
    pnl_dollars: str | None = None,
    executed_at: str | None = None,
) -> None:
    now = executed_at or datetime.now(UTC).isoformat()
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE paper_orders
            SET status = 'executed',
                filled_at = COALESCE(filled_at, ?),
                settled_at = COALESCE(settled_at, ?),
                settled_pnl_dollars = COALESCE(?, settled_pnl_dollars)
            WHERE id = ? AND status = 'resting'
            """,
            (now, now, pnl_dollars, order_id),
        )


def settle_paper_order(
    order_id: int,
    pnl_dollars: str,
    result: str,
    closing_price: float | None = None,
    settled_at: str | None = None,
) -> None:
    now = settled_at or datetime.now(UTC).isoformat()
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE paper_orders
            SET status = 'settled',
                settled_pnl_dollars = ?,
                settlement_result = ?,
                closing_price = COALESCE(closing_price, ?),
                settled_at = ?
            WHERE id = ?
            """,
            (pnl_dollars, result, closing_price, now, order_id),
        )


def get_paper_orders(
    statuses: tuple[str, ...] = ("resting",),
    *,
    order_action: str | None = None,
) -> list[sqlite3.Row]:
    placeholders = ",".join("?" for _ in statuses)
    query = f"SELECT * FROM paper_orders WHERE status IN ({placeholders})"
    params: list[Any] = list(statuses)
    if order_action is not None:
        query += " AND COALESCE(order_action, 'buy') = ?"
        params.append(order_action.strip().lower())
    query += " ORDER BY id DESC"
    with get_conn() as conn:
        return conn.execute(query, params).fetchall()


def get_paper_resting_buy_locked() -> Decimal:
    """Return total cost + fee currently locked in resting paper buy orders."""
    try:
        with get_conn() as conn:
            rows = conn.execute(
                """
                SELECT cost_dollars, fee_dollars
                FROM paper_orders
                WHERE status = 'resting'
                  AND COALESCE(order_action, 'buy') = 'buy'
                """
            ).fetchall()
    except sqlite3.OperationalError:
        return Decimal("0.00")
    total = sum(
        (
            Decimal(r["cost_dollars"]) + Decimal(r["fee_dollars"] or "0.00")
            for r in rows
        ),
        Decimal("0.00"),
    )
    return total.quantize(Decimal("0.01"))


def get_paper_order(order_id: int) -> sqlite3.Row | None:
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM paper_orders WHERE id = ?", (order_id,)
        ).fetchone()


def count_daily_paper_auto_trades(utc_day: str | None = None) -> int:
    """Count non-canceled paper buy orders placed by auto-trade on a UTC day (YYYY-MM-DD)."""
    day_prefix = (utc_day or datetime.now(UTC).strftime("%Y-%m-%d")).strip()
    try:
        with get_conn() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM paper_orders
                WHERE strategy_group_id LIKE 'auto_trade:%'
                  AND COALESCE(order_action, 'buy') = 'buy'
                  AND status != 'canceled'
                  AND created_at LIKE ?
                """,
                (f"{day_prefix}%",),
            ).fetchone()
        return int(row["cnt"]) if row is not None else 0
    except sqlite3.OperationalError:
        return 0


def get_resting_sell_contracts(
    mode: str,
    ticker: str,
    side: str,
    *,
    exclude_order_id: int | str | None = None,
) -> Decimal:
    """Return total resting SELL contracts on (ticker, side) for paper or prod."""
    norm_side = side.strip().upper()
    with get_conn() as conn:
        if mode == "paper":
            query = (
                "SELECT contracts FROM paper_orders "
                "WHERE kalshi_ticker = ? AND UPPER(side) = ? "
                "AND status = 'resting' AND COALESCE(order_action, 'buy') = 'sell'"
            )
            params: list[Any] = [ticker, norm_side]
            if exclude_order_id is not None:
                query += " AND id != ?"
                params.append(int(exclude_order_id))
        else:
            query = (
                "SELECT contracts FROM orders "
                "WHERE env = 'prod' AND kalshi_ticker = ? AND UPPER(side) = ? "
                "AND COALESCE(status, 'open') = 'open' AND COALESCE(order_action, 'buy') = 'sell'"
            )
            params = [ticker, norm_side]
            if exclude_order_id is not None:
                query += " AND kalshi_order_id != ?"
                params.append(str(exclude_order_id))
        rows = conn.execute(query, params).fetchall()
    return sum((_parse_contracts(r["contracts"]) for r in rows), Decimal("0.00")).quantize(
        Decimal("0.01")
    )


def get_filled_buy_contracts(mode: str, ticker: str, side: str) -> Decimal:
    """Return total filled BUY contracts on (ticker, side)."""
    norm_side = side.strip().upper()
    with get_conn() as conn:
        if mode == "paper":
            rows = conn.execute(
                """
                SELECT contracts FROM paper_orders
                WHERE kalshi_ticker = ? AND UPPER(side) = ?
                  AND status = 'filled' AND COALESCE(order_action, 'buy') = 'buy'
                """,
                (ticker, norm_side),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT contracts FROM orders
                WHERE env = 'prod' AND kalshi_ticker = ? AND UPPER(side) = ?
                  AND COALESCE(status, 'open') = 'filled'
                  AND COALESCE(order_action, 'buy') = 'buy'
                """,
                (ticker, norm_side),
            ).fetchall()
    return sum((_parse_contracts(r["contracts"]) for r in rows), Decimal("0.00")).quantize(
        Decimal("0.01")
    )


def get_active_buy_order_for_ticker(
    mode: str, ticker: str, side: str
) -> sqlite3.Row | None:
    """Return the most recent active BUY order row for (ticker, side)."""
    norm_side = side.strip().upper()
    with get_conn() as conn:
        if mode == "paper":
            return conn.execute(
                """
                SELECT * FROM paper_orders
                WHERE kalshi_ticker = ? AND UPPER(side) = ?
                  AND COALESCE(order_action, 'buy') = 'buy'
                  AND status = 'filled'
                ORDER BY id DESC LIMIT 1
                """,
                (ticker, norm_side),
            ).fetchone()
        return conn.execute(
            """
            SELECT * FROM orders
            WHERE env = 'prod' AND kalshi_ticker = ? AND UPPER(side) = ?
              AND COALESCE(order_action, 'buy') = 'buy'
              AND COALESCE(status, 'open') IN ('filled', 'open')
            ORDER BY CASE WHEN COALESCE(status, 'open') = 'filled' THEN 0 ELSE 1 END, id DESC
            LIMIT 1
            """,
            (ticker, norm_side),
        ).fetchone()


MM_STRATEGY_NAME = "mm_twosided"


def has_non_mm_active_exposure(mode: str, ticker: str) -> bool:
    """Return True if a non-MM directional/pair order or position is active on ticker."""
    with get_conn() as conn:
        if mode == "paper":
            row = conn.execute(
                """
                SELECT 1 FROM paper_orders
                WHERE kalshi_ticker = ?
                  AND COALESCE(order_action, 'buy') = 'buy'
                  AND status IN ('resting', 'filled')
                  AND COALESCE(strategy, '') != ?
                LIMIT 1
                """,
                (ticker, MM_STRATEGY_NAME),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT 1 FROM orders
                WHERE env = 'prod'
                  AND kalshi_ticker = ?
                  AND COALESCE(order_action, 'buy') = 'buy'
                  AND COALESCE(status, 'open') IN ('open', 'filled')
                  AND COALESCE(strategy, '') != ?
                LIMIT 1
                """,
                (ticker, MM_STRATEGY_NAME),
            ).fetchone()
    return row is not None


def get_resting_mm_orders(
    mode: str, ticker: str | None = None
) -> list[sqlite3.Row]:
    """Return all resting/open two-sided MM buy quotes for paper or prod."""
    with get_conn() as conn:
        if mode == "paper":
            query = (
                "SELECT * FROM paper_orders "
                "WHERE status = 'resting' "
                "AND COALESCE(order_action, 'buy') = 'buy' "
                "AND strategy = ?"
            )
            params: list[Any] = [MM_STRATEGY_NAME]
        else:
            query = (
                "SELECT * FROM orders "
                "WHERE env = 'prod' "
                "AND COALESCE(status, 'open') = 'open' "
                "AND COALESCE(order_action, 'buy') = 'buy' "
                "AND strategy = ?"
            )
            params = [MM_STRATEGY_NAME]
        if ticker is not None:
            query += " AND kalshi_ticker = ?"
            params.append(ticker)
        query += " ORDER BY id DESC"
        return conn.execute(query, params).fetchall()


def get_active_mm_tickers(mode: str) -> list[str]:
    """Return sorted distinct tickers with active resting or filled MM orders."""
    with get_conn() as conn:
        if mode == "paper":
            rows = conn.execute(
                """
                SELECT DISTINCT kalshi_ticker FROM paper_orders
                WHERE strategy = ?
                  AND COALESCE(order_action, 'buy') = 'buy'
                  AND status IN ('resting', 'filled')
                ORDER BY kalshi_ticker ASC
                """,
                (MM_STRATEGY_NAME,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT DISTINCT kalshi_ticker FROM orders
                WHERE env = 'prod'
                  AND strategy = ?
                  AND COALESCE(order_action, 'buy') = 'buy'
                  AND COALESCE(status, 'open') IN ('open', 'filled')
                ORDER BY kalshi_ticker ASC
                """,
                (MM_STRATEGY_NAME,),
            ).fetchall()
    return [str(r["kalshi_ticker"]) for r in rows if r["kalshi_ticker"]]


def get_mm_inventory(mode: str, ticker: str) -> dict[str, Any]:
    """Summarize filled & resting two-sided MM inventory and exposure for a ticker."""
    with get_conn() as conn:
        if mode == "paper":
            rows = conn.execute(
                """
                SELECT * FROM paper_orders
                WHERE kalshi_ticker = ?
                  AND strategy = ?
                  AND COALESCE(order_action, 'buy') = 'buy'
                  AND status IN ('resting', 'filled')
                ORDER BY id ASC
                """,
                (ticker, MM_STRATEGY_NAME),
            ).fetchall()
            resting_status = "resting"
        else:
            rows = conn.execute(
                """
                SELECT * FROM orders
                WHERE env = 'prod'
                  AND kalshi_ticker = ?
                  AND strategy = ?
                  AND COALESCE(order_action, 'buy') = 'buy'
                  AND COALESCE(status, 'open') IN ('open', 'filled')
                ORDER BY id ASC
                """,
                (ticker, MM_STRATEGY_NAME),
            ).fetchall()
            resting_status = "open"

    yes_qty = Decimal("0.00")
    no_qty = Decimal("0.00")
    yes_cost = Decimal("0.00")
    no_cost = Decimal("0.00")
    resting_yes_qty = Decimal("0.00")
    resting_no_qty = Decimal("0.00")
    resting_yes_orders: list[dict[str, Any]] = []
    resting_no_orders: list[dict[str, Any]] = []
    total_exposure = Decimal("0.00")

    for r in rows:
        side = str(r["side"] or "YES").strip().upper()
        status = str(r["status"] or resting_status).strip().lower()
        qty = _parse_contracts(r["contracts"])
        cost = Decimal(str(r["cost_dollars"] or "0.00"))
        price = Decimal(str(r["price_dollars"] or "0.00")).quantize(Decimal("0.01"))
        total_exposure += cost

        if status == "filled":
            if side == "YES":
                yes_qty += qty
                yes_cost += cost
            elif side == "NO":
                no_qty += qty
                no_cost += cost
        elif status == resting_status:
            oid = str(r["id"]) if mode == "paper" else str(r["kalshi_order_id"] or "")
            entry = {
                "order_id": oid,
                "side": side,
                "price": price,
                "contracts": qty,
                "cost": cost,
            }
            if side == "YES":
                resting_yes_qty += qty
                resting_yes_orders.append(entry)
            elif side == "NO":
                resting_no_qty += qty
                resting_no_orders.append(entry)

    avg_yes = (
        (yes_cost / yes_qty).quantize(Decimal("0.0001"))
        if yes_qty > Decimal("0")
        else None
    )
    avg_no = (
        (no_cost / no_qty).quantize(Decimal("0.0001"))
        if no_qty > Decimal("0")
        else None
    )

    return {
        "ticker": ticker,
        "yes_contracts": yes_qty.quantize(Decimal("0.01")),
        "no_contracts": no_qty.quantize(Decimal("0.01")),
        "avg_yes_entry": avg_yes,
        "avg_no_entry": avg_no,
        "resting_yes_contracts": resting_yes_qty.quantize(Decimal("0.01")),
        "resting_no_contracts": resting_no_qty.quantize(Decimal("0.01")),
        "resting_yes_orders": resting_yes_orders,
        "resting_no_orders": resting_no_orders,
        "total_exposure_dollars": total_exposure.quantize(Decimal("0.01")),
    }


def get_mm_daily_realized_pnl(
    mode: str, *, utc_date: str | None = None
) -> Decimal:
    """Return UTC-day realized P&L across settled/closed mm_twosided orders."""
    today_prefix = utc_date or datetime.now(UTC).strftime("%Y-%m-%d")
    with get_conn() as conn:
        if mode == "paper":
            rows = conn.execute(
                """
                SELECT settled_pnl_dollars FROM paper_orders
                WHERE strategy = ?
                  AND COALESCE(order_action, 'buy') = 'buy'
                  AND status IN ('settled', 'closed')
                  AND settled_pnl_dollars IS NOT NULL
                  AND COALESCE(settled_at, created_at) LIKE ?
                """,
                (MM_STRATEGY_NAME, f"{today_prefix}%"),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT settled_pnl_dollars FROM orders
                WHERE env = 'prod'
                  AND strategy = ?
                  AND COALESCE(order_action, 'buy') = 'buy'
                  AND COALESCE(status, 'open') IN ('settled', 'closed')
                  AND settled_pnl_dollars IS NOT NULL
                  AND COALESCE(settled_at, created_at) LIKE ?
                """,
                (MM_STRATEGY_NAME, f"{today_prefix}%"),
            ).fetchall()
    total = sum(
        (Decimal(str(r["settled_pnl_dollars"])) for r in rows),
        Decimal("0.00"),
    )
    return total.quantize(Decimal("0.01"))


def amend_paper_order(
    order_id: int,
    price: str,
    contracts: int | float | Decimal,
    cost: str,
    *,
    fee_dollars: str | None = None,
    net_edge: float | None = None,
    expected_ev_dollars: str | None = None,
) -> None:
    contracts_val = _db_contracts_value(_parse_contracts(contracts))
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE paper_orders
            SET price_dollars = ?,
                contracts = ?,
                cost_dollars = ?,
                fee_dollars = COALESCE(?, fee_dollars),
                net_edge_at_bet = COALESCE(?, net_edge_at_bet),
                expected_ev_dollars = COALESCE(?, expected_ev_dollars)
            WHERE id = ?
            """,
            (
                price,
                contracts_val,
                cost,
                fee_dollars,
                net_edge,
                expected_ev_dollars,
                order_id,
            ),
        )


def cancel_paper_order(order_id: int) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE paper_orders SET status = 'canceled' WHERE id = ?", (order_id,)
        )


def _close_position_fifo(
    conn: sqlite3.Connection,
    table: str,
    rows: list[sqlite3.Row],
    exit_price: Decimal,
    to_close: Decimal,
    exit_fee: Decimal,
    now: str,
    *,
    is_prod: bool,
) -> Decimal:
    exit_fee_dec = Decimal(str(exit_fee or "0.00"))
    exit_fee_quant = (
        Decimal("0.0001")
        if exit_fee_dec != exit_fee_dec.quantize(Decimal("0.01"))
        else Decimal("0.01")
    )
    remaining = to_close
    remaining_exit_fee = exit_fee_dec
    total_pnl = Decimal("0.00")

    for r in rows:
        if remaining <= Decimal("0.00"):
            break
        row_qty = _parse_contracts(r["contracts"])
        if row_qty <= Decimal("0.00"):
            continue
        row_cost = Decimal(r["cost_dollars"])
        row_fee = Decimal(r["fee_dollars"] or "0.00")
        row_keys = set(r.keys())
        prev_exit_fee = Decimal(
            (r["exit_fee_dollars"] if "exit_fee_dollars" in row_keys else "0.00")
            or "0.00"
        )
        take_qty = row_qty if row_qty <= remaining else remaining
        if take_qty == remaining:
            lot_exit_fee = remaining_exit_fee
        else:
            lot_exit_fee = (exit_fee_dec * take_qty / to_close).quantize(exit_fee_quant)
        remaining_exit_fee -= lot_exit_fee

        if row_qty <= remaining:
            proceeds = (exit_price * row_qty).quantize(Decimal("0.01"))
            tot_lot_exit_fee = prev_exit_fee + lot_exit_fee
            pnl = (proceeds - row_cost - row_fee - tot_lot_exit_fee).quantize(
                Decimal("0.01")
            )
            total_pnl += pnl
            conn.execute(
                f"""
                UPDATE {table}
                SET status = 'closed',
                    settled_pnl_dollars = ?,
                    exit_price_dollars = ?,
                    exit_fee_dollars = ?,
                    settled_at = ?
                WHERE id = ?
                """,
                (
                    f"{pnl:.2f}",
                    f"{exit_price:.2f}",
                    format_fee_dollars(tot_lot_exit_fee),
                    now,
                    r["id"],
                ),
            )
            remaining = (remaining - row_qty).quantize(Decimal("0.01"))
        else:
            kept_qty = (row_qty - remaining).quantize(Decimal("0.01"))
            kept_cost = (Decimal(r["price_dollars"]) * kept_qty).quantize(
                Decimal("0.01")
            )
            closed_cost = (row_cost - kept_cost).quantize(Decimal("0.01"))
            fee_quant = (
                Decimal("0.0001")
                if row_fee != row_fee.quantize(Decimal("0.01"))
                else Decimal("0.01")
            )
            closed_fee = (row_fee * remaining / row_qty).quantize(fee_quant)
            kept_fee = row_fee - closed_fee
            kept_fee_str = format_fee_dollars(kept_fee)
            closed_fee_str = format_fee_dollars(closed_fee)
            _, kept_ev = _derive_entry_metrics(
                str(r["price_dollars"]),
                kept_qty,
                kept_fee_str,
                float(r["fair_prob_at_bet"]),
            )
            _, closed_ev = _derive_entry_metrics(
                str(r["price_dollars"]),
                remaining,
                closed_fee_str,
                float(r["fair_prob_at_bet"]),
            )
            proceeds = (exit_price * remaining).quantize(Decimal("0.01"))
            pnl = (proceeds - closed_cost - closed_fee - lot_exit_fee).quantize(
                Decimal("0.01")
            )
            total_pnl += pnl
            conn.execute(
                f"""
                UPDATE {table}
                SET contracts = ?, cost_dollars = ?, fee_dollars = ?, expected_ev_dollars = ?
                WHERE id = ?
                """,
                (
                    _db_contracts_value(kept_qty),
                    f"{kept_cost:.2f}",
                    kept_fee_str,
                    kept_ev,
                    r["id"],
                ),
            )
            parent_val = (
                (r["parent_order_id"] if "parent_order_id" in row_keys else None)
                or (r["id"] if is_prod else None)
            )
            post_only_val = int(r["post_only"]) if "post_only" in row_keys else 0
            if is_prod:
                conn.execute(
                    """
                    INSERT INTO orders (
                        kalshi_ticker, env, strategy, order_style, side, team,
                        sport, market_type, matchup, commence_time, book_source,
                        price_dollars, kalshi_ask_at_bet, contracts, cost_dollars, fee_dollars,
                        fair_prob_at_bet, net_edge_at_bet, expected_ev_dollars,
                        kalshi_order_id, status, settled_pnl_dollars,
                        closing_price, closing_captured_at,
                        order_action, parent_order_id, exit_price_dollars, exit_fee_dollars,
                        post_only, filled_at, settled_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'closed', ?, ?, ?, 'buy', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        r["kalshi_ticker"],
                        r["env"],
                        r["strategy"],
                        r["order_style"],
                        r["side"],
                        r["team"] or "",
                        r["sport"],
                        r["market_type"],
                        r["matchup"],
                        r["commence_time"],
                        r["book_source"] or "",
                        r["price_dollars"],
                        r["kalshi_ask_at_bet"],
                        _db_contracts_value(remaining),
                        f"{closed_cost:.2f}",
                        closed_fee_str,
                        r["fair_prob_at_bet"],
                        r["net_edge_at_bet"],
                        closed_ev,
                        f"{pnl:.2f}",
                        r["closing_price"],
                        r["closing_captured_at"],
                        parent_val,
                        f"{exit_price:.2f}",
                        format_fee_dollars(lot_exit_fee),
                        post_only_val,
                        r["filled_at"],
                        now,
                        r["created_at"],
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO paper_orders (
                        kalshi_ticker, strategy, order_style, side, team,
                        sport, market_type, matchup, commence_time, book_source,
                        price_dollars, kalshi_ask_at_bet, contracts, cost_dollars, fee_dollars,
                        fair_prob_at_bet, net_edge_at_bet, expected_ev_dollars,
                        status, settled_pnl_dollars,
                        closing_price, closing_captured_at,
                        order_action, parent_order_id, exit_price_dollars, exit_fee_dollars,
                        post_only, filled_at, settled_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'closed', ?, ?, ?, 'buy', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        r["kalshi_ticker"],
                        r["strategy"],
                        r["order_style"],
                        r["side"],
                        r["team"] or "",
                        r["sport"],
                        r["market_type"],
                        r["matchup"],
                        r["commence_time"],
                        r["book_source"] or "",
                        r["price_dollars"],
                        r["kalshi_ask_at_bet"],
                        _db_contracts_value(remaining),
                        f"{closed_cost:.2f}",
                        closed_fee_str,
                        r["fair_prob_at_bet"],
                        r["net_edge_at_bet"],
                        closed_ev,
                        f"{pnl:.2f}",
                        r["closing_price"],
                        r["closing_captured_at"],
                        parent_val,
                        f"{exit_price:.2f}",
                        format_fee_dollars(lot_exit_fee),
                        post_only_val,
                        r["filled_at"],
                        now,
                        r["created_at"],
                    ),
                )
            remaining = Decimal("0.00")

    return total_pnl.quantize(Decimal("0.01"))


def close_paper_position(
    ticker: str,
    exit_price: Decimal,
    contracts: int | float | Decimal | None = None,
    *,
    exit_fee: Decimal = Decimal("0.00"),
    side: str | None = None,
    closed_at: str | None = None,
) -> Decimal:
    """Close filled paper BUY contracts FIFO (all or a partial quantity) and return realized PnL."""
    now = closed_at or datetime.now(UTC).isoformat()
    with get_conn() as conn:
        query = (
            "SELECT * FROM paper_orders "
            "WHERE kalshi_ticker = ? AND status = 'filled' "
            "AND COALESCE(order_action, 'buy') = 'buy'"
        )
        params: list[Any] = [ticker]
        if side is not None:
            query += " AND UPPER(side) = ?"
            params.append(side.strip().upper())
        query += " ORDER BY id ASC"
        rows = conn.execute(query, params).fetchall()
        total_filled = sum((_parse_contracts(r["contracts"]) for r in rows), Decimal("0.00"))
        if total_filled <= Decimal("0.00"):
            raise ValueError(f"No filled paper position found for {ticker}")

        to_close = total_filled if contracts is None else _parse_contracts(contracts)
        if to_close <= Decimal("0.00") or to_close > total_filled:
            raise ValueError(
                f"Requested close qty {format_contracts(to_close)} exceeds open paper position {format_contracts(total_filled)}"
            )

        return _close_position_fifo(
            conn,
            "paper_orders",
            rows,
            exit_price,
            to_close,
            exit_fee,
            now,
            is_prod=False,
        )


def close_prod_position(
    ticker: str,
    exit_price: Decimal,
    contracts: int | float | Decimal | None = None,
    *,
    exit_fee: Decimal = Decimal("0.00"),
    side: str | None = None,
    closed_at: str | None = None,
) -> Decimal | None:
    """Close tracked prod BUY contracts FIFO when an exit fills, returning realized PnL or None."""
    now = closed_at or datetime.now(UTC).isoformat()
    with get_conn() as conn:
        query = (
            "SELECT * FROM orders "
            "WHERE env = 'prod' AND kalshi_ticker = ? "
            "AND COALESCE(order_action, 'buy') = 'buy' "
            "AND COALESCE(status, 'open') IN ('filled', 'open')"
        )
        params: list[Any] = [ticker]
        if side is not None:
            query += " AND UPPER(side) = ?"
            params.append(side.strip().upper())
        query += (
            " ORDER BY CASE WHEN COALESCE(status, 'open') = 'filled' THEN 0 ELSE 1 END, id ASC"
        )
        rows = conn.execute(query, params).fetchall()
        total_avail = sum((_parse_contracts(r["contracts"]) for r in rows), Decimal("0.00"))
        if total_avail <= Decimal("0.00"):
            return None

        req_close = total_avail if contracts is None else _parse_contracts(contracts)
        to_close = min(total_avail, req_close)
        if to_close <= Decimal("0.00"):
            return None

        return _close_position_fifo(
            conn,
            "orders",
            rows,
            exit_price,
            to_close,
            exit_fee,
            now,
            is_prod=True,
        )


def get_paper_stats() -> dict[str, object]:
    """Return realized PnL, win rate, and average CLV across closed/settled paper trades."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT price_dollars, settled_pnl_dollars, closing_price
            FROM paper_orders
            WHERE status IN ('closed', 'settled')
              AND COALESCE(order_action, 'buy') = 'buy'
            """
        ).fetchall()

    realized = sum(
        (
            Decimal(r["settled_pnl_dollars"])
            for r in rows
            if r["settled_pnl_dollars"] is not None
        ),
        Decimal("0.00"),
    ).quantize(Decimal("0.01"))
    wins = sum(
        1
        for r in rows
        if r["settled_pnl_dollars"] is not None
        and Decimal(r["settled_pnl_dollars"]) > Decimal("0.00")
    )
    losses = sum(
        1
        for r in rows
        if r["settled_pnl_dollars"] is not None
        and Decimal(r["settled_pnl_dollars"]) < Decimal("0.00")
    )
    decided = wins + losses
    win_rate_pct = round((wins / decided) * 100.0, 1) if decided > 0 else None
    clv_vals = [
        (float(r["closing_price"]) - float(r["price_dollars"])) * 100.0
        for r in rows
        if r["closing_price"] is not None
    ]
    avg_clv_pct = round(sum(clv_vals) / len(clv_vals), 2) if clv_vals else None
    return {
        "realized_pnl": f"{realized:+.2f}",
        "realized_pnl_positive": realized >= Decimal("0.00"),
        "settled_count": len(rows),
        "wins": wins,
        "losses": losses,
        "win_rate_pct": win_rate_pct,
        "avg_clv_pct": avg_clv_pct,
    }


def get_last_kalshi_ask(ticker: str) -> float | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT last_ask FROM kalshi_snapshots WHERE ticker = ?", (ticker,)
        ).fetchone()
    return float(row["last_ask"]) if row and row["last_ask"] is not None else None


def get_kalshi_quote(ticker: str) -> dict[str, float | str | bool | None]:
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT last_bid, last_ask, title, subtitle, fractional_enabled,
                   volume, volume_24h, open_interest, commence_time,
                   meta_hydrated_at, updated_at
            FROM kalshi_snapshots WHERE ticker = ?
            """,
            (ticker,),
        ).fetchone()
    if not row:
        return {
            "bid": None,
            "ask": None,
            "title": "",
            "subtitle": "",
            "fractional_enabled": None,
            "volume": None,
            "volume_24h": None,
            "open_interest": None,
            "commence_time": None,
            "meta_hydrated_at": None,
            "updated_at": None,
        }
    return {
        "bid": float(row["last_bid"]) if row["last_bid"] is not None else None,
        "ask": float(row["last_ask"]) if row["last_ask"] is not None else None,
        "title": row["title"] or "",
        "subtitle": row["subtitle"] or "",
        "fractional_enabled": (
            bool(row["fractional_enabled"])
            if row["fractional_enabled"] is not None
            else None
        ),
        "volume": float(row["volume"]) if row["volume"] is not None else None,
        "volume_24h": float(row["volume_24h"]) if row["volume_24h"] is not None else None,
        "open_interest": (
            float(row["open_interest"]) if row["open_interest"] is not None else None
        ),
        "commence_time": row["commence_time"],
        "meta_hydrated_at": row["meta_hydrated_at"],
        "updated_at": row["updated_at"],
    }


def get_kalshi_quotes(
    tickers: list[str],
) -> dict[str, dict[str, float | str | bool | None]]:
    unique = sorted({t for t in tickers if t})
    if not unique:
        return {}
    placeholders = ",".join("?" for _ in unique)
    with get_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT ticker, last_bid, last_ask, title, subtitle, fractional_enabled,
                   volume, volume_24h, open_interest, commence_time,
                   meta_hydrated_at, updated_at
            FROM kalshi_snapshots WHERE ticker IN ({placeholders})
            """,
            unique,
        ).fetchall()
    return {
        r["ticker"]: {
            "bid": float(r["last_bid"]) if r["last_bid"] is not None else None,
            "ask": float(r["last_ask"]) if r["last_ask"] is not None else None,
            "title": r["title"] or "",
            "subtitle": r["subtitle"] or "",
            "fractional_enabled": (
                bool(r["fractional_enabled"])
                if r["fractional_enabled"] is not None
                else None
            ),
            "volume": float(r["volume"]) if r["volume"] is not None else None,
            "volume_24h": float(r["volume_24h"]) if r["volume_24h"] is not None else None,
            "open_interest": (
                float(r["open_interest"]) if r["open_interest"] is not None else None
            ),
            "commence_time": r["commence_time"],
            "meta_hydrated_at": r["meta_hydrated_at"],
            "updated_at": r["updated_at"],
        }
        for r in rows
    }


def upsert_kalshi_snapshot(
    ticker: str,
    ask: float | None,
    updated_at: str,
    sport_key: str | None = None,
    bid: float | None = None,
    title: str | None = None,
    subtitle: str | None = None,
    meta_hydrated_at: str | None = None,
    fractional_enabled: bool | None = None,
    volume: float | None = None,
    volume_24h: float | None = None,
    open_interest: float | None = None,
    commence_time: str | None = None,
) -> None:
    frac_db = None if fractional_enabled is None else (1 if fractional_enabled else 0)
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO kalshi_snapshots (
                ticker, sport_key, title, subtitle, last_bid, last_ask, fractional_enabled,
                volume, volume_24h, open_interest, commence_time,
                meta_hydrated_at, updated_at
            )
            VALUES (?, COALESCE(?, ''), COALESCE(?, ''), COALESCE(?, ''), ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(ticker) DO UPDATE SET
                sport_key = CASE WHEN excluded.sport_key != '' THEN excluded.sport_key ELSE kalshi_snapshots.sport_key END,
                title = CASE WHEN excluded.title != '' THEN excluded.title ELSE kalshi_snapshots.title END,
                subtitle = CASE WHEN excluded.subtitle != '' THEN excluded.subtitle ELSE kalshi_snapshots.subtitle END,
                last_bid = COALESCE(excluded.last_bid, kalshi_snapshots.last_bid),
                last_ask = COALESCE(excluded.last_ask, kalshi_snapshots.last_ask),
                fractional_enabled = COALESCE(excluded.fractional_enabled, kalshi_snapshots.fractional_enabled),
                volume = COALESCE(excluded.volume, kalshi_snapshots.volume),
                volume_24h = COALESCE(excluded.volume_24h, kalshi_snapshots.volume_24h),
                open_interest = COALESCE(excluded.open_interest, kalshi_snapshots.open_interest),
                commence_time = COALESCE(excluded.commence_time, kalshi_snapshots.commence_time),
                meta_hydrated_at = COALESCE(excluded.meta_hydrated_at, kalshi_snapshots.meta_hydrated_at),
                updated_at = excluded.updated_at
            """,
            (
                ticker,
                sport_key,
                title,
                subtitle,
                bid,
                ask,
                frac_db,
                volume,
                volume_24h,
                open_interest,
                commence_time,
                meta_hydrated_at,
                updated_at,
            ),
        )


def get_last_sport_scan(sport_key: str) -> str | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT last_scanned_at FROM sport_scans WHERE sport_key = ?", (sport_key,)
        ).fetchone()
    return row["last_scanned_at"] if row else None


def mark_sport_scanned(sport_key: str, scanned_at: str) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO sport_scans (sport_key, last_scanned_at)
            VALUES (?, ?)
            ON CONFLICT(sport_key) DO UPDATE SET last_scanned_at = excluded.last_scanned_at
            """,
            (sport_key, scanned_at),
        )


def get_kalshi_snapshots(tickers: list[str]) -> dict[str, dict[str, float | bool | None]]:
    if not tickers:
        return {}
    placeholders = ",".join("?" for _ in tickers)
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT ticker, last_bid, last_ask, fractional_enabled FROM kalshi_snapshots WHERE ticker IN ({placeholders})",
            tickers,
        ).fetchall()
    return {
        r["ticker"]: {
            "bid": float(r["last_bid"]) if r["last_bid"] is not None else None,
            "ask": float(r["last_ask"]) if r["last_ask"] is not None else None,
            "fractional_enabled": (
                bool(r["fractional_enabled"])
                if r["fractional_enabled"] is not None
                else None
            ),
        }
        for r in rows
    }


def get_alert_log(dedup_key: str) -> sqlite3.Row | None:
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM alert_log WHERE dedup_key = ?", (dedup_key,)
        ).fetchone()


def record_alert_log(
    dedup_key: str,
    event_type: str,
    last_edge: float | None = None,
    sent_at: str | None = None,
) -> None:
    now = sent_at or datetime.now(UTC).isoformat()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO alert_log (dedup_key, event_type, last_edge, sent_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(dedup_key) DO UPDATE SET
                event_type = excluded.event_type,
                last_edge = excluded.last_edge,
                sent_at = excluded.sent_at
            """,
            (dedup_key, event_type, last_edge, now),
        )


def get_alert_preferences() -> dict[str, str]:
    """Return persisted alert preference overrides from SQLite."""
    try:
        with get_conn() as conn:
            rows = conn.execute("SELECT key, value FROM alert_preferences").fetchall()
        return {str(r["key"]): str(r["value"]) for r in rows}
    except sqlite3.OperationalError:
        return {}


def set_alert_preferences(
    updates: dict[str, str], updated_at: str | None = None
) -> None:
    """Persist alert preference key/value overrides in SQLite."""
    if not updates:
        return
    now = updated_at or datetime.now(UTC).isoformat()
    rows = [(str(k), str(v), now) for k, v in updates.items()]
    with get_conn() as conn:
        conn.executemany(
            """
            INSERT INTO alert_preferences (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            rows,
        )


def get_app_settings() -> dict[str, str]:
    """Return persisted application settings from SQLite."""
    try:
        with get_conn() as conn:
            rows = conn.execute("SELECT key, value FROM app_settings").fetchall()
        return {str(r["key"]): str(r["value"]) for r in rows}
    except sqlite3.OperationalError:
        return {}


def get_app_setting(key: str, default: str | None = None) -> str | None:
    """Return a single persisted application setting value, or default if missing."""
    try:
        with get_conn() as conn:
            row = conn.execute(
                "SELECT value FROM app_settings WHERE key = ?",
                (str(key),),
            ).fetchone()
        return str(row["value"]) if row is not None else default
    except sqlite3.OperationalError:
        return default


def set_app_settings(
    updates: dict[str, str], updated_at: str | None = None
) -> None:
    """Persist application settings key/value pairs in SQLite."""
    if not updates:
        return
    now = updated_at or datetime.now(UTC).isoformat()
    rows = [(str(k), str(v), now) for k, v in updates.items()]
    with get_conn() as conn:
        conn.executemany(
            """
            INSERT INTO app_settings (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            rows,
        )


def set_app_setting(
    key: str, value: str, updated_at: str | None = None
) -> None:
    """Persist a single application setting in SQLite."""
    set_app_settings({key: value}, updated_at=updated_at)


def record_known_login_ip(ip: str, seen_at: str | None = None) -> bool:
    """Record an authenticated admin login IP; return True if newly seen."""
    norm_ip = str(ip or "").strip() or "unknown"
    now = seen_at or datetime.now(UTC).isoformat()
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT ip FROM known_login_ips WHERE ip = ?",
            (norm_ip,),
        ).fetchone()
        if existing is None:
            conn.execute(
                """
                INSERT INTO known_login_ips (ip, first_seen_at, last_seen_at)
                VALUES (?, ?, ?)
                """,
                (norm_ip, now, now),
            )
            return True
        conn.execute(
            "UPDATE known_login_ips SET last_seen_at = ? WHERE ip = ?",
            (now, norm_ip),
        )
        return False


def get_prod_orders(
    statuses: tuple[str, ...] = ("open", "filled"),
    *,
    order_action: str | None = None,
) -> list[sqlite3.Row]:
    placeholders = ",".join("?" for _ in statuses)
    query = (
        f"SELECT * FROM orders "
        f"WHERE env = 'prod' AND COALESCE(status, 'open') IN ({placeholders})"
    )
    params: list[Any] = list(statuses)
    if order_action is not None:
        query += " AND COALESCE(order_action, 'buy') = ?"
        params.append(order_action.strip().lower())
    query += " ORDER BY id DESC"
    with get_conn() as conn:
        return conn.execute(query, params).fetchall()


def settle_prod_order(
    order_id: int,
    pnl_dollars: str,
    result: str,
    closing_price: float | None = None,
    settled_at: str | None = None,
    fee_dollars: str | None = None,
) -> None:
    now = settled_at or datetime.now(UTC).isoformat()
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE orders
            SET status = 'settled',
                settled_pnl_dollars = ?,
                settlement_result = ?,
                closing_price = COALESCE(closing_price, ?),
                settled_at = ?,
                fee_dollars = COALESCE(?, fee_dollars)
            WHERE id = ?
            """,
            (pnl_dollars, result, closing_price, now, fee_dollars, order_id),
        )


def _parse_utc_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt


def get_orders_needing_closing_line(
    mode: str, start_iso: str, end_iso: str
) -> list[sqlite3.Row]:
    """Return active orders whose commence_time is inside [start_iso, end_iso] without pre-game CLV."""
    start_dt = _parse_utc_dt(start_iso)
    end_dt = _parse_utc_dt(end_iso)
    if start_dt is None or end_dt is None:
        return []

    with get_conn() as conn:
        if mode == "paper":
            rows = conn.execute(
                """
                SELECT * FROM paper_orders
                WHERE (status IN ('resting', 'filled') OR (status = 'canceled' AND order_style = 'maker'))
                  AND COALESCE(order_action, 'buy') = 'buy'
                  AND closing_captured_at IS NULL
                  AND commence_time IS NOT NULL
                ORDER BY id ASC
                """
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM orders
                WHERE env = 'prod'
                  AND COALESCE(order_action, 'buy') = 'buy'
                  AND (COALESCE(status, 'open') IN ('open', 'filled') OR (COALESCE(status, 'open') = 'canceled' AND order_style = 'maker'))
                  AND closing_captured_at IS NULL
                  AND commence_time IS NOT NULL
                ORDER BY id ASC
                """
            ).fetchall()

    matched: list[sqlite3.Row] = []
    for row in rows:
        dt = _parse_utc_dt(row["commence_time"])
        if dt is not None and start_dt <= dt <= end_dt:
            matched.append(row)
    return matched


def record_closing_line(
    mode: str, row_id: int, closing_price: float, captured_at: str | None = None
) -> None:
    """Persist a pre-game closing line snapshot for an order."""
    now = captured_at or datetime.now(UTC).isoformat()
    table = "paper_orders" if mode == "paper" else "orders"
    with get_conn() as conn:
        conn.execute(
            f"""
            UPDATE {table}
            SET closing_price = ?, closing_captured_at = ?
            WHERE id = ?
            """,
            (closing_price, now, row_id),
        )


def _load_mode_orders(conn: sqlite3.Connection, mode: str) -> list[sqlite3.Row]:
    if mode == "paper":
        return conn.execute(
            """
            SELECT * FROM paper_orders
            WHERE COALESCE(order_action, 'buy') = 'buy'
            ORDER BY id DESC
            """
        ).fetchall()
    return conn.execute(
        """
        SELECT * FROM orders
        WHERE env = 'prod' AND COALESCE(order_action, 'buy') = 'buy'
        ORDER BY id DESC
        """
    ).fetchall()


def _date_range_cutoff(
    date_range: str | None, now: datetime | None = None
) -> datetime | None:
    key = str(date_range or "all").strip().lower()
    ref = now or datetime.now(UTC)
    if key == "30d":
        return ref - timedelta(days=30)
    if key == "90d":
        return ref - timedelta(days=90)
    if key == "ytd":
        return datetime(ref.year, 1, 1, tzinfo=UTC)
    if key == "1y":
        return ref - timedelta(days=365)
    return None


def _normalize_trade_row(r: sqlite3.Row, mode: str) -> dict[str, Any]:
    price = float(r["price_dollars"])
    contracts_dec = _parse_contracts(r["contracts"])
    closing = float(r["closing_price"]) if r["closing_price"] is not None else None
    clv_pct = round((closing - price) * 100.0, 2) if closing is not None else None
    pnl_raw = r["settled_pnl_dollars"]
    pnl_dec = Decimal(pnl_raw) if pnl_raw is not None else None
    cost_dec = Decimal(r["cost_dollars"])
    fee_dec = Decimal(r["fee_dollars"] or "0.00")
    fair_raw = float(r["fair_prob_at_bet"])
    row_keys = set(r.keys())
    team = str((r["team"] if "team" in row_keys else "") or "").strip()
    book_source = str((r["book_source"] if "book_source" in row_keys else "") or "").strip()
    ask_raw = r["kalshi_ask_at_bet"] if "kalshi_ask_at_bet" in row_keys else None
    stored_net_edge = r["net_edge_at_bet"] if "net_edge_at_bet" in row_keys else None
    stored_ev = r["expected_ev_dollars"] if "expected_ev_dollars" in row_keys else None
    filled_at = r["filled_at"] if "filled_at" in row_keys else None
    exit_price_raw = r["exit_price_dollars"] if "exit_price_dollars" in row_keys else None
    exit_price = (
        f"{Decimal(str(exit_price_raw)):.2f}" if exit_price_raw else None
    )
    exit_fee_raw = r["exit_fee_dollars"] if "exit_fee_dollars" in row_keys else "0.00"
    exit_fee_dec = Decimal(str(exit_fee_raw or "0.00"))
    total_fee_dec = fee_dec + exit_fee_dec
    order_action = str(
        (r["order_action"] if "order_action" in row_keys else "buy") or "buy"
    ).strip().lower()
    post_only = bool(r["post_only"]) if "post_only" in row_keys else False

    if stored_net_edge is not None:
        entry_net_edge_pct: float | None = round(float(stored_net_edge) * 100.0, 2)
    elif contracts_dec > Decimal("0"):
        entry_net_edge_pct = round(
            (fair_raw - price - (float(fee_dec) / float(contracts_dec))) * 100.0,
            2,
        )
    else:
        entry_net_edge_pct = None

    if stored_ev is not None:
        ev_dec = Decimal(str(stored_ev)).quantize(Decimal("0.01"))
    else:
        ev_dec = (
            contracts_dec * (Decimal(str(fair_raw)) - Decimal(r["price_dollars"]))
            - fee_dec
        ).quantize(Decimal("0.01"))

    order_ref = f"PAPER-{r['id']}" if mode == "paper" else (r["kalshi_order_id"] or f"PROD-{r['id']}")
    return {
        "id": int(r["id"]),
        "order_ref": order_ref,
        "mode": mode,
        "ticker": r["kalshi_ticker"],
        "team": team,
        "sport": (r["sport"] or "").strip(),
        "market_type": (r["market_type"] or "").strip(),
        "matchup": (r["matchup"] or "").strip(),
        "commence_time": r["commence_time"],
        "book_source": book_source,
        "source_tier": _source_tier(book_source),
        "source_depth": _source_depth_bucket(book_source),
        "strategy": r["strategy"] or "taker_3pct",
        "order_style": r["order_style"] or "taker",
        "side": (r["side"] or "yes").strip().upper(),
        "price": f"{Decimal(r['price_dollars']):.2f}",
        "kalshi_ask": f"{float(ask_raw):.2f}" if ask_raw is not None else None,
        "kalshi_ask_cents": round(float(ask_raw) * 100) if ask_raw is not None else None,
        "contracts": _db_contracts_value(contracts_dec),
        "contracts_str": format_contracts(contracts_dec),
        "cost": f"{cost_dec:.2f}",
        "fee": format_fee_dollars(fee_dec),
        "exit_price": exit_price,
        "exit_fee": format_fee_dollars(exit_fee_dec),
        "total_fee": format_fee_dollars(total_fee_dec),
        "order_action": order_action,
        "post_only": post_only,
        "fair_prob": round(fair_raw * 100.0, 1),
        "entry_net_edge_pct": entry_net_edge_pct,
        "expected_ev": f"{ev_dec:+.2f}",
        "expected_ev_float": float(ev_dec),
        "expected_ev_positive": ev_dec >= Decimal("0.00"),
        "closing_price": f"{closing:.2f}" if closing is not None else None,
        "closing_captured_at": r["closing_captured_at"],
        "clv_pct": clv_pct,
        "clv_is_pregame": bool(r["closing_captured_at"]),
        "status": (r["status"] or "open").strip().lower(),
        "settlement_result": (r["settlement_result"] or "").strip().upper() or None,
        "pnl": f"{pnl_dec:+.2f}" if pnl_dec is not None else None,
        "pnl_float": float(pnl_dec) if pnl_dec is not None else None,
        "pnl_positive": pnl_dec >= Decimal("0.00") if pnl_dec is not None else True,
        "filled_at": filled_at,
        "settled_at": r["settled_at"],
        "created_at": r["created_at"],
        "strategy_group_id": r["strategy_group_id"] if "strategy_group_id" in r.keys() else None,
    }


def _load_normalized_orders(
    conn: sqlite3.Connection, mode: str, date_range: str | None = None
) -> list[dict[str, Any]]:
    norm_mode = str(mode or "paper").strip().lower()
    if norm_mode == "combined":
        paper_items = [
            _normalize_trade_row(r, "paper")
            for r in _load_mode_orders(conn, "paper")
        ]
        prod_items = [
            _normalize_trade_row(r, "prod")
            for r in _load_mode_orders(conn, "prod")
        ]
        items = sorted(
            [*paper_items, *prod_items],
            key=lambda x: (str(x.get("created_at") or ""), int(x["id"])),
            reverse=True,
        )
    else:
        eff_mode = "paper" if norm_mode == "paper" else "prod"
        items = [_normalize_trade_row(r, eff_mode) for r in _load_mode_orders(conn, eff_mode)]

    cutoff = _date_range_cutoff(date_range)
    if cutoff is None:
        return items
    filtered: list[dict[str, Any]] = []
    for item in items:
        dt = _parse_utc_dt(item.get("created_at"))
        if dt is not None and dt >= cutoff:
            filtered.append(item)
    return filtered


def get_trade_history(
    mode: str,
    *,
    sport: str | None = None,
    market_type: str | None = None,
    strategy: str | None = None,
    status: str | None = None,
    source: str | None = None,
    date_range: str = "all",
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Return normalized, filterable trade journal entries for paper, prod, or combined mode."""
    with get_conn() as conn:
        all_items = _load_normalized_orders(conn, mode, date_range=date_range)

    sport_f = sport.strip().upper() if sport else ""
    mtype_f = market_type.strip().upper() if market_type else ""
    strat_f = strategy.strip() if strategy else ""
    status_f = status.strip().lower() if status else ""
    source_f = source.strip().lower() if source else ""

    items: list[dict[str, Any]] = []
    for item in all_items:
        if sport_f and item["sport"].upper() != sport_f:
            continue
        if mtype_f and item["market_type"].upper() != mtype_f:
            continue
        if strat_f and item["strategy"] != strat_f:
            continue
        if status_f and item["status"] != status_f:
            continue
        if source_f and item["source_tier"].lower() != source_f:
            continue
        items.append(item)
        if len(items) >= limit:
            break
    return items


def _summarize_trade_group(label: str, items: list[dict[str, Any]]) -> dict[str, Any]:
    wins = sum(1 for x in items if (x["pnl_float"] or 0.0) > 0.0)
    losses = sum(1 for x in items if (x["pnl_float"] or 0.0) < 0.0)
    voids = sum(1 for x in items if x["pnl_float"] == 0.0)
    decided = wins + losses
    win_rate_pct = round((wins / decided) * 100.0, 1) if decided > 0 else None
    staked = sum((Decimal(x["cost"]) + Decimal(x["fee"]) for x in items), Decimal("0.00"))
    pnl = sum((Decimal(x["pnl"]) for x in items if x["pnl"] is not None), Decimal("0.00"))
    exp_ev = sum((Decimal(x["expected_ev"]) for x in items), Decimal("0.00")).quantize(
        Decimal("0.01")
    )
    roi_pct = round((float(pnl) / float(staked)) * 100.0, 1) if staked > Decimal("0.00") else None
    expected_roi_pct = (
        round((float(exp_ev) / float(staked)) * 100.0, 1)
        if staked > Decimal("0.00")
        else None
    )
    edge_vals = [x["entry_net_edge_pct"] for x in items if x["entry_net_edge_pct"] is not None]
    avg_entry_edge_pct = round(sum(edge_vals) / len(edge_vals), 2) if edge_vals else None
    clv_vals = [x["clv_pct"] for x in items if x["clv_pct"] is not None]
    avg_clv_pct = round(sum(clv_vals) / len(clv_vals), 2) if clv_vals else None
    return {
        "label": label or "Unspecified",
        "trades": len(items),
        "wins": wins,
        "losses": losses,
        "voids": voids,
        "win_rate_pct": win_rate_pct,
        "staked": f"{staked:.2f}",
        "pnl": f"{pnl:+.2f}",
        "pnl_float": float(pnl),
        "pnl_positive": pnl >= Decimal("0.00"),
        "roi_pct": roi_pct,
        "expected_ev": f"{exp_ev:+.2f}",
        "expected_ev_positive": exp_ev >= Decimal("0.00"),
        "expected_roi_pct": expected_roi_pct,
        "avg_entry_edge_pct": avg_entry_edge_pct,
        "avg_clv_pct": avg_clv_pct,
    }


def get_performance_analytics(
    mode: str, *, date_range: str = "all"
) -> dict[str, Any]:
    """Compute realized P&L, ROI, true CLV, equity curve, and breakdowns for paper, prod, or combined."""
    with get_conn() as conn:
        all_items = _load_normalized_orders(conn, mode, date_range=date_range)
    settled = [
        x
        for x in all_items
        if x["status"] in ("closed", "settled") and x["pnl"] is not None
    ]
    open_items = [x for x in all_items if x["status"] in ("resting", "open", "filled")]
    open_exposure = sum(
        (Decimal(x["cost"]) + Decimal(x["fee"]) for x in open_items),
        Decimal("0.00"),
    ).quantize(Decimal("0.01"))
    open_expected_ev = sum(
        (Decimal(x["expected_ev"]) for x in open_items),
        Decimal("0.00"),
    ).quantize(Decimal("0.01"))
    active_edge_vals = [
        x["entry_net_edge_pct"]
        for x in [*settled, *open_items]
        if x["entry_net_edge_pct"] is not None
    ]
    all_avg_entry_edge_pct = (
        round(sum(active_edge_vals) / len(active_edge_vals), 2)
        if active_edge_vals
        else None
    )

    overall = _summarize_trade_group("Overall", settled)
    total_fees = sum(
        (Decimal(x["fee"]) + Decimal(x.get("exit_fee") or "0.00") for x in settled),
        Decimal("0.00"),
    )
    clv_all = [x["clv_pct"] for x in settled if x["clv_pct"] is not None]
    pregame_clv_count = sum(
        1 for x in all_items if x["clv_pct"] is not None and x["clv_is_pregame"]
    )

    chronological = sorted(
        settled,
        key=lambda x: ((x["settled_at"] or x["created_at"]), x["id"]),
    )
    running = Decimal("0.00")
    equity_curve: list[dict[str, Any]] = []
    for item in chronological:
        running += Decimal(item["pnl"])
        equity_curve.append(
            {
                "ts": item["settled_at"] or item["created_at"],
                "cumulative_pnl": float(running.quantize(Decimal("0.01"))),
                "ticker": item["ticker"],
            }
        )

    def _breakdown(field: str) -> list[dict[str, Any]]:
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for item in settled:
            grouped[str(item.get(field) or "Unknown")].append(item)
        return sorted(
            (_summarize_trade_group(k, v) for k, v in grouped.items()),
            key=lambda g: (-g["trades"], g["label"]),
        )

    return {
        "mode": mode,
        "total_trades": len(settled),
        "open_count": len(open_items),
        "open_exposure": f"{open_exposure:.2f}",
        "open_expected_ev": f"{open_expected_ev:+.2f}",
        "open_expected_ev_positive": open_expected_ev >= Decimal("0.00"),
        "wins": overall["wins"],
        "losses": overall["losses"],
        "voids": overall["voids"],
        "win_rate_pct": overall["win_rate_pct"],
        "realized_pnl": overall["pnl"],
        "realized_pnl_positive": overall["pnl_positive"],
        "total_staked": overall["staked"],
        "roi_pct": overall["roi_pct"],
        "expected_ev": overall["expected_ev"],
        "expected_ev_positive": overall["expected_ev_positive"],
        "expected_roi_pct": overall["expected_roi_pct"],
        "avg_entry_edge_pct": overall["avg_entry_edge_pct"],
        "all_avg_entry_edge_pct": all_avg_entry_edge_pct,
        "total_fees": format_fee_dollars(total_fees),
        "avg_clv_pct": overall["avg_clv_pct"],
        "clv_sample_size": len(clv_all),
        "pregame_clv_count": pregame_clv_count,
        "equity_curve": equity_curve,
        "by_sport": _breakdown("sport"),
        "by_market_type": _breakdown("market_type"),
        "by_strategy": _breakdown("strategy"),
        "by_side": _breakdown("side"),
        "by_source": _breakdown("source_tier"),
    }
