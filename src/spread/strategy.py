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


def exact_kalshi_fee_dollars(
    price: Decimal, contracts: int, coeff: float = 0.07
) -> Decimal:
    """Compute Kalshi fee rounded up to the nearest cent per order."""
    if contracts <= 0 or coeff <= 0:
        return Decimal("0.00")
    raw_cents = coeff * contracts * float(price) * (1.0 - float(price)) * 100.0
    if raw_cents <= 0.0:
        return Decimal("0.00")
    cents = math.ceil(raw_cents - 1e-12)
    return (Decimal(cents) / Decimal(100)).quantize(Decimal("0.01"))


def kalshi_fee_per_contract(
    price: float,
    reference_stake: Decimal = Decimal("5.00"),
    coeff: float = 0.07,
) -> float:
    """Return effective per-contract Kalshi fee at a reference stake size."""
    price_dec = Decimal(f"{price:.2f}")
    if price_dec <= Decimal("0.00") or price_dec >= Decimal("1.00"):
        return 0.0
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
) -> dict[str, Any]:
    """Compute fee-adjusted fractional Kelly stake & whole contracts for a binary contract."""
    zero = {
        "stake_dollars": Decimal("0.00"),
        "raw_stake_dollars": Decimal("0.00"),
        "contracts": 0,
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
                        float(price_dec), reference_stake=max_order, coeff=fee_coeff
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

    contracts = int((target_stake / price_dec).to_integral_value(rounding=ROUND_DOWN))
    if contracts < 1:
        return {
            **zero,
            "raw_stake_dollars": raw_stake,
            "kelly_pct": round(float(frac_kelly) * 100.0, 2),
            "full_kelly_pct": round(float(full_kelly) * 100.0, 2),
            "capped_by": capped_by or "below_min_contract",
        }

    stake_dollars = (Decimal(contracts) * price_dec).quantize(Decimal("0.01"))
    fee_dollars = exact_kalshi_fee_dollars(price_dec, contracts, coeff=fee_coeff)
    raw_ev = Decimal(contracts) * (fair_dec - price_dec) - fee_dollars
    if raw_ev <= Decimal("0"):
        return {
            **zero,
            "raw_stake_dollars": raw_stake,
            "kelly_pct": round(float(frac_kelly) * 100.0, 2),
            "full_kelly_pct": round(float(full_kelly) * 100.0, 2),
            "capped_by": "fee_exceeds_edge",
        }
    expected_ev_dollars = raw_ev.quantize(Decimal("0.01"))

    return {
        "stake_dollars": stake_dollars,
        "raw_stake_dollars": raw_stake,
        "contracts": contracts,
        "fee_dollars": fee_dollars,
        "expected_ev_dollars": expected_ev_dollars,
        "kelly_pct": round(float(frac_kelly) * 100.0, 2),
        "full_kelly_pct": round(float(full_kelly) * 100.0, 2),
        "capped_by": capped_by,
    }


def format_kelly_label(sizing: dict[str, Any], price: Decimal) -> str:
    """Format Kelly stake or explicit Pass reason for lead cards."""
    contracts = int(sizing.get("contracts") or 0)
    stake = Decimal(str(sizing.get("stake_dollars") or "0.00"))
    if contracts >= 1 and stake > Decimal("0.00"):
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
        price_cents = int(
            (
                Decimal(str(price)).quantize(Decimal("0.01")) * Decimal(100)
            ).to_integral_value()
        )
        return f"Pass (${raw_stake:.2f} < {price_cents}¢)"
    if reason == "invalid":
        return "Pass (invalid)"
    return "Pass ($0.00)"
