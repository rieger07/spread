import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from spread import db
from spread.config import settings
from spread.quota import quota_manager
from spread.strategy import STRATEGIES, kalshi_fee_per_contract
from spread.time_utils import KALSHI_TICKER_TZ

ODDS_API_KEY = settings.odds_api_key
ODDS_API_BASE = settings.odds_api_base
ODDS_BOOKMAKERS = settings.odds_bookmakers
ODDS_REGIONS = settings.odds_regions
ODDS_MARKETS = settings.odds_markets
KALSHI_PUBLIC_BASE = settings.kalshi_public_api_base
# Backwards-compatible alias: Kalshi ticker date slugs (e.g. 26DEC06) follow US Eastern schedule dates.
LOCAL_TZ = KALSHI_TICKER_TZ
MAX_ORDER_DOLLARS = settings.max_order_dollars
ALLOW_FRACTIONAL_CONTRACTS = settings.allow_fractional_contracts
SUBCENT_FEES = settings.subcent_fees

MARKET_TYPE_TO_ODDS: dict[str, str] = {
    "ML": "h2h",
    "SPREAD": "spreads",
    "TOTAL": "totals",
}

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


def _format_book_source(tier: str, book_keys: list[str]) -> str:
    """Format a tier label plus exact contributing sportsbook keys."""
    unique = sorted({str(k).strip().lower() for k in book_keys if str(k).strip()})
    if not unique:
        return tier
    if len(unique) <= 3:
        return f"{tier} ({', '.join(unique)})"
    return f"{tier} ({len(unique)}: {', '.join(unique[:3])}, +{len(unique) - 3})"

MULTI_WORD_MASCOTS = {
    "trail blazers",
    "blue jackets",
    "golden knights",
    "red wings",
    "maple leafs",
    "tar heels",
    "blue devils",
    "crimson tide",
    "fighting illini",
    "yellow jackets",
    "golden gophers",
    "golden eagles",
    "horned frogs",
    "nittany lions",
    "scarlet knights",
    "sun devils",
    "demon deacons",
    "red raiders",
    "green wave",
    "ragin cajuns",
    "blue hens",
    "blue raiders",
    "wolf pack",
    "mean green",
    "golden flashes",
    "golden hurricane",
    "red storm",
    "red hawks",
    "fighting irish",
    "runnin rebels",
    "thundering herd",
    "black knights",
    "purple aces",
    "mountain hawks",
    "golden bears",
    "golden grizzlies",
    "golden lions",
    "red foxes",
    "blue demons",
    "red sox",
    "white sox",
    "blue jays",
}

COLLEGE_QUALIFIER_TOKENS = {
    "state",
    "st",
    "tech",
    "oh",
    "am",
    "international",
    "atlantic",
    "coast",
    "southern",
    "northern",
    "central",
    "eastern",
    "western",
    "city",
    "valley",
    "christian",
    "baptist",
    "methodist",
}

