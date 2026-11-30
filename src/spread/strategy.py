from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class StrategyConfig:
    name: str
    label: str
    min_net_edge: float
    prefer_maker: bool = False
    maker_price_offset: Decimal = Decimal("0.01")
    maker_fee_rate: float = 0.0
    taker_fee_coeff: float = 0.07
    stake_dollars: Decimal = Decimal("5.00")


STRATEGIES: dict[str, StrategyConfig] = {
    "taker_3pct": StrategyConfig(
        name="taker_3pct",
        label="Taker (Cross Ask)",
        min_net_edge=0.03,
        prefer_maker=False,
        taker_fee_coeff=0.07,
        stake_dollars=Decimal("5.00"),
    ),
    "maker_1c_2pct": StrategyConfig(
        name="maker_1c_2pct",
        label="Maker (-1¢ Post-Only)",
        min_net_edge=0.02,
        prefer_maker=True,
        maker_price_offset=Decimal("0.01"),
        maker_fee_rate=0.0,
        stake_dollars=Decimal("5.00"),
    ),
}
