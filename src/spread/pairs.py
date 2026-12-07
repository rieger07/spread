"""Zero-credit Kalshi cross-market arbitrage and middle detector (Phase A)."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx

from spread import scanner
from spread.strategy import STRATEGIES, exact_kalshi_fee_dollars, kalshi_fee_per_contract

# Explicit historical margin priors at balanced 50/50 matchup (single-team win by exact margin).
# Displayed explicitly as "Historical Margin Prior" — never presented as sportsbook devigged truth.
SINGLE_TEAM_EXACT_1_PRIORS: dict[str, float] = {
    "NBA": 0.035,
    "NCAAB": 0.035,
    "NFL": 0.0175,  # half of ~3.5% game-level exact-1 margin rate
    "NHL": 0.20,  # half of ~40% game-level 1-goal regulation + OT/shootout rate
}

GAME_EXACT_1_NOTES: dict[str, str] = {
    "NHL": "~40% game 1-goal/OT rate",
}

SPREAD_MARGIN_PRIORS: dict[str, dict[int, float]] = {
    "NFL": {
        1: 0.0175,
        2: 0.020,
        3: 0.095,
        4: 0.040,
        5: 0.025,
        6: 0.045,
        7: 0.065,
        8: 0.030,
        10: 0.045,
        14: 0.040,
    },
    "NBA": {
        1: 0.035,
        2: 0.035,
        3: 0.042,
        4: 0.042,
        5: 0.040,
        6: 0.038,
    },
    "NCAAB": {
        1: 0.035,
        2: 0.038,
        3: 0.044,
        4: 0.042,
        5: 0.040,
        6: 0.038,
    },
    "NHL": {
        1: 0.20,
        2: 0.14,
        3: 0.11,
        4: 0.05,
    },
}

NFL_KEY_NUMBERS: set[int] = {3, 4, 6, 7, 10}
NFL_KEY_NOTES: dict[int, str] = {
    3: "NFL key # · ~14.5% game rate",
    7: "NFL key # · ~9.5% game rate",
    6: "NFL key #",
    10: "NFL key #",
    4: "NFL key #",
}
NBA_KEY_MARGINS: set[int] = {1, 2, 3, 4, 5, 6}


@dataclass
class PairOpportunity:
    pair_key: str
    pair_type: str
    sport: str
    matchup: str
    commence_time: str

    leg1_ticker: str
    leg1_side: str
    leg1_label: str
    leg1_ask: float
    leg1_maker_price: float
    leg1_fractional: bool

    leg2_ticker: str
    leg2_side: str
    leg2_label: str
    leg2_ask: float
    leg2_maker_price: float
    leg2_fractional: bool

    middle_label: str
    middle_prior_prob: float

    maker_total_cost: float
    maker_total_fee: float
    maker_floor_pnl: float
    maker_middle_ev: float
    is_strict_maker_arb: bool

    taker_total_cost: float
    taker_total_fee: float
    taker_floor_pnl: float
    taker_middle_ev: float
    is_strict_taker_arb: bool

    mirror_note: str = ""
    leg1_bid: float | None = None
    leg1_volume: float = 0.0
    leg1_volume_24h: float = 0.0
    leg1_open_interest: float = 0.0
    leg2_bid: float | None = None
    leg2_volume: float = 0.0
    leg2_volume_24h: float = 0.0
    leg2_open_interest: float = 0.0
    min_volume: float = 0.0
    max_spread_cents: float = 0.0
    strategy_delta: float = 0.0
    strategy_gamma: float = 0.0
    lockup_hours: float = 0.0
    annualized_roc: float | None = None
    rr_ratio: float | None = None


@dataclass
class PairScanReport:
    opportunities: list[PairOpportunity] = field(default_factory=list)
    scanned_sports: list[str] = field(default_factory=list)
    skipped_sports: dict[str, str] = field(default_factory=dict)
    markets_inspected: int = 0
    expired_count: int = 0


def _scaled_margin_prior(base_prior: float, p_center: float) -> float:
    """Scale balanced 50/50 margin prior by bell proximity 4 * p * (1 - p)."""
    if base_prior <= 0.0:
        return 0.0
    p = max(0.01, min(0.99, float(p_center)))
    bell = 4.0 * p * (1.0 - p)
    return round(base_prior * bell, 4)


def _base_spread_margin_prior(sport_label: str, exact_margin: int) -> float:
    table = SPREAD_MARGIN_PRIORS.get(sport_label, {})
    if exact_margin in table:
        return table[exact_margin]
    if sport_label == "NFL":
        return 0.025
    if sport_label == "NBA":
        return 0.030 if exact_margin <= 15 else 0.020
    if sport_label == "NCAAB":
        return 0.028 if exact_margin <= 15 else 0.018
    if sport_label == "NHL":
        return 0.030
    return 0.025


def compute_pair_economics(
    leg1_price: Decimal,
    leg2_price: Decimal,
    *,
    contracts: Decimal = Decimal("1"),
    coeff: float,
    leg1_subcent: bool = False,
    leg2_subcent: bool = False,
    middle_prior_prob: float = 0.0,
    allow_strict_arb: bool = True,
) -> dict[str, Any]:
    """Compute exact 2-leg cost, fees, floor P&L, and middle-adjusted EV at matched qty."""
    qty = Decimal(str(contracts))
    p1 = Decimal(str(leg1_price)).quantize(Decimal("0.01"))
    p2 = Decimal(str(leg2_price)).quantize(Decimal("0.01"))
    total_cost = ((p1 + p2) * qty).quantize(Decimal("0.0001"))
    fee1 = exact_kalshi_fee_dollars(p1, qty, coeff=coeff, subcent=leg1_subcent)
    fee2 = exact_kalshi_fee_dollars(p2, qty, coeff=coeff, subcent=leg2_subcent)
    total_fee = (fee1 + fee2).quantize(Decimal("0.0001"))
    floor_pnl = (qty * Decimal("1.00") - total_cost - total_fee).quantize(Decimal("0.0001"))
    middle_bonus = (qty * Decimal(str(middle_prior_prob))).quantize(Decimal("0.0001"))
    middle_ev = (floor_pnl + middle_bonus).quantize(Decimal("0.0001"))
    is_strict_arb = bool(allow_strict_arb and floor_pnl > Decimal("0"))
    return {
        "total_cost": total_cost,
        "total_fee": total_fee,
        "floor_pnl": floor_pnl,
        "middle_ev": middle_ev,
        "is_strict_arb": is_strict_arb,
    }


def _extract_game_key(market: dict[str, Any]) -> str:
    ticker = str(market.get("ticker") or "").upper()
    t_date = scanner.extract_ticker_date(ticker)
    matchup_code, _ = scanner.extract_ticker_matchup_code(ticker)
    if t_date and matchup_code:
        return f"{t_date}{matchup_code}"
    event_ticker = str(market.get("event_ticker") or "").upper()
    if "-" in event_ticker:
        return event_ticker.split("-", 1)[1]
    if ticker.count("-") >= 2:
        return ticker.split("-")[1]
    return event_ticker or ticker


def _extract_suffix_alpha(ticker: str) -> str:
    upper = str(ticker or "").upper()
    _, suffix = scanner.extract_ticker_matchup_code(upper)
    if suffix:
        alpha_m = re.match(r"^([A-Z]+)", suffix)
        if alpha_m:
            return alpha_m.group(1)
    if "-" in upper:
        tail = upper.rsplit("-", 1)[-1]
        alpha_m = re.match(r"^([A-Z]+)", tail)
        if alpha_m:
            return alpha_m.group(1)
    return ""


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _extract_commence_time(market: dict[str, Any]) -> str:
    for key in (
        "commence_time",
        "game_start_time",
        "expected_expiration_time",
        "close_time",
        "expiration_time",
    ):
        dt = _parse_iso_utc(market.get(key))
        if dt is not None:
            return dt.isoformat()

    ticker = str(market.get("ticker") or "")
    t_date = scanner.extract_ticker_date(ticker)
    if t_date:
        try:
            local_day = datetime.strptime(t_date, "%y%b%d")
            local_dt = local_day.replace(
                hour=23, minute=59, second=59, tzinfo=scanner.KALSHI_TICKER_TZ
            )
            return local_dt.astimezone(UTC).isoformat()
        except ValueError:
            pass

    return (datetime.now(UTC) + timedelta(hours=12)).isoformat()


def _is_market_open_and_future(market: dict[str, Any], now_utc: datetime) -> bool:
    status = str(market.get("status") or "").strip().lower()
    if status and status not in ("open", "active"):
        return False
    dt = _parse_iso_utc(_extract_commence_time(market))
    return dt is not None and dt > now_utc


def _team_alias_group(code: str, sport_key: str) -> set[str]:
    codes_map = scanner.LEAGUE_TEAM_CODES.get(sport_key, {})
    for alias_set in codes_map.values():
        if code in alias_set:
            return alias_set
    return {code} if code else set()


def _same_team_for_game(
    ml_m: dict[str, Any],
    spread_m: dict[str, Any],
    spread_team_hint: str,
    sport_key: str,
) -> bool:
    ml_ticker = str(ml_m.get("ticker") or "")
    sp_ticker = str(spread_m.get("ticker") or "")
    ml_sub = str(ml_m.get("yes_sub_title") or ml_m.get("subtitle") or "").strip()

    ml_code = _extract_suffix_alpha(ml_ticker)
    sp_code = _extract_suffix_alpha(sp_ticker)
    if ml_code and sp_code:
        if ml_code == sp_code:
            return True
        if sp_code in _team_alias_group(ml_code, sport_key):
            return True
        # Distinct canonical ticker codes within the same game belong to opposing teams (e.g. NYG vs NYJ).
        if sport_key in scanner.LEAGUE_TEAM_CODES:
            return False

    if ml_sub and spread_team_hint:
        if scanner.normalize(ml_sub) == scanner.normalize(spread_team_hint):
            return True
        if scanner.team_matches(
            ml_sub, spread_team_hint, sport_key=sport_key, ticker=sp_ticker
        ):
            return True
        if scanner.team_matches(
            spread_team_hint, ml_sub, sport_key=sport_key, ticker=ml_ticker
        ):
            return True
    return False


def _clean_matchup_title(title: str, fallback: str) -> str:
    raw = str(title or "").strip().rstrip("?").strip()
    low = raw.lower()
    if " at " in low or " vs " in low:
        return re.sub(r"\s+winner$", "", raw, flags=re.IGNORECASE).strip()
    return fallback


def _ml_team_label(market: dict[str, Any]) -> str:
    sub = str(market.get("yes_sub_title") or market.get("subtitle") or "").strip()
    if sub:
        return sub
    code = _extract_suffix_alpha(str(market.get("ticker") or ""))
    return code or str(market.get("ticker") or "")


def _clean_spread_team_label(team_hint: str, ticker: str) -> str:
    clean = str(team_hint or "").strip()
    if clean:
        return clean
    return _extract_suffix_alpha(ticker) or ticker


def _build_matchup_by_game(ml_markets: list[dict[str, Any]]) -> dict[str, str]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for m in ml_markets:
        gk = _extract_game_key(m)
        if gk:
            grouped[gk].append(m)

    matchups: dict[str, str] = {}
    for gk, group in grouped.items():
        if len(group) == 2:
            s = sorted(group, key=lambda x: str(x.get("ticker") or ""))
            lbl1 = _ml_team_label(s[0])
            lbl2 = _ml_team_label(s[1])
            fallback = f"{lbl1} vs {lbl2}"
            title = str(s[0].get("title") or s[1].get("title") or "")
            matchups[gk] = _clean_matchup_title(title, fallback)
        elif group:
            lbls = [_ml_team_label(m) for m in group]
            matchups[gk] = _clean_matchup_title(
                str(group[0].get("title") or ""), " vs ".join(lbls[:2])
            )
    return matchups


def _effective_flags(
    allow_fractional: bool | None,
    subcent_fees: bool | None,
) -> tuple[bool, bool]:
    eff_frac = (
        bool(scanner.ALLOW_FRACTIONAL_CONTRACTS)
        if allow_fractional is None
        else bool(allow_fractional)
    )
    eff_subcent = (
        bool(scanner.SUBCENT_FEES) if subcent_fees is None else bool(subcent_fees)
    )
    return eff_frac, eff_subcent


def _extract_market_liquidity(
    m: dict[str, Any],
    q: dict[str, float | None],
    side: str,
) -> dict[str, float | None]:
    """Extract side bid, volume, 24h volume, open interest, and bid-ask spread (cents)."""
    def _num(val: Any) -> float:
        if val is None:
            return 0.0
        try:
            return max(0.0, float(val))
        except (TypeError, ValueError):
            return 0.0

    vol = _num(m.get("volume_fp") if m.get("volume_fp") is not None else m.get("volume"))
    vol24 = _num(
        m.get("volume_24h_fp") if m.get("volume_24h_fp") is not None else m.get("volume_24h")
    )
    oi = _num(
        m.get("open_interest_fp")
        if m.get("open_interest_fp") is not None
        else m.get("open_interest")
    )
    s_up = side.strip().upper()
    side_bid = q.get("yes_bid") if s_up == "YES" else q.get("no_bid")
    side_ask = q.get("yes_ask") if s_up == "YES" else q.get("no_ask")
    spread_c: float | None = None
    if side_bid is not None and side_ask is not None:
        spread_c = max(0.0, round((float(side_ask) - float(side_bid)) * 100.0, 1))
    return {
        "bid": round(float(side_bid), 4) if side_bid is not None else None,
        "volume": vol,
        "volume_24h": vol24,
        "open_interest": oi,
        "spread_cents": spread_c,
    }


def _build_pair_opportunity(
    *,
    pair_type: str,
    sport_label: str,
    matchup: str,
    commence_time: str,
    leg1_ticker: str,
    leg1_side: str,
    leg1_label: str,
    leg1_ask: float,
    leg1_fractional: bool,
    leg2_ticker: str,
    leg2_side: str,
    leg2_label: str,
    leg2_ask: float,
    leg2_fractional: bool,
    middle_label: str,
    middle_prior_prob: float,
    allow_fractional: bool,
    subcent_fees: bool,
    mirror_note: str = "",
    leg1_liq: dict[str, float | None] | None = None,
    leg2_liq: dict[str, float | None] | None = None,
    leg1_strike: float | None = None,
    leg2_strike: float | None = None,
    window_width: int = 1,
    ladder_yes_probs: dict[float, float] | None = None,
) -> PairOpportunity:
    from spread.options import PAIR_TYPE_TO_STRATEGY_TYPE, compute_strategy_greeks

    ask1_dec = Decimal(f"{leg1_ask:.2f}")
    ask2_dec = Decimal(f"{leg2_ask:.2f}")
    maker1_dec = max(Decimal("0.01"), ask1_dec - Decimal("0.01"))
    maker2_dec = max(Decimal("0.01"), ask2_dec - Decimal("0.01"))
    maker_valid = (maker1_dec < ask1_dec) and (maker2_dec < ask2_dec)

    eff_leg1_frac = bool(allow_fractional and leg1_fractional)
    eff_leg2_frac = bool(allow_fractional and leg2_fractional)
    leg1_subcent = bool(subcent_fees and eff_leg1_frac)
    leg2_subcent = bool(subcent_fees and eff_leg2_frac)

    maker_coeff = STRATEGIES["maker_1c_2pct"].maker_fee_rate
    taker_coeff = STRATEGIES["taker_3pct"].taker_fee_coeff

    maker_econ = compute_pair_economics(
        maker1_dec,
        maker2_dec,
        contracts=Decimal("1"),
        coeff=maker_coeff,
        leg1_subcent=leg1_subcent,
        leg2_subcent=leg2_subcent,
        middle_prior_prob=middle_prior_prob,
        allow_strict_arb=maker_valid,
    )
    taker_econ = compute_pair_economics(
        ask1_dec,
        ask2_dec,
        contracts=Decimal("1"),
        coeff=taker_coeff,
        leg1_subcent=leg1_subcent,
        leg2_subcent=leg2_subcent,
        middle_prior_prob=middle_prior_prob,
        allow_strict_arb=True,
    )

    l1 = leg1_liq or {}
    l2 = leg2_liq or {}
    stype = PAIR_TYPE_TO_STRATEGY_TYPE.get(pair_type, "long_pin")
    gross_cost = float(maker_econ["total_cost"]) + float(maker_econ["total_fee"])
    net_risk = max(0.0, gross_cost - 1.0)
    max_payout = 1.0 if stype == "box_arb" else 2.0
    max_profit = max_payout - gross_cost
    l1_yes_p = leg1_ask if leg1_side.upper() == "YES" else (1.0 - leg1_ask)
    l2_yes_p = leg2_ask if leg2_side.upper() == "YES" else (1.0 - leg2_ask)

    greeks = compute_strategy_greeks(
        strategy_type=stype,
        sport=sport_label,
        commence_time=commence_time,
        leg1_yes_prob=l1_yes_p,
        leg1_side=leg1_side,
        leg1_strike=leg1_strike,
        leg1_volume=float(l1.get("volume") or 0.0),
        leg1_volume_24h=float(l1.get("volume_24h") or 0.0),
        leg1_open_interest=float(l1.get("open_interest") or 0.0),
        leg1_spread_cents=l1.get("spread_cents"),
        leg2_yes_prob=l2_yes_p,
        leg2_side=leg2_side,
        leg2_strike=leg2_strike,
        leg2_volume=float(l2.get("volume") or 0.0),
        leg2_volume_24h=float(l2.get("volume_24h") or 0.0),
        leg2_open_interest=float(l2.get("open_interest") or 0.0),
        leg2_spread_cents=l2.get("spread_cents"),
        net_risk_per_ct=net_risk,
        gross_cost_per_ct=gross_cost,
        max_profit_per_ct=max_profit,
        expected_ev_per_ct=float(maker_econ["middle_ev"]),
        prior_prob=float(middle_prior_prob),
        window_width=window_width,
        ladder_yes_probs=ladder_yes_probs,
    )

    pair_key = f"{pair_type}:{leg1_ticker}:{leg1_side}:{leg2_ticker}:{leg2_side}"
    return PairOpportunity(
        pair_key=pair_key,
        pair_type=pair_type,
        sport=sport_label,
        matchup=matchup,
        commence_time=commence_time,
        leg1_ticker=leg1_ticker,
        leg1_side=leg1_side,
        leg1_label=leg1_label,
        leg1_ask=float(ask1_dec),
        leg1_maker_price=float(maker1_dec),
        leg1_fractional=eff_leg1_frac,
        leg2_ticker=leg2_ticker,
        leg2_side=leg2_side,
        leg2_label=leg2_label,
        leg2_ask=float(ask2_dec),
        leg2_maker_price=float(maker2_dec),
        leg2_fractional=eff_leg2_frac,
        middle_label=middle_label,
        middle_prior_prob=round(float(middle_prior_prob), 4),
        maker_total_cost=round(float(maker_econ["total_cost"]), 4),
        maker_total_fee=round(float(maker_econ["total_fee"]), 4),
        maker_floor_pnl=round(float(maker_econ["floor_pnl"]), 4),
        maker_middle_ev=round(float(maker_econ["middle_ev"]), 4),
        is_strict_maker_arb=bool(maker_econ["is_strict_arb"]),
        taker_total_cost=round(float(taker_econ["total_cost"]), 4),
        taker_total_fee=round(float(taker_econ["total_fee"]), 4),
        taker_floor_pnl=round(float(taker_econ["floor_pnl"]), 4),
        taker_middle_ev=round(float(taker_econ["middle_ev"]), 4),
        is_strict_taker_arb=bool(taker_econ["is_strict_arb"]),
        mirror_note=mirror_note,
        leg1_bid=l1.get("bid"),
        leg1_volume=float(l1.get("volume") or 0.0),
        leg1_volume_24h=float(l1.get("volume_24h") or 0.0),
        leg1_open_interest=float(l1.get("open_interest") or 0.0),
        leg2_bid=l2.get("bid"),
        leg2_volume=float(l2.get("volume") or 0.0),
        leg2_volume_24h=float(l2.get("volume_24h") or 0.0),
        leg2_open_interest=float(l2.get("open_interest") or 0.0),
        min_volume=float(greeks["min_volume"]),
        max_spread_cents=float(greeks["max_spread_cents"]),
        strategy_delta=float(greeks["delta"]),
        strategy_gamma=float(greeks["gamma"]),
        lockup_hours=float(greeks["lockup_hours"]),
        annualized_roc=greeks["annualized_roc"],
        rr_ratio=greeks["rr_ratio"],
    )


def _valid_ask(val: float | None) -> float | None:
    if val is None:
        return None
    f = round(float(val), 2)
    if 0.01 <= f <= 0.99:
        return f
    return None


def _compute_mirror_savings_note(
    m1: dict[str, Any],
    q1: dict[str, float | None],
    lbl1: str,
    m2: dict[str, Any],
    q2: dict[str, float | None],
    lbl2: str,
    *,
    allow_fractional: bool,
    subcent_fees: bool,
) -> str:
    """Compare equivalent Team A YES vs Team B NO (and vice versa) after fees."""
    taker_coeff = STRATEGIES["taker_3pct"].taker_fee_coeff
    maker_coeff = STRATEGIES["maker_1c_2pct"].maker_fee_rate
    sub1 = bool(subcent_fees and allow_fractional and m1.get("fractional_trading_enabled"))
    sub2 = bool(subcent_fees and allow_fractional and m2.get("fractional_trading_enabled"))

    notes: list[str] = []
    comparisons = [
        (lbl1, "YES", _valid_ask(q1.get("yes_ask")), sub1, lbl2, "NO", _valid_ask(q2.get("no_ask")), sub2),
        (lbl2, "YES", _valid_ask(q2.get("yes_ask")), sub2, lbl1, "NO", _valid_ask(q1.get("no_ask")), sub1),
    ]
    for l_yes, s_yes, ask_yes, sub_yes, l_no, s_no, ask_no, sub_no in comparisons:
        if ask_yes is None or ask_no is None:
            continue
        cost_yes = ask_yes + kalshi_fee_per_contract(
            ask_yes, reference_stake=scanner.MAX_ORDER_DOLLARS, coeff=taker_coeff, subcent=sub_yes
        )
        cost_no = ask_no + kalshi_fee_per_contract(
            ask_no, reference_stake=scanner.MAX_ORDER_DOLLARS, coeff=taker_coeff, subcent=sub_no
        )
        diff = cost_yes - cost_no
        if diff >= 0.005:
            notes.append(
                f"Mirror saving: Buy {l_no} {s_no} ({round(ask_no * 100)}¢) vs "
                f"{l_yes} {s_yes} ({round(ask_yes * 100)}¢) — saves {diff * 100:.1f}¢/ct"
            )
            continue

        # Fallback check on maker (-1¢) prices when taker prices match closely
        m_yes = max(0.01, round(ask_yes - 0.01, 2))
        m_no = max(0.01, round(ask_no - 0.01, 2))
        m_cost_yes = m_yes + kalshi_fee_per_contract(
            m_yes, reference_stake=scanner.MAX_ORDER_DOLLARS, coeff=maker_coeff, subcent=sub_yes
        )
        m_cost_no = m_no + kalshi_fee_per_contract(
            m_no, reference_stake=scanner.MAX_ORDER_DOLLARS, coeff=maker_coeff, subcent=sub_no
        )
        m_diff = m_cost_yes - m_cost_no
        if m_diff >= 0.005:
            notes.append(
                f"Maker mirror saving: Bid {l_no} {s_no} ({round(m_no * 100)}¢) vs "
                f"{l_yes} {s_yes} ({round(m_yes * 100)}¢) — saves {m_diff * 100:.1f}¢/ct"
            )

    return "; ".join(notes)


def detect_ml_parity(
    ml_markets: list[dict[str, Any]],
    *,
    sport_key: str,
    sport_label: str,
    allow_fractional: bool | None = None,
    subcent_fees: bool | None = None,
) -> list[PairOpportunity]:
    """Detect dual-ticker ML parity opportunities (YES+YES, NO+NO, and mirror savings)."""
    eff_frac, eff_subcent = _effective_flags(allow_fractional, subcent_fees)
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for m in ml_markets:
        event_key = str(m.get("event_ticker") or "").strip().upper() or _extract_game_key(m)
        if event_key:
            groups[event_key].append(m)

    opps: list[PairOpportunity] = []
    for _event_key, raw_group in groups.items():
        by_ticker: dict[str, dict[str, Any]] = {}
        for m in raw_group:
            t = str(m.get("ticker") or "")
            if t and t not in by_ticker:
                by_ticker[t] = m
        if len(by_ticker) != 2:
            continue

        m1, m2 = sorted(by_ticker.values(), key=lambda x: str(x.get("ticker") or ""))
        t1 = str(m1["ticker"])
        t2 = str(m2["ticker"])
        lbl1 = _ml_team_label(m1)
        lbl2 = _ml_team_label(m2)
        matchup = _clean_matchup_title(
            str(m1.get("title") or m2.get("title") or ""), f"{lbl1} vs {lbl2}"
        )
        commence_time = _extract_commence_time(m1)

        q1 = scanner._extract_quotes(m1)
        q2 = scanner._extract_quotes(m2)
        frac1 = bool(m1.get("fractional_trading_enabled", False))
        frac2 = bool(m2.get("fractional_trading_enabled", False))

        mirror_note = _compute_mirror_savings_note(
            m1,
            q1,
            lbl1,
            m2,
            q2,
            lbl2,
            allow_fractional=eff_frac,
            subcent_fees=eff_subcent,
        )

        y1 = _valid_ask(q1.get("yes_ask"))
        y2 = _valid_ask(q2.get("yes_ask"))
        if y1 is not None and y2 is not None:
            opps.append(
                _build_pair_opportunity(
                    pair_type="ml_parity",
                    sport_label=sport_label,
                    matchup=matchup,
                    commence_time=commence_time,
                    leg1_ticker=t1,
                    leg1_side="YES",
                    leg1_label=f"{lbl1} ML",
                    leg1_ask=y1,
                    leg1_fractional=frac1,
                    leg2_ticker=t2,
                    leg2_side="YES",
                    leg2_label=f"{lbl2} ML",
                    leg2_ask=y2,
                    leg2_fractional=frac2,
                    middle_label="Dual-ticker ML parity (guaranteed $1.00 payout)",
                    middle_prior_prob=0.0,
                    allow_fractional=eff_frac,
                    subcent_fees=eff_subcent,
                    mirror_note=mirror_note,
                    leg1_liq=_extract_market_liquidity(m1, q1, "YES"),
                    leg2_liq=_extract_market_liquidity(m2, q2, "YES"),
                )
            )

        n1 = _valid_ask(q1.get("no_ask"))
        n2 = _valid_ask(q2.get("no_ask"))
        if n1 is not None and n2 is not None:
            opps.append(
                _build_pair_opportunity(
                    pair_type="ml_parity",
                    sport_label=sport_label,
                    matchup=matchup,
                    commence_time=commence_time,
                    leg1_ticker=t1,
                    leg1_side="NO",
                    leg1_label=f"{lbl1} ML",
                    leg1_ask=n1,
                    leg1_fractional=frac1,
                    leg2_ticker=t2,
                    leg2_side="NO",
                    leg2_label=f"{lbl2} ML",
                    leg2_ask=n2,
                    leg2_fractional=frac2,
                    middle_label="Dual-ticker ML parity (NO+NO complementary $1.00 payout)",
                    middle_prior_prob=0.0,
                    allow_fractional=eff_frac,
                    subcent_fees=eff_subcent,
                    mirror_note=mirror_note,
                    leg1_liq=_extract_market_liquidity(m1, q1, "NO"),
                    leg2_liq=_extract_market_liquidity(m2, q2, "NO"),
                )
            )

    return opps


def detect_ml_spread_middles(
    ml_markets: list[dict[str, Any]],
    spread_markets: list[dict[str, Any]],
    *,
    sport_key: str,
    sport_label: str,
    matchup_by_game: dict[str, str] | None = None,
    allow_fractional: bool | None = None,
    subcent_fees: bool | None = None,
) -> list[PairOpportunity]:
    """Detect ML YES + (-1.5) Spread NO monotonicity inversions & 1-point middles."""
    eff_frac, eff_subcent = _effective_flags(allow_fractional, subcent_fees)
    matchups = matchup_by_game if matchup_by_game is not None else _build_matchup_by_game(ml_markets)

    minus_15_by_game: dict[str, list[tuple[dict[str, Any], str]]] = defaultdict(list)
    all_minus_15: list[tuple[dict[str, Any], str]] = []
    for sp in spread_markets:
        parsed = scanner._parse_kalshi_spread(sp)
        if not parsed:
            continue
        team_hint, strike = parsed
        if abs(strike - (-1.5)) > 1e-6:
            continue
        gk = _extract_game_key(sp)
        entry = (sp, team_hint)
        all_minus_15.append(entry)
        if gk:
            minus_15_by_game[gk].append(entry)

    if not all_minus_15:
        return []

    ml_teams_by_game: dict[str, list[str]] = defaultdict(list)
    for m in ml_markets:
        gk = _extract_game_key(m)
        if gk:
            ml_teams_by_game[gk].append(_ml_team_label(m))

    base_prior = SINGLE_TEAM_EXACT_1_PRIORS.get(sport_label, 0.035)
    game_note = GAME_EXACT_1_NOTES.get(sport_label, "")
    opps: list[PairOpportunity] = []

    for ml_m in ml_markets:
        ml_ticker = str(ml_m.get("ticker") or "")
        if not ml_ticker:
            continue
        q_ml = scanner._extract_quotes(ml_m)
        ml_yes_ask = _valid_ask(q_ml.get("yes_ask"))
        if ml_yes_ask is None:
            continue

        gk = _extract_game_key(ml_m)
        ml_commence = _extract_commence_time(ml_m)
        candidates = minus_15_by_game.get(gk, [])
        if not candidates and len(ml_teams_by_game.get(gk, [])) == 2:
            team_a, team_b = ml_teams_by_game[gk]
            candidates = [
                (sp, hint)
                for sp, hint in all_minus_15
                if scanner.date_matches(ml_commence, str(sp.get("ticker") or ""))
                and scanner.ticker_matches_game(
                    str(sp.get("ticker") or ""), team_a, team_b, sport_key
                )
                is True
            ]

        team_name = _ml_team_label(ml_m)
        matchup = matchups.get(gk) or _clean_matchup_title(
            str(ml_m.get("title") or ""), team_name
        )

        for sp_m, team_hint in candidates:
            sp_ticker = str(sp_m.get("ticker") or "")
            if not sp_ticker or sp_ticker == ml_ticker:
                continue
            if not _same_team_for_game(ml_m, sp_m, team_hint, sport_key):
                continue
            q_sp = scanner._extract_quotes(sp_m)
            sp_no_ask = _valid_ask(q_sp.get("no_ask"))
            if sp_no_ask is None:
                continue

            prior = _scaled_margin_prior(base_prior, ml_yes_ask)
            label_parts = [f"{team_name} wins by exactly 1 (Historical Margin Prior)"]
            if game_note:
                label_parts.append(game_note)

            opps.append(
                _build_pair_opportunity(
                    pair_type="ml_spread_middle",
                    sport_label=sport_label,
                    matchup=matchup,
                    commence_time=ml_commence,
                    leg1_ticker=ml_ticker,
                    leg1_side="YES",
                    leg1_label=f"{team_name} ML",
                    leg1_ask=ml_yes_ask,
                    leg1_fractional=bool(ml_m.get("fractional_trading_enabled", False)),
                    leg2_ticker=sp_ticker,
                    leg2_side="NO",
                    leg2_label=f"{team_name} -1.5",
                    leg2_ask=sp_no_ask,
                    leg2_fractional=bool(sp_m.get("fractional_trading_enabled", False)),
                    middle_label=" · ".join(label_parts),
                    middle_prior_prob=prior,
                    allow_fractional=eff_frac,
                    subcent_fees=eff_subcent,
                    leg1_liq=_extract_market_liquidity(ml_m, q_ml, "YES"),
                    leg2_liq=_extract_market_liquidity(sp_m, q_sp, "NO"),
                    leg1_strike=-0.5,
                    leg2_strike=-1.5,
                    window_width=1,
                )
            )

    return opps


def detect_spread_ladder_middles(
    spread_markets: list[dict[str, Any]],
    *,
    sport_key: str,
    sport_label: str,
    matchup_by_game: dict[str, str] | None = None,
    allow_fractional: bool | None = None,
    subcent_fees: bool | None = None,
) -> list[PairOpportunity]:
    """Detect adjacent half-point spread ladder middles (-X.5 YES + -(X+1).5 NO)."""
    eff_frac, eff_subcent = _effective_flags(allow_fractional, subcent_fees)
    matchups = matchup_by_game or {}

    grouped: dict[tuple[str, str], dict[float, tuple[dict[str, Any], str]]] = defaultdict(dict)
    for m in spread_markets:
        ticker = str(m.get("ticker") or "")
        if not ticker:
            continue
        parsed = scanner._parse_kalshi_spread(m)
        if not parsed:
            continue
        team_hint, strike = parsed
        if strike >= 0.0 or not scanner._is_half_point(strike):
            continue

        gk = _extract_game_key(m)
        team_key = _extract_suffix_alpha(ticker) or scanner.normalize(team_hint)
        if not gk or not team_key:
            continue

        q = scanner._extract_quotes(m)
        y_ask = _valid_ask(q.get("yes_ask"))
        n_ask = _valid_ask(q.get("no_ask"))
        if y_ask is None and n_ask is None:
            continue

        existing = grouped[(gk, team_key)].get(strike)
        if existing is None:
            grouped[(gk, team_key)][strike] = (m, team_hint)
        else:
            prev_q = scanner._extract_quotes(existing[0])
            prev_y = _valid_ask(prev_q.get("yes_ask"))
            if y_ask is not None and (prev_y is None or y_ask < prev_y):
                grouped[(gk, team_key)][strike] = (m, team_hint)

    opps: list[PairOpportunity] = []
    for (gk, _team_key), by_strike in grouped.items():
        if len(by_strike) < 2:
            continue
        sorted_items = sorted(by_strike.items(), key=lambda kv: abs(kv[0]))
        ladder_yes_probs: dict[float, float] = {}
        for sk, (sm, _sh) in sorted_items:
            sq = scanner._extract_quotes(sm)
            ya = _valid_ask(sq.get("yes_ask"))
            yb = sq.get("yes_bid")
            if ya is not None and yb is not None:
                ladder_yes_probs[sk] = round(0.5 * (ya + float(yb)), 4)
            elif ya is not None:
                ladder_yes_probs[sk] = ya

        for idx in range(len(sorted_items) - 1):
            s1, (m1, hint1) = sorted_items[idx]
            s2, (m2, _hint2) = sorted_items[idx + 1]
            if abs((abs(s2) - abs(s1)) - 1.0) > 1e-6:
                continue
            t1 = str(m1["ticker"])
            t2 = str(m2["ticker"])
            if t1 == t2:
                continue

            q1 = scanner._extract_quotes(m1)
            q2 = scanner._extract_quotes(m2)
            leg1_ask = _valid_ask(q1.get("yes_ask"))
            leg2_ask = _valid_ask(q2.get("no_ask"))
            if leg1_ask is None or leg2_ask is None:
                continue

            exact_margin = int(round(abs(s1) + 0.5))
            p_center = 0.5 * (leg1_ask + (1.0 - leg2_ask))
            base_prior = _base_spread_margin_prior(sport_label, exact_margin)
            prior = _scaled_margin_prior(base_prior, p_center)

            team_display = _clean_spread_team_label(hint1, t1)
            matchup = matchups.get(gk) or _clean_matchup_title(
                str(m1.get("title") or m2.get("title") or ""), team_display
            )
            commence_time = _extract_commence_time(m1)

            if sport_label == "NFL" and exact_margin in NFL_KEY_NUMBERS:
                middle_label = (
                    f"{team_display} wins by exactly {exact_margin} "
                    f"({NFL_KEY_NOTES[exact_margin]} · Historical Margin Prior)"
                )
            elif sport_label in ("NBA", "NCAAB") and exact_margin in NBA_KEY_MARGINS:
                middle_label = (
                    f"{team_display} wins by exactly {exact_margin} "
                    f"({sport_label} key margin · Historical Margin Prior)"
                )
            else:
                middle_label = (
                    f"{team_display} wins by exactly {exact_margin} "
                    f"(Historical Margin Prior)"
                )

            opps.append(
                _build_pair_opportunity(
                    pair_type="spread_ladder_middle",
                    sport_label=sport_label,
                    matchup=matchup,
                    commence_time=commence_time,
                    leg1_ticker=t1,
                    leg1_side="YES",
                    leg1_label=f"{team_display} {s1:+.1f}",
                    leg1_ask=leg1_ask,
                    leg1_fractional=bool(m1.get("fractional_trading_enabled", False)),
                    leg2_ticker=t2,
                    leg2_side="NO",
                    leg2_label=f"{team_display} {s2:+.1f}",
                    leg2_ask=leg2_ask,
                    leg2_fractional=bool(m2.get("fractional_trading_enabled", False)),
                    middle_label=middle_label,
                    middle_prior_prob=prior,
                    allow_fractional=eff_frac,
                    subcent_fees=eff_subcent,
                    leg1_liq=_extract_market_liquidity(m1, q1, "YES"),
                    leg2_liq=_extract_market_liquidity(m2, q2, "NO"),
                    leg1_strike=s1,
                    leg2_strike=s2,
                    window_width=1,
                    ladder_yes_probs=ladder_yes_probs,
                )
            )

    return opps


def detect_spread_condors(
    spread_markets: list[dict[str, Any]],
    *,
    sport_key: str,
    sport_label: str,
    matchup_by_game: dict[str, str] | None = None,
    allow_fractional: bool | None = None,
    subcent_fees: bool | None = None,
) -> list[PairOpportunity]:
    """Detect 2-point Long Condor windows (-X.5 YES + -(X+2).5 NO -> wins by X+1 or X+2)."""
    eff_frac, eff_subcent = _effective_flags(allow_fractional, subcent_fees)
    matchups = matchup_by_game or {}

    grouped: dict[tuple[str, str], dict[float, tuple[dict[str, Any], str]]] = defaultdict(dict)
    for m in spread_markets:
        ticker = str(m.get("ticker") or "")
        if not ticker:
            continue
        parsed = scanner._parse_kalshi_spread(m)
        if not parsed:
            continue
        team_hint, strike = parsed
        if strike >= 0.0 or not scanner._is_half_point(strike):
            continue

        gk = _extract_game_key(m)
        team_key = _extract_suffix_alpha(ticker) or scanner.normalize(team_hint)
        if not gk or not team_key:
            continue

        q = scanner._extract_quotes(m)
        if _valid_ask(q.get("yes_ask")) is None and _valid_ask(q.get("no_ask")) is None:
            continue
        grouped[(gk, team_key)].setdefault(strike, (m, team_hint))

    opps: list[PairOpportunity] = []
    for (gk, _team_key), by_strike in grouped.items():
        if len(by_strike) < 2:
            continue
        sorted_items = sorted(by_strike.items(), key=lambda kv: abs(kv[0]))
        ladder_yes_probs: dict[float, float] = {}
        for sk, (sm, _sh) in sorted_items:
            sq = scanner._extract_quotes(sm)
            ya = _valid_ask(sq.get("yes_ask"))
            yb = sq.get("yes_bid")
            if ya is not None and yb is not None:
                ladder_yes_probs[sk] = round(0.5 * (ya + float(yb)), 4)
            elif ya is not None:
                ladder_yes_probs[sk] = ya

        for s1, (m1, hint1) in sorted_items:
            s2 = s1 - 2.0
            if s2 not in by_strike:
                continue
            m2, _hint2 = by_strike[s2]
            t1 = str(m1["ticker"])
            t2 = str(m2["ticker"])
            if t1 == t2:
                continue

            q1 = scanner._extract_quotes(m1)
            q2 = scanner._extract_quotes(m2)
            leg1_ask = _valid_ask(q1.get("yes_ask"))
            leg2_ask = _valid_ask(q2.get("no_ask"))
            if leg1_ask is None or leg2_ask is None:
                continue

            low_m = int(round(abs(s1) + 0.5))
            high_m = low_m + 1
            p_center = 0.5 * (leg1_ask + (1.0 - leg2_ask))
            base_prior = _base_spread_margin_prior(sport_label, low_m) + _base_spread_margin_prior(
                sport_label, high_m
            )
            prior = _scaled_margin_prior(base_prior, p_center)

            team_display = _clean_spread_team_label(hint1, t1)
            matchup = matchups.get(gk) or _clean_matchup_title(
                str(m1.get("title") or m2.get("title") or ""), team_display
            )
            commence_time = _extract_commence_time(m1)
            has_key = (
                sport_label == "NFL" and (low_m in NFL_KEY_NUMBERS or high_m in NFL_KEY_NUMBERS)
            )
            note = "NFL key # window · Historical Margin Prior" if has_key else "2-pt Condor · Historical Margin Prior"
            middle_label = f"{team_display} wins by {low_m}–{high_m} ({note})"

            opps.append(
                _build_pair_opportunity(
                    pair_type="spread_condor",
                    sport_label=sport_label,
                    matchup=matchup,
                    commence_time=commence_time,
                    leg1_ticker=t1,
                    leg1_side="YES",
                    leg1_label=f"{team_display} {s1:+.1f}",
                    leg1_ask=leg1_ask,
                    leg1_fractional=bool(m1.get("fractional_trading_enabled", False)),
                    leg2_ticker=t2,
                    leg2_side="NO",
                    leg2_label=f"{team_display} {s2:+.1f}",
                    leg2_ask=leg2_ask,
                    leg2_fractional=bool(m2.get("fractional_trading_enabled", False)),
                    middle_label=middle_label,
                    middle_prior_prob=prior,
                    allow_fractional=eff_frac,
                    subcent_fees=eff_subcent,
                    leg1_liq=_extract_market_liquidity(m1, q1, "YES"),
                    leg2_liq=_extract_market_liquidity(m2, q2, "NO"),
                    leg1_strike=s1,
                    leg2_strike=s2,
                    window_width=2,
                    ladder_yes_probs=ladder_yes_probs,
                )
            )

    return opps


def scan_kalshi_pairs(
    sports: list[str] | None = None,
    *,
    min_ev: float = 0.0,
    allow_fractional: bool | None = None,
    subcent_fees: bool | None = None,
    client: httpx.Client | None = None,
) -> PairScanReport:
    """Scan open Kalshi ML & Spread markets for 0-credit arbs, inversions, and middles."""
    eff_frac, eff_subcent = _effective_flags(allow_fractional, subcent_fees)
    target_sports = sports or list(scanner.SPORT_SERIES_MAP.keys())
    report = PairScanReport()
    now_utc = datetime.now(UTC)
    by_key: dict[str, PairOpportunity] = {}

    def _run_with_client(http_client: httpx.Client) -> None:
        for sport_key in target_sports:
            series_by_type = scanner.SPORT_SERIES_MAP.get(sport_key)
            if not series_by_type:
                report.skipped_sports[sport_key] = "unsupported sport"
                continue

            ml_series = series_by_type.get("ML", "")
            sp_series = series_by_type.get("SPREAD", "")
            raw_ml = scanner.fetch_kalshi_markets(http_client, ml_series) if ml_series else []
            raw_sp = scanner.fetch_kalshi_markets(http_client, sp_series) if sp_series else []

            ml_markets = [m for m in raw_ml if _is_market_open_and_future(m, now_utc)]
            sp_markets = [m for m in raw_sp if _is_market_open_and_future(m, now_utc)]
            report.markets_inspected += len(ml_markets) + len(sp_markets)
            report.scanned_sports.append(sport_key)

            sport_label = sport_key.split("_")[-1].upper()
            matchup_by_game = _build_matchup_by_game(ml_markets)

            candidates: list[PairOpportunity] = []
            candidates.extend(
                detect_ml_parity(
                    ml_markets,
                    sport_key=sport_key,
                    sport_label=sport_label,
                    allow_fractional=eff_frac,
                    subcent_fees=eff_subcent,
                )
            )
            candidates.extend(
                detect_ml_spread_middles(
                    ml_markets,
                    sp_markets,
                    sport_key=sport_key,
                    sport_label=sport_label,
                    matchup_by_game=matchup_by_game,
                    allow_fractional=eff_frac,
                    subcent_fees=eff_subcent,
                )
            )
            candidates.extend(
                detect_spread_ladder_middles(
                    sp_markets,
                    sport_key=sport_key,
                    sport_label=sport_label,
                    matchup_by_game=matchup_by_game,
                    allow_fractional=eff_frac,
                    subcent_fees=eff_subcent,
                )
            )
            candidates.extend(
                detect_spread_condors(
                    sp_markets,
                    sport_key=sport_key,
                    sport_label=sport_label,
                    matchup_by_game=matchup_by_game,
                    allow_fractional=eff_frac,
                    subcent_fees=eff_subcent,
                )
            )

            for opp in candidates:
                keep = (
                    opp.is_strict_taker_arb
                    or opp.is_strict_maker_arb
                    or opp.maker_middle_ev >= min_ev
                    or opp.taker_middle_ev >= min_ev
                    or bool(opp.mirror_note)
                )
                if keep:
                    by_key[opp.pair_key] = opp

    if client is not None:
        _run_with_client(client)
    else:
        with httpx.Client(timeout=15.0) as owned_client:
            _run_with_client(owned_client)

    opps = list(by_key.values())
    opps.sort(
        key=lambda p: (
            -int(p.is_strict_taker_arb),
            -int(p.is_strict_maker_arb),
            -p.maker_middle_ev,
            p.commence_time,
            p.pair_key,
        )
    )
    report.opportunities = opps
    return report