LEAGUE_TEAM_CODES: dict[str, dict[str, set[str]]] = {
    "basketball_nba": {
        "atlanta hawks": {"ATL"},
        "boston celtics": {"BOS"},
        "brooklyn nets": {"BKN", "BRK"},
        "charlotte hornets": {"CHA", "CHO"},
        "chicago bulls": {"CHI"},
        "cleveland cavaliers": {"CLE"},
        "dallas mavericks": {"DAL"},
        "denver nuggets": {"DEN"},
        "detroit pistons": {"DET"},
        "golden state warriors": {"GSW", "GS"},
        "houston rockets": {"HOU"},
        "indiana pacers": {"IND"},
        "los angeles clippers": {"LAC"},
        "la clippers": {"LAC"},
        "los angeles lakers": {"LAL"},
        "la lakers": {"LAL"},
        "memphis grizzlies": {"MEM"},
        "miami heat": {"MIA"},
        "milwaukee bucks": {"MIL"},
        "minnesota timberwolves": {"MIN"},
        "new orleans pelicans": {"NOP", "NO"},
        "new york knicks": {"NYK", "NY"},
        "oklahoma city thunder": {"OKC"},
        "orlando magic": {"ORL"},
        "philadelphia 76ers": {"PHI"},
        "phoenix suns": {"PHX", "PHO"},
        "portland trail blazers": {"POR"},
        "sacramento kings": {"SAC"},
        "san antonio spurs": {"SAS", "SA"},
        "toronto raptors": {"TOR"},
        "utah jazz": {"UTA"},
        "washington wizards": {"WAS", "WSH"},
    },
    "americanfootball_nfl": {
        "arizona cardinals": {"ARI"},
        "atlanta falcons": {"ATL"},
        "baltimore ravens": {"BAL"},
        "buffalo bills": {"BUF"},
        "carolina panthers": {"CAR"},
        "chicago bears": {"CHI"},
        "cincinnati bengals": {"CIN"},
        "cleveland browns": {"CLE"},
        "dallas cowboys": {"DAL"},
        "denver broncos": {"DEN"},
        "detroit lions": {"DET"},
        "green bay packers": {"GB", "GBP"},
        "houston texans": {"HOU"},
        "indianapolis colts": {"IND"},
        "jacksonville jaguars": {"JAX", "JAC"},
        "kansas city chiefs": {"KC", "KCC"},
        "las vegas raiders": {"LV", "LVR"},
        "los angeles chargers": {"LAC"},
        "la chargers": {"LAC"},
        "los angeles rams": {"LA", "LAR"},
        "la rams": {"LA", "LAR"},
        "miami dolphins": {"MIA"},
        "minnesota vikings": {"MIN"},
        "new england patriots": {"NE", "NEP"},
        "new orleans saints": {"NO", "NOS"},
        "new york giants": {"NYG"},
        "new york jets": {"NYJ"},
        "philadelphia eagles": {"PHI"},
        "pittsburgh steelers": {"PIT"},
        "san francisco 49ers": {"SF", "SFO"},
        "seattle seahawks": {"SEA"},
        "tampa bay buccaneers": {"TB", "TBB"},
        "tennessee titans": {"TEN"},
        "washington commanders": {"WAS", "WSH"},
    },
    "icehockey_nhl": {
        "anaheim ducks": {"ANA"},
        "boston bruins": {"BOS"},
        "buffalo sabres": {"BUF"},
        "calgary flames": {"CGY", "CAL"},
        "carolina hurricanes": {"CAR"},
        "chicago blackhawks": {"CHI"},
        "colorado avalanche": {"COL"},
        "columbus blue jackets": {"CBJ"},
        "dallas stars": {"DAL"},
        "detroit red wings": {"DET"},
        "edmonton oilers": {"EDM"},
        "florida panthers": {"FLA"},
        "los angeles kings": {"LA", "LAK"},
        "la kings": {"LA", "LAK"},
        "minnesota wild": {"MIN"},
        "montreal canadiens": {"MTL"},
        "nashville predators": {"NSH", "NAS"},
        "new jersey devils": {"NJ", "NJD"},
        "new york islanders": {"NYI"},
        "new york rangers": {"NYR"},
        "ottawa senators": {"OTT"},
        "philadelphia flyers": {"PHI"},
        "pittsburgh penguins": {"PIT"},
        "san jose sharks": {"SJ", "SJS"},
        "seattle kraken": {"SEA"},
        "st louis blues": {"STL"},
        "tampa bay lightning": {"TB", "TBL"},
        "toronto maple leafs": {"TOR"},
        "utah hockey club": {"UTA", "UTAH"},
        "utah mammoth": {"UTA", "UTAH"},
        "vancouver canucks": {"VAN"},
        "vegas golden knights": {"VGK", "LAS"},
        "washington capitals": {"WSH", "WAS"},
        "winnipeg jets": {"WPG", "WIN"},
    },
}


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
    side: str = "YES"
    fractional_enabled: bool = False
    maker_net_edge: float | None = None


@dataclass
class ScanReport:
    opportunities: list[EdgeOpportunity] = field(default_factory=list)
    scanned_sports: list[str] = field(default_factory=list)
    skipped_sports: dict[str, str] = field(default_factory=dict)
    credits_used: int = 0
    expired_count: int = 0


def on_odds_response(response: httpx.Response) -> None:
    url = str(response.request.url)
    if "the-odds-api.com" in url:
        markets_param = response.request.url.params.get("markets", "")
        fallback_cost = (
            len([m for m in markets_param.split(",") if m.strip()])
            if response.status_code < 400 and markets_param
            else 0
        )
        quota_manager.record_headers(
            dict(response.headers), fallback_cost=fallback_cost
        )
        response._quota_recorded = True  # type: ignore[attr-defined]


