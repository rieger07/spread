"""Options-style strategy classification, sports-native digital Greeks, and position/history grouping."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from spread import scanner

# Sport-specific standard deviations of final scoring margin (points/goals)
# used as fallback when adjacent Kalshi spread ladder strikes are unavailable.
SPORT_MARGIN_SIGMA: dict[str, float] = {
    "NFL": 13.5,
    "NBA": 12.0,
    "NCAAB": 11.0,
    "NHL": 2.3,
}

STRATEGY_TYPE_BADGES: dict[str, str] = {
    "long_pin": "Long Pin / Butterfly",
    "long_condor": "Long Condor",
    "box_arb": "Box / Arb",
    "standalone_digital": "Standalone Digital",
}

PAIR_TYPE_TO_STRATEGY_TYPE: dict[str, str] = {
    "ml_parity": "box_arb",
    "ml_spread_middle": "long_pin",
    "spread_ladder_middle": "long_pin",
    "spread_condor": "long_condor",
}

SERIES_PREFIX_TO_SPORT: dict[str, str] = {
    "KXNFL": "NFL",
    "KXNBA": "NBA",
    "KXNCAAM": "NCAAB",
    "KXNCAAB": "NCAAB",
    "KXNHL": "NHL",
}

_NORMAL_INV_SQRT_2PI = 1.0 / math.sqrt(2.0 * math.pi)


def _norm_pdf(z: float) -> float:
    return _NORMAL_INV_SQRT_2PI * math.exp(-0.5 * z * z)


def _norm_ppf(p: float) -> float:
    """Acklam-style rational approximation for standard normal inverse CDF."""
    p = max(1e-4, min(1.0 - 1e-4, float(p)))
    # Coefficients for rational approximation
    a = (
        -3.969683028665376e01,
        2.209460984245205e02,
        -2.759285104469687e02,
        1.383577518672690e02,
        -3.066479806614716e01,
        2.506628277459239e00,
    )
    b = (
        -5.447609879822406e01,
        1.615858368580409e02,
        -1.556989798598866e02,
        6.680131188771972e01,
        -1.328068155288572e01,
    )
    c = (
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e00,
        -2.549732539343734e00,
        4.374664141464968e00,
        2.938163982698783e00,
    )
    d = (
        7.784695709041462e-03,
        3.224671290700398e-01,
        2.445134137142996e00,
        3.754408661907416e00,
    )
    p_low = 0.02425
    p_high = 1.0 - p_low
    if p < p_low:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )
    if p <= p_high:
        q = p - 0.5
        r = q * q
        return (
            (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5])
            * q
            / (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)
        )
    q = math.sqrt(-2.0 * math.log(1.0 - p))
    return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
        (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
    )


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


def _format_qty(val: Decimal) -> str:
    q = val.quantize(Decimal("0.01"))
    s = f"{q:f}".rstrip("0").rstrip(".")
    return s or "0"


def format_compact_number(val: float | int | None) -> str:
    """Format volume / OI compactly (e.g., 1.2k, 450, 0)."""
    if val is None:
        return "—"
    v = float(val)
    if v <= 0:
        return "0"
    if v >= 1_000_000:
        return f"{v / 1_000_000:.1f}M"
    if v >= 1_000:
        return f"{v / 1_000:.1f}k"
    return f"{int(round(v))}"


def format_lockup_hours(hours: float | None) -> str:
    if hours is None or hours <= 0:
        return "Live/Soon"
    if hours >= 48.0:
        return f"{hours / 24.0:.1f}d"
    if hours >= 1.0:
        return f"{hours:.0f}h"
    return f"{max(1, int(round(hours * 60.0)))}m"


def parse_ticker_structure(
    ticker: str,
    *,
    label: str = "",
    matchup: str = "",
    sport_hint: str = "",
) -> dict[str, Any]:
    """Parse Kalshi sports ticker + label into game_key, sport, market_type, team_code, strike."""
    upper = str(ticker or "").strip().upper()
    parts = upper.split("-")
    series = parts[0] if parts else ""

    sport = str(sport_hint or "").strip().upper()
    if not sport:
        for pref, sp in SERIES_PREFIX_TO_SPORT.items():
            if series.startswith(pref):
                sport = sp
                break

    if "SPREAD" in series:
        market_type = "SPREAD"
    elif "GAME" in series:
        market_type = "ML"
    elif "TOTAL" in series:
        market_type = "TOTAL"
    else:
        market_type = "OTHER"

    t_date = scanner.extract_ticker_date(upper)
    matchup_code, suffix = scanner.extract_ticker_matchup_code(upper)
    if t_date and matchup_code:
        game_key = f"{t_date}{matchup_code}"
    elif len(parts) >= 2:
        game_key = parts[1]
    else:
        game_key = upper

    tail = suffix or (parts[-1] if len(parts) >= 3 else "")
    alpha_m = re.match(r"^([A-Z]+)", tail)
    team_code = alpha_m.group(1) if alpha_m else tail

    strike: float | None = None
    team_display = ""
    if market_type == "SPREAD":
        # Try parsing from human-readable label first (e.g. "Chicago wins by over 6.5 points" or "CHI -6.5")
        if label:
            over_m = re.search(
                r"^(.*?)\s+wins\s+by\s+over\s+(\d+(?:\.\d+)?)\s+(?:points?|goals?)",
                label.strip(),
                flags=re.IGNORECASE,
            )
            if over_m:
                team_display = over_m.group(1).strip()
                strike = -float(over_m.group(2))
            else:
                signed_m = re.search(r"^(.*?)\s+([+-]\d+(?:\.\d+)?)\b", label.strip())
                if signed_m:
                    team_display = signed_m.group(1).strip()
                    strike = float(signed_m.group(2))
        if strike is None and tail:
            # Kalshi spread ticker suffix e.g. CHI7 -> wins by over 6.5 -> strike -6.5
            num_m = re.search(r"([A-Z]+)(\d+(?:\.\d+)?)$", tail)
            if num_m:
                raw_n = float(num_m.group(2))
                if raw_n.is_integer() and raw_n >= 1.0:
                    strike = -(raw_n - 0.5)
                else:
                    strike = -raw_n
    elif market_type == "ML":
        if label:
            team_display = re.sub(r"\s+ML$", "", label.strip(), flags=re.IGNORECASE).strip()

    if not team_display:
        team_display = team_code or upper

    return {
        "ticker": upper,
        "series": series,
        "sport": sport,
        "market_type": market_type,
        "game_key": game_key,
        "team_code": team_code,
        "team_display": team_display,
        "strike": strike,
        "matchup": matchup,
    }


def _single_leg_delta_per_point(
    prob_yes: float,
    sport: str,
    *,
    strike: float | None = None,
    ladder_yes_probs: dict[float, float] | None = None,
) -> float:
    """Estimate dP(YES)/d(margin_mean) per 1-point shift in consensus spread.

    Uses adjacent Kalshi spread ladder strikes when available, otherwise falls
    back to the sport-specific Normal margin density at the implied z-score.
    """
    p = max(0.01, min(0.99, float(prob_yes)))
    if strike is not None and ladder_yes_probs and len(ladder_yes_probs) >= 2:
        # Adjacent strikes around `strike` (e.g. -4.5 and -6.5 around -5.5)
        lower_strike = strike + 1.0  # looser handicap (higher prob)
        higher_strike = strike - 1.0  # tighter handicap (lower prob)
        p_lo = ladder_yes_probs.get(lower_strike)
        p_hi = ladder_yes_probs.get(higher_strike)
        if p_lo is not None and p_hi is not None:
            return max(0.0, (p_lo - p_hi) / 2.0)
        if p_lo is not None:
            return max(0.0, p_lo - p)
        if p_hi is not None:
            return max(0.0, p - p_hi)

    sigma = SPORT_MARGIN_SIGMA.get(sport.upper(), 12.0)
    z = _norm_ppf(p)
    return max(0.0, _norm_pdf(z) / sigma)


def compute_strategy_greeks(
    *,
    strategy_type: str,
    sport: str,
    commence_time: str | None,
    leg1_yes_prob: float,
    leg1_side: str,
    leg1_strike: float | None = None,
    leg1_volume: float = 0.0,
    leg1_volume_24h: float = 0.0,
    leg1_open_interest: float = 0.0,
    leg1_spread_cents: float | None = None,
    leg2_yes_prob: float | None = None,
    leg2_side: str | None = None,
    leg2_strike: float | None = None,
    leg2_volume: float | None = None,
    leg2_volume_24h: float | None = None,
    leg2_open_interest: float | None = None,
    leg2_spread_cents: float | None = None,
    net_risk_per_ct: float = 0.0,
    gross_cost_per_ct: float = 0.0,
    max_profit_per_ct: float = 0.0,
    expected_ev_per_ct: float = 0.0,
    prior_prob: float = 0.0,
    window_width: int = 1,
    ladder_yes_probs: dict[float, float] | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Compute liquidity metrics and sports-native digital Greeks (Delta, Gamma, Theta/Lockup)."""
    now = now_utc or datetime.now(UTC)
    dt_start = _parse_iso_utc(commence_time)
    lockup_hours = (
        max(0.0, (dt_start - now).total_seconds() / 3600.0) if dt_start is not None else 0.0
    )

    # Liquidity metrics
    v1 = max(0.0, float(leg1_volume or 0.0))
    v2 = max(0.0, float(leg2_volume or 0.0)) if leg2_volume is not None else None
    v24_1 = max(0.0, float(leg1_volume_24h or 0.0))
    v24_2 = max(0.0, float(leg2_volume_24h or 0.0)) if leg2_volume_24h is not None else None
    oi1 = max(0.0, float(leg1_open_interest or 0.0))
    oi2 = max(0.0, float(leg2_open_interest or 0.0)) if leg2_open_interest is not None else None

    min_volume = min(v1, v2) if v2 is not None else v1
    total_volume = v1 + (v2 or 0.0)
    min_volume_24h = min(v24_1, v24_2) if v24_2 is not None else v24_1
    min_open_interest = min(oi1, oi2) if oi2 is not None else oi1

    spreads = [s for s in (leg1_spread_cents, leg2_spread_cents) if s is not None and s >= 0]
    max_spread_cents = max(spreads) if spreads else 0.0
    total_spread_cents = sum(spreads) if spreads else 0.0

    # Delta: sensitivity (in cents per +1 point move in team margin)
    s1_sign = 1.0 if str(leg1_side).upper() == "YES" else -1.0
    d1 = s1_sign * _single_leg_delta_per_point(
        leg1_yes_prob, sport, strike=leg1_strike, ladder_yes_probs=ladder_yes_probs
    )

    if strategy_type == "box_arb":
        # Mutually exclusive outcomes -> market neutral
        delta_prob = 0.0
        gamma_cents = 0.0
    elif leg2_yes_prob is not None and leg2_side is not None:
        s2_sign = 1.0 if str(leg2_side).upper() == "YES" else -1.0
        d2 = s2_sign * _single_leg_delta_per_point(
            leg2_yes_prob, sport, strike=leg2_strike, ladder_yes_probs=ladder_yes_probs
        )
        delta_prob = d1 + d2
        # Gamma: pin convexity (cents of peak probability mass per point of window width)
        width = max(1, int(window_width))
        if prior_prob > 0.0:
            gamma_cents = (prior_prob * 100.0) / width
        else:
            gamma_cents = abs(abs(d1) + abs(d2)) * 50.0 / width
    else:
        delta_prob = d1
        sigma = SPORT_MARGIN_SIGMA.get(sport.upper(), 12.0)
        z = _norm_ppf(leg1_yes_prob)
        gamma_cents = (-z / (sigma * sigma)) * _norm_pdf(z) * 100.0 * s1_sign

    delta_cents = round(delta_prob * 100.0, 2)
    gamma_val = round(gamma_cents, 2)

    # Annualized ROC on locked gross capital
    annualized_roc: float | None = None
    if gross_cost_per_ct > 0.0 and lockup_hours >= 1.0:
        per_turn_roc = expected_ev_per_ct / gross_cost_per_ct
        turns_per_year = 8760.0 / max(lockup_hours, 2.0)
        raw_ann = per_turn_roc * turns_per_year * 100.0
        annualized_roc = round(max(-999.0, min(9999.0, raw_ann)), 1)

    # Reward-to-Risk ratio
    rr_ratio: float | None
    if strategy_type == "box_arb" or net_risk_per_ct <= 0.0:
        rr_ratio = None
        rr_display = "ARB" if max_profit_per_ct > 0 else "—"
    else:
        rr_ratio = round(max_profit_per_ct / net_risk_per_ct, 1)
        rr_display = f"{rr_ratio:.1f}:1" if rr_ratio < 100 else f"{rr_ratio:.0f}:1"

    return {
        "min_volume": round(min_volume, 1),
        "total_volume": round(total_volume, 1),
        "min_volume_24h": round(min_volume_24h, 1),
        "min_open_interest": round(min_open_interest, 1),
        "max_spread_cents": round(max_spread_cents, 1),
        "total_spread_cents": round(total_spread_cents, 1),
        "delta": delta_cents,
        "gamma": gamma_val,
        "lockup_hours": round(lockup_hours, 1),
        "lockup_display": format_lockup_hours(lockup_hours),
        "annualized_roc": annualized_roc,
        "annualized_roc_display": (
            f"{annualized_roc:+.0f}% ann" if annualized_roc is not None else "—"
        ),
        "rr_ratio": rr_ratio,
        "rr_display": rr_display,
        "is_delta_neutral": abs(delta_cents) <= 0.75,
    }


