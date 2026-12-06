import math
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from typing import Any

KALSHI_TAKER_FEE_COEFF = 0.07
KALSHI_SPORTS_MAKER_FEE_COEFF = 0.0175


@dataclass(frozen=True)
class StrategyConfig:
    name: str
    label: str
    min_net_edge: float
    prefer_maker: bool = False
    maker_price_offset: Decimal = Decimal("0.01")
    maker_fee_rate: float = KALSHI_SPORTS_MAKER_FEE_COEFF
    taker_fee_coeff: float = KALSHI_TAKER_FEE_COEFF
    stake_dollars: Decimal = Decimal("5.00")


STRATEGIES: dict[str, StrategyConfig] = {
    "taker_3pct": StrategyConfig(
        name="taker_3pct",
        label="Taker (Cross Ask)",
        min_net_edge=0.03,
        prefer_maker=False,
        taker_fee_coeff=KALSHI_TAKER_FEE_COEFF,
        stake_dollars=Decimal("5.00"),
    ),
    "maker_1c_2pct": StrategyConfig(
        name="maker_1c_2pct",
        label="Maker (-1¢ Post-Only)",
        min_net_edge=0.02,
        prefer_maker=True,
        maker_price_offset=Decimal("0.01"),
        maker_fee_rate=KALSHI_SPORTS_MAKER_FEE_COEFF,
        stake_dollars=Decimal("5.00"),
    ),
}


def format_contracts(qty: int | float | Decimal | str) -> str:
    """Format contract quantities cleanly without trailing .00 (e.g. '1', '0.78', '1.5')."""
    dec = Decimal(str(qty or 0)).quantize(Decimal("0.01"))
    if dec == Decimal("0.00"):
        return "0"
    return f"{dec:f}".rstrip("0").rstrip(".") or "0"


def format_fee_dollars(fee: Decimal) -> str:
    """Format fee dollars keeping 2 decimals unless sub-cent ($0.0001) precision exists."""
    q4 = Decimal(str(fee or "0.00")).quantize(Decimal("0.0001"))
    q2 = q4.quantize(Decimal("0.01"))
    if q4 == q2:
        return f"{q2:.2f}"
    return f"{q4:.4f}".rstrip("0")


def exact_kalshi_fee_dollars(
    price: Decimal,
    contracts: int | float | Decimal,
    coeff: float = 0.07,
    *,
    subcent: bool = False,
) -> Decimal:
    """Compute Kalshi fee rounded up to the nearest cent or sub-cent ($0.0001)."""
    qty = Decimal(str(contracts))
    if qty <= Decimal("0") or coeff <= 0:
        return Decimal("0.00")
    raw_dollars = float(coeff) * float(qty) * float(price) * (1.0 - float(price))
    if raw_dollars <= 0.0:
        return Decimal("0.00")
    if subcent:
        units = math.ceil(raw_dollars * 10000.0 - 1e-12)
        return (Decimal(units) / Decimal(10000)).quantize(Decimal("0.0001"))
    cents = math.ceil(raw_dollars * 100.0 - 1e-12)
    return (Decimal(cents) / Decimal(100)).quantize(Decimal("0.01"))


def kalshi_fee_per_contract(
    price: float,
    reference_stake: Decimal = Decimal("5.00"),
    coeff: float = 0.07,
    *,
    subcent: bool = False,
) -> float:
    """Return effective per-contract Kalshi fee at a reference stake size or sub-cent rate."""
    price_dec = Decimal(f"{price:.2f}")
    if price_dec <= Decimal("0.00") or price_dec >= Decimal("1.00") or coeff <= 0:
        return 0.0
    if subcent:
        return float(coeff) * float(price_dec) * (1.0 - float(price_dec))
    contracts = max(
        1, int((reference_stake / price_dec).to_integral_value(rounding=ROUND_DOWN))
    )
    total_fee = exact_kalshi_fee_dollars(price_dec, contracts, coeff=coeff)
    return float(total_fee) / contracts