def normalize(name: str) -> str:
    ascii_name = (
        unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    )
    no_apos = re.sub(r"['’]", "", ascii_name.lower())
    cleaned = re.sub(r"[^a-z0-9 ]", " ", no_apos)
    return re.sub(r"\s+", " ", cleaned).strip()


def extract_ticker_date(ticker: str) -> str | None:
    m = re.search(r"-(\d{2}[A-Z]{3}\d{2})", ticker)
    return m.group(1) if m else None


def extract_ticker_matchup_code(ticker: str) -> tuple[str | None, str | None]:
    m = re.search(r"-(\d{2}[A-Z]{3}\d{2})([A-Z0-9]+?)(?:-([A-Z0-9]+))?$", ticker.upper())
    if not m:
        return None, None
    return m.group(2), m.group(3)


def date_matches(commence_iso: str, ticker: str) -> bool:
    t_date = extract_ticker_date(ticker)
    if not t_date:
        return True
    dt_local = datetime.fromisoformat(commence_iso.replace("Z", "+00:00")).astimezone(
        KALSHI_TICKER_TZ
    )
    return t_date == dt_local.strftime("%y%b%d").upper()


def _split_team_loc_mascot(tokens: list[str]) -> tuple[list[str], list[str]]:
    if len(tokens) >= 3 and " ".join(tokens[-2:]) in MULTI_WORD_MASCOTS:
        return tokens[:-2], tokens[-2:]
    if len(tokens) >= 2:
        return tokens[:-1], tokens[-1:]
    return tokens, []


def ticker_matches_game(
    ticker: str, home: str, away: str, sport_key: str
) -> bool | None:
    codes_map = LEAGUE_TEAM_CODES.get(sport_key)
    if not codes_map:
        return None
    home_codes = codes_map.get(normalize(home))
    away_codes = codes_map.get(normalize(away))
    if not home_codes or not away_codes:
        return None
    matchup_code, _ = extract_ticker_matchup_code(ticker)
    if not matchup_code:
        return None
    valid_pairs = {a + h for a in away_codes for h in home_codes} | {
        h + a for a in away_codes for h in home_codes
    }
    return matchup_code in valid_pairs


def team_matches(
    odds_team: str, kalshi_sub: str, sport_key: str = "", ticker: str = ""
) -> bool:
    o_tokens = normalize(odds_team).split()
    k_tokens = normalize(kalshi_sub).split()
    if not o_tokens or not k_tokens:
        return False

    o_loc, o_mascot = _split_team_loc_mascot(o_tokens)

    # Check canonical league code suffix when ticker and sport_key are known
    if ticker and sport_key:
        codes_map = LEAGUE_TEAM_CODES.get(sport_key, {})
        team_codes = codes_map.get(" ".join(o_tokens))
        matchup_code, suffix = extract_ticker_matchup_code(ticker)
        if team_codes and suffix:
            alpha_m = re.match(r"^([A-Z]+)", suffix)
            if alpha_m and alpha_m.group(1) in team_codes:
                if not matchup_code or any(c in matchup_code for c in team_codes):
                    return True

    if k_tokens == o_loc or k_tokens == o_tokens:
        return True

    # Handle abbreviated multi-word cities with mascot, e.g. "SF 49ers", "LA Clippers"
    if len(o_loc) >= 2 and o_mascot:
        initials = "".join(t[0] for t in o_loc)
        if k_tokens[: 1 + len(o_mascot)] == [initials] + o_mascot:
            return True

    # Handle disambiguated city + mascot initial, e.g. "New York I" -> "New York Islanders"
    if (
        o_loc
        and o_mascot
        and len(k_tokens) == len(o_loc) + 1
        and k_tokens[: len(o_loc)] == o_loc
        and len(k_tokens[-1]) == 1
    ):
        return o_mascot[0].startswith(k_tokens[-1])

    # Handle full team prefix ("Portland Trail Blazers win by over 3.5")
    if len(k_tokens) > len(o_tokens) and k_tokens[: len(o_tokens)] == o_tokens:
        return True

    # Handle location-only prefix ("Detroit wins by over 1.5 points", "Buffalo -6.5"),
    # rejecting college/state qualifier collisions like "Miami OH" or "Ohio State"
    if o_loc and len(k_tokens) > len(o_loc) and k_tokens[: len(o_loc)] == o_loc:
        next_tok = k_tokens[len(o_loc)]
        if next_tok in {"win", "wins", "by", "over", "under", "ml"} or next_tok.isdigit():
            return True

    return False