def _can_pair_legs(
    meta1: dict[str, Any],
    side1: str,
    meta2: dict[str, Any],
    side2: str,
) -> dict[str, Any] | None:
    """Check if two parsed legs form a recognized 2-leg binary options strategy."""
    if meta1["ticker"] == meta2["ticker"]:
        return None
    if not meta1["game_key"] or meta1["game_key"] != meta2["game_key"]:
        return None

    m1, m2 = meta1["market_type"], meta2["market_type"]
    s1, s2 = side1.upper(), side2.upper()
    same_team = bool(meta1["team_code"] and meta1["team_code"] == meta2["team_code"])

    # 1. Spread + Spread on same team: YES on looser (-X.5), NO on tighter (-Y.5)
    if m1 == "SPREAD" and m2 == "SPREAD" and same_team:
        k1, k2 = meta1["strike"], meta2["strike"]
        if k1 is not None and k2 is not None and k1 < 0 and k2 < 0:
            # Order so leg_lo is the YES leg (smaller |strike|) and leg_hi is the NO leg (larger |strike|)
            if s1 == "YES" and s2 == "NO" and abs(k2) > abs(k1):
                lo_meta = meta1
                lo_k, hi_k = k1, k2
                swapped = False
            elif s2 == "YES" and s1 == "NO" and abs(k1) > abs(k2):
                lo_meta = meta2
                lo_k, hi_k = k2, k1
                swapped = True
            else:
                return None

            width = abs(hi_k) - abs(lo_k)
            if abs(width - 1.0) <= 1e-6:
                exact_m = int(round(abs(lo_k) + 0.5))
                return {
                    "strategy_type": "long_pin",
                    "target_label": f"{lo_meta['team_display']} wins by exactly {exact_m}",
                    "exact_margins": [exact_m],
                    "window_width": 1,
                    "swapped": swapped,
                }
            if 1.5 <= width <= 4.0 + 1e-6:
                low_m = int(round(abs(lo_k) + 0.5))
                high_m = int(round(abs(hi_k) - 0.5))
                margins = list(range(low_m, high_m + 1))
                return {
                    "strategy_type": "long_condor",
                    "target_label": f"{lo_meta['team_display']} wins by {low_m}–{high_m}",
                    "exact_margins": margins,
                    "window_width": len(margins),
                    "swapped": swapped,
                }

    # 2. ML YES + Spread NO on same team
    if {m1, m2} == {"ML", "SPREAD"} and same_team:
        if m1 == "ML" and s1 == "YES" and m2 == "SPREAD" and s2 == "NO":
            ml_meta, sp_meta = meta1, meta2
            swapped = False
        elif m2 == "ML" and s2 == "YES" and m1 == "SPREAD" and s1 == "NO":
            ml_meta, sp_meta = meta2, meta1
            swapped = True
        else:
            return None

        sp_k = sp_meta["strike"]
        if sp_k is not None and sp_k < 0:
            if abs(sp_k - (-1.5)) <= 1e-6:
                return {
                    "strategy_type": "long_pin",
                    "target_label": f"{ml_meta['team_display']} wins by exactly 1",
                    "exact_margins": [1],
                    "window_width": 1,
                    "swapped": swapped,
                }
            if 2.0 <= abs(sp_k) <= 4.5:
                high_m = int(round(abs(sp_k) - 0.5))
                margins = list(range(1, high_m + 1))
                return {
                    "strategy_type": "long_condor",
                    "target_label": f"{ml_meta['team_display']} wins by 1–{high_m}",
                    "exact_margins": margins,
                    "window_width": len(margins),
                    "swapped": swapped,
                }

    # 3. ML Parity (Box / Arb): distinct teams on same game, YES+YES or NO+NO
    if m1 == "ML" and m2 == "ML" and not same_team and s1 == s2:
        return {
            "strategy_type": "box_arb",
            "target_label": f"ML Parity ({s1}+{s2} guaranteed $1.00 payout)",
            "exact_margins": [],
            "window_width": 0,
            "swapped": False,
        }

    return None