def compute_kelly_sizing(
    *,
    fair_prob: float,
    price: Decimal,
    bankroll: Decimal,
    fee_coeff: float = 0.07,
    kelly_fraction: float = 0.25,
    max_order: Decimal = Decimal("5.00"),
    remaining_daily: Decimal | None = None,
    deployable_cash: Decimal | None = None,
    allow_fractional: bool = False,
    subcent_fees: bool = False,
) -> dict[str, Any]:
    """Compute fee-adjusted fractional Kelly stake & contracts for a binary contract."""
    zero: dict[str, Any] = {
        "stake_dollars": Decimal("0.00"),
        "raw_stake_dollars": Decimal("0.00"),
        "contracts": 0,
        "contracts_str": "0",
        "fee_dollars": Decimal("0.00"),
        "expected_ev_dollars": Decimal("0.00"),
        "kelly_pct": 0.0,
        "full_kelly_pct": 0.0,
        "capped_by": None,
    }
    price_dec = Decimal(str(price)).quantize(Decimal("0.01"))
    bankroll_dec = Decimal(str(bankroll)).quantize(Decimal("0.01"))
    if (
        price_dec <= Decimal("0.00")
        or price_dec >= Decimal("1.00")
        or bankroll_dec <= Decimal("0.00")
        or kelly_fraction <= 0.0
    ):
        return {**zero, "capped_by": "invalid"}

    fee_per_contract = (
        Decimal(
            str(
                round(
                    kalshi_fee_per_contract(
                        float(price_dec),
                        reference_stake=max_order,
                        coeff=fee_coeff,
                        subcent=subcent_fees,
                    ),
                    6,
                )
            )
        )
        if fee_coeff > 0
        else Decimal("0")
    )
    eff_cost = price_dec + fee_per_contract
    fair_dec = Decimal(str(fair_prob))
    net_edge = fair_dec - eff_cost
    if net_edge <= Decimal("0") or eff_cost >= Decimal("1"):
        return {**zero, "capped_by": "no_edge"}

    full_kelly = max(Decimal("0"), min(Decimal("1"), net_edge / (Decimal("1") - eff_cost)))
    frac_kelly = min(Decimal("1"), full_kelly * Decimal(str(kelly_fraction)))
    raw_stake = (bankroll_dec * frac_kelly).quantize(
        Decimal("0.01"), rounding=ROUND_DOWN
    )

    caps: list[tuple[str, Decimal]] = [("max_order", max(Decimal("0.00"), max_order))]
    if remaining_daily is not None:
        caps.append(("daily_cap", max(Decimal("0.00"), Decimal(str(remaining_daily)))))
    if deployable_cash is not None:
        caps.append(("cash_reserve", max(Decimal("0.00"), Decimal(str(deployable_cash)))))

    binding_name, binding_cap = min(caps, key=lambda pair: pair[1])
    capped_by: str | None = None
    target_stake = raw_stake
    if raw_stake > binding_cap:
        target_stake = binding_cap
        capped_by = binding_name

    if allow_fractional:
        contracts_dec = (target_stake / price_dec).quantize(
            Decimal("0.01"), rounding=ROUND_DOWN
        )
        stake_check = (contracts_dec * price_dec).quantize(
            Decimal("0.01"), rounding=ROUND_DOWN
        )
        below_min = contracts_dec < Decimal("0.01") or stake_check < Decimal("0.01")
    else:
        contracts_dec = (target_stake / price_dec).to_integral_value(
            rounding=ROUND_DOWN
        )
        below_min = contracts_dec < Decimal("1")

    if below_min:
        return {
            **zero,
            "raw_stake_dollars": raw_stake,
            "kelly_pct": round(float(frac_kelly) * 100.0, 2),
            "full_kelly_pct": round(float(full_kelly) * 100.0, 2),
            "capped_by": capped_by or "below_min_contract",
        }

    stake_dollars = (contracts_dec * price_dec).quantize(Decimal("0.01"))
    fee_dollars = exact_kalshi_fee_dollars(
        price_dec, contracts_dec, coeff=fee_coeff, subcent=subcent_fees
    )
    raw_ev = contracts_dec * (fair_dec - price_dec) - fee_dollars
    if raw_ev <= Decimal("0"):
        return {
            **zero,
            "raw_stake_dollars": raw_stake,
            "kelly_pct": round(float(frac_kelly) * 100.0, 2),
            "full_kelly_pct": round(float(full_kelly) * 100.0, 2),
            "capped_by": "fee_exceeds_edge",
        }
    expected_ev_dollars = raw_ev.quantize(Decimal("0.01"))
    contracts_val: int | float = (
        int(contracts_dec)
        if contracts_dec == contracts_dec.to_integral_value()
        else float(contracts_dec)
    )

    return {
        "stake_dollars": stake_dollars,
        "raw_stake_dollars": raw_stake,
        "contracts": contracts_val,
        "contracts_str": format_contracts(contracts_dec),
        "fee_dollars": fee_dollars,
        "expected_ev_dollars": expected_ev_dollars,
        "kelly_pct": round(float(frac_kelly) * 100.0, 2),
        "full_kelly_pct": round(float(full_kelly) * 100.0, 2),
        "capped_by": capped_by,
    }