def _title_contains_team(title_norm: str, team_name: str) -> bool:
    tokens = normalize(team_name).split()
    if not tokens:
        return False
    o_loc, o_mascot = _split_team_loc_mascot(tokens)
    full_phrase = " ".join(tokens)
    if re.search(rf"\b{re.escape(full_phrase)}\b", title_norm):
        return True
    if o_loc:
        loc_phrase = " ".join(o_loc)
        for m in re.finditer(rf"\b{re.escape(loc_phrase)}\b(?:\s+([a-z0-9]+))?", title_norm):
            next_tok = m.group(1)
            if next_tok is None or next_tok not in COLLEGE_QUALIFIER_TOKENS:
                return True
    if o_mascot and len(" ".join(o_mascot)) >= 4:
        mascot_phrase = " ".join(o_mascot)
        if re.search(rf"\b{re.escape(mascot_phrase)}\b", title_norm):
            return True
    return False


def devig_two_way(dec_a: float, dec_b: float) -> tuple[float, float]:
    """Power-method devigging to remove overround and favorite-longshot bias."""
    raw_a = 1.0 / dec_a
    raw_b = 1.0 / dec_b
    total = raw_a + raw_b
    if total <= 1.0 + 1e-12:
        return raw_a / total, raw_b / total

    low, high = 1.0, 2.0
    while (raw_a**high + raw_b**high) > 1.0 and high < 64.0:
        high *= 2.0
    for _ in range(60):
        mid = 0.5 * (low + high)
        if (raw_a**mid + raw_b**mid) > 1.0:
            low = mid
        else:
            high = mid
    k = 0.5 * (low + high)
    p_a = raw_a**k
    p_b = raw_b**k
    norm = p_a + p_b
    return p_a / norm, p_b / norm


def kalshi_taker_fee(price: float) -> float:
    return kalshi_fee_per_contract(
        price, reference_stake=MAX_ORDER_DOLLARS, coeff=0.07
    )


def kalshi_maker_quote(
    ask: float, *, fractional_enabled: bool = False
) -> tuple[float, float]:
    """Return Maker (-1c) post-only price and effective per-contract fee."""
    maker_strat = STRATEGIES["maker_1c_2pct"]
    maker_price = max(0.01, round(ask - float(maker_strat.maker_price_offset), 2))
    use_subcent = (
        bool(SUBCENT_FEES)
        and bool(ALLOW_FRACTIONAL_CONTRACTS)
        and bool(fractional_enabled)
    )
    maker_fee = kalshi_fee_per_contract(
        maker_price,
        reference_stake=MAX_ORDER_DOLLARS,
        coeff=maker_strat.maker_fee_rate,
        subcent=use_subcent,
    )
    return maker_price, maker_fee


def _is_half_point(val: float) -> bool:
    return abs((abs(val) % 1.0) - 0.5) < 1e-6


