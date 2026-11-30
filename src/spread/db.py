import os
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

DB_PATH = Path(os.getenv("SPREAD_DB_PATH", "spread.db"))
PAPER_STARTING_CASH = Decimal(os.getenv("PAPER_STARTING_CASH", "30.00"))


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS edges (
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

            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kalshi_ticker TEXT NOT NULL,
                env TEXT NOT NULL,
                strategy TEXT NOT NULL DEFAULT 'taker_3pct',
                order_style TEXT NOT NULL DEFAULT 'taker',
                side TEXT NOT NULL,
                price_dollars TEXT NOT NULL,
                contracts INTEGER NOT NULL,
                cost_dollars TEXT NOT NULL,
                fair_prob_at_bet REAL NOT NULL,
                kalshi_order_id TEXT,
                status TEXT NOT NULL DEFAULT 'open',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS paper_orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kalshi_ticker TEXT NOT NULL,
                strategy TEXT NOT NULL,
                order_style TEXT NOT NULL,
                side TEXT NOT NULL,
                price_dollars TEXT NOT NULL,
                contracts INTEGER NOT NULL,
                cost_dollars TEXT NOT NULL,
                fair_prob_at_bet REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'resting',
                settled_pnl_dollars TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS kalshi_snapshots (
                ticker TEXT PRIMARY KEY,
                sport_key TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                subtitle TEXT NOT NULL DEFAULT '',
                last_bid REAL,
                last_ask REAL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sport_scans (
                sport_key TEXT PRIMARY KEY,
                last_scanned_at TEXT NOT NULL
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

        order_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(orders)").fetchall()
        }
        if "strategy" not in order_cols:
            conn.execute(
                "ALTER TABLE orders ADD COLUMN strategy TEXT NOT NULL DEFAULT 'taker_3pct'"
            )
        if "order_style" not in order_cols:
            conn.execute(
                "ALTER TABLE orders ADD COLUMN order_style TEXT NOT NULL DEFAULT 'taker'"
            )
        if "status" not in order_cols:
            conn.execute(
                "ALTER TABLE orders ADD COLUMN status TEXT NOT NULL DEFAULT 'open'"
            )

        snap_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(kalshi_snapshots)").fetchall()
        }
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


def upsert_edges(opportunities: list) -> None:
    now = datetime.now(UTC).isoformat()
    with get_conn() as conn:
        for e in opportunities:
            mtype = getattr(e, "market_type", "ML")
            conn.execute(
                """
                INSERT INTO edges (
                    kalshi_ticker, sport, market_type, matchup, commence_time, team,
                    kalshi_ask, fair_prob, est_fee, net_edge, book_source, volume, status, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)
                ON CONFLICT(kalshi_ticker) DO UPDATE SET
                    market_type=excluded.market_type,
                    team=excluded.team,
                    kalshi_ask=excluded.kalshi_ask,
                    fair_prob=excluded.fair_prob,
                    est_fee=excluded.est_fee,
                    net_edge=excluded.net_edge,
                    book_source=excluded.book_source,
                    volume=excluded.volume,
                    updated_at=excluded.updated_at
                """,
                (
                    e.kalshi_ticker,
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


def get_edge_meta(ticker: str) -> dict[str, str] | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT team, matchup, market_type FROM edges WHERE kalshi_ticker = ?",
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


def set_edge_status(ticker: str, status: str) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE edges SET status = ? WHERE kalshi_ticker = ?", (status, ticker)
        )


def get_daily_spend(mode: str) -> Decimal:
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    with get_conn() as conn:
        if mode == "paper":
            rows = conn.execute(
                "SELECT cost_dollars FROM paper_orders WHERE status != 'canceled' AND created_at LIKE ?",
                (f"{today}%",),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT cost_dollars FROM orders WHERE env = ? AND status != 'canceled' AND created_at LIKE ?",
                (mode, f"{today}%"),
            ).fetchall()
    return sum((Decimal(r["cost_dollars"]) for r in rows), Decimal("0.00"))


def get_paper_cash() -> Decimal:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT cost_dollars, settled_pnl_dollars, status FROM paper_orders"
        ).fetchall()
    spent = sum(
        (Decimal(r["cost_dollars"]) for r in rows if r["status"] != "canceled"),
        Decimal("0.00"),
    )
    settled = sum(
        (
            Decimal(r["settled_pnl_dollars"])
            for r in rows
            if r["settled_pnl_dollars"] is not None
        ),
        Decimal("0.00"),
    )
    return (PAPER_STARTING_CASH - spent + settled).quantize(Decimal("0.01"))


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
) -> None:
    now = datetime.now(UTC).isoformat()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO orders (
                kalshi_ticker, env, strategy, order_style, side, price_dollars,
                contracts, cost_dollars, fair_prob_at_bet, kalshi_order_id, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)
            """,
            (
                ticker,
                env,
                strategy,
                order_style,
                side,
                price,
                contracts,
                cost,
                fair_prob,
                order_id,
                now,
            ),
        )


def mark_order_canceled(order_id: str) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE orders SET status = 'canceled' WHERE kalshi_order_id = ?",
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
) -> int:
    now = datetime.now(UTC).isoformat()
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO paper_orders (
                kalshi_ticker, strategy, order_style, side, price_dollars,
                contracts, cost_dollars, fair_prob_at_bet, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'resting', ?)
            """,
            (
                ticker,
                strategy,
                order_style,
                side,
                price,
                contracts,
                cost,
                fair_prob,
                now,
            ),
        )
        return int(cur.lastrowid)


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


