"""Live sports scoreboard fetching, matching, caching, and display formatting."""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timedelta
from typing import Any

import httpx

from spread import scanner
from spread.config import settings
from spread.time_utils import (
    KALSHI_TICKER_TZ,
    format_display_event_dt,
    get_display_timezone_name,
    parse_utc_dt,
    to_utc_iso,
    utc_now_iso,
)

logger = logging.getLogger(__name__)

ESPN_SCOREBOARD_BASE = "https://site.api.espn.com/apis/site/v2/sports"

SPORT_ESPN_ENDPOINTS: dict[str, tuple[str, dict[str, str]]] = {
    "NBA": ("basketball/nba", {}),
    "NFL": ("football/nfl", {}),
    "NHL": ("hockey/nhl", {}),
    "NCAAB": (
        "basketball/mens-college-basketball",
        {"groups": "50", "limit": "500"},
    ),
    "MLB": ("baseball/mlb", {}),
    "NCAAF": (
        "football/college-football",
        {"groups": "80", "limit": "500"},
    ),
    "WNBA": ("basketball/wnba", {}),
}

SPORT_TO_SCANNER_KEY: dict[str, str] = {
    "NBA": "basketball_nba",
    "NFL": "americanfootball_nfl",
    "NHL": "icehockey_nhl",
    "NCAAB": "basketball_ncaab",
}

SERIES_PREFIX_TO_SPORT: tuple[tuple[str, str], ...] = (
    ("KXNFL", "NFL"),
    ("KXNBA", "NBA"),
    ("KXNCAAB", "NCAAB"),
    ("KXNCAAM", "NCAAB"),
    ("KXNCAAMB", "NCAAB"),
    ("KXNHL", "NHL"),
    ("KXMLB", "MLB"),
    ("KXNCAAF", "NCAAF"),
    ("KXCFB", "NCAAF"),
    ("KXWNBA", "WNBA"),
)

_ALIAS_GROUPS: tuple[tuple[str, ...], ...] = (
    ("GS", "GSW"),
    ("NY", "NYK"),
    ("NO", "NOP", "NOS"),
    ("SA", "SAS"),
    ("WSH", "WAS"),
    ("UTAH", "UTA"),
    ("TB", "TBB", "TBL"),
    ("NE", "NEP"),
    ("SF", "SFO"),
    ("GB", "GBP"),
    ("KC", "KCC"),
    ("LV", "LVR"),
    ("LA", "LAR", "LAK"),
    ("JAC", "JAX"),
    ("NJ", "NJD"),
    ("SJ", "SJS"),
    ("VGK", "LAS"),
    ("CAL", "CGY"),
    ("NAS", "NSH"),
    ("UCONN", "CONN"),
    ("PHO", "PHX"),
    ("BRK", "BKN"),
    ("CHO", "CHA"),
    ("WIN", "WPG"),
)

ABBR_ALIASES: dict[str, set[str]] = {}
for _group in _ALIAS_GROUPS:
    _group_set = set(_group)
    for _code in _group:
        ABBR_ALIASES[_code] = ABBR_ALIASES.get(_code, set()) | _group_set

LIVE_CACHE_TTL_SECONDS = 15.0
IDLE_CACHE_TTL_SECONDS = 120.0
ERROR_CACHE_TTL_SECONDS = 30.0
HTTP_TIMEOUT_SECONDS = 4.0


