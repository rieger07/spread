import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from spread.config import settings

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
                sport TEXT NOT NULL DEFAULT '',
                market_type TEXT NOT NULL DEFAULT '',
                matchup TEXT NOT NULL DEFAULT '',
                commence_time TEXT,
                price_dollars TEXT NOT NULL,
                contracts INTEGER NOT NULL,
                cost_dollars TEXT NOT NULL,
                fee_dollars TEXT NOT NULL DEFAULT '0.00',
                fair_prob_at_bet REAL NOT NULL,
                kalshi_order_id TEXT,
                status TEXT NOT NULL DEFAULT 'open',
                closing_price REAL,
                closing_captured_at TEXT,
                settled_pnl_dollars TEXT,
                settlement_result TEXT,
                settled_at TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS paper_orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kalshi_ticker TEXT NOT NULL,
                strategy TEXT NOT NULL,
                order_style TEXT NOT NULL,
                side TEXT NOT NULL,
                sport TEXT NOT NULL DEFAULT '',
                market_type TEXT NOT NULL DEFAULT '',
                matchup TEXT NOT NULL DEFAULT '',
                commence_time TEXT,
                price_dollars TEXT NOT NULL,
                contracts INTEGER NOT NULL,
                cost_dollars TEXT NOT NULL,
                fee_dollars TEXT NOT NULL DEFAULT '0.00',
                fair_prob_at_bet REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'resting',
                settled_pnl_dollars TEXT,
                settlement_result TEXT,
                closing_price REAL,
                closing_captured_at TEXT,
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

        order_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(orders)").fetchall()
        }
        order_migrations = [
            ("strategy", "TEXT NOT NULL DEFAULT 'taker_3pct'"),
            ("order_style", "TEXT NOT NULL DEFAULT 'taker'"),
            ("status", "TEXT NOT NULL DEFAULT 'open'"),
            ("sport", "TEXT NOT NULL DEFAULT ''"),
            ("market_type", "TEXT NOT NULL DEFAULT ''"),
            ("matchup", "TEXT NOT NULL DEFAULT ''"),
            ("commence_time", "TEXT"),
            ("fee_dollars", "TEXT NOT NULL DEFAULT '0.00'"),
            ("closing_price", "REAL"),
            ("closing_captured_at", "TEXT"),
            ("settled_pnl_dollars", "TEXT"),
            ("settlement_result", "TEXT"),
            ("settled_at", "TEXT"),
        ]
        for col_name, col_def in order_migrations:
            if col_name not in order_cols:
                conn.execute(f"ALTER TABLE orders ADD COLUMN {col_name} {col_def}")

        paper_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(paper_orders)").fetchall()
        }
        paper_migrations = [
            ("fee_dollars", "TEXT NOT NULL DEFAULT '0.00'"),
            ("settlement_result", "TEXT"),
            ("closing_price", "REAL"),
            ("filled_at", "TEXT"),
            ("settled_at", "TEXT"),
            ("sport", "TEXT NOT NULL DEFAULT ''"),
            ("market_type", "TEXT NOT NULL DEFAULT ''"),
            ("matchup", "TEXT NOT NULL DEFAULT ''"),
            ("commence_time", "TEXT"),
            ("closing_captured_at", "TEXT"),
        ]
        for col_name, col_def in paper_migrations:
            if col_name not in paper_cols:
                conn.execute(f"ALTER TABLE paper_orders ADD COLUMN {col_name} {col_def}")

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

        conn.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_edges_status_commence
                ON edges(status, commence_time);
            CREATE INDEX IF NOT EXISTS idx_orders_env_status_created
                ON orders(env, status, created_at);
            CREATE INDEX IF NOT EXISTS idx_orders_kalshi_order_id
                ON orders(kalshi_order_id);
            CREATE INDEX IF NOT EXISTS idx_paper_orders_status_created
                ON paper_orders(status, created_at);
            CREATE INDEX IF NOT EXISTS idx_paper_orders_ticker_status
                ON paper_orders(kalshi_ticker, status);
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
            active_keys.add((e.kalshi_ticker, side))
            conn.execute(
                """
                INSERT INTO edges (
                    kalshi_ticker, side, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, status, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)
                ON CONFLICT(kalshi_ticker, side) DO UPDATE SET
                    market_type=excluded.market_type,
                    team=excluded.team,
                    kalshi_ask=excluded.kalshi_ask,
                    fair_prob=excluded.fair_prob,
                    est_fee=excluded.est_fee,
                    net_edge=excluded.net_edge,
                    book_source=excluded.book_source,
                    volume=excluded.volume,
                    status=CASE WHEN edges.status = 'expired' THEN 'open' ELSE edges.status END,
                    updated_at=excluded.updated_at
                """,
                (
                    e.kalshi_ticker,
                    side,
                    e.sport,
                    mtype,
                    e.matchup,
                    e.commence_time,
                    e.team,
                    e.kalshi_ask,
                    e.fair_prob,
                    e.est_fee,
                    e.net_edge,
                    e.book_source,
                    e.volume,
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


def get_edge_meta(ticker: str) -> dict[str, str] | None:
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT team, matchup, market_type FROM edges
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


def record_odds_credits(credits: int) -> int:
    if credits <= 0:
        return get_today_odds_credits()
    now = datetime.now(UTC).isoformat()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO odds_credit_usage (usage_date, credits_used, updated_at)
            VALUES (date('now', 'localtime'), ?, ?)
            ON CONFLICT(usage_date) DO UPDATE SET
                credits_used = odds_credit_usage.credits_used + excluded.credits_used,
                updated_at = excluded.updated_at
            """,
            (credits, now),
        )
        row = conn.execute(
            "SELECT credits_used FROM odds_credit_usage WHERE usage_date = date('now', 'localtime')"
        ).fetchone()
    return int(row["credits_used"]) if row else credits


def get_today_odds_credits() -> int:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT credits_used FROM odds_credit_usage WHERE usage_date = date('now', 'localtime')"
        ).fetchone()
    return int(row["credits_used"]) if row else 0


def get_local_daily_spend(mode: str) -> Decimal:
    """Return today's local recorded non-canceled buy cost in USD for the active mode."""
    with get_conn() as conn:
        if mode == "paper":
            rows = conn.execute(
                """
                SELECT cost_dollars, fee_dollars FROM paper_orders
                WHERE status != 'canceled'
                  AND date(created_at, 'localtime') = date('now', 'localtime')
                """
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
                  AND date(created_at, 'localtime') = date('now', 'localtime')
                """
            ).fetchall()
            return sum(
                (Decimal(r["cost_dollars"]) for r in rows), Decimal("0.00")
            ).quantize(Decimal("0.01"))


def has_active_paper_exposure(ticker: str) -> bool:
    """Return True if a resting or filled paper order exists for ticker."""
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT 1 FROM paper_orders
            WHERE kalshi_ticker = ? AND status IN ('resting', 'filled')
            LIMIT 1
            """,
            (ticker,),
        ).fetchone()
    return row is not None


def get_paper_cash() -> Decimal:
    """Compute paper cash: starting bankroll minus open/filled cost+fees plus realized PnL."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT cost_dollars, fee_dollars, settled_pnl_dollars, status FROM paper_orders"
        ).fetchall()
    locked_cost = sum(
        (
            Decimal(r["cost_dollars"]) + Decimal(r["fee_dollars"] or "0.00")
            for r in rows
            if r["status"] in ("resting", "filled")
        ),
        Decimal("0.00"),
    )
    realized_pnl = sum(
        (
            Decimal(r["settled_pnl_dollars"])
            for r in rows
            if r["status"] in ("closed", "settled")
            and r["settled_pnl_dollars"] is not None
        ),
        Decimal("0.00"),
    )
    return (PAPER_STARTING_CASH - locked_cost + realized_pnl).quantize(Decimal("0.01"))


def _lookup_edge_metadata(
    conn: sqlite3.Connection, ticker: str, side: str
) -> dict[str, str | None]:
    """Fetch sport, market_type, matchup, and commence_time from the edges table."""
    row = conn.execute(
        """
        SELECT sport, market_type, matchup, commence_time
        FROM edges
        WHERE kalshi_ticker = ? AND UPPER(side) = ?
        LIMIT 1
        """,
        (ticker, side.strip().upper()),
    ).fetchone()
    if row is None:
        row = conn.execute(
            """
            SELECT sport, market_type, matchup, commence_time
            FROM edges
            WHERE kalshi_ticker = ?
            LIMIT 1
            """,
            (ticker,),
        ).fetchone()
    if row is None:
        return {"sport": "", "market_type": "", "matchup": "", "commence_time": None}
    return {
        "sport": row["sport"] or "",
        "market_type": row["market_type"] or "",
        "matchup": row["matchup"] or "",
        "commence_time": row["commence_time"],
    }


def record_order(
    ticker: str,
    env: str,
    side: str,
    price: str,
    contracts: int,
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
) -> None:
    now = datetime.now(UTC).isoformat()
    with get_conn() as conn:
        meta = _lookup_edge_metadata(conn, ticker, side)
        conn.execute(
            """
            INSERT INTO orders (
                kalshi_ticker, env, strategy, order_style, side,
                sport, market_type, matchup, commence_time,
                price_dollars, contracts, cost_dollars, fee_dollars,
                fair_prob_at_bet, kalshi_order_id, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)
            """,
            (
                ticker,
                env,
                strategy,
                order_style,
                side,
                sport or (meta["sport"] or ""),
                market_type or (meta["market_type"] or ""),
                matchup or (meta["matchup"] or ""),
                commence_time if commence_time is not None else meta["commence_time"],
                price,
                contracts,
                cost,
                fee_dollars,
                fair_prob,
                order_id,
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
    order_id: str, price: str, contracts: int, cost: str
) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE orders
            SET price_dollars = ?, contracts = ?, cost_dollars = ?
            WHERE kalshi_order_id = ?
            """,
            (price, contracts, cost, order_id),
        )


def mark_order_canceled(order_id: str) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE orders SET status = 'canceled' WHERE kalshi_order_id = ?",
            (order_id,),
        )