def close_paper_position(ticker: str, exit_price: Decimal) -> Decimal:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, contracts, cost_dollars FROM paper_orders WHERE kalshi_ticker = ? AND status = 'filled'",
            (ticker,),
        ).fetchall()
        total_pnl = Decimal("0.00")
        for r in rows:
            proceeds = (exit_price * Decimal(str(r["contracts"]))).quantize(
                Decimal("0.01")
            )
            pnl = (proceeds - Decimal(r["cost_dollars"])).quantize(Decimal("0.01"))
            total_pnl += pnl
            conn.execute(
                "UPDATE paper_orders SET status = 'closed', settled_pnl_dollars = ? WHERE id = ?",
                (f"{pnl:.2f}", r["id"]),
            )
    return total_pnl


def get_last_kalshi_ask(ticker: str) -> float | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT last_ask FROM kalshi_snapshots WHERE ticker = ?", (ticker,)
        ).fetchone()
    return float(row["last_ask"]) if row and row["last_ask"] is not None else None


def get_kalshi_quote(ticker: str) -> dict[str, float | str | None]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT last_bid, last_ask, title, subtitle, updated_at FROM kalshi_snapshots WHERE ticker = ?",
            (ticker,),
        ).fetchone()
    if not row:
        return {
            "bid": None,
            "ask": None,
            "title": "",
            "subtitle": "",
            "updated_at": None,
        }
    return {
        "bid": float(row["last_bid"]) if row["last_bid"] is not None else None,
        "ask": float(row["last_ask"]) if row["last_ask"] is not None else None,
        "title": row["title"] or "",
        "subtitle": row["subtitle"] or "",
        "updated_at": row["updated_at"],
    }


def upsert_kalshi_snapshot(
    ticker: str,
    ask: float | None,
    updated_at: str,
    sport_key: str | None = None,
    bid: float | None = None,
    title: str | None = None,
    subtitle: str | None = None,
) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO kalshi_snapshots (ticker, sport_key, title, subtitle, last_bid, last_ask, updated_at)
            VALUES (?, COALESCE(?, ''), COALESCE(?, ''), COALESCE(?, ''), ?, ?, ?)
            ON CONFLICT(ticker) DO UPDATE SET
                sport_key = CASE WHEN excluded.sport_key != '' THEN excluded.sport_key ELSE kalshi_snapshots.sport_key END,
                title = CASE WHEN excluded.title != '' THEN excluded.title ELSE kalshi_snapshots.title END,
                subtitle = CASE WHEN excluded.subtitle != '' THEN excluded.subtitle ELSE kalshi_snapshots.subtitle END,
                last_bid = COALESCE(excluded.last_bid, kalshi_snapshots.last_bid),
                last_ask = COALESCE(excluded.last_ask, kalshi_snapshots.last_ask),
                updated_at = excluded.updated_at
            """,
            (ticker, sport_key, title, subtitle, bid, ask, updated_at),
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