def _estimate_window_prior(sport: str, exact_margins: list[int], p_center: float) -> float:
    """Sum sport-specific historical margin priors across the target integer window."""
    if not exact_margins:
        return 0.0
    from spread.pairs import _base_spread_margin_prior, _scaled_margin_prior

    sp = sport.upper() or "NFL"
    raw_sum = sum(_base_spread_margin_prior(sp, m) for m in exact_margins)
    return _scaled_margin_prior(raw_sum, p_center)


def _leg_spread_cents(pos: dict[str, Any]) -> float | None:
    bid = pos.get("bid_dollars")
    ask = pos.get("ask_dollars")
    if bid is not None and ask is not None:
        return max(0.0, round((float(ask) - float(bid)) * 100.0, 1))
    return None


def _leg_yes_prob(pos: dict[str, Any]) -> float:
    bid = pos.get("bid_dollars")
    ask = pos.get("ask_dollars")
    if bid is not None and ask is not None:
        return max(0.01, min(0.99, 0.5 * (float(bid) + float(ask))))
    if ask is not None:
        return max(0.01, min(0.99, float(ask)))
    if bid is not None:
        return max(0.01, min(0.99, float(bid)))
    avg = float(pos.get("avg_price") or 0.5)
    side = str(pos.get("side") or "YES").upper()
    return max(0.01, min(0.99, avg if side == "YES" else 1.0 - avg))