def mark_order_filled(order_id: str) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE orders SET status = 'filled' WHERE kalshi_order_id = ?",
            (order_id,),
        )


def record_paper_order(
    ticker: str,
    strategy: str,
    order_style: str,
    side: str,
    price: str,
    contracts: int,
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
) -> int:
    now = datetime.now(UTC).isoformat()
    eff_filled_at = (now if status == "filled" else None) if filled_at is None else filled_at
    with get_conn() as conn:
        meta = _lookup_edge_metadata(conn, ticker, side)
        cur = conn.execute(
            """
            INSERT INTO paper_orders (
                kalshi_ticker, strategy, order_style, side,
                sport, market_type, matchup, commence_time,
                price_dollars, contracts, cost_dollars, fee_dollars,
                fair_prob_at_bet, status, filled_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ticker,
                strategy,
                order_style,
                side,
                sport or (meta["sport"] or ""),
                market_type or (meta["market_type"] or ""),
                matchup or (meta["matchup"] or ""),
                commence_time if commence_time is not None else meta["commence_time"],
                price,
                contracts,
                cost,
                fee_dollars,
                fair_prob,
                status,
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


def get_paper_orders(statuses: tuple[str, ...] = ("resting",)) -> list[sqlite3.Row]:
    placeholders = ",".join("?" for _ in statuses)
    with get_conn() as conn:
        return conn.execute(
            f"SELECT * FROM paper_orders WHERE status IN ({placeholders}) ORDER BY id DESC",
            statuses,
        ).fetchall()


def get_paper_order(order_id: int) -> sqlite3.Row | None:
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM paper_orders WHERE id = ?", (order_id,)
        ).fetchone()


def amend_paper_order(order_id: int, price: str, contracts: int, cost: str) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE paper_orders SET price_dollars = ?, contracts = ?, cost_dollars = ? WHERE id = ?",
            (price, contracts, cost, order_id),
        )


def cancel_paper_order(order_id: int) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE paper_orders SET status = 'canceled' WHERE id = ?", (order_id,)
        )


def close_paper_position(
    ticker: str, exit_price: Decimal, contracts: int | None = None
) -> Decimal:
    """Close filled paper contracts FIFO (all or a partial quantity) and return realized PnL."""
    now = datetime.now(UTC).isoformat()
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT * FROM paper_orders
            WHERE kalshi_ticker = ? AND status = 'filled'
            ORDER BY id ASC
            """,
            (ticker,),
        ).fetchall()
        total_filled = sum(int(r["contracts"]) for r in rows)
        if total_filled <= 0:
            raise ValueError(f"No filled paper position found for {ticker}")

        to_close = total_filled if contracts is None else int(contracts)
        if to_close <= 0 or to_close > total_filled:
            raise ValueError(
                f"Requested close qty {to_close} exceeds open paper position {total_filled}"
            )

        remaining = to_close
        total_pnl = Decimal("0.00")
        for r in rows:
            if remaining <= 0:
                break
            row_qty = int(r["contracts"])
            row_cost = Decimal(r["cost_dollars"])
            row_fee = Decimal(r["fee_dollars"] or "0.00")
            if row_qty <= remaining:
                proceeds = (exit_price * Decimal(row_qty)).quantize(Decimal("0.01"))
                pnl = (proceeds - row_cost - row_fee).quantize(Decimal("0.01"))
                total_pnl += pnl
                conn.execute(
                    """
                    UPDATE paper_orders
                    SET status = 'closed', settled_pnl_dollars = ?, settled_at = ?
                    WHERE id = ?
                    """,
                    (f"{pnl:.2f}", now, r["id"]),
                )
                remaining -= row_qty
            else:
                kept_qty = row_qty - remaining
                kept_cost = (Decimal(r["price_dollars"]) * Decimal(kept_qty)).quantize(
                    Decimal("0.01")
                )
                closed_cost = (row_cost - kept_cost).quantize(Decimal("0.01"))
                closed_fee = (
                    row_fee * Decimal(remaining) / Decimal(row_qty)
                ).quantize(Decimal("0.01"))
                kept_fee = (row_fee - closed_fee).quantize(Decimal("0.01"))
                proceeds = (exit_price * Decimal(remaining)).quantize(Decimal("0.01"))
                pnl = (proceeds - closed_cost - closed_fee).quantize(Decimal("0.01"))
                total_pnl += pnl
                conn.execute(
                    """
                    UPDATE paper_orders
                    SET contracts = ?, cost_dollars = ?, fee_dollars = ?
                    WHERE id = ?
                    """,
                    (kept_qty, f"{kept_cost:.2f}", f"{kept_fee:.2f}", r["id"]),
                )
                conn.execute(
                    """
                    INSERT INTO paper_orders (
                        kalshi_ticker, strategy, order_style, side,
                        sport, market_type, matchup, commence_time,
                        price_dollars, contracts, cost_dollars, fee_dollars,
                        fair_prob_at_bet, status, settled_pnl_dollars,
                        closing_price, closing_captured_at, filled_at, settled_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'closed', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        r["kalshi_ticker"],
                        r["strategy"],
                        r["order_style"],
                        r["side"],
                        r["sport"],
                        r["market_type"],
                        r["matchup"],
                        r["commence_time"],
                        r["price_dollars"],
                        remaining,
                        f"{closed_cost:.2f}",
                        f"{closed_fee:.2f}",
                        r["fair_prob_at_bet"],
                        f"{pnl:.2f}",
                        r["closing_price"],
                        r["closing_captured_at"],
                        r["filled_at"],
                        now,
                        r["created_at"],
                    ),
                )
                remaining = 0

    return total_pnl.quantize(Decimal("0.01"))


def get_paper_stats() -> dict[str, object]:
    """Return realized PnL, win rate, and average CLV across closed/settled paper trades."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT price_dollars, settled_pnl_dollars, closing_price
            FROM paper_orders
            WHERE status IN ('closed', 'settled')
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


def get_kalshi_quote(ticker: str) -> dict[str, float | str | None]:
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT last_bid, last_ask, title, subtitle, meta_hydrated_at, updated_at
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
            "meta_hydrated_at": None,
            "updated_at": None,
        }
    return {
        "bid": float(row["last_bid"]) if row["last_bid"] is not None else None,
        "ask": float(row["last_ask"]) if row["last_ask"] is not None else None,
        "title": row["title"] or "",
        "subtitle": row["subtitle"] or "",
        "meta_hydrated_at": row["meta_hydrated_at"],
        "updated_at": row["updated_at"],
    }