def fetch_sportsbook_fair_probs(
    client: httpx.Client,
    sport_key: str,
    odds_markets: list[str] | None = None,
) -> list[dict[str, Any]]:
    if not ODDS_API_KEY:
        raise ValueError("Set THE_ODDS_API_KEY in your .env file")

    market_list = odds_markets or [
        m.strip() for m in ODDS_MARKETS.split(",") if m.strip()
    ]
    params: dict[str, str] = {
        "apiKey": ODDS_API_KEY,
        "markets": ",".join(market_list),
        "oddsFormat": "decimal",
    }
    if ODDS_BOOKMAKERS:
        params["bookmakers"] = ODDS_BOOKMAKERS
    else:
        params["regions"] = ODDS_REGIONS

    resp = client.get(f"{ODDS_API_BASE}/{sport_key}/odds", params=params)
    resp.raise_for_status()
    if not getattr(resp, "_quota_recorded", False):
        quota_manager.record_headers(
            dict(resp.headers), fallback_cost=len(market_list)
        )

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
        h2h_sharp_books: list[str] = []
        h2h_all_books: list[str] = []

        spread_buckets: dict[tuple[str, float], dict[str, Any]] = defaultdict(
            lambda: {"sharp": [], "all": [], "sharp_books": [], "all_books": []}
        )
        total_buckets: dict[tuple[str, float], dict[str, Any]] = defaultdict(
            lambda: {"sharp": [], "all": [], "sharp_books": [], "all_books": []}
        )

        for book in event.get("bookmakers", []):
            book_key = str(book.get("key") or "").strip().lower()
            is_sharp = book_key in SHARP_BOOKS
            markets_by_key = {m["key"]: m for m in book.get("markets", [])}

            h2h = markets_by_key.get("h2h")
            if h2h and len(h2h.get("outcomes", [])) == 2:
                prices = {o["name"]: o["price"] for o in h2h["outcomes"]}
                if home in prices and away in prices:
                    p_home, p_away = devig_two_way(prices[home], prices[away])
                    h2h_all.append((p_home, p_away))
                    if book_key:
                        h2h_all_books.append(book_key)
                    if is_sharp:
                        h2h_sharp.append((p_home, p_away))
                        if book_key:
                            h2h_sharp_books.append(book_key)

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
                        if book_key:
                            spread_buckets[(home, h_pt)]["all_books"].append(book_key)
                            spread_buckets[(away, a_pt)]["all_books"].append(book_key)
                        if is_sharp:
                            spread_buckets[(home, h_pt)]["sharp"].append(p_h)
                            spread_buckets[(away, a_pt)]["sharp"].append(p_a)
                            if book_key:
                                spread_buckets[(home, h_pt)]["sharp_books"].append(book_key)
                                spread_buckets[(away, a_pt)]["sharp_books"].append(book_key)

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
                        if book_key:
                            total_buckets[("Over", ov_pt)]["all_books"].append(book_key)
                            total_buckets[("Under", un_pt)]["all_books"].append(book_key)
                        if is_sharp:
                            total_buckets[("Over", ov_pt)]["sharp"].append(p_ov)
                            total_buckets[("Under", un_pt)]["sharp"].append(p_un)
                            if book_key:
                                total_buckets[("Over", ov_pt)]["sharp_books"].append(book_key)
                                total_buckets[("Under", un_pt)]["sharp_books"].append(book_key)

        if not h2h_all and not spread_buckets and not total_buckets:
            continue

        if h2h_sharp:
            avg_home = sum(p[0] for p in h2h_sharp) / len(h2h_sharp)
            avg_away = sum(p[1] for p in h2h_sharp) / len(h2h_sharp)
            source = _format_book_source("sharp", h2h_sharp_books)
        elif h2h_all:
            avg_home = sum(p[0] for p in h2h_all) / len(h2h_all)
            avg_away = sum(p[1] for p in h2h_all) / len(h2h_all)
            source = _format_book_source("consensus", h2h_all_books)
        else:
            avg_home = avg_away = 0.0
            source = "sharp"

        fair_spreads: dict[tuple[str, float], tuple[float, str]] = {}
        for key, b in spread_buckets.items():
            if b["sharp"]:
                fair_spreads[key] = (
                    sum(b["sharp"]) / len(b["sharp"]),
                    _format_book_source("sharp", b["sharp_books"]),
                )
            elif b["all"]:
                fair_spreads[key] = (
                    sum(b["all"]) / len(b["all"]),
                    _format_book_source("consensus", b["all_books"]),
                )

        fair_totals: dict[tuple[str, float], tuple[float, str]] = {}
        for key, b in total_buckets.items():
            if b["sharp"]:
                fair_totals[key] = (
                    sum(b["sharp"]) / len(b["sharp"]),
                    _format_book_source("sharp", b["sharp_books"]),
                )
            elif b["all"]:
                fair_totals[key] = (
                    sum(b["all"]) / len(b["all"]),
                    _format_book_source("consensus", b["all_books"]),
                )

        games.append(
            {
                "matchup": f"{away} @ {home}",
                "home": home,
                "away": away,
                "commence_time": commence_dt.astimezone(UTC).isoformat(),
                "source": source,
                "teams": {home: avg_home, away: avg_away} if h2h_all else {},
                "spreads": fair_spreads,
                "totals": fair_totals,
            }
        )

    return games


