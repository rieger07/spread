"""Zero-credit 7-day sports schedule aggregator, Kalshi overlay, wave planner, and watcher gate."""

from __future__ import annotations

import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx

from spread import db, kalshi, options, quota, scanner, scores
from spread.config import settings
from spread.time_utils import (
    KALSHI_TICKER_TZ,
    format_countdown_hours,
    format_display_event_dt,
    get_display_timezone_name,
    get_display_tz,
    get_timezone_abbr,
    parse_utc_dt,
    utc_now_iso,
)

logger = logging.getLogger(__name__)

SCHEDULE_SPORTS: tuple[tuple[str, str], ...] = (
    ("NBA", "basketball_nba"),
    ("NFL", "americanfootball_nfl"),
    ("NCAAB", "basketball_ncaab"),
    ("NHL", "icehockey_nhl"),
)
SPORT_LABEL_TO_KEY: dict[str, str] = {label: key for label, key in SCHEDULE_SPORTS}
SPORT_KEY_TO_LABEL: dict[str, str] = {key: label for label, key in SCHEDULE_SPORTS}
MARKET_TYPES: tuple[str, ...] = ("ML", "SPREAD", "TOTAL")

TODAY_SCHEDULE_TTL_SECONDS = 300.0
FUTURE_SCHEDULE_TTL_SECONDS = 3600.0
KALSHI_OVERLAY_TTL_SECONDS = 120.0
ERROR_CACHE_TTL_SECONDS = 60.0
HTTP_TIMEOUT_SECONDS = 6.0


def is_schedule_fetching_enabled() -> bool:
    """Return True when live schedule fetching is enabled for the active environment."""
    raw_explicit = os.getenv("SPREAD_SCHEDULE_ENABLED")
    if raw_explicit is not None and raw_explicit.strip():
        return raw_explicit.strip().lower() in ("1", "true", "yes", "on")

    if os.getenv("SPREAD_DISABLE_SCHEDULE", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    ):
        return False

    disable_stream = os.getenv(
        "SPREAD_DISABLE_STREAM",
        "true" if settings.disable_stream else "false",
    ).strip().lower() in ("1", "true", "yes", "on")
    if disable_stream:
        return False

    return bool(settings.schedule_enabled)


def resolve_watcher_gate_config() -> dict[str, Any]:
    """Return effective Watcher pre-tip window gate settings from app_settings or env."""
    saved = db.get_app_settings()
    raw_enabled = saved.get("watcher_window_gate_enabled")
    if raw_enabled is not None and raw_enabled.strip():
        enabled = raw_enabled.strip().lower() in ("1", "true", "yes", "on")
    else:
        enabled = bool(settings.watcher_window_gate_enabled)

    max_hours = float(settings.watcher_pre_tip_max_hours)
    raw_max = saved.get("watcher_pre_tip_max_hours")
    if raw_max is not None and raw_max.strip():
        try:
            max_hours = max(0.5, min(168.0, float(raw_max)))
        except ValueError:
            pass

    min_mins = int(settings.watcher_pre_tip_min_mins)
    raw_min = saved.get("watcher_pre_tip_min_mins")
    if raw_min is not None and raw_min.strip():
        try:
            min_mins = max(0, min(180, int(float(raw_min))))
        except ValueError:
            pass

    return {
        "enabled": enabled,
        "pre_tip_max_hours": max_hours,
        "pre_tip_min_mins": min_mins,
    }


def _format_local_clock(dt_utc: datetime, tz_name: str | None) -> str:
    tz = get_display_tz(tz_name)
    local_dt = dt_utc.astimezone(tz)
    tz_abbr = local_dt.tzname() or get_timezone_abbr(tz_name, dt_utc)
    return f"{local_dt.strftime('%-I:%M %p')} {tz_abbr}".strip()


def _format_local_clock_short(dt_utc: datetime, tz_name: str | None) -> str:
    tz = get_display_tz(tz_name)
    return dt_utc.astimezone(tz).strftime("%-I:%M %p")


def _compute_espn_ttl(espn_date: str, now: datetime | None = None) -> float:
    ref = now or datetime.now(UTC)
    et_today = ref.astimezone(KALSHI_TICKER_TZ).date()
    near_dates = {
        (et_today - timedelta(days=1)).strftime("%Y%m%d"),
        et_today.strftime("%Y%m%d"),
        (et_today + timedelta(days=1)).strftime("%Y%m%d"),
    }
    return TODAY_SCHEDULE_TTL_SECONDS if espn_date in near_dates else FUTURE_SCHEDULE_TTL_SECONDS


def _espn_dates_for_display_dates(
    display_dates: list[date], tz_name: str
) -> list[str]:
    """Return sorted YYYYMMDD Eastern dates needed to cover all display_dates."""
    if not display_dates:
        return []
    tz = get_display_tz(tz_name)
    first_local = datetime.combine(display_dates[0], datetime.min.time(), tzinfo=tz)
    last_local = datetime.combine(display_dates[-1], datetime.max.time(), tzinfo=tz)
    start_et = first_local.astimezone(KALSHI_TICKER_TZ).date()
    end_et = last_local.astimezone(KALSHI_TICKER_TZ).date()
    if tz_name.upper() != "AMERICA/NEW_YORK":
        start_et = start_et - timedelta(days=1)

    dates: list[str] = []
    cur = start_et
    while cur <= end_et:
        dates.append(cur.strftime("%Y%m%d"))
        cur += timedelta(days=1)
    return dates


def _is_quotable_market(
    market: dict[str, Any], min_price: float = 0.25, max_price: float = 0.75
) -> bool:
    quotes = scanner._extract_quotes(market)
    for ask in (quotes["yes_ask"], quotes["no_ask"]):
        if ask is not None and min_price <= ask <= max_price:
            return True
    return False