def get_kalshi_quotes(
    tickers: list[str],
) -> dict[str, dict[str, float | str | None]]:
    unique = sorted({t for t in tickers if t})
    if not unique:
        return {}
    placeholders = ",".join("?" for _ in unique)
    with get_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT ticker, last_bid, last_ask, title, subtitle, meta_hydrated_at, updated_at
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
) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO kalshi_snapshots (
                ticker, sport_key, title, subtitle, last_bid, last_ask, meta_hydrated_at, updated_at
            )
            VALUES (?, COALESCE(?, ''), COALESCE(?, ''), COALESCE(?, ''), ?, ?, ?, ?)
            ON CONFLICT(ticker) DO UPDATE SET
                sport_key = CASE WHEN excluded.sport_key != '' THEN excluded.sport_key ELSE kalshi_snapshots.sport_key END,
                title = CASE WHEN excluded.title != '' THEN excluded.title ELSE kalshi_snapshots.title END,
                subtitle = CASE WHEN excluded.subtitle != '' THEN excluded.subtitle ELSE kalshi_snapshots.subtitle END,
                last_bid = COALESCE(excluded.last_bid, kalshi_snapshots.last_bid),
                last_ask = COALESCE(excluded.last_ask, kalshi_snapshots.last_ask),
                meta_hydrated_at = COALESCE(excluded.meta_hydrated_at, kalshi_snapshots.meta_hydrated_at),
                updated_at = excluded.updated_at
            """,
            (ticker, sport_key, title, subtitle, bid, ask, meta_hydrated_at, updated_at),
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


def get_kalshi_snapshots(tickers: list[str]) -> dict[str, dict[str, float | None]]:
    if not tickers:
        return {}
    placeholders = ",".join("?" for _ in tickers)
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT ticker, last_bid, last_ask FROM kalshi_snapshots WHERE ticker IN ({placeholders})",
            tickers,
        ).fetchall()
    return {
        r["ticker"]: {
            "bid": float(r["last_bid"]) if r["last_bid"] is not None else None,
            "ask": float(r["last_ask"]) if r["last_ask"] is not None else None,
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


def get_prod_orders(statuses: tuple[str, ...] = ("open", "filled")) -> list[sqlite3.Row]:
    placeholders = ",".join("?" for _ in statuses)
    with get_conn() as conn:
        return conn.execute(
            f"""
            SELECT * FROM orders
            WHERE env = 'prod' AND COALESCE(status, 'open') IN ({placeholders})
            ORDER BY id DESC
            """,
            statuses,
        ).fetchall()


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
                WHERE status IN ('resting', 'filled')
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
                  AND COALESCE(status, 'open') IN ('open', 'filled')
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
            "SELECT * FROM paper_orders ORDER BY id DESC"
        ).fetchall()
    return conn.execute(
        "SELECT * FROM orders WHERE env = 'prod' ORDER BY id DESC"
    ).fetchall()


def _normalize_trade_row(r: sqlite3.Row, mode: str) -> dict[str, Any]:
    price = float(r["price_dollars"])
    closing = float(r["closing_price"]) if r["closing_price"] is not None else None
    clv_pct = round((closing - price) * 100.0, 2) if closing is not None else None
    pnl_raw = r["settled_pnl_dollars"]
    pnl_dec = Decimal(pnl_raw) if pnl_raw is not None else None
    cost_dec = Decimal(r["cost_dollars"])
    fee_dec = Decimal(r["fee_dollars"] or "0.00")
    order_ref = f"PAPER-{r['id']}" if mode == "paper" else (r["kalshi_order_id"] or f"PROD-{r['id']}")
    return {
        "id": int(r["id"]),
        "order_ref": order_ref,
        "mode": mode,
        "ticker": r["kalshi_ticker"],
        "sport": (r["sport"] or "").strip(),
        "market_type": (r["market_type"] or "").strip(),
        "matchup": (r["matchup"] or "").strip(),
        "commence_time": r["commence_time"],
        "strategy": r["strategy"] or "taker_3pct",
        "order_style": r["order_style"] or "taker",
        "side": (r["side"] or "yes").strip().upper(),
        "price": f"{Decimal(r['price_dollars']):.2f}",
        "contracts": int(r["contracts"]),
        "cost": f"{cost_dec:.2f}",
        "fee": f"{fee_dec:.2f}",
        "fair_prob": round(float(r["fair_prob_at_bet"]) * 100.0, 1),
        "closing_price": f"{closing:.2f}" if closing is not None else None,
        "closing_captured_at": r["closing_captured_at"],
        "clv_pct": clv_pct,
        "clv_is_pregame": bool(r["closing_captured_at"]),
        "status": (r["status"] or "open").strip().lower(),
        "settlement_result": (r["settlement_result"] or "").strip().upper() or None,
        "pnl": f"{pnl_dec:+.2f}" if pnl_dec is not None else None,
        "pnl_float": float(pnl_dec) if pnl_dec is not None else None,
        "pnl_positive": pnl_dec >= Decimal("0.00") if pnl_dec is not None else True,
        "settled_at": r["settled_at"],
        "created_at": r["created_at"],
    }


def get_trade_history(
    mode: str,
    *,
    sport: str | None = None,
    market_type: str | None = None,
    strategy: str | None = None,
    status: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Return normalized, filterable trade journal entries for paper or prod mode."""
    with get_conn() as conn:
        rows = _load_mode_orders(conn, mode)

    sport_f = sport.strip().upper() if sport else ""
    mtype_f = market_type.strip().upper() if market_type else ""
    strat_f = strategy.strip() if strategy else ""
    status_f = status.strip().lower() if status else ""

    items: list[dict[str, Any]] = []
    for r in rows:
        item = _normalize_trade_row(r, mode)
        if sport_f and item["sport"].upper() != sport_f:
            continue
        if mtype_f and item["market_type"].upper() != mtype_f:
            continue
        if strat_f and item["strategy"] != strat_f:
            continue
        if status_f and item["status"] != status_f:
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
    roi_pct = round((float(pnl) / float(staked)) * 100.0, 1) if staked > Decimal("0.00") else None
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
        "avg_clv_pct": avg_clv_pct,
    }