def group_positions_into_strategies(
    positions: list[dict[str, Any]],
    *,
    resting_orders: list[dict[str, Any]] | None = None,
    now_utc: datetime | None = None,
) -> list[dict[str, Any]]:
    """Group flat active positions into hybrid options strategies with residuals & Greeks."""
    if not positions:
        return []

    now = now_utc or datetime.now(UTC)

    # Track remaining unmatched quantity per position index
    remaining: list[Decimal] = [
        Decimal(str(p.get("contracts") or "0")).quantize(Decimal("0.01"))
        for p in positions
    ]
    parsed: list[dict[str, Any]] = [
        parse_ticker_structure(
            str(p.get("ticker") or ""),
            label=str(p.get("market_label") or ""),
            matchup=str(p.get("matchup") or ""),
            sport_hint=str(p.get("sport") or ""),
        )
        for p in positions
    ]

    strategies: list[dict[str, Any]] = []
    used_pairs: set[tuple[int, int]] = set()

    def _emit_paired_strategy(i: int, j: int, match_info: dict[str, Any]) -> None:
        nonlocal strategies
        if remaining[i] <= Decimal("0") or remaining[j] <= Decimal("0"):
            return
        idx1, idx2 = (j, i) if match_info.get("swapped") else (i, j)
        p1, p2 = positions[idx1], positions[idx2]
        m1, m2 = parsed[idx1], parsed[idx2]

        matched_qty = min(remaining[idx1], remaining[idx2]).quantize(Decimal("0.01"))
        if matched_qty <= Decimal("0"):
            return
        remaining[idx1] = (remaining[idx1] - matched_qty).quantize(Decimal("0.01"))
        remaining[idx2] = (remaining[idx2] - matched_qty).quantize(Decimal("0.01"))

        avg1 = Decimal(str(p1.get("avg_price") or "0.00"))
        avg2 = Decimal(str(p2.get("avg_price") or "0.00"))
        gross_cost_per_ct = (avg1 + avg2).quantize(Decimal("0.01"))
        gross_cost = (gross_cost_per_ct * matched_qty).quantize(Decimal("0.01"))

        stype = str(match_info["strategy_type"])
        floor_per_ct = Decimal("1.00")
        max_payout_per_ct = Decimal("1.00") if stype == "box_arb" else Decimal("2.00")
        floor_payout = (floor_per_ct * matched_qty).quantize(Decimal("0.01"))
        max_payout = (max_payout_per_ct * matched_qty).quantize(Decimal("0.01"))

        net_risk_per_ct = (gross_cost_per_ct - floor_per_ct).quantize(Decimal("0.01"))
        net_risk = (gross_cost - floor_payout).quantize(Decimal("0.01"))
        max_profit_per_ct = (max_payout_per_ct - gross_cost_per_ct).quantize(Decimal("0.01"))
        max_profit = (max_payout - gross_cost).quantize(Decimal("0.01"))

        # Proportional live value & P&L for the matched slice
        q1_tot = Decimal(str(p1.get("contracts") or "1"))
        q2_tot = Decimal(str(p2.get("contracts") or "1"))
        r1 = matched_qty / q1_tot if q1_tot > 0 else Decimal("1")
        r2 = matched_qty / q2_tot if q2_tot > 0 else Decimal("1")
        val1 = Decimal(str(p1.get("value") or "0")) * r1
        val2 = Decimal(str(p2.get("value") or "0")) * r2
        pnl1 = Decimal(str(p1.get("pnl") or "0")) * r1
        pnl2 = Decimal(str(p2.get("pnl") or "0")) * r2
        comb_val = (val1 + val2).quantize(Decimal("0.01"))
        comb_pnl = (pnl1 + pnl2).quantize(Decimal("0.01"))

        sport = m1["sport"] or m2["sport"] or ""
        p_center = 0.5 * (_leg_yes_prob(p1) + _leg_yes_prob(p2))
        prior_prob = _estimate_window_prior(sport, match_info.get("exact_margins", []), p_center)
        implied_prob_pct = (
            round(max(0.0, float(net_risk_per_ct)) * 100.0, 1)
            if stype != "box_arb"
            else 0.0
        )
        expected_ev_per_ct = float(floor_per_ct - gross_cost_per_ct) + prior_prob

        commence = str(p1.get("commence_time") or p2.get("commence_time") or "")
        greeks = compute_strategy_greeks(
            strategy_type=stype,
            sport=sport,
            commence_time=commence,
            leg1_yes_prob=_leg_yes_prob(p1),
            leg1_side=str(p1.get("side") or "YES"),
            leg1_strike=m1["strike"],
            leg1_volume=float(p1.get("volume") or 0.0),
            leg1_volume_24h=float(p1.get("volume_24h") or 0.0),
            leg1_open_interest=float(p1.get("open_interest") or 0.0),
            leg1_spread_cents=_leg_spread_cents(p1),
            leg2_yes_prob=_leg_yes_prob(p2),
            leg2_side=str(p2.get("side") or "NO"),
            leg2_strike=m2["strike"],
            leg2_volume=float(p2.get("volume") or 0.0),
            leg2_volume_24h=float(p2.get("volume_24h") or 0.0),
            leg2_open_interest=float(p2.get("open_interest") or 0.0),
            leg2_spread_cents=_leg_spread_cents(p2),
            net_risk_per_ct=float(net_risk_per_ct),
            gross_cost_per_ct=float(gross_cost_per_ct),
            max_profit_per_ct=float(max_profit_per_ct),
            expected_ev_per_ct=expected_ev_per_ct,
            prior_prob=prior_prob,
            window_width=max(1, int(match_info.get("window_width") or 1)),
            now_utc=now,
        )

        strat_key = f"{stype}:{p1['ticker']}:{p1['side']}:{p2['ticker']}:{p2['side']}"
        strategies.append(
            {
                "strategy_key": strat_key,
                "strategy_type": stype,
                "strategy_badge": STRATEGY_TYPE_BADGES.get(stype, "Strategy"),
                "is_multi_leg": True,
                "is_unhedged_residual": False,
                "pending_leg_note": "",
                "sport": sport,
                "matchup": str(p1.get("matchup") or p2.get("matchup") or ""),
                "commence_time": commence,
                "commence_display": str(
                    p1.get("commence_display") or p2.get("commence_display") or ""
                ),
                "live_score": p1.get("live_score") or p2.get("live_score"),
                "target_label": str(match_info["target_label"]),
                "matched_qty": _format_qty(matched_qty),
                "gross_cost": f"{gross_cost:.2f}",
                "gross_cost_per_ct": f"{gross_cost_per_ct:.2f}",
                "floor_payout": f"{floor_payout:.2f}",
                "net_risk": f"{net_risk:.2f}",
                "net_risk_cents_per_ct": round(float(net_risk_per_ct) * 100.0, 1),
                "is_locked_arb": net_risk_per_ct < Decimal("0.00"),
                "max_payout": f"{max_payout:.2f}",
                "max_profit": f"{max_profit:+.2f}",
                "max_profit_per_ct": f"{max_profit_per_ct:+.2f}",
                "value": f"{comb_val:.2f}",
                "pnl": f"{comb_pnl:+.2f}",
                "pnl_positive": comb_pnl >= Decimal("0.00"),
                "implied_prob_pct": implied_prob_pct,
                "prior_prob_pct": round(prior_prob * 100.0, 1) if prior_prob > 0 else None,
                "min_volume": greeks["min_volume"],
                "min_volume_display": format_compact_number(greeks["min_volume"]),
                "min_oi_display": format_compact_number(greeks["min_open_interest"]),
                "total_spread_cents": greeks["total_spread_cents"],
                "delta": greeks["delta"],
                "gamma": greeks["gamma"],
                "is_delta_neutral": greeks["is_delta_neutral"],
                "lockup_display": greeks["lockup_display"],
                "annualized_roc_display": greeks["annualized_roc_display"],
                "rr_display": greeks["rr_display"],
                "legs": [p1, p2],
            }
        )

    # Pass 1: Explicit strategy_group_id matches
    by_group: dict[str, list[int]] = defaultdict(list)
    for idx, p in enumerate(positions):
        gid = str(p.get("strategy_group_id") or "").strip()
        if gid:
            by_group[gid].append(idx)

    for _gid, idxs in by_group.items():
        if len(idxs) >= 2:
            i, j = idxs[0], idxs[1]
            info = _can_pair_legs(
                parsed[i],
                str(positions[i].get("side") or "YES"),
                parsed[j],
                str(positions[j].get("side") or "YES"),
            )
            if info is not None:
                used_pairs.add((min(i, j), max(i, j)))
                _emit_paired_strategy(i, j, info)

    # Pass 2: Auto-detect Pins, Condors, and Boxes among remaining positions
    # Prefer tighter pins (width=1) before wider condors
    candidate_pairs: list[tuple[int, int, int, dict[str, Any]]] = []
    n = len(positions)
    for i in range(n):
        if remaining[i] <= Decimal("0"):
            continue
        for j in range(i + 1, n):
            if remaining[j] <= Decimal("0"):
                continue
            if (i, j) in used_pairs:
                continue
            info = _can_pair_legs(
                parsed[i],
                str(positions[i].get("side") or "YES"),
                parsed[j],
                str(positions[j].get("side") or "YES"),
            )
            if info is not None:
                prio = 0 if info["strategy_type"] == "long_pin" else (
                    1 if info["strategy_type"] == "box_arb" else 2
                )
                candidate_pairs.append((prio, i, j, info))

    candidate_pairs.sort(key=lambda x: (x[0], x[1], x[2]))
    for _prio, i, j, info in candidate_pairs:
        if remaining[i] > Decimal("0") and remaining[j] > Decimal("0"):
            _emit_paired_strategy(i, j, info)

    # Pre-parse resting orders to annotate pending matching legs on standalone positions
    parsed_resting: list[tuple[dict[str, Any], dict[str, Any], str, Decimal]] = []
    for ro in resting_orders or []:
        r_ticker = str(ro.get("ticker") or ro.get("kalshi_ticker") or "")
        if not r_ticker:
            continue
        eff_side, eff_price = _normalize_resting_order_exposure(ro)
        parsed_resting.append(
            (
                ro,
                parse_ticker_structure(
                    r_ticker,
                    label=str(ro.get("market_label") or ""),
                    matchup=str(ro.get("matchup") or ""),
                ),
                eff_side,
                eff_price,
            )
        )

    # Pass 3: Remaining positions (standalone digitals or unhedged residuals)
    for idx, p in enumerate(positions):
        rem = remaining[idx]
        if rem <= Decimal("0"):
            continue
        tot = Decimal(str(p.get("contracts") or "0")).quantize(Decimal("0.01"))
        is_residual = rem < tot
        ratio = (rem / tot) if tot > Decimal("0") else Decimal("1")
        cost_dec = (Decimal(str(p.get("cost") or "0")) * ratio).quantize(Decimal("0.01"))
        val_dec = (Decimal(str(p.get("value") or "0")) * ratio).quantize(Decimal("0.01"))
        pnl_dec = (Decimal(str(p.get("pnl") or "0")) * ratio).quantize(Decimal("0.01"))
        avg_dec = Decimal(str(p.get("avg_price") or "0.00"))
        max_profit_per_ct = (Decimal("1.00") - avg_dec).quantize(Decimal("0.01"))
        max_profit = (max_profit_per_ct * rem).quantize(Decimal("0.01"))

        m = parsed[idx]
        pending_note = ""
        for ro, rm, ro_side, ro_price_dec in parsed_resting:
            pair_check = _can_pair_legs(m, str(p.get("side") or "YES"), rm, ro_side)
            if pair_check is not None:
                ro_qty = ro.get("remaining") or ro.get("contracts") or ""
                pending_note = (
                    f"Resting leg: {ro_qty}x {rm['team_display']} {ro_side} @ ${ro_price_dec:.2f} "
                    f"({STRATEGY_TYPE_BADGES.get(pair_check['strategy_type'], 'Pair')})"
                )
                break

        greeks = compute_strategy_greeks(
            strategy_type="standalone_digital",
            sport=m["sport"],
            commence_time=str(p.get("commence_time") or ""),
            leg1_yes_prob=_leg_yes_prob(p),
            leg1_side=str(p.get("side") or "YES"),
            leg1_strike=m["strike"],
            leg1_volume=float(p.get("volume") or 0.0),
            leg1_volume_24h=float(p.get("volume_24h") or 0.0),
            leg1_open_interest=float(p.get("open_interest") or 0.0),
            leg1_spread_cents=_leg_spread_cents(p),
            net_risk_per_ct=float(avg_dec),
            gross_cost_per_ct=float(avg_dec),
            max_profit_per_ct=float(max_profit_per_ct),
            expected_ev_per_ct=0.0,
            now_utc=now,
        )

        side_str = str(p.get("side") or "YES").upper()
        target_lbl = str(p.get("market_label") or p.get("ticker") or "")
        if side_str == "NO" and target_lbl:
            target_lbl = f"NO: {target_lbl}"

        strat_key = f"standalone:{p['ticker']}:{side_str}" + (":residual" if is_residual else "")
        strategies.append(
            {
                "strategy_key": strat_key,
                "strategy_type": "standalone_digital",
                "strategy_badge": (
                    "Unhedged Residual" if is_residual else STRATEGY_TYPE_BADGES["standalone_digital"]
                ),
                "is_multi_leg": False,
                "is_unhedged_residual": is_residual,
                "pending_leg_note": pending_note,
                "sport": m["sport"],
                "matchup": str(p.get("matchup") or ""),
                "commence_time": str(p.get("commence_time") or ""),
                "commence_display": str(p.get("commence_display") or ""),
                "live_score": p.get("live_score"),
                "target_label": target_lbl,
                "matched_qty": _format_qty(rem),
                "gross_cost": f"{cost_dec:.2f}",
                "gross_cost_per_ct": f"{avg_dec:.2f}",
                "floor_payout": "0.00",
                "net_risk": f"{cost_dec:.2f}",
                "net_risk_cents_per_ct": round(float(avg_dec) * 100.0, 1),
                "is_locked_arb": False,
                "max_payout": f"{rem:.2f}",
                "max_profit": f"{max_profit:+.2f}",
                "max_profit_per_ct": f"{max_profit_per_ct:+.2f}",
                "value": f"{val_dec:.2f}",
                "pnl": f"{pnl_dec:+.2f}",
                "pnl_positive": pnl_dec >= Decimal("0.00"),
                "implied_prob_pct": round(float(avg_dec) * 100.0, 1),
                "prior_prob_pct": None,
                "min_volume": greeks["min_volume"],
                "min_volume_display": format_compact_number(greeks["min_volume"]),
                "min_oi_display": format_compact_number(greeks["min_open_interest"]),
                "total_spread_cents": greeks["total_spread_cents"],
                "delta": greeks["delta"],
                "gamma": greeks["gamma"],
                "is_delta_neutral": greeks["is_delta_neutral"],
                "lockup_display": greeks["lockup_display"],
                "annualized_roc_display": greeks["annualized_roc_display"],
                "rr_display": greeks["rr_display"],
                "legs": [p],
            }
        )

    # Multi-leg strategies first, then standalone digitals
    strategies.sort(key=lambda s: (0 if s["is_multi_leg"] else 1, s["strategy_key"]))
    return strategies