def format_kelly_label(
    sizing: dict[str, Any], price: Decimal, *, allow_fractional: bool = False
) -> str:
    """Format Kelly stake or explicit Pass reason for lead cards."""
    contracts_dec = Decimal(str(sizing.get("contracts") or 0))
    stake = Decimal(str(sizing.get("stake_dollars") or "0.00"))
    if contracts_dec > Decimal("0") and stake > Decimal("0.00"):
        return f"${stake:.2f}"

    reason = str(sizing.get("capped_by") or "")
    if reason == "no_edge":
        return "Pass (no edge)"
    if reason == "fee_exceeds_edge":
        return "Pass (fee > edge)"
    if reason == "cash_reserve":
        return "Pass (cash reserve)"
    if reason == "daily_cap":
        return "Pass (daily cap)"
    if reason == "max_order":
        return "Pass (max order)"
    if reason == "below_min_contract":
        raw_stake = Decimal(str(sizing.get("raw_stake_dollars") or "0.00"))
        if allow_fractional:
            return f"Pass (${raw_stake:.2f} < 1¢)"
        price_cents = int(
            (
                Decimal(str(price)).quantize(Decimal("0.01")) * Decimal(100)
            ).to_integral_value()
        )
        return f"Pass (${raw_stake:.2f} < {price_cents}¢)"
    if reason == "invalid":
        return "Pass (invalid)"
    return "Pass ($0.00)"


_SHARP_BOOK_KEYS = ("pinnacle", "circa", "lowvig", "betonlineag")


def is_sharp_book_source(book_source: str | None) -> bool:
    """Return True if book_source reflects a sharp consensus rather than soft/pair books."""
    low = str(book_source or "").strip().lower()
    if not low or low.startswith("pair:") or low.startswith("consensus"):
        return False
    if low.startswith("sharp"):
        return True
    return any(key in low for key in _SHARP_BOOK_KEYS)


def _optional_price_dec(raw: float | Decimal | str | None) -> Decimal | None:
    if raw is None or raw == "":
        return None
    try:
        dec = Decimal(str(raw)).quantize(Decimal("0.01"))
    except Exception:
        return None
    if Decimal("0.01") <= dec <= Decimal("0.99"):
        return dec
    return None