def fetch_kalshi_markets(
    client: httpx.Client, series_ticker: str, max_pages: int = 25
) -> list[dict[str, Any]]:
    markets: list[dict[str, Any]] = []
    cursor: str | None = None

    for _ in range(max_pages):
        params: dict[str, Any] = {
            "series_ticker": series_ticker,
            "status": "open",
            "limit": 200,
        }
        if cursor:
            params["cursor"] = cursor
        resp = client.get(f"{KALSHI_PUBLIC_BASE}/markets", params=params)
        if resp.status_code == 404:
            return markets
        resp.raise_for_status()
        payload = resp.json()
        batch = payload.get("markets", [])
        markets.extend(batch)
        cursor = payload.get("cursor")
        if not cursor or not batch:
            break

    return markets


def _extract_quotes(m: dict[str, Any]) -> dict[str, float | None]:
    yes_bid: float | None = None
    if m.get("yes_bid_dollars") is not None:
        yes_bid = float(m["yes_bid_dollars"])
    elif m.get("yes_bid") is not None:
        yes_bid = float(m["yes_bid"]) / 100.0

    yes_ask: float | None = None
    if m.get("yes_ask_dollars") is not None:
        yes_ask = float(m["yes_ask_dollars"])
    elif m.get("yes_ask") is not None:
        yes_ask = float(m["yes_ask"]) / 100.0

    no_ask: float | None = None
    if m.get("no_ask_dollars") is not None:
        no_ask = float(m["no_ask_dollars"])
    elif m.get("no_ask") is not None:
        no_ask = float(m["no_ask"]) / 100.0
    elif yes_bid is not None and 0.0 < yes_bid < 1.0:
        no_ask = round(1.0 - yes_bid, 4)

    no_bid: float | None = None
    if m.get("no_bid_dollars") is not None:
        no_bid = float(m["no_bid_dollars"])
    elif m.get("no_bid") is not None:
        no_bid = float(m["no_bid"]) / 100.0
    elif yes_ask is not None and 0.0 < yes_ask < 1.0:
        no_bid = round(1.0 - yes_ask, 4)

    return {
        "yes_bid": yes_bid,
        "yes_ask": yes_ask,
        "no_bid": no_bid,
        "no_ask": no_ask,
    }


def _extract_ask(m: dict[str, Any]) -> float | None:
    return _extract_quotes(m)["yes_ask"]


def _parse_kalshi_spread(m: dict[str, Any]) -> tuple[str, float] | None:
    sub = (m.get("yes_sub_title") or m.get("subtitle") or "").strip()
    strike = m.get("floor_strike")

    over_m = re.match(
        r"^(.+?)\s+win[s]?\s+by\s+over\s+(\d+(?:\.\d+)?)", sub, re.IGNORECASE
    )
    if over_m:
        return over_m.group(1).strip(), -float(over_m.group(2))

    signed_m = re.match(r"^(.+?)\s*[:\-]?\s*([+-]\d+(?:\.\d+)?)\b", sub)
    if signed_m:
        return signed_m.group(1).strip(), float(signed_m.group(2))

    if strike is not None and sub:
        val = float(strike)
        if val > 0:
            return sub, -val

    return None


def _parse_kalshi_total(m: dict[str, Any]) -> tuple[str, float] | None:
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


def _market_matches_game(
    m: dict[str, Any], game: dict[str, Any], sport_key: str = ""
) -> bool:
    if not date_matches(game["commence_time"], m["ticker"]):
        return False
    ticker_check = ticker_matches_game(
        m["ticker"], game["home"], game["away"], sport_key
    )
    if ticker_check is not None:
        return ticker_check
    title_norm = normalize(m.get("title") or "")
    return _title_contains_team(title_norm, game["home"]) and _title_contains_team(
        title_norm, game["away"]
    )