def is_live_scores_enabled() -> bool:
    """Return True when live score fetching is enabled for the active environment."""
    raw_explicit = os.getenv("SPREAD_LIVE_SCORES_ENABLED")
    if raw_explicit is not None and raw_explicit.strip():
        return raw_explicit.strip().lower() in ("1", "true", "yes", "on")

    if os.getenv("SPREAD_DISABLE_LIVE_SCORES", "").strip().lower() in (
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

    return bool(settings.live_scores_enabled)


def _safe_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return None


def _expand_abbr(abbr: str) -> set[str]:
    clean = str(abbr or "").strip().upper()
    if not clean:
        return set()
    return ABBR_ALIASES.get(clean, {clean})


def parse_espn_scoreboard(
    payload: dict[str, Any], sport: str, fetched_at: str
) -> list[dict[str, Any]]:
    """Normalize an ESPN scoreboard JSON payload into timezone-agnostic game records."""
    games: list[dict[str, Any]] = []
    norm_sport = str(sport or "").strip().upper()

    for event in payload.get("events") or []:
        if not isinstance(event, dict):
            continue
        competitions = event.get("competitions") or []
        comp = competitions[0] if competitions and isinstance(competitions[0], dict) else {}
        competitors = comp.get("competitors") or []
        if not isinstance(competitors, list) or len(competitors) < 2:
            continue

        home_comp: dict[str, Any] | None = None
        away_comp: dict[str, Any] | None = None
        for c in competitors:
            if not isinstance(c, dict):
                continue
            ha = str(c.get("homeAway") or "").strip().lower()
            if ha == "home":
                home_comp = c
            elif ha == "away":
                away_comp = c
        if home_comp is None or away_comp is None:
            continue

        status = comp.get("status") or event.get("status") or {}
        if not isinstance(status, dict):
            status = {}
        stype = status.get("type") or {}
        if not isinstance(stype, dict):
            stype = {}

        completed = bool(stype.get("completed"))
        raw_state = str(stype.get("state") or "pre").strip().lower()
        if raw_state in ("pre", "in", "post"):
            state = raw_state
        else:
            state = "post" if completed else "pre"

        raw_home_team = home_comp.get("team")
        home_team: dict[str, Any] = (
            raw_home_team if isinstance(raw_home_team, dict) else {}
        )
        raw_away_team = away_comp.get("team")
        away_team: dict[str, Any] = (
            raw_away_team if isinstance(raw_away_team, dict) else {}
        )

        home_abbr = str(home_team.get("abbreviation") or "").strip().upper()
        away_abbr = str(away_team.get("abbreviation") or "").strip().upper()
        home_name = str(
            home_team.get("displayName")
            or home_team.get("name")
            or home_abbr
            or ""
        ).strip()
        away_name = str(
            away_team.get("displayName")
            or away_team.get("name")
            or away_abbr
            or ""
        ).strip()
        home_short = str(home_team.get("shortDisplayName") or home_name).strip()
        away_short = str(away_team.get("shortDisplayName") or away_name).strip()
        home_location = str(home_team.get("location") or "").strip()
        away_location = str(away_team.get("location") or "").strip()

        if state in ("in", "post"):
            away_score = _safe_int(away_comp.get("score"))
            home_score = _safe_int(home_comp.get("score"))
        else:
            away_score = None
            home_score = None

        short_detail = str(
            stype.get("shortDetail")
            or stype.get("detail")
            or stype.get("description")
            or ""
        ).strip()
        display_clock = str(status.get("displayClock") or "").strip()
        period = _safe_int(status.get("period"))
        start_time_utc = to_utc_iso(comp.get("date") or event.get("date"))

        situation = ""
        if state == "in":
            sit_obj = comp.get("situation")
            if isinstance(sit_obj, dict):
                situation = str(
                    sit_obj.get("shortDownDistanceText")
                    or sit_obj.get("downDistanceText")
                    or ""
                ).strip()

        games.append(
            {
                "source": "espn",
                "event_id": str(event.get("id") or ""),
                "sport": norm_sport,
                "state": state,
                "completed": completed,
                "short_detail": short_detail,
                "display_clock": display_clock,
                "period": period,
                "away_abbr": away_abbr,
                "away_name": away_name,
                "away_short": away_short,
                "away_location": away_location,
                "away_score": away_score,
                "home_abbr": home_abbr,
                "home_name": home_name,
                "home_short": home_short,
                "home_location": home_location,
                "home_score": home_score,
                "situation": situation,
                "start_time_utc": start_time_utc,
                "fetched_at": fetched_at,
            }
        )

    return games


def format_live_score(
    game: dict[str, Any], *, tz_name: str | None = None
) -> dict[str, Any]:
    """Format a normalized raw game dict for UI/JSON output in the configured display timezone."""
    state = str(game.get("state") or "pre").strip().lower()
    if state not in ("pre", "in", "post"):
        state = "post" if game.get("completed") else "pre"

    start_time_utc = game.get("start_time_utc")
    start_time_display = format_display_event_dt(start_time_utc, tz_name=tz_name)
    short_detail = str(game.get("short_detail") or "").strip()
    display_clock = str(game.get("display_clock") or "").strip()
    period = game.get("period")

    if state == "in":
        status_label = "● LIVE"
        detail_display = short_detail or (
            f"P{period} {display_clock}".strip() if period else "In Progress"
        )
    elif state == "post":
        status_label = "FINAL"
        detail_display = short_detail or "Final"
    else:
        status_label = "PRE"
        detail_display = start_time_display or "Scheduled"

    away_abbr = str(game.get("away_abbr") or game.get("away_short") or "").strip()
    home_abbr = str(game.get("home_abbr") or game.get("home_short") or "").strip()
    away_score = game.get("away_score")
    home_score = game.get("home_score")

    if (
        state in ("in", "post")
        and isinstance(away_score, int)
        and isinstance(home_score, int)
    ):
        score_line = f"{away_abbr} {away_score} - {home_score} {home_abbr}".strip()
        total_points: int | None = away_score + home_score
        if away_score > home_score:
            leader_margin = f"{away_abbr} +{away_score - home_score}".strip()
        elif home_score > away_score:
            leader_margin = f"{home_abbr} +{home_score - away_score}".strip()
        else:
            leader_margin = "Tied"
        meta_parts = [leader_margin, f"Tot {total_points}"]
        situation = str(game.get("situation") or "").strip()
        if state == "in" and situation:
            meta_parts.append(situation)
        meta_display = " · ".join(p for p in meta_parts if p)
    else:
        score_line = f"{away_abbr} @ {home_abbr}".strip(" @")
        leader_margin = ""
        total_points = None
        meta_display = ""
        situation = ""

    return {
        "source": str(game.get("source") or "espn"),
        "event_id": str(game.get("event_id") or ""),
        "sport": str(game.get("sport") or ""),
        "state": state,
        "completed": bool(game.get("completed")),
        "status_label": status_label,
        "short_detail": short_detail,
        "detail_display": detail_display,
        "display_clock": display_clock,
        "period": period,
        "away_abbr": away_abbr,
        "away_name": str(game.get("away_name") or ""),
        "away_score": away_score,
        "home_abbr": home_abbr,
        "home_name": str(game.get("home_name") or ""),
        "home_score": home_score,
        "score_line": score_line,
        "leader_margin": leader_margin,
        "total_points": total_points,
        "situation": situation,
        "meta_display": meta_display,
        "start_time_utc": start_time_utc,
        "start_time_display": start_time_display,
        "fetched_at": game.get("fetched_at"),
    }


def _team_names_for_match(
    game: dict[str, Any], side: str
) -> tuple[list[str], list[str]]:
    full = str(game.get(f"{side}_name") or "").strip()
    short = str(game.get(f"{side}_short") or "").strip()
    loc = str(game.get(f"{side}_location") or "").strip()
    full_list = [n for n in (full,) if n]
    loc_list = [n for n in (short, loc) if n and n != full]
    return full_list, loc_list


def _matchup_contains_any(title_norm: str, candidates: list[str]) -> bool:
    for name in candidates:
        if scanner._title_contains_team(title_norm, name):
            return True
    return False


def match_position_to_game(
    item: dict[str, Any], sport: str, games: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Match an active position/order dict to the best normalized scoreboard game."""
    if not games:
        return None

    ticker = str(item.get("ticker") or item.get("kalshi_ticker") or "").strip().upper()
    matchup_raw = str(item.get("matchup") or item.get("title") or "").strip()
    matchup_norm = scanner.normalize(matchup_raw) if matchup_raw else ""
    commence_dt = parse_utc_dt(item.get("commence_time"))
    matchup_code, _ = scanner.extract_ticker_matchup_code(ticker) if ticker else (None, None)
    scanner_sport_key = SPORT_TO_SCANNER_KEY.get(sport.upper(), "")

    best_score: tuple[int, float] | None = None
    best_game: dict[str, Any] | None = None

    for g in games:
        tier = 0
        home_name = str(g.get("home_name") or "")
        away_name = str(g.get("away_name") or "")

        t_check: bool | None = None
        if ticker and scanner_sport_key and home_name and away_name:
            t_check = scanner.ticker_matches_game(
                ticker, home_name, away_name, scanner_sport_key
            )
            if t_check is True:
                tier = 100

        if tier == 0 and matchup_code:
            away_codes = _expand_abbr(str(g.get("away_abbr") or ""))
            home_codes = _expand_abbr(str(g.get("home_abbr") or ""))
            if away_codes and home_codes:
                valid_pairs = {a + h for a in away_codes for h in home_codes} | {
                    h + a for a in away_codes for h in home_codes
                }
                if matchup_code in valid_pairs:
                    tier = 90

        if tier == 0 and t_check is None and matchup_norm:
            away_full, away_alt = _team_names_for_match(g, "away")
            home_full, home_alt = _team_names_for_match(g, "home")
            away_full_ok = _matchup_contains_any(matchup_norm, away_full)
            home_full_ok = _matchup_contains_any(matchup_norm, home_full)
            if away_full_ok and home_full_ok:
                tier = 80
            else:
                away_any = away_full_ok or _matchup_contains_any(matchup_norm, away_alt)
                home_any = home_full_ok or _matchup_contains_any(matchup_norm, home_alt)
                if away_any and home_any:
                    tier = 70

        if tier == 0:
            continue

        time_penalty = 0.0
        if commence_dt is not None:
            g_dt = parse_utc_dt(g.get("start_time_utc"))
            if g_dt is not None:
                time_penalty = -abs((g_dt - commence_dt).total_seconds())

        score = (tier, time_penalty)
        if best_score is None or score > best_score:
            best_score = score
            best_game = g

    return best_game


class LiveScoreManager:
    """Thread-safe live scoreboard fetcher and TTL cache for active sports markets."""

    def __init__(self) -> None:
        self._cache_lock = threading.Lock()
        self._cache: dict[tuple[str, str], tuple[float, float, list[dict[str, Any]]]] = {}

    def clear_cache(self) -> None:
        with self._cache_lock:
            self._cache.clear()

    @staticmethod
    def _infer_sport(item: dict[str, Any]) -> str:
        raw_sport = str(item.get("sport") or "").strip().upper()
        if raw_sport:
            short = raw_sport.split("_")[-1]
            if short in SPORT_ESPN_ENDPOINTS:
                return short
            if raw_sport in SPORT_ESPN_ENDPOINTS:
                return raw_sport
        ticker = str(item.get("ticker") or item.get("kalshi_ticker") or "").strip().upper()
        for prefix, sp in SERIES_PREFIX_TO_SPORT:
            if ticker.startswith(prefix):
                return sp
        return ""

    @staticmethod
    def _infer_espn_date(item: dict[str, Any]) -> str:
        ticker = str(item.get("ticker") or item.get("kalshi_ticker") or "").strip().upper()
        t_date = scanner.extract_ticker_date(ticker) if ticker else None
        if t_date:
            try:
                return datetime.strptime(t_date, "%y%b%d").strftime("%Y%m%d")
            except ValueError:
                pass
        commence_dt = parse_utc_dt(item.get("commence_time"))
        if commence_dt is not None:
            return commence_dt.astimezone(KALSHI_TICKER_TZ).strftime("%Y%m%d")
        return datetime.now(KALSHI_TICKER_TZ).strftime("%Y%m%d")

    @staticmethod
    def _compute_cache_ttl(games: list[dict[str, Any]], espn_date: str) -> float:
        if any(g.get("state") == "in" for g in games):
            return LIVE_CACHE_TTL_SECONDS
        if games and all(g.get("state") == "post" for g in games):
            return IDLE_CACHE_TTL_SECONDS
        et_today = datetime.now(KALSHI_TICKER_TZ).date()
        recent_dates = {
            et_today.strftime("%Y%m%d"),
            (et_today - timedelta(days=1)).strftime("%Y%m%d"),
        }
        if espn_date in recent_dates:
            return LIVE_CACHE_TTL_SECONDS
        return IDLE_CACHE_TTL_SECONDS

    def _fetch_scoreboard(
        self,
        sport: str,
        espn_date: str,
        http_client: httpx.Client | None = None,
    ) -> list[dict[str, Any]]:
        endpoint = SPORT_ESPN_ENDPOINTS.get(sport)
        if endpoint is None:
            return []

        cache_key = (sport, espn_date)
        now_mono = time.monotonic()
        prev_games: list[dict[str, Any]] = []
        with self._cache_lock:
            cached = self._cache.get(cache_key)
            if cached is not None:
                fetched_mono, ttl, cached_games = cached
                if (now_mono - fetched_mono) < ttl:
                    return list(cached_games)
                prev_games = list(cached_games)

        path, extra_params = endpoint
        url = f"{ESPN_SCOREBOARD_BASE}/{path}/scoreboard"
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
            games = parse_espn_scoreboard(payload, sport, utc_now_iso())
            ttl = self._compute_cache_ttl(games, espn_date)
            with self._cache_lock:
                self._cache[cache_key] = (time.monotonic(), ttl, games)
            return games
        except Exception as exc:
            logger.warning(
                "Live scoreboard fetch failed for %s (%s): %s",
                sport,
                espn_date,
                exc,
            )
            with self._cache_lock:
                self._cache[cache_key] = (
                    time.monotonic(),
                    ERROR_CACHE_TTL_SECONDS,
                    prev_games,
                )
            return prev_games

    def get_scores_for_items(
        self,
        items: list[dict[str, Any]],
        *,
        tz_name: str | None = None,
        http_client: httpx.Client | None = None,
        force_enabled: bool = False,
    ) -> dict[str, dict[str, Any]]:
        """Fetch and match live scores keyed by ticker for a list of positions or orders."""
        if not items:
            return {}
        if not force_enabled and http_client is None and not is_live_scores_enabled():
            return {}

        eff_tz = tz_name if tz_name is not None else get_display_timezone_name()
        item_targets: list[tuple[str, str, str, dict[str, Any]]] = []
        unique_boards: set[tuple[str, str]] = set()
        seen_tickers: set[str] = set()

        for item in items:
            ticker = str(item.get("ticker") or item.get("kalshi_ticker") or "").strip()
            if not ticker or ticker in seen_tickers:
                continue
            sport = self._infer_sport(item)
            if sport not in SPORT_ESPN_ENDPOINTS:
                continue
            espn_date = self._infer_espn_date(item)
            seen_tickers.add(ticker)
            unique_boards.add((sport, espn_date))
            item_targets.append((ticker, sport, espn_date, item))

        if not unique_boards:
            return {}

        boards: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for sport, espn_date in sorted(unique_boards):
            boards[(sport, espn_date)] = self._fetch_scoreboard(
                sport, espn_date, http_client=http_client
            )

        out: dict[str, dict[str, Any]] = {}
        for ticker, sport, espn_date, item in item_targets:
            matched = match_position_to_game(item, sport, boards.get((sport, espn_date), []))
            if matched is not None:
                out[ticker] = format_live_score(matched, tz_name=eff_tz)
        return out

    def attach_live_scores(
        self,
        items: list[dict[str, Any]],
        *,
        tz_name: str | None = None,
        http_client: httpx.Client | None = None,
        force_enabled: bool = False,
    ) -> list[dict[str, Any]]:
        """Attach `live_score` and timezone-formatted `commence_display` in place."""
        eff_tz = tz_name if tz_name is not None else get_display_timezone_name()
        scores_by_ticker = self.get_scores_for_items(
            items,
            tz_name=eff_tz,
            http_client=http_client,
            force_enabled=force_enabled,
        )
        for item in items:
            ticker = str(item.get("ticker") or item.get("kalshi_ticker") or "").strip()
            score = scores_by_ticker.get(ticker)
            item["live_score"] = score
            if score and score.get("start_time_utc") and not item.get("commence_time"):
                item["commence_time"] = score["start_time_utc"]
            item["commence_display"] = format_display_event_dt(
                item.get("commence_time"), tz_name=eff_tz
            )
        return items


live_score_manager = LiveScoreManager()