def _normalize_resting_order_exposure(order: dict[str, Any]) -> tuple[str, Decimal]:
    """Normalize a resting order's economic opening exposure (SELL YES @ p == BUY NO @ 1-p)."""
    action = str(order.get("action") or order.get("order_action") or "BUY").strip().upper()
    side = str(order.get("outcome_side") or order.get("side") or "YES").strip().upper()
    raw_price = Decimal(str(order.get("price") or order.get("price_dollars") or "0.00")).quantize(
        Decimal("0.01")
    )
    if action == "SELL":
        eff_side = "NO" if side == "YES" else "YES"
        eff_price = (Decimal("1.00") - raw_price).quantize(Decimal("0.01"))
        return eff_side, eff_price
    return side, raw_price


def group_resting_orders_into_strategies(
    orders: list[dict[str, Any]],
    *,
    now_utc: datetime | None = None,
) -> list[dict[str, Any]]:
    """Group resting orders into options strategies (handling Kalshi SELL YES == BUY NO)."""
    if not orders:
        return []

    now = now_utc or datetime.now(UTC)
    remaining: list[Decimal] = [
        Decimal(str(o.get("contracts") or o.get("remaining") or "0")).quantize(Decimal("0.01"))
        for o in orders
    ]
    exposures: list[tuple[str, Decimal]] = [
        _normalize_resting_order_exposure(o) for o in orders
    ]
    parsed: list[dict[str, Any]] = [
        parse_ticker_structure(
            str(o.get("ticker") or ""),
            label=str(o.get("market_label") or ""),
            matchup=str(o.get("matchup") or ""),
            sport_hint=str(o.get("sport") or ""),
        )
        for o in orders
    ]

    strategies: list[dict[str, Any]] = []
    candidate_pairs: list[tuple[int, int, int, dict[str, Any]]] = []
    n = len(orders)
    for i in range(n):
        if remaining[i] <= Decimal("0"):
            continue
        for j in range(i + 1, n):
            if remaining[j] <= Decimal("0"):
                continue
            info = _can_pair_legs(
                parsed[i],
                exposures[i][0],
                parsed[j],
                exposures[j][0],
            )
            if info is not None:
                prio = 0 if info["strategy_type"] == "long_pin" else (
                    1 if info["strategy_type"] == "box_arb" else 2
                )
                candidate_pairs.append((prio, i, j, info))

    candidate_pairs.sort(key=lambda x: (x[0], x[1], x[2]))
    for _prio, i, j, info in candidate_pairs:
        if remaining[i] <= Decimal("0") or remaining[j] <= Decimal("0"):
            continue
        idx1, idx2 = (j, i) if info.get("swapped") else (i, j)
        o1, o2 = orders[idx1], orders[idx2]
        m1, m2 = parsed[idx1], parsed[idx2]
        s1, p1_dec = exposures[idx1]
        s2, p2_dec = exposures[idx2]

        matched_qty = min(remaining[idx1], remaining[idx2]).quantize(Decimal("0.01"))
        remaining[idx1] = (remaining[idx1] - matched_qty).quantize(Decimal("0.01"))
        remaining[idx2] = (remaining[idx2] - matched_qty).quantize(Decimal("0.01"))

        stype = str(info["strategy_type"])
        gross_cost_per_ct = (p1_dec + p2_dec).quantize(Decimal("0.01"))
        gross_cost = (gross_cost_per_ct * matched_qty).quantize(Decimal("0.01"))
        floor_per_ct = Decimal("1.00")
        max_payout_per_ct = Decimal("1.00") if stype == "box_arb" else Decimal("2.00")
        floor_payout = (floor_per_ct * matched_qty).quantize(Decimal("0.01"))
        max_payout = (max_payout_per_ct * matched_qty).quantize(Decimal("0.01"))
        net_risk_per_ct = (gross_cost_per_ct - floor_per_ct).quantize(Decimal("0.01"))
        net_risk = (gross_cost - floor_payout).quantize(Decimal("0.01"))
        max_profit_per_ct = (max_payout_per_ct - gross_cost_per_ct).quantize(Decimal("0.01"))
        max_profit = (max_payout - gross_cost).quantize(Decimal("0.01"))

        sport = m1["sport"] or m2["sport"] or ""
        p1_yes = float(p1_dec) if s1 == "YES" else (1.0 - float(p1_dec))
        p2_yes = float(p2_dec) if s2 == "YES" else (1.0 - float(p2_dec))
        p_center = 0.5 * (p1_yes + p2_yes)
        prior_prob = _estimate_window_prior(sport, info.get("exact_margins", []), p_center)
        implied_prob_pct = (
            round(max(0.0, float(net_risk_per_ct)) * 100.0, 1)
            if stype != "box_arb"
            else 0.0
        )
        expected_ev_per_ct = float(floor_per_ct - gross_cost_per_ct) + prior_prob
        commence = str(o1.get("commence_time") or o2.get("commence_time") or "")

        greeks = compute_strategy_greeks(
            strategy_type=stype,
            sport=sport,
            commence_time=commence,
            leg1_yes_prob=p1_yes,
            leg1_side=s1,
            leg1_strike=m1["strike"],
            leg1_volume=float(o1.get("volume") or 0.0),
            leg1_volume_24h=float(o1.get("volume_24h") or 0.0),
            leg1_open_interest=float(o1.get("open_interest") or 0.0),
            leg1_spread_cents=_leg_spread_cents(o1),
            leg2_yes_prob=p2_yes,
            leg2_side=s2,
            leg2_strike=m2["strike"],
            leg2_volume=float(o2.get("volume") or 0.0),
            leg2_volume_24h=float(o2.get("volume_24h") or 0.0),
            leg2_open_interest=float(o2.get("open_interest") or 0.0),
            leg2_spread_cents=_leg_spread_cents(o2),
            net_risk_per_ct=float(net_risk_per_ct),
            gross_cost_per_ct=float(gross_cost_per_ct),
            max_profit_per_ct=float(max_profit_per_ct),
            expected_ev_per_ct=expected_ev_per_ct,
            prior_prob=prior_prob,
            window_width=max(1, int(info.get("window_width") or 1)),
            now_utc=now,
        )

        # Annotate effective exposure on legs so SELL YES shows "(= BUY NO @ $0.60)" clearly
        leg1_view = {**o1, "eff_side": s1, "eff_price": f"{p1_dec:.2f}"}
        leg2_view = {**o2, "eff_side": s2, "eff_price": f"{p2_dec:.2f}"}
        strat_key = f"order:{stype}:{o1['id']}:{o2['id']}"
        strategies.append(
            {
                "strategy_key": strat_key,
                "strategy_type": stype,
                "strategy_badge": STRATEGY_TYPE_BADGES.get(stype, "Strategy"),
                "is_multi_leg": True,
                "sport": sport,
                "matchup": str(o1.get("matchup") or o2.get("matchup") or ""),
                "commence_time": commence,
                "commence_display": str(
                    o1.get("commence_display") or o2.get("commence_display") or ""
                ),
                "live_score": o1.get("live_score") or o2.get("live_score"),
                "target_label": str(info["target_label"]),
                "matched_qty": _format_qty(matched_qty),
                "gross_cost": f"{gross_cost:.2f}",
                "gross_cost_per_ct": f"{gross_cost_per_ct:.2f}",
                "floor_payout": f"{floor_payout:.2f}",
                "net_risk": f"{net_risk:.2f}",
                "net_risk_cents_per_ct": round(float(net_risk_per_ct) * 100.0, 1),
                "is_locked_arb": net_risk_per_ct < Decimal("0.00"),
                "max_profit": f"{max_profit:+.2f}",
                "max_profit_per_ct": f"{max_profit_per_ct:+.2f}",
                "implied_prob_pct": implied_prob_pct,
                "prior_prob_pct": round(prior_prob * 100.0, 1) if prior_prob > 0 else None,
                "min_volume_display": format_compact_number(greeks["min_volume"]),
                "min_oi_display": format_compact_number(greeks["min_open_interest"]),
                "total_spread_cents": greeks["total_spread_cents"],
                "delta": greeks["delta"],
                "gamma": greeks["gamma"],
                "is_delta_neutral": greeks["is_delta_neutral"],
                "lockup_display": greeks["lockup_display"],
                "annualized_roc_display": greeks["annualized_roc_display"],
                "rr_display": greeks["rr_display"],
                "legs": [leg1_view, leg2_view],
            }
        )

    for idx, o in enumerate(orders):
        if remaining[idx] <= Decimal("0"):
            continue
        s_eff, p_eff = exposures[idx]
        m = parsed[idx]
        strategies.append(
            {
                "strategy_key": f"order:standalone:{o.get('id')}",
                "strategy_type": "standalone_digital",
                "strategy_badge": "Standalone Order",
                "is_multi_leg": False,
                "sport": m["sport"],
                "matchup": str(o.get("matchup") or ""),
                "commence_time": str(o.get("commence_time") or ""),
                "commence_display": str(o.get("commence_display") or ""),
                "live_score": o.get("live_score"),
                "target_label": str(o.get("market_label") or o.get("ticker") or ""),
                "matched_qty": _format_qty(remaining[idx]),
                "legs": [{**o, "eff_side": s_eff, "eff_price": f"{p_eff:.2f}"}],
            }
        )

    strategies.sort(key=lambda s: (0 if s["is_multi_leg"] else 1, s["strategy_key"]))
    return strategies