def _append_two_sided_opps(
    opportunities: list[EdgeOpportunity],
    *,
    sport_label: str,
    game: dict[str, Any],
    market: dict[str, Any],
    market_type: str,
    fair_yes: float,
    yes_label: str,
    no_label: str,
    book_source: str,
    min_edge: float,
    min_price: float,
    max_price: float,
    edge_basis: str = "maker",
) -> None:
    quotes = _extract_quotes(market)
    vol = float(market.get("volume_fp") or market.get("volume") or 0)
    is_frac = bool(market.get("fractional_trading_enabled", False))
    sides = (
        ("YES", fair_yes, quotes["yes_ask"], yes_label),
        ("NO", 1.0 - fair_yes, quotes["no_ask"], no_label),
    )
    for side, side_fair, ask, label in sides:
        if ask is None or not (min_price <= ask <= max_price):
            continue
        taker_fee = kalshi_taker_fee(ask)
        taker_edge = side_fair - ask - taker_fee
        maker_price, maker_fee = kalshi_maker_quote(ask, fractional_enabled=is_frac)
        maker_edge = side_fair - maker_price - maker_fee
        compare_edge = taker_edge if edge_basis == "taker" else maker_edge
        if compare_edge >= min_edge:
            opportunities.append(
                EdgeOpportunity(
                    sport=sport_label,
                    matchup=game["matchup"],
                    commence_time=game["commence_time"],
                    team=label,
                    kalshi_ticker=market["ticker"],
                    kalshi_ask=ask,
                    fair_prob=side_fair,
                    est_fee=taker_fee,
                    net_edge=taker_edge,
                    book_source=book_source,
                    volume=vol,
                    market_type=market_type,
                    side=side,
                    fractional_enabled=is_frac,
                    maker_net_edge=maker_edge,
                )
            )


def _has_quotable_market(
    markets: list[dict[str, Any]], min_price: float, max_price: float
) -> bool:
    for m in markets:
        q = _extract_quotes(m)
        for ask in (q["yes_ask"], q["no_ask"]):
            if ask is not None and min_price <= ask <= max_price:
                return True
    return False