def compute_round_trip_fees(
    entry_price: float | Decimal | str,
    exit_price: float | Decimal | str,
    contracts: int | float | Decimal | str,
    *,
    entry_fee_coeff: float = KALSHI_SPORTS_MAKER_FEE_COEFF,
    exit_fee_coeff: float = KALSHI_SPORTS_MAKER_FEE_COEFF,
    entry_fee_override: float | Decimal | str | None = None,
    subcent: bool = False,
) -> dict[str, Any]:
    """Compute entry cost, exit proceeds, round-trip Kalshi fees, and net scalp profit."""
    entry_dec = Decimal(str(entry_price)).quantize(Decimal("0.01"))
    exit_dec = Decimal(str(exit_price)).quantize(Decimal("0.01"))
    qty_dec = Decimal(str(contracts)).quantize(Decimal("0.01"))

    entry_cost = (entry_dec * qty_dec).quantize(Decimal("0.01"))
    exit_proceeds = (exit_dec * qty_dec).quantize(Decimal("0.01"))

    if entry_fee_override is not None:
        entry_fee = Decimal(str(entry_fee_override))
    else:
        entry_fee = exact_kalshi_fee_dollars(
            entry_dec, qty_dec, coeff=entry_fee_coeff, subcent=subcent
        )

    exit_fee = exact_kalshi_fee_dollars(
        exit_dec, qty_dec, coeff=exit_fee_coeff, subcent=subcent
    )
    total_fee = entry_fee + exit_fee
    net_profit_exact = (exit_proceeds - entry_cost - total_fee).quantize(Decimal("0.0001"))
    net_profit = (exit_proceeds - entry_cost - total_fee).quantize(Decimal("0.01"))
    cost_basis = entry_cost + entry_fee
    roi_pct = (
        round((float(net_profit_exact) / float(cost_basis)) * 100.0, 1)
        if cost_basis > Decimal("0")
        else 0.0
    )

    return {
        "entry_cost": entry_cost,
        "exit_proceeds": exit_proceeds,
        "entry_fee": entry_fee,
        "exit_fee": exit_fee,
        "total_fee": total_fee,
        "net_profit": net_profit,
        "net_profit_exact": net_profit_exact,
        "roi_pct": roi_pct,
    }


