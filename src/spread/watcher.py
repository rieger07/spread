from datetime import UTC, datetime, timedelta

from spread import db
from spread.quota import quota_manager
from spread.scanner import SPORT_MAP, fetch_kalshi_markets


def detect_kalshi_triggers(change_threshold: float = 0.02) -> list[str]:
    """Return sport keys that have Kalshi price shifts needing an Odds API check."""
    q = quota_manager.status()
    cooldown = timedelta(minutes=q["cooldown_minutes"])
    now = datetime.now(UTC)
    sports_to_scan: set[str] = set()

    for sport_key, series in SPORT_MAP.items():
        last_scan = db.get_last_sport_scan(sport_key)
        if last_scan and (now - datetime.fromisoformat(last_scan)) < cooldown:
            continue

        markets = fetch_kalshi_markets(series)
        for m in markets:
            ticker = m.get("ticker")
            ask_raw = m.get("yes_ask_dollars")
            if not ticker or ask_raw is None:
                continue
            ask = float(ask_raw)
            prev_ask = db.get_last_kalshi_ask(ticker)
            db.upsert_kalshi_snapshot(ticker, sport_key, ask, now.isoformat())

            if prev_ask is None or abs(ask - prev_ask) >= change_threshold:
                sports_to_scan.add(sport_key)

    return sorted(sports_to_scan)
