import os
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from dotenv import load_dotenv

from spread import db
from spread.quota import quota_manager

load_dotenv()

ODDS_API_KEY = os.getenv("THE_ODDS_API_KEY", "")
ODDS_API_BASE = "https://api.the-odds-api.com/v4/sports"
ODDS_REGIONS = os.getenv("ODDS_REGIONS", "us")
ODDS_MARKETS = os.getenv("ODDS_MARKETS", "h2h,spreads,totals")
KALSHI_PUBLIC_BASE = "https://api.elections.kalshi.com/trade-api/v2"

SPORT_SERIES_MAP: dict[str, dict[str, str]] = {
    "americanfootball_nfl": {
        "ML": "KXNFLGAME",
        "SPREAD": "KXNFLSPREAD",
        "TOTAL": "KXNFLTOTAL",
    },
    "basketball_nba": {
        "ML": "KXNBAGAME",
        "SPREAD": "KXNBASPREAD",
        "TOTAL": "KXNBATOTAL",
    },
    "basketball_ncaab": {
        "ML": "KXNCAABGAME",
        "SPREAD": "KXNCAABSPREAD",
        "TOTAL": "KXNCAABTOTAL",
    },
    "icehockey_nhl": {
        "ML": "KXNHLGAME",
        "SPREAD": "KXNHLSPREAD",
        "TOTAL": "KXNHLTOTAL",
    },
}

SHARP_BOOKS = {"pinnacle", "circa", "lowvig", "betonlineag"}


@dataclass
class EdgeOpportunity:
    sport: str
    matchup: str
    commence_time: str
    team: str
    kalshi_ticker: str
    kalshi_ask: float
    fair_prob: float
    est_fee: float
    net_edge: float
    book_source: str
    volume: float
    market_type: str = "ML"


def on_odds_response(response: httpx.Response) -> None:
    if "the-odds-api.com" in str(response.request.url):
        quota_manager.record_headers(dict(response.headers))