def scan_edges_with_report(
    sports: list[str] | None = None,
    market_types: list[str] | None = None,
    min_edge: float = 0.02,
    min_price: float = 0.25,
    max_price: float = 0.75,
    force: bool = False,
    respect_quota: bool = True,
    edge_basis: str = "maker",
) -> ScanReport:
    target_sports = sports or ["basketball_nba", "americanfootball_nfl"]
    raw_mtypes = market_types or ["ML", "SPREAD", "TOTAL"]
    selected_mtypes = [
        m.upper() for m in raw_mtypes if m.upper() in MARKET_TYPE_TO_ODDS
    ] or ["ML", "SPREAD", "TOTAL"]

    report = ScanReport()

    with httpx.Client(
        timeout=15.0, event_hooks={"response": [on_odds_response]}
    ) as client:
        for sport_key in target_sports:
            series_by_type = SPORT_SERIES_MAP.get(sport_key)
            if not series_by_type:
                report.skipped_sports[sport_key] = "unsupported sport"
                continue

            if respect_quota and not force:
                in_cooldown, rem_mins = quota_manager.check_sport_cooldown(sport_key)
                if in_cooldown:
                    report.skipped_sports[sport_key] = f"cooldown ({rem_mins}m left)"
                    continue

            # Kalshi-first gating (FREE): only spend Odds API credits where open Kalshi markets exist
            markets_by_type: dict[str, list[dict[str, Any]]] = {}
            active_mtypes: list[str] = []
            for mtype in selected_mtypes:
                series = series_by_type.get(mtype)
                if not series:
                    continue
                fetched = fetch_kalshi_markets(client, series)
                markets_by_type[mtype] = fetched
                if _has_quotable_market(fetched, min_price, max_price):
                    active_mtypes.append(mtype)

            if not active_mtypes:
                report.skipped_sports[sport_key] = "no open Kalshi markets"
                continue

            odds_markets = [MARKET_TYPE_TO_ODDS[mt] for mt in active_mtypes]
            if respect_quota:
                allowed, reason = quota_manager.can_spend(len(odds_markets))
                if not allowed:
                    report.skipped_sports[sport_key] = reason or "quota limit"
                    continue

            games = fetch_sportsbook_fair_probs(
                client, sport_key, odds_markets=odds_markets
            )
            report.scanned_sports.append(sport_key)
            report.credits_used += len(odds_markets)
            sport_label = sport_key.split("_")[-1].upper()

            for game in games:
                # 1. Moneylines (ML)
                for team, fair_prob in game["teams"].items():
                    for m in markets_by_type.get("ML", []):
                        t_check = ticker_matches_game(
                            m["ticker"], game["home"], game["away"], sport_key
                        )
                        if t_check is False:
                            continue
                        subtitle = m.get("yes_sub_title") or m.get("subtitle") or ""
                        if not (
                            team_matches(
                                team, subtitle, sport_key=sport_key, ticker=m["ticker"]
                            )
                            and date_matches(game["commence_time"], m["ticker"])
                        ):
                            continue
                        if t_check is None:
                            title_norm = normalize(m.get("title") or "")
                            if (" at " in title_norm or " vs " in title_norm) and not _market_matches_game(
                                m, game, sport_key=sport_key
                            ):
                                continue

                        _append_two_sided_opps(
                            report.opportunities,
                            sport_label=sport_label,
                            game=game,
                            market=m,
                            market_type="ML",
                            fair_yes=fair_prob,
                            yes_label=team,
                            no_label=team,
                            book_source=game["source"],
                            min_edge=min_edge,
                            min_price=min_price,
                            max_price=max_price,
                            edge_basis=edge_basis,
                        )

                # 2. Point Spreads (SPREAD)
                for m in markets_by_type.get("SPREAD", []):
                    t_check = ticker_matches_game(
                        m["ticker"], game["home"], game["away"], sport_key
                    )
                    if t_check is False:
                        continue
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
                            s_team, team_hint, sport_key=sport_key, ticker=m["ticker"]
                        ):
                            continue
                        if t_check is None:
                            title_norm = normalize(m.get("title") or "")
                            if (" at " in title_norm or " vs " in title_norm) and not _market_matches_game(
                                m, game, sport_key=sport_key
                            ):
                                continue
                        opponent = (
                            game["away"] if s_team == game["home"] else game["home"]
                        )
                        _append_two_sided_opps(
                            report.opportunities,
                            sport_label=sport_label,
                            game=game,
                            market=m,
                            market_type="SPREAD",
                            fair_yes=fair_prob,
                            yes_label=f"{s_team} {s_point:+.1f}",
                            no_label=f"{opponent} {-s_point:+.1f}",
                            book_source=s_source,
                            min_edge=min_edge,
                            min_price=min_price,
                            max_price=max_price,
                            edge_basis=edge_basis,
                        )

                # 3. Game Totals (TOTAL)
                for m in markets_by_type.get("TOTAL", []):
                    if not _market_matches_game(m, game, sport_key=sport_key):
                        continue
                    parsed_tot = _parse_kalshi_total(m)
                    if not parsed_tot:
                        continue
                    tot_side, k_total = parsed_tot

                    match_tot = game["totals"].get((tot_side, k_total))
                    if not match_tot:
                        continue
                    fair_prob, t_source = match_tot
                    opp_side = "Under" if tot_side == "Over" else "Over"
                    _append_two_sided_opps(
                        report.opportunities,
                        sport_label=sport_label,
                        game=game,
                        market=m,
                        market_type="TOTAL",
                        fair_yes=fair_prob,
                        yes_label=f"{tot_side} {k_total:.1f}",
                        no_label=f"{opp_side} {k_total:.1f}",
                        book_source=t_source,
                        min_edge=min_edge,
                        min_price=min_price,
                        max_price=max_price,
                        edge_basis=edge_basis,
                    )

    if edge_basis == "taker":
        report.opportunities.sort(key=lambda x: x.net_edge, reverse=True)
    else:
        report.opportunities.sort(
            key=lambda x: (
                x.maker_net_edge if x.maker_net_edge is not None else x.net_edge
            ),
            reverse=True,
        )
    return report


def scan_edges(
    sports: list[str] | None = None,
    min_edge: float = 0.02,
    min_price: float = 0.25,
    max_price: float = 0.75,
    market_types: list[str] | None = None,
    force: bool = False,
    respect_quota: bool = False,
    edge_basis: str = "maker",
) -> list[EdgeOpportunity]:
    return scan_edges_with_report(
        sports=sports,
        market_types=market_types,
        min_edge=min_edge,
        min_price=min_price,
        max_price=max_price,
        force=force,
        respect_quota=respect_quota,
        edge_basis=edge_basis,
    ).opportunities