def group_history_into_strategies(
    trades: list[dict[str, Any]],
) -> dict[str, Any]:
    """Group trade history rows into options strategy rollups and compute per-strategy KPIs."""
    eligible = [
        t for t in trades if str(t.get("status") or "").lower() != "canceled"
    ]
    if not eligible:
        return {
            "by_options_strategy": [],
            "strategy_journal": [],
            "standalone_trades": list(trades),
        }

    parsed = [
        parse_ticker_structure(
            str(t.get("ticker") or ""),
            label=str(t.get("team") or ""),
            matchup=str(t.get("matchup") or ""),
            sport_hint=str(t.get("sport") or ""),
        )
        for t in eligible
    ]

    used: set[int] = set()
    journal: list[dict[str, Any]] = []

    def _trade_pnl_dec(t: dict[str, Any]) -> Decimal | None:
        raw = t.get("pnl")
        if raw is None or raw == "":
            return None
        try:
            return Decimal(str(raw))
        except Exception:
            return None

    def _is_settled(t: dict[str, Any]) -> bool:
        return str(t.get("status") or "").lower() in ("settled", "closed")

    # Pass 1: Explicit strategy_group_id matches (same mode)
    by_gid: dict[tuple[str, str], list[int]] = defaultdict(list)
    for idx, t in enumerate(eligible):
        gid = str(t.get("strategy_group_id") or "").strip()
        if gid:
            by_gid[(str(t.get("mode") or ""), gid)].append(idx)

    paired_indices: list[tuple[int, int, dict[str, Any]]] = []
    for _k, idxs in by_gid.items():
        if len(idxs) >= 2:
            i, j = idxs[0], idxs[1]
            info = _can_pair_legs(
                parsed[i],
                str(eligible[i].get("side") or "YES"),
                parsed[j],
                str(eligible[j].get("side") or "YES"),
            )
            if info is not None:
                used.add(i)
                used.add(j)
                paired_indices.append((i, j, info))

    # Pass 2: Auto-detect pairs within same mode
    n = len(eligible)
    for i in range(n):
        if i in used:
            continue
        for j in range(i + 1, n):
            if j in used:
                continue
            if str(eligible[i].get("mode") or "") != str(eligible[j].get("mode") or ""):
                continue
            info = _can_pair_legs(
                parsed[i],
                str(eligible[i].get("side") or "YES"),
                parsed[j],
                str(eligible[j].get("side") or "YES"),
            )
            if info is not None:
                used.add(i)
                used.add(j)
                paired_indices.append((i, j, info))
                break

    # Aggregate stats per strategy_type
    agg: dict[str, dict[str, Any]] = {}

    def _record_agg(
        stype: str,
        *,
        settled: bool,
        pnl_dec: Decimal | None,
        staked_dec: Decimal,
        net_risk_dec: Decimal,
    ) -> None:
        bucket = agg.setdefault(
            stype,
            {
                "strategy_type": stype,
                "label": STRATEGY_TYPE_BADGES.get(stype, stype),
                "total": 0,
                "settled": 0,
                "wins": 0,
                "losses": 0,
                "staked": Decimal("0.00"),
                "net_risk": Decimal("0.00"),
                "pnl": Decimal("0.00"),
            },
        )
        bucket["total"] += 1
        if settled and pnl_dec is not None:
            bucket["settled"] += 1
            bucket["staked"] += staked_dec
            bucket["net_risk"] += max(Decimal("0.00"), net_risk_dec)
            bucket["pnl"] += pnl_dec
            if pnl_dec > Decimal("0.00"):
                bucket["wins"] += 1
            elif pnl_dec < Decimal("0.00"):
                bucket["losses"] += 1

    paired_trade_keys: set[tuple[str, Any]] = set()
    for i, j, info in paired_indices:
        idx1, idx2 = (j, i) if info.get("swapped") else (i, j)
        t1, t2 = eligible[idx1], eligible[idx2]
        paired_trade_keys.add((str(t1.get("mode") or ""), t1.get("id")))
        paired_trade_keys.add((str(t2.get("mode") or ""), t2.get("id")))
        stype = str(info["strategy_type"])
        q1 = Decimal(str(t1.get("contracts") or "0"))
        q2 = Decimal(str(t2.get("contracts") or "0"))
        matched_q = min(q1, q2).quantize(Decimal("0.01"))
        cost1 = Decimal(str(t1.get("cost") or "0"))
        cost2 = Decimal(str(t2.get("cost") or "0"))
        fee1 = Decimal(str(t1.get("total_fee") or t1.get("fee") or "0"))
        fee2 = Decimal(str(t2.get("total_fee") or t2.get("fee") or "0"))
        gross_cost = (cost1 + cost2).quantize(Decimal("0.01"))
        total_fees = (fee1 + fee2).quantize(Decimal("0.0001"))
        total_outlay = (gross_cost + total_fees).quantize(Decimal("0.01"))
        floor_payout = matched_q
        net_risk = (gross_cost + total_fees - floor_payout).quantize(Decimal("0.01"))
        net_risk_cents_per_ct = (
            round(float(net_risk / matched_q) * 100.0, 1)
            if matched_q > Decimal("0")
            else 0.0
        )
        max_payout = matched_q * (Decimal("1.00") if stype == "box_arb" else Decimal("2.00"))
        max_profit = (max_payout - gross_cost - total_fees).quantize(Decimal("0.01"))
        ev1 = Decimal(str(t1.get("expected_ev") or "0"))
        ev2 = Decimal(str(t2.get("expected_ev") or "0"))
        comb_ev = (ev1 + ev2).quantize(Decimal("0.01"))

        both_settled = _is_settled(t1) and _is_settled(t2)
        p1, p2 = _trade_pnl_dec(t1), _trade_pnl_dec(t2)
        comb_pnl = (p1 + p2).quantize(Decimal("0.01")) if (p1 is not None and p2 is not None) else None

        _record_agg(
            stype,
            settled=both_settled,
            pnl_dec=comb_pnl,
            staked_dec=total_outlay,
            net_risk_dec=net_risk,
        )

        status_lbl = (
            ("WIN" if comb_pnl > Decimal("0") else ("LOSS" if comb_pnl < Decimal("0") else "PUSH"))
            if (both_settled and comb_pnl is not None)
            else "OPEN"
        )
        journal.append(
            {
                "strategy_type": stype,
                "strategy_badge": STRATEGY_TYPE_BADGES.get(stype, "Strategy"),
                "target_label": str(info["target_label"]),
                "sport": str(t1.get("sport") or t2.get("sport") or ""),
                "matchup": str(t1.get("matchup") or t2.get("matchup") or ""),
                "mode": str(t1.get("mode") or ""),
                "matched_qty": _format_qty(matched_q),
                "gross_cost": f"{gross_cost:.2f}",
                "total_outlay": f"{total_outlay:.2f}",
                "floor_payout": f"{floor_payout:.2f}",
                "net_risk": f"{net_risk:.2f}",
                "net_risk_cents_per_ct": net_risk_cents_per_ct,
                "is_locked_arb": net_risk < Decimal("0.00"),
                "max_profit": f"{max_profit:+.2f}",
                "expected_ev": f"{comb_ev:+.2f}",
                "expected_ev_positive": comb_ev >= Decimal("0.00"),
                "total_fees": f"{total_fees:.4f}".rstrip("0").rstrip(".") if total_fees != total_fees.quantize(Decimal("0.01")) else f"{total_fees:.2f}",
                "pnl": f"{comb_pnl:+.2f}" if comb_pnl is not None else None,
                "pnl_positive": comb_pnl >= Decimal("0.00") if comb_pnl is not None else True,
                "status_label": status_lbl,
                "placed_display": str(t1.get("placed_display") or t2.get("placed_display") or ""),
                "commence_display": str(t1.get("commence_display") or t2.get("commence_display") or ""),
                "settled_display": str(t1.get("settled_display") or t2.get("settled_display") or ""),
                "created_at": str(t1.get("created_at") or t2.get("created_at") or ""),
                "legs": [t1, t2],
            }
        )

    for idx, t in enumerate(eligible):
        if idx in used:
            continue
        cost = Decimal(str(t.get("cost") or "0")).quantize(Decimal("0.01"))
        fee = Decimal(str(t.get("total_fee") or t.get("fee") or "0")).quantize(Decimal("0.0001"))
        staked = (cost + fee).quantize(Decimal("0.01"))
        pnl_dec = _trade_pnl_dec(t)
        settled = _is_settled(t)
        _record_agg(
            "standalone_digital",
            settled=settled,
            pnl_dec=pnl_dec,
            staked_dec=staked,
            net_risk_dec=staked,
        )

    standalone_trades = [
        t
        for t in trades
        if (str(t.get("mode") or ""), t.get("id")) not in paired_trade_keys
    ]

    order = ["long_pin", "long_condor", "box_arb", "standalone_digital"]
    by_options_strategy: list[dict[str, Any]] = []
    for key in order:
        if key not in agg:
            continue
        b = agg[key]
        pnl_val: Decimal = b["pnl"]
        staked_val: Decimal = b["staked"]
        roi_pct = (
            round(float(pnl_val / staked_val) * 100.0, 1)
            if staked_val > Decimal("0.00")
            else None
        )
        by_options_strategy.append(
            {
                "strategy_type": key,
                "label": b["label"],
                "total": b["total"],
                "settled": b["settled"],
                "wins": b["wins"],
                "losses": b["losses"],
                "staked": f"{staked_val:.2f}",
                "net_risk": f"{b['net_risk']:.2f}",
                "pnl": f"{pnl_val:+.2f}",
                "pnl_positive": pnl_val >= Decimal("0.00"),
                "roi_pct": roi_pct,
            }
        )

    journal.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    return {
        "by_options_strategy": by_options_strategy,
        "strategy_journal": journal,
        "standalone_trades": standalone_trades,
    }