def get_performance_analytics(mode: str) -> dict[str, Any]:
    """Compute realized P&L, ROI, true CLV, equity curve, and breakdowns for paper or prod."""
    with get_conn() as conn:
        rows = _load_mode_orders(conn, mode)

    all_items = [_normalize_trade_row(r, mode) for r in rows]
    settled = [
        x
        for x in all_items
        if x["status"] in ("closed", "settled") and x["pnl"] is not None
    ]
    open_count = sum(1 for x in all_items if x["status"] in ("resting", "open", "filled"))

    overall = _summarize_trade_group("Overall", settled)
    total_fees = sum((Decimal(x["fee"]) for x in settled), Decimal("0.00"))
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
        "open_count": open_count,
        "wins": overall["wins"],
        "losses": overall["losses"],
        "voids": overall["voids"],
        "win_rate_pct": overall["win_rate_pct"],
        "realized_pnl": overall["pnl"],
        "realized_pnl_positive": overall["pnl_positive"],
        "total_staked": overall["staked"],
        "roi_pct": overall["roi_pct"],
        "total_fees": f"{total_fees:.2f}",
        "avg_clv_pct": overall["avg_clv_pct"],
        "clv_sample_size": len(clv_all),
        "pregame_clv_count": pregame_clv_count,
        "equity_curve": equity_curve,
        "by_sport": _breakdown("sport"),
        "by_market_type": _breakdown("market_type"),
        "by_strategy": _breakdown("strategy"),
        "by_side": _breakdown("side"),
    }