def match_kalshi_market_to_espn_game(
    market: dict[str, Any], game: dict[str, Any], sport_key: str
) -> bool:
    """Return True if a Kalshi market dict corresponds to the normalized ESPN game."""
    ticker = str(market.get("ticker") or "").strip().upper()
    start_utc = str(game.get("start_time_utc") or "").strip()
    if start_utc and ticker and not scanner.date_matches(start_utc, ticker):
        return False

    home_name = str(game.get("home_name") or "").strip()
    away_name = str(game.get("away_name") or "").strip()

    t_check: bool | None = None
    if ticker and sport_key and home_name and away_name:
        t_check = scanner.ticker_matches_game(ticker, home_name, away_name, sport_key)
        if t_check is not None:
            return t_check

    matchup_code, _ = (
        scanner.extract_ticker_matchup_code(ticker) if ticker else (None, None)
    )
    if matchup_code:
        away_codes = scores._expand_abbr(str(game.get("away_abbr") or ""))
        home_codes = scores._expand_abbr(str(game.get("home_abbr") or ""))
        if away_codes and home_codes:
            valid_pairs = {a + h for a in away_codes for h in home_codes} | {
                h + a for a in away_codes for h in home_codes
            }
            if matchup_code in valid_pairs:
                return True

    title_norm = scanner.normalize(str(market.get("title") or ""))
    if title_norm:
        away_full, away_alt = scores._team_names_for_match(game, "away")
        home_full, home_alt = scores._team_names_for_match(game, "home")
        away_ok = scores._matchup_contains_any(
            title_norm, away_full
        ) or scores._matchup_contains_any(title_norm, away_alt)
        home_ok = scores._matchup_contains_any(
            title_norm, home_full
        ) or scores._matchup_contains_any(title_norm, home_alt)
        if away_ok and home_ok:
            return True

    return False


def _index_kalshi_markets_by_date(
    markets_by_type: dict[str, list[dict[str, Any]]],
) -> dict[str, list[tuple[str, dict[str, Any]]]]:
    indexed: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for mtype in MARKET_TYPES:
        for market in markets_by_type.get(mtype, []):
            ticker = str(market.get("ticker") or "").strip().upper()
            t_date = scanner.extract_ticker_date(ticker) or "" if ticker else ""
            indexed.setdefault(t_date, []).append((mtype, market))
    return indexed


def _overlay_kalshi_on_game(
    raw_game: dict[str, Any],
    *,
    sport_label: str,
    sport_key: str,
    indexed_kalshi: dict[str, list[tuple[str, dict[str, Any]]]] | None,
    tz_name: str,
    now: datetime,
) -> dict[str, Any]:
    formatted = scores.format_live_score(raw_game, tz_name=tz_name)
    start_utc = str(raw_game.get("start_time_utc") or "")
    start_dt = parse_utc_dt(start_utc)
    display_tz = get_display_tz(tz_name)
    display_date_iso = (
        start_dt.astimezone(display_tz).date().isoformat() if start_dt is not None else ""
    )
    hours_until = (
        (start_dt - now).total_seconds() / 3600.0 if start_dt is not None else None
    )
    state = str(formatted.get("state") or "pre")
    countdown = ""
    if state != "post" and hours_until is not None:
        countdown = format_countdown_hours(hours_until)

    away_name = str(raw_game.get("away_name") or "").strip()
    home_name = str(raw_game.get("home_name") or "").strip()
    away_abbr = str(formatted.get("away_abbr") or "").strip()
    home_abbr = str(formatted.get("home_abbr") or "").strip()
    short_matchup = (
        f"{away_abbr} @ {home_abbr}".strip(" @")
        or f"{away_name} @ {home_name}".strip(" @")
    )
    matchup = f"{away_name} @ {home_name}".strip(" @") or short_matchup

    matched_types_set: set[str] = set()
    quotable_types_set: set[str] = set()
    matched_count = 0
    total_vol = 0.0
    best_ml_ticker = ""
    best_ml_vol = -1.0
    best_any_ticker = ""
    best_any_vol = -1.0

    if indexed_kalshi is not None and start_dt is not None:
        et_slug = start_dt.astimezone(KALSHI_TICKER_TZ).strftime("%y%b%d").upper()
        candidates: list[tuple[str, dict[str, Any]]] = []
        candidates.extend(indexed_kalshi.get(et_slug, []))
        candidates.extend(indexed_kalshi.get("", []))

        for mtype, m in candidates:
            if not match_kalshi_market_to_espn_game(m, raw_game, sport_key):
                continue
            matched_count += 1
            matched_types_set.add(mtype)
            if _is_quotable_market(m):
                quotable_types_set.add(mtype)
            vol = float(m.get("volume_fp") or m.get("volume") or 0.0)
            total_vol += vol
            ticker = str(m.get("ticker") or "").strip()
            if ticker:
                if mtype == "ML" and vol > best_ml_vol:
                    best_ml_vol = vol
                    best_ml_ticker = ticker
                if vol > best_any_vol:
                    best_any_vol = vol
                    best_any_ticker = ticker

    kalshi_markets = [mt for mt in MARKET_TYPES if mt in matched_types_set]
    kalshi_quotable = [mt for mt in MARKET_TYPES if mt in quotable_types_set]
    link_ticker = best_ml_ticker or best_any_ticker
    kalshi_url = kalshi.build_kalshi_market_url(link_ticker) if link_ticker else None
    kalshi_listed = matched_count > 0

    return {
        "sport": sport_label,
        "sport_key": sport_key,
        "event_id": str(raw_game.get("event_id") or ""),
        "away_name": away_name,
        "home_name": home_name,
        "away_abbr": away_abbr,
        "home_abbr": home_abbr,
        "matchup": matchup,
        "short_matchup": short_matchup,
        "state": state,
        "completed": bool(formatted.get("completed")),
        "start_time_utc": start_utc,
        "display_date_iso": display_date_iso,
        "start_time_short": (
            _format_local_clock(start_dt, tz_name) if start_dt is not None else ""
        ),
        "start_time_display": str(formatted.get("start_time_display") or ""),
        "countdown": countdown,
        "score_line": str(formatted.get("score_line") or short_matchup),
        "status_label": str(formatted.get("status_label") or "PRE"),
        "detail_display": str(formatted.get("detail_display") or ""),
        "kalshi_listed": kalshi_listed,
        "kalshi_markets": kalshi_markets,
        "kalshi_quotable_markets": kalshi_quotable,
        "kalshi_market_count": matched_count,
        "kalshi_volume": total_vol,
        "kalshi_volume_display": (
            options.format_compact_number(total_vol) if kalshi_listed else ""
        ),
        "kalshi_url": kalshi_url,
    }