def normalize(name: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", name.lower()).strip()


def extract_ticker_date(ticker: str) -> str | None:
    m = re.search(r"-(\d{2}[A-Z]{3}\d{2})", ticker)
    return m.group(1) if m else None


def date_matches(commence_iso: str, ticker: str) -> bool:
    t_date = extract_ticker_date(ticker)
    if not t_date:
        return True
    dt_est = datetime.fromisoformat(commence_iso.replace("Z", "+00:00")) - timedelta(
        hours=5
    )
    return t_date == dt_est.strftime("%y%b%d").upper()


def team_matches(odds_team: str, kalshi_sub: str) -> bool:
    o_tokens = normalize(odds_team).split()
    k_tokens = normalize(kalshi_sub).split()
    if not o_tokens or not k_tokens:
        return False

    o_loc, o_mascot = o_tokens[:-1], o_tokens[-1]

    if k_tokens == o_loc or k_tokens == o_tokens:
        return True

    if len(k_tokens[-1]) == 1 and k_tokens[:-1] == o_loc:
        return o_mascot.startswith(k_tokens[-1])

    # Handle spread subtitles like "Buffalo Bills win by over 6.5 points" or "Buffalo -6.5"
    joined_k = " ".join(k_tokens)
    joined_o = " ".join(o_tokens)
    joined_loc = " ".join(o_loc)
    if joined_k.startswith(joined_o + " ") or (
        joined_loc and joined_k.startswith(joined_loc + " ")
    ):
        return True

    return False


def devig_two_way(dec_a: float, dec_b: float) -> tuple[float, float]:
    raw_a = 1.0 / dec_a
    raw_b = 1.0 / dec_b
    total = raw_a + raw_b
    return raw_a / total, raw_b / total


def kalshi_taker_fee(price: float) -> float:
    return round(0.07 * price * (1.0 - price), 4)


def _is_half_point(val: float) -> bool:
    return abs((abs(val) % 1.0) - 0.5) < 1e-6


def fetch_sportsbook_fair_probs(
    client: httpx.Client, sport_key: str
) -> list[dict[str, Any]]:
    if not ODDS_API_KEY:
        raise ValueError("Set THE_ODDS_API_KEY in your .env file")

    resp = client.get(
        f"{ODDS_API_BASE}/{sport_key}/odds",
        params={
            "apiKey": ODDS_API_KEY,
            "regions": ODDS_REGIONS,
            "markets": ODDS_MARKETS,
            "oddsFormat": "decimal",
        },
    )
    resp.raise_for_status()
    db.mark_sport_scanned(sport_key, datetime.now(UTC).isoformat())
    games = []

    for event in resp.json():
        commence_dt = datetime.fromisoformat(
            event["commence_time"].replace("Z", "+00:00")
        )
        if commence_dt <= datetime.now(UTC):
            continue

        home = event["home_team"]
        away = event["away_team"]

        h2h_sharp: list[tuple[float, float]] = []
        h2h_all: list[tuple[float, float]] = []

        # (team, point) -> {"sharp": [...], "all": [...]}
        spread_buckets: dict[tuple[str, float], dict[str, list[float]]] = defaultdict(
            lambda: {"sharp": [], "all": []}
        )
        # ("Over"|"Under", point) -> {"sharp": [...], "all": [...]}
        total_buckets: dict[tuple[str, float], dict[str, list[float]]] = defaultdict(
            lambda: {"sharp": [], "all": []}
        )

        for book in event.get("bookmakers", []):
            is_sharp = book["key"] in SHARP_BOOKS
            markets_by_key = {m["key"]: m for m in book.get("markets", [])}

            # 1. Moneyline (h2h)
            h2h = markets_by_key.get("h2h")
            if h2h and len(h2h.get("outcomes", [])) == 2:
                prices = {o["name"]: o["price"] for o in h2h["outcomes"]}
                if home in prices and away in prices:
                    p_home, p_away = devig_two_way(prices[home], prices[away])
                    h2h_all.append((p_home, p_away))
                    if is_sharp:
                        h2h_sharp.append((p_home, p_away))

            # 2. Point Spreads
            spreads = markets_by_key.get("spreads")
            if spreads and len(spreads.get("outcomes", [])) == 2:
                by_team = {o["name"]: o for o in spreads["outcomes"]}
                if home in by_team and away in by_team:
                    h_out, a_out = by_team[home], by_team[away]
                    h_pt = float(h_out.get("point", 0))
                    a_pt = float(a_out.get("point", 0))
                    if _is_half_point(h_pt) and _is_half_point(a_pt):
                        p_h, p_a = devig_two_way(h_out["price"], a_out["price"])
                        spread_buckets[(home, h_pt)]["all"].append(p_h)
                        spread_buckets[(away, a_pt)]["all"].append(p_a)
                        if is_sharp:
                            spread_buckets[(home, h_pt)]["sharp"].append(p_h)
                            spread_buckets[(away, a_pt)]["sharp"].append(p_a)

            # 3. Totals (Over / Under)
            totals = markets_by_key.get("totals")
            if totals and len(totals.get("outcomes", [])) == 2:
                by_side = {o["name"]: o for o in totals["outcomes"]}
                if "Over" in by_side and "Under" in by_side:
                    ov, un = by_side["Over"], by_side["Under"]
                    ov_pt = float(ov.get("point", 0))
                    un_pt = float(un.get("point", 0))
                    if ov_pt == un_pt and _is_half_point(ov_pt):
                        p_ov, p_un = devig_two_way(ov["price"], un["price"])
                        total_buckets[("Over", ov_pt)]["all"].append(p_ov)
                        total_buckets[("Under", un_pt)]["all"].append(p_un)
                        if is_sharp:
                            total_buckets[("Over", ov_pt)]["sharp"].append(p_ov)
                            total_buckets[("Under", un_pt)]["sharp"].append(p_un)

        if not h2h_all and not spread_buckets and not total_buckets:
            continue

        if h2h_sharp:
            avg_home = sum(p[0] for p in h2h_sharp) / len(h2h_sharp)
            avg_away = sum(p[1] for p in h2h_sharp) / len(h2h_sharp)
            source = f"sharp ({len(h2h_sharp)} books)"
        elif h2h_all:
            avg_home = sum(p[0] for p in h2h_all) / len(h2h_all)
            avg_away = sum(p[1] for p in h2h_all) / len(h2h_all)
            source = f"consensus ({len(h2h_all)} books)"
        else:
            avg_home = avg_away = 0.0
            source = "sharp"

        fair_spreads: dict[tuple[str, float], tuple[float, str]] = {}
        for key, b in spread_buckets.items():
            if b["sharp"]:
                fair_spreads[key] = (
                    sum(b["sharp"]) / len(b["sharp"]),
                    f"sharp ({len(b['sharp'])} books)",
                )
            elif b["all"]:
                fair_spreads[key] = (
                    sum(b["all"]) / len(b["all"]),
                    f"consensus ({len(b['all'])} books)",
                )

        fair_totals: dict[tuple[str, float], tuple[float, str]] = {}
        for key, b in total_buckets.items():
            if b["sharp"]:
                fair_totals[key] = (
                    sum(b["sharp"]) / len(b["sharp"]),
                    f"sharp ({len(b['sharp'])} books)",
                )
            elif b["all"]:
                fair_totals[key] = (
                    sum(b["all"]) / len(b["all"]),
                    f"consensus ({len(b['all'])} books)",
                )

        games.append(
            {
                "matchup": f"{away} @ {home}",
                "home": home,
                "away": away,
                "commence_time": event["commence_time"],
                "source": source,
                "teams": {home: avg_home, away: avg_away} if h2h_all else {},
                "spreads": fair_spreads,
                "totals": fair_totals,
            }
        )

    return games


def fetch_kalshi_markets(
    client: httpx.Client, series_ticker: str
) -> list[dict[str, Any]]:
    resp = client.get(
        f"{KALSHI_PUBLIC_BASE}/markets",
        params={"series_ticker": series_ticker, "status": "open", "limit": 200},
    )
    if resp.status_code == 404:
        return []
    resp.raise_for_status()
    return resp.json().get("markets", [])


def _extract_ask(m: dict[str, Any]) -> float | None:
    ask_raw = m.get("yes_ask_dollars")
    if ask_raw is not None:
        return float(ask_raw)
    if m.get("yes_ask") is not None:
        return float(m["yes_ask"]) / 100.0
    return None


def _parse_kalshi_spread(m: dict[str, Any]) -> tuple[str, float] | None:
    """
    Returns (team_hint, point) in sportsbook convention:
    - "Buffalo Bills win by over 6.5 points" -> ("Buffalo Bills", -6.5)
    - "Buffalo Bills: -6.5" or "+6.5" -> ("Buffalo Bills", -6.5 / +6.5)
    """
    sub = (m.get("yes_sub_title") or m.get("subtitle") or "").strip()
    strike = m.get("floor_strike")

    # Pattern 1: "<Team> win by over X.5 points"
    over_m = re.match(
        r"^(.+?)\s+win[s]?\s+by\s+over\s+(\d+(?:\.\d+)?)", sub, re.IGNORECASE
    )
    if over_m:
        return over_m.group(1).strip(), -float(over_m.group(2))

    # Pattern 2: "<Team> +X.5" or "<Team> -X.5"
    signed_m = re.match(r"^(.+?)\s*[:\-]?\s*([+-]\d+(?:\.\d+)?)\b", sub)
    if signed_m:
        return signed_m.group(1).strip(), float(signed_m.group(2))

    # Fallback using floor_strike if subtitle is just the team name
    if strike is not None and sub:
        val = float(strike)
        if val > 0:
            return sub, -val

    return None


def _parse_kalshi_total(m: dict[str, Any]) -> tuple[str, float] | None:
    """
    Returns ("Over" | "Under", point), e.g. ("Over", 47.5).
    """
    sub = (m.get("yes_sub_title") or m.get("subtitle") or "").strip()
    strike = (
        m.get("floor_strike")
        if m.get("floor_strike") is not None
        else m.get("cap_strike")
    )

    tot_m = re.search(r"\b(over|under)\s+(\d+(?:\.\d+)?)", sub, re.IGNORECASE)
    if tot_m:
        side = "Over" if tot_m.group(1).lower() == "over" else "Under"
        return side, float(tot_m.group(2))

    if strike is not None:
        if "under" in sub.lower():
            return "Under", float(strike)
        if "over" in sub.lower():
            return "Over", float(strike)

    return None


def _market_matches_game(m: dict[str, Any], game: dict[str, Any]) -> bool:
    if not date_matches(game["commence_time"], m["ticker"]):
        return False
    title = normalize(m.get("title") or "")
    home_loc = normalize(game["home"]).split()[:-1]
    away_loc = normalize(game["away"]).split()[:-1]
    home_mascot = normalize(game["home"]).split()[-1]
    away_mascot = normalize(game["away"]).split()[-1]

    home_hit = (home_loc and " ".join(home_loc) in title) or (home_mascot in title)
    away_hit = (away_loc and " ".join(away_loc) in title) or (away_mascot in title)
    return bool(home_hit and away_hit)


def scan_edges(
    sports: list[str] | None = None,
    min_edge: float = 0.03,
    min_price: float = 0.25,
    max_price: float = 0.75,
) -> list[EdgeOpportunity]:
    sports = sports or ["basketball_nba", "americanfootball_nfl"]
    opportunities: list[EdgeOpportunity] = []

    with httpx.Client(
        timeout=15.0, event_hooks={"response": [on_odds_response]}
    ) as client:
        for sport_key in sports:
            series_by_type = SPORT_SERIES_MAP.get(sport_key)
            if not series_by_type:
                continue

            games = fetch_sportsbook_fair_probs(client, sport_key)
            markets_by_type = {
                mtype: fetch_kalshi_markets(client, series)
                for mtype, series in series_by_type.items()
            }
            sport_label = sport_key.split("_")[-1].upper()

            for game in games:
                # 1. Moneylines (ML)
                for team, fair_prob in game["teams"].items():
                    for m in markets_by_type.get("ML", []):
                        subtitle = m.get("yes_sub_title") or m.get("subtitle") or ""
                        if not (
                            team_matches(team, subtitle)
                            and date_matches(game["commence_time"], m["ticker"])
                        ):
                            continue

                        ask = _extract_ask(m)
                        if ask is None or not (min_price <= ask <= max_price):
                            continue

                        fee = kalshi_taker_fee(ask)
                        net_edge = fair_prob - ask - fee
                        if net_edge >= min_edge:
                            opportunities.append(
                                EdgeOpportunity(
                                    sport=sport_label,
                                    matchup=game["matchup"],
                                    commence_time=game["commence_time"],
                                    team=team,
                                    kalshi_ticker=m["ticker"],
                                    kalshi_ask=ask,
                                    fair_prob=fair_prob,
                                    est_fee=fee,
                                    net_edge=net_edge,
                                    book_source=game["source"],
                                    volume=float(
                                        m.get("volume_fp") or m.get("volume") or 0
                                    ),
                                    market_type="ML",
                                )
                            )

                # 2. Point Spreads (SPREAD)
                for m in markets_by_type.get("SPREAD", []):
                    if not date_matches(game["commence_time"], m["ticker"]):
                        continue
                    parsed = _parse_kalshi_spread(m)
                    if not parsed:
                        continue
                    team_hint, k_point = parsed

                    for (s_team, s_point), (fair_prob, s_source) in game[
                        "spreads"
                    ].items():
                        if abs(s_point - k_point) > 1e-6 or not team_matches(
                            s_team, team_hint
                        ):
                            continue

                        ask = _extract_ask(m)
                        if ask is None or not (min_price <= ask <= max_price):
                            continue

                        fee = kalshi_taker_fee(ask)
                        net_edge = fair_prob - ask - fee
                        if net_edge >= min_edge:
                            opportunities.append(
                                EdgeOpportunity(
                                    sport=sport_label,
                                    matchup=game["matchup"],
                                    commence_time=game["commence_time"],
                                    team=f"{s_team} {s_point:+.1f}",
                                    kalshi_ticker=m["ticker"],
                                    kalshi_ask=ask,
                                    fair_prob=fair_prob,
                                    est_fee=fee,
                                    net_edge=net_edge,
                                    book_source=s_source,
                                    volume=float(
                                        m.get("volume_fp") or m.get("volume") or 0
                                    ),
                                    market_type="SPREAD",
                                )
                            )

                # 3. Game Totals (TOTAL)
                for m in markets_by_type.get("TOTAL", []):
                    if not _market_matches_game(m, game):
                        continue
                    parsed_tot = _parse_kalshi_total(m)
                    if not parsed_tot:
                        continue
                    side, k_total = parsed_tot

                    match_tot = game["totals"].get((side, k_total))
                    if not match_tot:
                        continue
                    fair_prob, t_source = match_tot

                    ask = _extract_ask(m)
                    if ask is None or not (min_price <= ask <= max_price):
                        continue

                    fee = kalshi_taker_fee(ask)
                    net_edge = fair_prob - ask - fee
                    if net_edge >= min_edge:
                        opportunities.append(
                            EdgeOpportunity(
                                sport=sport_label,
                                matchup=game["matchup"],
                                commence_time=game["commence_time"],
                                team=f"{side} {k_total:.1f}",
                                kalshi_ticker=m["ticker"],
                                kalshi_ask=ask,
                                fair_prob=fair_prob,
                                est_fee=fee,
                                net_edge=net_edge,
                                book_source=t_source,
                                volume=float(
                                    m.get("volume_fp") or m.get("volume") or 0
                                ),
                                market_type="TOTAL",
                            )
                        )

    opportunities.sort(key=lambda x: x.net_edge, reverse=True)
    return opportunities