def compute_scalp_target(
    entry_price: float | Decimal | str,
    contracts: int | float | Decimal | str,
    fair_prob: float | None,
    current_bid: float | Decimal | str | None,
    current_ask: float | Decimal | str | None,
    min_profit_cents: int = 2,
    fee_coeff: float = KALSHI_SPORTS_MAKER_FEE_COEFF,
    *,
    entry_fee_coeff: float | None = None,
    entry_fee_override: float | Decimal | str | None = None,
    subcent: bool = False,
) -> dict[str, Any]:
    """Compute a fair-anchored post-only maker sell price and round-trip net profit."""
    entry_dec = _optional_price_dec(entry_price)
    try:
        qty_dec = Decimal(str(contracts)).quantize(Decimal("0.01"))
    except Exception:
        qty_dec = Decimal("0.00")

    if entry_dec is None or qty_dec < Decimal("0.01"):
        zero = Decimal("0.00")
        return {
            "target_price": zero,
            "target_price_str": "0.00",
            "target_cents": 0,
            "profit_cents": 0,
            "entry_price": entry_dec or zero,
            "contracts": qty_dec,
            "entry_cost": zero,
            "exit_proceeds": zero,
            "entry_fee": zero,
            "exit_fee": zero,
            "total_fee": zero,
            "entry_fee_str": "0.00",
            "exit_fee_str": "0.00",
            "total_fee_str": "0.00",
            "net_profit": zero,
            "net_profit_exact": Decimal("0.0000"),
            "net_profit_str": "+0.00",
            "roi_pct": 0.0,
            "is_post_only_valid": False,
            "eligible": False,
            "reason": "Invalid entry price or quantity",
        }

    min_step = (Decimal(max(1, int(min_profit_cents))) / Decimal(100)).quantize(
        Decimal("0.01")
    )
    min_profit_floor = entry_dec + min_step

    if fair_prob is not None and 0.0 < float(fair_prob) < 1.0:
        fair_dec = Decimal(f"{float(fair_prob):.2f}")
        fair_desired = fair_dec + Decimal("0.01")
    else:
        fair_dec = min_profit_floor
        fair_desired = min_profit_floor

    bid_dec = _optional_price_dec(current_bid)
    ask_dec = _optional_price_dec(current_ask)
    post_only_floor = (
        (bid_dec + Decimal("0.01")) if bid_dec is not None else Decimal("0.01")
    )

    hard_floor = max(min_profit_floor, fair_dec, post_only_floor)
    desired = max(min_profit_floor, fair_desired, post_only_floor)

    if ask_dec is not None:
        undercut = ask_dec - Decimal("0.01")
        if hard_floor <= undercut < desired:
            target = undercut
        else:
            target = desired
    else:
        target = desired

    target = min(Decimal("0.99"), max(Decimal("0.01"), target))
    eff_entry_coeff = fee_coeff if entry_fee_coeff is None else entry_fee_coeff

    rt = compute_round_trip_fees(
        entry_dec,
        target,
        qty_dec,
        entry_fee_coeff=eff_entry_coeff,
        exit_fee_coeff=fee_coeff,
        entry_fee_override=entry_fee_override,
        subcent=subcent,
    )
    while rt["net_profit_exact"] <= Decimal("0.0000") and target < Decimal("0.99"):
        target = (target + Decimal("0.01")).quantize(Decimal("0.01"))
        rt = compute_round_trip_fees(
            entry_dec,
            target,
            qty_dec,
            entry_fee_coeff=eff_entry_coeff,
            exit_fee_coeff=fee_coeff,
            entry_fee_override=entry_fee_override,
            subcent=subcent,
        )

    is_post_only_valid = (bid_dec is None) or (target > bid_dec)
    meets_min_profit = (target - entry_dec) >= min_step and rt[
        "net_profit_exact"
    ] > Decimal("0.0000")
    eligible = (
        is_post_only_valid
        and meets_min_profit
        and qty_dec >= Decimal("0.01")
        and target > entry_dec
    )

    reason: str | None = None
    if not eligible:
        if bid_dec is not None and bid_dec >= Decimal("0.99"):
            reason = "Live bid is already at 99¢; cannot rest post-only sell"
        elif not is_post_only_valid and bid_dec is not None:
            reason = (
                f"Target {int((target * 100).to_integral_value())}¢ would cross live bid "
                f"{int((bid_dec * 100).to_integral_value())}¢"
            )
        elif rt["net_profit_exact"] <= Decimal("0.0000"):
            reason = "Net profit after fees is <= $0.00"
        else:
            reason = "Target below minimum profit threshold"

    target_cents = int((target * Decimal(100)).to_integral_value())
    profit_cents = int(((target - entry_dec) * Decimal(100)).to_integral_value())
    net_profit_dec = rt["net_profit"]

    return {
        "target_price": target,
        "target_price_str": f"{target:.2f}",
        "target_cents": target_cents,
        "profit_cents": profit_cents,
        "entry_price": entry_dec,
        "contracts": qty_dec,
        "entry_cost": rt["entry_cost"],
        "exit_proceeds": rt["exit_proceeds"],
        "entry_fee": rt["entry_fee"],
        "exit_fee": rt["exit_fee"],
        "total_fee": rt["total_fee"],
        "entry_fee_str": format_fee_dollars(rt["entry_fee"]),
        "exit_fee_str": format_fee_dollars(rt["exit_fee"]),
        "total_fee_str": format_fee_dollars(rt["total_fee"]),
        "net_profit": net_profit_dec,
        "net_profit_exact": rt["net_profit_exact"],
        "net_profit_str": f"{net_profit_dec:+.2f}",
        "roi_pct": rt["roi_pct"],
        "is_post_only_valid": is_post_only_valid,
        "eligible": eligible,
        "reason": reason,
    }