def _wave_label(first_local: datetime, game_count: int) -> str:
    if game_count <= 1:
        return "Single Game"
    hour = first_local.hour
    if hour < 12:
        return "Morning Wave"
    if hour < 17:
        return "Afternoon Wave"
    if hour < 21:
        return "Evening Wave"
    return "Late Wave"


def cluster_games_into_waves(
    games: list[dict[str, Any]],
    *,
    display_date_iso: str,
    tz_name: str | None = None,
    lead_minutes: int = 90,
    gap_minutes: int = 75,
    max_span_minutes: int = 120,
    now: datetime | None = None,
    open_mtypes_by_sport: dict[str, list[str]] | None = None,
) -> list[dict[str, Any]]:
    """Cluster a day's games into tipoff waves with recommended Odds API scan windows."""
    if not games:
        return []

    eff_tz = tz_name if tz_name is not None else get_display_timezone_name()
    display_tz = get_display_tz(eff_tz)
    ref_now = parse_utc_dt(now) or datetime.now(UTC)
    eff_lead = max(15, int(lead_minutes))
    end_offset_mins = min(30, max(10, eff_lead // 2))

    dated_games: list[tuple[datetime, dict[str, Any]]] = []
    for g in games:
        dt = parse_utc_dt(g.get("start_time_utc"))
        if dt is not None:
            dated_games.append((dt, g))
    dated_games.sort(
        key=lambda pair: (
            pair[0],
            str(pair[1].get("sport") or ""),
            str(pair[1].get("matchup") or ""),
        )
    )
    if not dated_games:
        return []

    groups: list[list[tuple[datetime, dict[str, Any]]]] = []
    gap_td = timedelta(minutes=max(15, int(gap_minutes)))
    span_td = timedelta(minutes=max(30, int(max_span_minutes)))

    for dt, g in dated_games:
        if not groups:
            groups.append([(dt, g)])
            continue
        cur_group = groups[-1]
        first_dt = cur_group[0][0]
        prev_dt = cur_group[-1][0]
        if (dt - prev_dt) <= gap_td and (dt - first_dt) <= span_td:
            cur_group.append((dt, g))
        else:
            groups.append([(dt, g)])

    sport_order = [label for label, _ in SCHEDULE_SPORTS]
    waves: list[dict[str, Any]] = []
    for group in groups:
        first_dt = group[0][0]
        last_dt = group[-1][0]
        wave_games = [item[1] for item in group]

        first_local = first_dt.astimezone(display_tz)
        tz_abbr = first_local.tzname() or get_timezone_abbr(eff_tz, first_dt)

        start_short = _format_local_clock_short(first_dt, eff_tz)
        end_short = _format_local_clock_short(last_dt, eff_tz)
        if first_dt == last_dt or start_short == end_short:
            time_range_display = f"{start_short} {tz_abbr}".strip()
        else:
            time_range_display = f"{start_short} – {end_short} {tz_abbr}".strip()

        scan_start = first_dt - timedelta(minutes=eff_lead)
        scan_end = first_dt - timedelta(minutes=end_offset_mins)
        scan_start_s = _format_local_clock_short(scan_start, eff_tz)
        scan_end_s = _format_local_clock_short(scan_end, eff_tz)
        scan_tz_abbr = (
            scan_start.astimezone(display_tz).tzname()
            or get_timezone_abbr(eff_tz, scan_start)
        )
        scan_window_display = f"{scan_start_s} – {scan_end_s} {scan_tz_abbr}".strip()

        has_live = any(g.get("state") == "in" for g in wave_games)
        all_post = all(g.get("state") == "post" for g in wave_games)
        if all_post or (last_dt <= ref_now and not has_live):
            wave_status = "past"
        elif has_live or (first_dt <= ref_now < last_dt):
            wave_status = "live"
        elif scan_start <= ref_now < first_dt:
            wave_status = "scan_now"
        else:
            wave_status = "upcoming"

        mins_until_first = (first_dt - ref_now).total_seconds() / 60.0
        if wave_status == "past":
            countdown_display = "Final"
        elif wave_status == "live":
            countdown_display = "Live"
        elif wave_status == "scan_now":
            tip_cd = format_countdown_hours(max(0.0, mins_until_first / 60.0))
            countdown_display = f"Scan open · tips in {tip_cd}"
        else:
            hrs_to_scan = (scan_start - ref_now).total_seconds() / 3600.0
            if hrs_to_scan > 0:
                countdown_display = f"Scan in {format_countdown_hours(hrs_to_scan)}"
            else:
                tip_cd = format_countdown_hours(max(0.0, mins_until_first / 60.0))
                countdown_display = f"Tips in {tip_cd}"

        raw_counts: dict[str, int] = {}
        raw_kalshi_counts: dict[str, int] = {}
        wave_mtypes_set: set[str] = set()
        for g in wave_games:
            sp = str(g.get("sport") or "")
            if sp:
                raw_counts[sp] = raw_counts.get(sp, 0) + 1
                if g.get("kalshi_listed"):
                    raw_kalshi_counts[sp] = raw_kalshi_counts.get(sp, 0) + 1
            for mt in g.get("kalshi_markets") or []:
                wave_mtypes_set.add(str(mt))

        ordered_sports = [s for s in sport_order if s in raw_counts] + [
            s for s in sorted(raw_counts) if s not in sport_order
        ]
        sport_counts = {s: raw_counts[s] for s in ordered_sports}
        kalshi_sport_counts = {
            s: raw_kalshi_counts[s] for s in ordered_sports if raw_kalshi_counts.get(s, 0) > 0
        }
        sport_keys = [
            SPORT_LABEL_TO_KEY[s] for s in ordered_sports if s in SPORT_LABEL_TO_KEY
        ]
        kalshi_sport_keys = [
            SPORT_LABEL_TO_KEY[s]
            for s in ordered_sports
            if s in SPORT_LABEL_TO_KEY and raw_kalshi_counts.get(s, 0) > 0
        ]

        target_keys = kalshi_sport_keys or sport_keys
        est_credits = 0
        for sk in target_keys:
            if open_mtypes_by_sport is not None:
                mtypes = open_mtypes_by_sport.get(sk, [])
                est_credits += max(1, len(mtypes))
            else:
                est_credits += 3

        recommended_market_types = [
            mt for mt in MARKET_TYPES if mt in wave_mtypes_set
        ] or list(MARKET_TYPES)

        waves.append(
            {
                "wave_id": f"{display_date_iso}:{first_dt.strftime('%Y%m%dT%H%M')}",
                "display_date_iso": display_date_iso,
                "label": _wave_label(first_local, len(wave_games)),
                "first_start_utc": first_dt.isoformat(),
                "last_start_utc": last_dt.isoformat(),
                "time_range_display": time_range_display,
                "recommended_scan_start_utc": scan_start.isoformat(),
                "recommended_scan_end_utc": scan_end.isoformat(),
                "scan_window_display": scan_window_display,
                "wave_status": wave_status,
                "mins_until_first": round(mins_until_first, 1),
                "countdown_display": countdown_display,
                "sports": ordered_sports,
                "sport_keys": sport_keys,
                "kalshi_sport_keys": kalshi_sport_keys,
                "sport_counts": sport_counts,
                "kalshi_sport_counts": kalshi_sport_counts,
                "game_count": len(wave_games),
                "kalshi_listed_count": sum(
                    1 for g in wave_games if g.get("kalshi_listed")
                ),
                "est_credits": est_credits,
                "recommended_market_types": recommended_market_types,
                "games": wave_games,
            }
        )

    return waves


class ScheduleManager:
    """Thread-safe 7-day ESPN schedule + Kalshi market overlay + watcher gate."""

    def __init__(self) -> None:
        self._cache_lock = threading.Lock()
        self._espn_cache: dict[
            tuple[str, str], tuple[float, float, list[dict[str, Any]], bool]
        ] = {}
        self._kalshi_cache: dict[
            str, tuple[float, float, dict[str, list[dict[str, Any]]], bool]
        ] = {}

    def clear_cache(self) -> None:
        with self._cache_lock:
            self._espn_cache.clear()
            self._kalshi_cache.clear()

    def _fetch_espn_date(
        self,
        sport: str,
        espn_date: str,
        *,
        http_client: httpx.Client | None = None,
        force_refresh: bool = False,
        now: datetime | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        endpoint = scores.SPORT_ESPN_ENDPOINTS.get(sport)
        if endpoint is None:
            return [], False

        cache_key = (sport, espn_date)
        now_mono = time.monotonic()
        prev_games: list[dict[str, Any]] = []
        with self._cache_lock:
            cached = self._espn_cache.get(cache_key)
            if cached is not None:
                fetched_mono, ttl, cached_games, had_error = cached
                if not force_refresh and (now_mono - fetched_mono) < ttl:
                    return list(cached_games), had_error
                prev_games = list(cached_games)

        path, extra_params = endpoint
        url = f"{scores.ESPN_SCOREBOARD_BASE}/{path}/scoreboard"
        params = {**extra_params, "dates": espn_date}

        try:
            if http_client is not None:
                resp = http_client.get(url, params=params)
            else:
                with httpx.Client(timeout=HTTP_TIMEOUT_SECONDS) as client:
                    resp = client.get(url, params=params)
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict):
                payload = {}
            games = scores.parse_espn_scoreboard(payload, sport, utc_now_iso())
            ttl = _compute_espn_ttl(espn_date, now=now)
            with self._cache_lock:
                self._espn_cache[cache_key] = (time.monotonic(), ttl, games, False)
            return games, False
        except Exception as exc:
            logger.warning(
                "Schedule ESPN fetch failed for %s (%s): %s", sport, espn_date, exc
            )
            with self._cache_lock:
                self._espn_cache[cache_key] = (
                    time.monotonic(),
                    ERROR_CACHE_TTL_SECONDS,
                    prev_games,
                    True,
                )
            return prev_games, True

    def _fetch_kalshi_sport(
        self,
        sport_key: str,
        *,
        http_client: httpx.Client | None = None,
        force_refresh: bool = False,
    ) -> tuple[dict[str, list[dict[str, Any]]], bool]:
        series_map = scanner.SPORT_SERIES_MAP.get(sport_key)
        if not series_map:
            return {}, False

        now_mono = time.monotonic()
        prev_data: dict[str, list[dict[str, Any]]] = {}
        with self._cache_lock:
            cached = self._kalshi_cache.get(sport_key)
            if cached is not None:
                fetched_mono, ttl, cached_data, had_error = cached
                if not force_refresh and (now_mono - fetched_mono) < ttl:
                    return dict(cached_data), had_error
                prev_data = dict(cached_data)

        result: dict[str, list[dict[str, Any]]] = {}
        try:
            if http_client is not None:
                for mtype in MARKET_TYPES:
                    series = series_map.get(mtype)
                    if series:
                        result[mtype] = scanner.fetch_kalshi_markets(http_client, series)
            else:
                with httpx.Client(timeout=HTTP_TIMEOUT_SECONDS) as client:
                    for mtype in MARKET_TYPES:
                        series = series_map.get(mtype)
                        if series:
                            result[mtype] = scanner.fetch_kalshi_markets(client, series)
            with self._cache_lock:
                self._kalshi_cache[sport_key] = (
                    time.monotonic(),
                    KALSHI_OVERLAY_TTL_SECONDS,
                    result,
                    False,
                )
            return result, False
        except Exception as exc:
            logger.warning(
                "Schedule Kalshi fetch failed for %s: %s", sport_key, exc
            )
            with self._cache_lock:
                self._kalshi_cache[sport_key] = (
                    time.monotonic(),
                    ERROR_CACHE_TTL_SECONDS,
                    prev_data,
                    True,
                )
            return prev_data, True

    def _collect_espn_boards(
        self,
        sports: list[str],
        espn_dates: list[str],
        *,
        http_client: httpx.Client | None = None,
        force_refresh: bool = False,
        now: datetime | None = None,
    ) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
        raw_by_sport: dict[str, list[dict[str, Any]]] = {sp: [] for sp in sports}
        error_sports: set[str] = set()
        tasks = [(sp, d) for sp in sports for d in espn_dates]

        results: dict[tuple[str, str], tuple[list[dict[str, Any]], bool]] = {}
        if http_client is not None or len(tasks) <= 1:
            for sp, d in tasks:
                results[(sp, d)] = self._fetch_espn_date(
                    sp,
                    d,
                    http_client=http_client,
                    force_refresh=force_refresh,
                    now=now,
                )
        else:
            with ThreadPoolExecutor(max_workers=6) as pool:
                futures = {
                    (sp, d): pool.submit(
                        self._fetch_espn_date,
                        sp,
                        d,
                        http_client=None,
                        force_refresh=force_refresh,
                        now=now,
                    )
                    for sp, d in tasks
                }
                for key, fut in futures.items():
                    results[key] = fut.result()

        seen_keys: dict[str, set[str]] = {sp: set() for sp in sports}
        for sp, d in tasks:
            games, had_error = results.get((sp, d), ([], False))
            if had_error and not games:
                error_sports.add(sp)
            for g in games:
                eid = str(g.get("event_id") or "").strip()
                dedup_id = (
                    f"{sp}:{eid}"
                    if eid
                    else f"{sp}:{g.get('away_name')}:{g.get('home_name')}:{g.get('start_time_utc')}"
                )
                if dedup_id in seen_keys[sp]:
                    continue
                seen_keys[sp].add(dedup_id)
                raw_by_sport[sp].append(g)

        return raw_by_sport, sorted(error_sports)

    def _collect_kalshi_overlays(
        self,
        sport_keys: list[str],
        *,
        http_client: httpx.Client | None = None,
        force_refresh: bool = False,
    ) -> tuple[dict[str, dict[str, list[dict[str, Any]]]], list[str]]:
        overlays: dict[str, dict[str, list[dict[str, Any]]]] = {}
        kalshi_errors: list[str] = []

        results: dict[str, tuple[dict[str, list[dict[str, Any]]], bool]] = {}
        if http_client is not None or len(sport_keys) <= 1:
            for sk in sport_keys:
                results[sk] = self._fetch_kalshi_sport(
                    sk, http_client=http_client, force_refresh=force_refresh
                )
        else:
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = {
                    sk: pool.submit(
                        self._fetch_kalshi_sport,
                        sk,
                        http_client=None,
                        force_refresh=force_refresh,
                    )
                    for sk in sport_keys
                }
                for sk, fut in futures.items():
                    results[sk] = fut.result()

        for sk in sport_keys:
            data, had_err = results.get(sk, ({}, False))
            overlays[sk] = data
            if had_err and not any(data.values()):
                kalshi_errors.append(SPORT_KEY_TO_LABEL.get(sk, sk))
        return overlays, sorted(kalshi_errors)

    def get_weekly_schedule(
        self,
        days: int = 7,
        *,
        tz_name: str | None = None,
        lead_minutes: int | None = None,
        now: datetime | None = None,
        http_client: httpx.Client | None = None,
        force_refresh: bool = False,
        force_enabled: bool = False,
        include_kalshi: bool = True,
    ) -> dict[str, Any]:
        """Aggregate the 7-day sports slate, Kalshi market availability, and scan waves."""
        eff_tz = tz_name if tz_name is not None else get_display_timezone_name()
        display_tz = get_display_tz(eff_tz)
        ref_now = parse_utc_dt(now) or datetime.now(UTC)
        tz_abbr = get_timezone_abbr(eff_tz, ref_now)
        eff_lead = (
            int(lead_minutes)
            if lead_minutes is not None
            else max(30, int(settings.alert_tipoff_lead_mins or 90))
        )
        eff_days = max(1, min(14, int(days)))
        display_today = ref_now.astimezone(display_tz).date()
        display_dates = [display_today + timedelta(days=i) for i in range(eff_days)]
        display_date_set = {d.isoformat() for d in display_dates}
        sport_labels = [label for label, _ in SCHEDULE_SPORTS]
        sport_keys = [key for _, key in SCHEDULE_SPORTS]

        quota_status = quota.quota_manager.status()
        if not force_enabled and http_client is None and not is_schedule_fetching_enabled():
            empty_days = _build_day_summaries(
                display_dates=display_dates,
                games_by_date={},
                display_today=display_today,
                tz_name=eff_tz,
                lead_minutes=eff_lead,
                now=ref_now,
                open_mtypes_by_sport=None,
            )
            return {
                "days": empty_days,
                "sport_readiness": _build_sport_readiness(
                    games_by_sport={},
                    display_today_iso=display_today.isoformat(),
                    open_mtypes_by_sport={},
                    tz_name=eff_tz,
                    now=ref_now,
                ),
                "next_wave": None,
                "quota_pacing": {
                    **quota_status,
                    "active_today_sports": [],
                    "active_today_market_types": list(MARKET_TYPES),
                    "active_today_credits": 0,
                    "recommended_sports_today": [],
                },
                "fetch_errors": [],
                "kalshi_errors": [],
                "fetching_disabled": True,
                "display_timezone": eff_tz,
                "display_timezone_abbr": tz_abbr,
                "generated_at": ref_now.isoformat(),
            }

        espn_dates = _espn_dates_for_display_dates(display_dates, eff_tz)
        raw_by_sport, fetch_errors = self._collect_espn_boards(
            sport_labels,
            espn_dates,
            http_client=http_client,
            force_refresh=force_refresh,
            now=ref_now,
        )

        kalshi_overlays: dict[str, dict[str, list[dict[str, Any]]]] = {}
        kalshi_errors: list[str] = []
        if include_kalshi:
            kalshi_overlays, kalshi_errors = self._collect_kalshi_overlays(
                sport_keys,
                http_client=http_client,
                force_refresh=force_refresh,
            )

        open_mtypes_by_sport: dict[str, list[str]] = {}
        indexed_by_sport: dict[str, dict[str, list[tuple[str, dict[str, Any]]]]] = {}
        for sk in sport_keys:
            m_by_type = kalshi_overlays.get(sk, {})
            indexed_by_sport[sk] = _index_kalshi_markets_by_date(m_by_type)
            open_mtypes_by_sport[sk] = [
                mt
                for mt in MARKET_TYPES
                if any(_is_quotable_market(m) for m in m_by_type.get(mt, []))
            ]

        games_by_date: dict[str, list[dict[str, Any]]] = {
            d.isoformat(): [] for d in display_dates
        }
        enriched_by_sport: dict[str, list[dict[str, Any]]] = {
            sp: [] for sp in sport_labels
        }

        for sp_label, sk in SCHEDULE_SPORTS:
            indexed = indexed_by_sport.get(sk) if include_kalshi else None
            for raw_g in raw_by_sport.get(sp_label, []):
                enriched = _overlay_kalshi_on_game(
                    raw_g,
                    sport_label=sp_label,
                    sport_key=sk,
                    indexed_kalshi=indexed,
                    tz_name=eff_tz,
                    now=ref_now,
                )
                d_iso = enriched["display_date_iso"]
                if d_iso not in display_date_set:
                    continue
                games_by_date[d_iso].append(enriched)
                enriched_by_sport[sp_label].append(enriched)

        day_summaries = _build_day_summaries(
            display_dates=display_dates,
            games_by_date=games_by_date,
            display_today=display_today,
            tz_name=eff_tz,
            lead_minutes=eff_lead,
            now=ref_now,
            open_mtypes_by_sport=open_mtypes_by_sport if include_kalshi else None,
        )

        next_wave: dict[str, Any] | None = None
        for d in day_summaries:
            for w in d["waves"]:
                if w["wave_status"] in ("scan_now", "live", "upcoming"):
                    next_wave = {
                        **w,
                        "day_label": d["day_label"],
                        "short_day": d["short_day"],
                        "short_date": d["short_date"],
                    }
                    break
            if next_wave is not None:
                break

        today_summary = day_summaries[0] if day_summaries else None
        active_today_sports = (
            list(today_summary["kalshi_sport_keys"] or today_summary["active_sport_keys"])
            if today_summary
            else []
        )
        active_mtypes_set: set[str] = set()
        if today_summary:
            for g in today_summary["games"]:
                if not today_summary["kalshi_sport_keys"] or g["kalshi_listed"]:
                    for mt in g.get("kalshi_quotable_markets") or g.get("kalshi_markets") or []:
                        active_mtypes_set.add(str(mt))
        active_today_market_types = [
            mt for mt in MARKET_TYPES if mt in active_mtypes_set
        ] or list(MARKET_TYPES)
        active_today_credits = (
            sum(
                max(1, len(open_mtypes_by_sport.get(sk, [])))
                for sk in active_today_sports
            )
            if include_kalshi
            else len(active_today_sports) * len(active_today_market_types)
        )

        readiness = _build_sport_readiness(
            games_by_sport=enriched_by_sport,
            display_today_iso=display_today.isoformat(),
            open_mtypes_by_sport=open_mtypes_by_sport,
            tz_name=eff_tz,
            now=ref_now,
        )

        return {
            "days": day_summaries,
            "sport_readiness": readiness,
            "next_wave": next_wave,
            "quota_pacing": {
                **quota_status,
                "active_today_sports": active_today_sports,
                "active_today_market_types": active_today_market_types,
                "active_today_credits": active_today_credits,
                "recommended_sports_today": active_today_sports,
            },
            "fetch_errors": fetch_errors,
            "kalshi_errors": kalshi_errors,
            "fetching_disabled": False,
            "display_timezone": eff_tz,
            "display_timezone_abbr": tz_abbr,
            "generated_at": ref_now.isoformat(),
        }

    def get_cached_sport_hints(
        self,
        *,
        tz_name: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Return 0-network scan hints (cooldown + cached today counts) keyed by sport_key."""
        eff_tz = tz_name if tz_name is not None else get_display_timezone_name()
        display_tz = get_display_tz(eff_tz)
        ref_now = parse_utc_dt(now) or datetime.now(UTC)
        display_today = ref_now.astimezone(display_tz).date()
        espn_dates = _espn_dates_for_display_dates([display_today], eff_tz)
        now_mono = time.monotonic()

        hints: dict[str, dict[str, Any]] = {}
        for sp_label, sk in SCHEDULE_SPORTS:
            in_cooldown, cooldown_mins = quota.quota_manager.check_sport_cooldown(sk)

            cached_games: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            all_dates_cached = True
            with self._cache_lock:
                for ed in espn_dates:
                    entry = self._espn_cache.get((sp_label, ed))
                    if entry is None:
                        all_dates_cached = False
                        continue
                    fetched_mono, ttl, games_list, _ = entry
                    if (now_mono - fetched_mono) >= ttl:
                        all_dates_cached = False
                        continue
                    for g in games_list:
                        eid = str(g.get("event_id") or "")
                        dedup = eid or f"{g.get('away_name')}:{g.get('home_name')}:{g.get('start_time_utc')}"
                        if dedup in seen_ids:
                            continue
                        seen_ids.add(dedup)
                        cached_games.append(g)

                k_entry = self._kalshi_cache.get(sk)
                kalshi_by_type: dict[str, list[dict[str, Any]]] | None = None
                if k_entry is not None and (now_mono - k_entry[0]) < k_entry[1]:
                    kalshi_by_type = k_entry[2]

            today_games: int | None = None
            today_kalshi_games: int | None = None
            if cached_games or all_dates_cached:
                today_list: list[dict[str, Any]] = []
                for g in cached_games:
                    g_dt = parse_utc_dt(g.get("start_time_utc"))
                    if g_dt is not None and g_dt.astimezone(display_tz).date() == display_today:
                        today_list.append(g)
                today_games = len(today_list)
                if kalshi_by_type is not None:
                    indexed = _index_kalshi_markets_by_date(kalshi_by_type)
                    listed = 0
                    for g in today_list:
                        g_dt = parse_utc_dt(g.get("start_time_utc"))
                        if g_dt is None:
                            continue
                        et_slug = g_dt.astimezone(KALSHI_TICKER_TZ).strftime("%y%b%d").upper()
                        cands = indexed.get(et_slug, []) + indexed.get("", [])
                        if any(
                            match_kalshi_market_to_espn_game(m, g, sk)
                            for _, m in cands
                        ):
                            listed += 1
                    today_kalshi_games = listed

            if in_cooldown:
                badge = f"{cooldown_mins}m"
                tooltip = f"{sp_label}: cooldown active ({cooldown_mins}m remaining)"
            elif today_kalshi_games is not None:
                badge = f"{today_kalshi_games}g"
                tooltip = (
                    f"{sp_label}: {today_kalshi_games} Kalshi-listed today "
                    f"({today_games or 0} total ESPN games)"
                )
            elif today_games is not None:
                badge = f"{today_games}g"
                tooltip = f"{sp_label}: {today_games} ESPN games today"
            else:
                badge = ""
                tooltip = f"{sp_label}: open Schedule tab to load today's slate"

            hints[sk] = {
                "sport": sp_label,
                "sport_key": sk,
                "in_cooldown": in_cooldown,
                "cooldown_mins": cooldown_mins,
                "today_games": today_games,
                "today_kalshi_games": today_kalshi_games,
                "has_kalshi_today": bool(
                    today_kalshi_games is not None and today_kalshi_games > 0
                ),
                "badge": badge,
                "tooltip": tooltip,
            }
        return hints

    def get_watcher_window_eligibility(
        self,
        sports: list[str] | None = None,
        *,
        max_hours_before_tip: float = 4.0,
        min_mins_before_tip: int = 15,
        now: datetime | None = None,
        http_client: httpx.Client | None = None,
        force_enabled: bool = False,
    ) -> dict[str, Any]:
        """Determine which sports have games in the pre-tip watcher window (fail-closed)."""
        ref_now = parse_utc_dt(now) or datetime.now(UTC)
        target_keys = list(sports or [key for _, key in SCHEDULE_SPORTS])
        max_hrs = max(0.5, float(max_hours_before_tip))
        min_mins = max(0, int(min_mins_before_tip))
        max_secs = max_hrs * 3600.0
        min_secs = float(min_mins) * 60.0

        if (
            not force_enabled
            and http_client is None
            and not is_schedule_fetching_enabled()
        ):
            blocked = {
                sk: "schedule fetching disabled (fail-closed)" for sk in target_keys
            }
            return {
                "eligible_sports": [],
                "blocked_sports": blocked,
                "error_sports": [],
                "in_window_et_dates": {},
                "next_in_window_game": None,
            }

        window_end = ref_now + timedelta(hours=max_hrs)
        start_et = ref_now.astimezone(KALSHI_TICKER_TZ).date()
        end_et = window_end.astimezone(KALSHI_TICKER_TZ).date()
        espn_dates: list[str] = []
        cur = start_et
        while cur <= end_et:
            espn_dates.append(cur.strftime("%Y%m%d"))
            cur += timedelta(days=1)

        label_for_key = {
            sk: SPORT_KEY_TO_LABEL[sk]
            for sk in target_keys
            if sk in SPORT_KEY_TO_LABEL
        }
        unique_labels = list(dict.fromkeys(label_for_key.values()))
        raw_by_sport, error_labels = self._collect_espn_boards(
            unique_labels,
            espn_dates,
            http_client=http_client,
            force_refresh=False,
            now=ref_now,
        )
        error_label_set = set(error_labels)

        eligible_sports: list[str] = []
        blocked_sports: dict[str, str] = {}
        error_sports: list[str] = []
        in_window_et_dates: dict[str, set[str]] = {}
        soonest_global: tuple[float, dict[str, Any]] | None = None

        for sk in target_keys:
            sp_label = SPORT_KEY_TO_LABEL.get(sk)
            if not sp_label:
                blocked_sports[sk] = "unsupported sport"
                continue

            games = raw_by_sport.get(sp_label, [])
            in_window: list[tuple[float, datetime, dict[str, Any]]] = []
            next_future_secs: float | None = None

            for g in games:
                if g.get("state") == "post":
                    continue
                g_dt = parse_utc_dt(g.get("start_time_utc"))
                if g_dt is None:
                    continue
                delta_secs = (g_dt - ref_now).total_seconds()
                if delta_secs > 0 and (
                    next_future_secs is None or delta_secs < next_future_secs
                ):
                    next_future_secs = delta_secs

                after_min = (
                    delta_secs > 0.0 if min_secs <= 0.0 else delta_secs >= min_secs
                )
                if after_min and delta_secs <= max_secs:
                    in_window.append((delta_secs, g_dt, g))

            if in_window:
                in_window.sort(key=lambda item: item[0])
                eligible_sports.append(sk)
                in_window_et_dates[sk] = {
                    g_dt.astimezone(KALSHI_TICKER_TZ).strftime("%y%b%d").upper()
                    for _, g_dt, _ in in_window
                }
                lead_secs, _, lead_game = in_window[0]
                if soonest_global is None or lead_secs < soonest_global[0]:
                    soonest_global = (
                        lead_secs,
                        {
                            "sport": sp_label,
                            "sport_key": sk,
                            "matchup": f"{lead_game.get('away_name', '')} @ {lead_game.get('home_name', '')}",
                            "start_time_utc": lead_game.get("start_time_utc"),
                            "countdown": format_countdown_hours(lead_secs / 3600.0),
                        },
                    )
            elif sp_label in error_label_set and not games:
                error_sports.append(sk)
                blocked_sports[sk] = "schedule fetch error (fail-closed)"
            elif next_future_secs is not None:
                if next_future_secs < min_secs:
                    blocked_sports[sk] = (
                        f"next game tips in {format_countdown_hours(next_future_secs / 3600.0)} (< {min_mins}m cutoff)"
                    )
                else:
                    blocked_sports[sk] = (
                        f"next game in {format_countdown_hours(next_future_secs / 3600.0)}"
                    )
            else:
                blocked_sports[sk] = f"no games in next {max_hrs:g}h"

        return {
            "eligible_sports": eligible_sports,
            "blocked_sports": blocked_sports,
            "error_sports": error_sports,
            "in_window_et_dates": in_window_et_dates,
            "next_in_window_game": soonest_global[1] if soonest_global else None,
        }


def _build_day_summaries(
    *,
    display_dates: list[date],
    games_by_date: dict[str, list[dict[str, Any]]],
    display_today: date,
    tz_name: str,
    lead_minutes: int,
    now: datetime,
    open_mtypes_by_sport: dict[str, list[str]] | None,
) -> list[dict[str, Any]]:
    sport_order = [label for label, _ in SCHEDULE_SPORTS]
    tomorrow = display_today + timedelta(days=1)
    summaries: list[dict[str, Any]] = []

    for d in display_dates:
        d_iso = d.isoformat()
        day_games = list(games_by_date.get(d_iso, []))
        day_games.sort(
            key=lambda g: (
                parse_utc_dt(g.get("start_time_utc")) or now,
                str(g.get("sport") or ""),
                str(g.get("matchup") or ""),
            )
        )
        waves = cluster_games_into_waves(
            day_games,
            display_date_iso=d_iso,
            tz_name=tz_name,
            lead_minutes=lead_minutes,
            now=now,
            open_mtypes_by_sport=open_mtypes_by_sport,
        )

        raw_counts: dict[str, int] = {}
        raw_kalshi_counts: dict[str, int] = {}
        start_dts: list[datetime] = []
        for g in day_games:
            sp = str(g.get("sport") or "")
            if sp:
                raw_counts[sp] = raw_counts.get(sp, 0) + 1
                if g.get("kalshi_listed"):
                    raw_kalshi_counts[sp] = raw_kalshi_counts.get(sp, 0) + 1
            dt = parse_utc_dt(g.get("start_time_utc"))
            if dt is not None:
                start_dts.append(dt)

        ordered_sports = [s for s in sport_order if s in raw_counts] + [
            s for s in sorted(raw_counts) if s not in sport_order
        ]
        sport_counts = {s: raw_counts[s] for s in ordered_sports}
        kalshi_sport_counts = {
            s: raw_kalshi_counts[s]
            for s in ordered_sports
            if raw_kalshi_counts.get(s, 0) > 0
        }
        active_sport_keys = [
            SPORT_LABEL_TO_KEY[s] for s in ordered_sports if s in SPORT_LABEL_TO_KEY
        ]
        kalshi_sport_keys = [
            SPORT_LABEL_TO_KEY[s]
            for s in ordered_sports
            if s in SPORT_LABEL_TO_KEY and raw_kalshi_counts.get(s, 0) > 0
        ]

        if start_dts:
            first_dt = min(start_dts)
            last_dt = max(start_dts)
            tz_abbr = get_timezone_abbr(tz_name, first_dt)
            s_str = _format_local_clock_short(first_dt, tz_name)
            e_str = _format_local_clock_short(last_dt, tz_name)
            time_window_display = (
                f"{s_str} {tz_abbr}"
                if first_dt == last_dt or s_str == e_str
                else f"{s_str} – {e_str} {tz_abbr}"
            )
        else:
            time_window_display = ""

        target_keys = kalshi_sport_keys or active_sport_keys
        est_credits = 0
        for sk in target_keys:
            if open_mtypes_by_sport is not None:
                est_credits += max(1, len(open_mtypes_by_sport.get(sk, [])))
            else:
                est_credits += 3

        is_today = d == display_today
        is_tomorrow = d == tomorrow
        prefix = "Today · " if is_today else ("Tomorrow · " if is_tomorrow else "")
        day_label = f"{prefix}{d.strftime('%a, %b %-d')}"

        summaries.append(
            {
                "date_iso": d_iso,
                "day_label": day_label,
                "short_day": d.strftime("%a"),
                "short_date": d.strftime("%b %-d"),
                "is_today": is_today,
                "is_tomorrow": is_tomorrow,
                "total_games": len(day_games),
                "kalshi_listed_games": sum(
                    1 for g in day_games if g.get("kalshi_listed")
                ),
                "upcoming_games": sum(1 for g in day_games if g.get("state") == "pre"),
                "live_games": sum(1 for g in day_games if g.get("state") == "in"),
                "sport_counts": sport_counts,
                "kalshi_sport_counts": kalshi_sport_counts,
                "active_sport_keys": active_sport_keys,
                "kalshi_sport_keys": kalshi_sport_keys,
                "time_window_display": time_window_display,
                "est_credits": est_credits,
                "waves": waves,
                "games": day_games,
            }
        )
    return summaries


def _build_sport_readiness(
    *,
    games_by_sport: dict[str, list[dict[str, Any]]],
    display_today_iso: str,
    open_mtypes_by_sport: dict[str, list[str]],
    tz_name: str,
    now: datetime,
) -> list[dict[str, Any]]:
    gate_cfg = resolve_watcher_gate_config()
    max_h = float(gate_cfg["pre_tip_max_hours"])
    min_m = int(gate_cfg["pre_tip_min_mins"])
    max_secs = max_h * 3600.0
    min_secs = float(min_m) * 60.0

    readiness: list[dict[str, Any]] = []
    for sp_label, sk in SCHEDULE_SPORTS:
        sp_games = games_by_sport.get(sp_label, [])
        today_games = [
            g for g in sp_games if g.get("display_date_iso") == display_today_iso
        ]
        today_kalshi = [g for g in today_games if g.get("kalshi_listed")]

        next_game: dict[str, Any] | None = None
        next_secs: float | None = None
        in_watcher_window = False
        for g in sp_games:
            if g.get("state") == "post":
                continue
            g_dt = parse_utc_dt(g.get("start_time_utc"))
            if g_dt is None:
                continue
            delta_secs = (g_dt - now).total_seconds()
            after_min = delta_secs > 0.0 if min_secs <= 0.0 else delta_secs >= min_secs
            if after_min and delta_secs <= max_secs:
                in_watcher_window = True
            if delta_secs >= -3600.0 and (
                next_secs is None or delta_secs < next_secs
            ):
                next_secs = delta_secs
                next_game = g

        in_cooldown, cooldown_mins = quota.quota_manager.check_sport_cooldown(sk)
        open_mtypes = list(open_mtypes_by_sport.get(sk, []))
        est_credits = len(open_mtypes)

        next_utc = str(next_game.get("start_time_utc") or "") if next_game else ""
        next_display = (
            format_display_event_dt(next_utc, tz_name=tz_name) if next_utc else ""
        )
        if next_game and next_game.get("state") == "in":
            next_countdown = "Live"
        elif next_secs is not None:
            next_countdown = format_countdown_hours(max(0.0, next_secs / 3600.0))
        else:
            next_countdown = ""

        readiness.append(
            {
                "sport": sp_label,
                "sport_key": sk,
                "today_games": len(today_games),
                "today_kalshi_games": len(today_kalshi),
                "week_games": len(sp_games),
                "week_kalshi_games": sum(
                    1 for g in sp_games if g.get("kalshi_listed")
                ),
                "next_game_utc": next_utc,
                "next_game_display": next_display,
                "next_game_countdown": next_countdown,
                "open_market_types": open_mtypes,
                "est_credits": est_credits,
                "in_cooldown": in_cooldown,
                "cooldown_mins": cooldown_mins,
                "in_watcher_window": in_watcher_window,
            }
        )
    return readiness


schedule_manager = ScheduleManager()
