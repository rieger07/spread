"""Fair-anchored two-sided Maker quoting engine, inventory skew, and kill-switches (Phase C)."""

from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from typing import Any

from spread import analytics, db
from spread.alerts import alert_manager
from spread.strategy import (
    KALSHI_SPORTS_MAKER_FEE_COEFF,
    exact_kalshi_fee_dollars,
    is_sharp_book_source,
)

logger = logging.getLogger("spread.quoter")

MM_STRATEGY_NAME = db.MM_STRATEGY_NAME
TOXIC_WINDOW_SECONDS = 60.0
TOXIC_COOLDOWN_SECONDS = 60.0


@dataclass(frozen=True)
class MMInventory:
    """Current filled and resting two-sided MM inventory for a single ticker."""

    ticker: str
    yes_contracts: Decimal = Decimal("0.00")
    no_contracts: Decimal = Decimal("0.00")
    avg_yes_entry: Decimal | None = None
    avg_no_entry: Decimal | None = None
    resting_yes_contracts: Decimal = Decimal("0.00")
    resting_no_contracts: Decimal = Decimal("0.00")
    total_exposure_dollars: Decimal = Decimal("0.00")

    @property
    def net_yes(self) -> Decimal:
        """Positive when long YES, negative when long NO."""
        return (self.yes_contracts - self.no_contracts).quantize(Decimal("0.01"))

    @property
    def paired_contracts(self) -> Decimal:
        return min(self.yes_contracts, self.no_contracts).quantize(Decimal("0.01"))

    @classmethod
    def from_db_dict(cls, data: dict[str, Any]) -> MMInventory:
        return cls(
            ticker=str(data.get("ticker") or ""),
            yes_contracts=Decimal(str(data.get("yes_contracts") or "0.00")).quantize(
                Decimal("0.01")
            ),
            no_contracts=Decimal(str(data.get("no_contracts") or "0.00")).quantize(
                Decimal("0.01")
            ),
            avg_yes_entry=(
                Decimal(str(data["avg_yes_entry"]))
                if data.get("avg_yes_entry") is not None
                else None
            ),
            avg_no_entry=(
                Decimal(str(data["avg_no_entry"]))
                if data.get("avg_no_entry") is not None
                else None
            ),
            resting_yes_contracts=Decimal(
                str(data.get("resting_yes_contracts") or "0.00")
            ).quantize(Decimal("0.01")),
            resting_no_contracts=Decimal(
                str(data.get("resting_no_contracts") or "0.00")
            ).quantize(Decimal("0.01")),
            total_exposure_dollars=Decimal(
                str(data.get("total_exposure_dollars") or "0.00")
            ).quantize(Decimal("0.01")),
        )


@dataclass(frozen=True)
class TwoSidedQuotePlan:
    """Computed fair-anchored two-sided YES + NO post-only bid quotes and economics."""

    ticker: str
    eligible: bool
    reason: str | None
    yes_bid: Decimal | None
    no_bid: Decimal | None
    yes_contracts: Decimal
    no_contracts: Decimal
    yes_fee: Decimal
    no_fee: Decimal
    combined_cost_per_pair: Decimal | None
    guaranteed_pair_margin: Decimal | None
    fair_yes: float
    book_width_cents: int
    net_inventory: Decimal
    skew_direction: str


def _parse_utc(raw: str | None) -> datetime | None:
    if not raw or not str(raw).strip():
        return None
    try:
        dt = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        return None


def _matches_whitelist(ticker: str, whitelist: tuple[str, ...]) -> bool:
    if not whitelist:
        return True
    upper = ticker.strip().upper()
    return any(upper == w or upper.startswith(w) for w in whitelist if w)


def _unit_fee_per_contract(
    price: Decimal,
    qty: Decimal,
    *,
    fee_coeff: float,
    subcent: bool,
) -> Decimal:
    eff_qty = qty if qty >= Decimal("0.01") else Decimal("1")
    total_fee = exact_kalshi_fee_dollars(
        price, eff_qty, coeff=fee_coeff, subcent=subcent
    )
    return (total_fee / eff_qty).quantize(Decimal("0.0001"))


def _contracts_for_budget(
    budget: Decimal,
    price: Decimal,
    *,
    allow_fractional: bool,
) -> Decimal:
    if budget <= Decimal("0.00") or price <= Decimal("0.00"):
        return Decimal("0.00")
    if allow_fractional:
        qty = (budget / price).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        if qty < Decimal("0.01") or (qty * price).quantize(Decimal("0.01"), rounding=ROUND_DOWN) < Decimal("0.01"):
            return Decimal("0.00")
        return qty
    qty = (budget / price).to_integral_value(rounding=ROUND_DOWN)
    return qty.quantize(Decimal("0.01")) if qty >= Decimal("1") else Decimal("0.00")


def check_market_eligibility(
    *,
    ticker: str,
    fair_yes: float | None,
    market_yes_bid: float | Decimal | None,
    market_yes_ask: float | Decimal | None,
    min_width_cents: int = 6,
    commence_time: str | None = None,
    cutoff_mins: int = 15,
    book_source: str | None = "pinnacle",
    fair_updated_at: str | None = None,
    max_fair_age_mins: int = 30,
    whitelist: tuple[str, ...] = (),
    now: datetime | None = None,
) -> tuple[bool, str | None, int]:
    """Validate whether a market is eligible for fair-anchored two-sided quoting."""
    ref_now = now or datetime.now(UTC)

    if not ticker or not ticker.strip():
        return False, "Missing ticker", 0

    if not _matches_whitelist(ticker, whitelist):
        return False, "Ticker not in SPREAD_MM_WHITELIST", 0

    if not is_sharp_book_source(book_source):
        return False, f"Non-sharp fair source ({book_source or 'unknown'})", 0

    if fair_yes is None or not (0.05 < float(fair_yes) < 0.95):
        return False, "Fair probability outside safe quoting band (5%-95%)", 0

    if fair_updated_at is not None and max_fair_age_mins > 0:
        updated_dt = _parse_utc(fair_updated_at)
        if updated_dt is None:
            return False, "Unparseable fair_prob timestamp", 0
        age = ref_now - updated_dt
        if age > timedelta(minutes=max_fair_age_mins):
            return (
                False,
                f"Stale sharp fair_prob ({int(age.total_seconds() // 60)}m > {max_fair_age_mins}m)",
                0,
            )

    if commence_time is not None:
        commence_dt = _parse_utc(commence_time)
        if commence_dt is None:
            return False, "Unparseable commence_time", 0
        if commence_dt <= ref_now + timedelta(minutes=max(1, cutoff_mins)):
            return (
                False,
                f"Within pre-game cutoff ({cutoff_mins}m before start)",
                0,
            )

    if market_yes_bid is None or market_yes_ask is None:
        return False, "Missing live two-sided market quotes", 0

    try:
        bid_f = float(market_yes_bid)
        ask_f = float(market_yes_ask)
    except (TypeError, ValueError):
        return False, "Invalid live quote numbers", 0

    if not (0.01 <= bid_f < ask_f <= 0.99):
        return False, "Invalid or crossed live book", 0

    width_cents = int(round((ask_f - bid_f) * 100.0))
    if width_cents < max(2, int(min_width_cents)):
        return (
            False,
            f"Book width {width_cents}¢ < minimum {min_width_cents}¢",
            width_cents,
        )

    return True, None, width_cents


def compute_two_sided_quotes(
    *,
    ticker: str,
    fair_yes: float | None,
    market_yes_bid: float | Decimal | None,
    market_yes_ask: float | Decimal | None,
    inventory: MMInventory | None = None,
    quote_dollars: Decimal = Decimal("2.00"),
    max_market_dollars: Decimal = Decimal("5.00"),
    min_width_cents: int = 6,
    safety_buffer_cents: int = 2,
    target_margin_cents: int = 2,
    fee_coeff: float = KALSHI_SPORTS_MAKER_FEE_COEFF,
    allow_fractional: bool = True,
    subcent_fees: bool = True,
    commence_time: str | None = None,
    book_source: str | None = "pinnacle",
    fair_updated_at: str | None = None,
    cutoff_mins: int = 15,
    max_fair_age_mins: int = 30,
    whitelist: tuple[str, ...] = (),
    now: datetime | None = None,
) -> TwoSidedQuotePlan:
    """Compute fair-anchored YES & NO post-only bids with inventory skewing."""
    inv = inventory or MMInventory(ticker=ticker)
    net = inv.net_yes

    def _ineligible(reason: str, width: int = 0) -> TwoSidedQuotePlan:
        return TwoSidedQuotePlan(
            ticker=ticker,
            eligible=False,
            reason=reason,
            yes_bid=None,
            no_bid=None,
            yes_contracts=Decimal("0.00"),
            no_contracts=Decimal("0.00"),
            yes_fee=Decimal("0.00"),
            no_fee=Decimal("0.00"),
            combined_cost_per_pair=None,
            guaranteed_pair_margin=None,
            fair_yes=float(fair_yes or 0.0),
            book_width_cents=width,
            net_inventory=net,
            skew_direction="neutral",
        )

    ok, reason, width_cents = check_market_eligibility(
        ticker=ticker,
        fair_yes=fair_yes,
        market_yes_bid=market_yes_bid,
        market_yes_ask=market_yes_ask,
        min_width_cents=min_width_cents,
        commence_time=commence_time,
        cutoff_mins=cutoff_mins,
        book_source=book_source,
        fair_updated_at=fair_updated_at,
        max_fair_age_mins=max_fair_age_mins,
        whitelist=whitelist,
        now=now,
    )
    if not ok or fair_yes is None or market_yes_bid is None or market_yes_ask is None:
        return _ineligible(reason or "Ineligible market", width_cents)

    m_yes_bid = Decimal(f"{float(market_yes_bid):.2f}")
    m_yes_ask = Decimal(f"{float(market_yes_ask):.2f}")
    m_no_bid = (Decimal("1.00") - m_yes_ask).quantize(Decimal("0.01"))
    m_no_ask = (Decimal("1.00") - m_yes_bid).quantize(Decimal("0.01"))

    fair_yes_dec = Decimal(f"{float(fair_yes):.4f}")
    fair_no_dec = (Decimal("1.0000") - fair_yes_dec).quantize(Decimal("0.0001"))
    safety_buf = (Decimal(max(0, int(safety_buffer_cents))) / Decimal(100)).quantize(
        Decimal("0.01")
    )
    target_margin = (
        Decimal(max(1, int(target_margin_cents))) / Decimal(100)
    ).quantize(Decimal("0.01"))

    # Safety ceilings: never bid above sharp fair - safety_buffer, and never cross live ask
    yes_fair_cap = (fair_yes_dec - safety_buf).quantize(
        Decimal("0.01"), rounding=ROUND_DOWN
    )
    no_fair_cap = (fair_no_dec - safety_buf).quantize(
        Decimal("0.01"), rounding=ROUND_DOWN
    )
    yes_po_cap = (m_yes_ask - Decimal("0.01")).quantize(Decimal("0.01"))
    no_po_cap = (m_no_ask - Decimal("0.01")).quantize(Decimal("0.01"))

    yes_cap = min(yes_fair_cap, yes_po_cap, Decimal("0.98"))
    no_cap = min(no_fair_cap, no_po_cap, Decimal("0.98"))

    if yes_cap < Decimal("0.01") or no_cap < Decimal("0.01"):
        return _ineligible(
            "Fair-anchored safety buffer leaves no valid post-only bid", width_cents
        )

    # Competitive inside-spread starting bids (+1c over best resting bid, clamped to caps)
    yes_bid = min(yes_cap, max(Decimal("0.01"), m_yes_bid + Decimal("0.01")))
    no_bid = min(no_cap, max(Decimal("0.01"), m_no_bid + Decimal("0.01")))

    # Inventory skewing: widen overweight side, tighten underweight side toward pair-lock price
    skew_direction = "neutral"
    if net > Decimal("0.00"):
        skew_direction = "flatten_yes"
        skew_cents = min(5, max(1, int(math.ceil(float(net)))))
        yes_bid = max(
            Decimal("0.01"),
            yes_bid - (Decimal(skew_cents) / Decimal(100)),
        ).quantize(Decimal("0.01"))
        if inv.avg_yes_entry is not None:
            lock_no = (Decimal("1.00") - inv.avg_yes_entry - target_margin).quantize(
                Decimal("0.01"), rounding=ROUND_DOWN
            )
            if lock_no > no_bid:
                no_bid = min(no_cap, lock_no)
    elif net < Decimal("0.00"):
        skew_direction = "flatten_no"
        skew_cents = min(5, max(1, int(math.ceil(float(abs(net))))))
        no_bid = max(
            Decimal("0.01"),
            no_bid - (Decimal(skew_cents) / Decimal(100)),
        ).quantize(Decimal("0.01"))
        if inv.avg_no_entry is not None:
            lock_yes = (Decimal("1.00") - inv.avg_no_entry - target_margin).quantize(
                Decimal("0.01"), rounding=ROUND_DOWN
            )
            if lock_yes > yes_bid:
                yes_bid = min(yes_cap, lock_yes)

    # Enforce pair margin invariant: yes_bid + no_bid + combined_maker_fees <= $0.99
    # When neutral, also aim for <= 1.00 - target_margin if feasible.
    max_pair_cost = min(Decimal("0.99"), Decimal("1.00") - target_margin)
    if skew_direction != "neutral":
        # When flattening, allow up to $0.99 strict positive pair margin
        max_pair_cost = Decimal("0.99")

    ref_qty = Decimal("1.00") if allow_fractional else Decimal("1")
    while True:
        y_unit_fee = _unit_fee_per_contract(
            yes_bid, ref_qty, fee_coeff=fee_coeff, subcent=subcent_fees
        )
        n_unit_fee = _unit_fee_per_contract(
            no_bid, ref_qty, fee_coeff=fee_coeff, subcent=subcent_fees
        )
        combined = (yes_bid + no_bid + y_unit_fee + n_unit_fee).quantize(
            Decimal("0.0001")
        )
        if combined <= max_pair_cost:
            break

        # Lower the overweight side first (or the higher-priced side if neutral)
        if skew_direction == "flatten_yes" and yes_bid > Decimal("0.01"):
            yes_bid = (yes_bid - Decimal("0.01")).quantize(Decimal("0.01"))
        elif skew_direction == "flatten_no" and no_bid > Decimal("0.01"):
            no_bid = (no_bid - Decimal("0.01")).quantize(Decimal("0.01"))
        elif yes_bid >= no_bid and yes_bid > Decimal("0.01"):
            yes_bid = (yes_bid - Decimal("0.01")).quantize(Decimal("0.01"))
        elif no_bid > Decimal("0.01"):
            no_bid = (no_bid - Decimal("0.01")).quantize(Decimal("0.01"))
        else:
            return _ineligible(
                "Cannot satisfy <= $0.99 paired cost after maker fees", width_cents
            )

    # Re-verify strict <= $0.99 cap and safety ceilings
    if yes_bid > yes_cap or no_bid > no_cap:
        return _ineligible("Quote exceeds fair safety ceiling or ask", width_cents)

    # Compute contract sizing respecting per-market exposure cap
    # Exclude currently resting quotes if caller passes exposure of filled-only or full;
    # here inv.total_exposure_dollars tracks filled + resting, so we compute budget from filled exposure
    # when planning target quotes, capped by max_market_dollars.
    filled_exposure = Decimal("0.00")
    if inv.avg_yes_entry is not None and inv.yes_contracts > Decimal("0"):
        filled_exposure += (inv.avg_yes_entry * inv.yes_contracts).quantize(Decimal("0.01"))
    if inv.avg_no_entry is not None and inv.no_contracts > Decimal("0"):
        filled_exposure += (inv.avg_no_entry * inv.no_contracts).quantize(Decimal("0.01"))

    remaining_budget = max(Decimal("0.00"), max_market_dollars - filled_exposure)
    if remaining_budget < Decimal("0.01"):
        return _ineligible(
            f"Market exposure cap reached (${filled_exposure:.2f} / ${max_market_dollars:.2f})",
            width_cents,
        )

    if skew_direction == "flatten_yes":
        # Prioritize flattening NO up to net YES contracts; shrink YES budget
        flatten_budget = min(
            remaining_budget,
            max(quote_dollars, (net * no_bid).quantize(Decimal("0.01"))),
        )
        no_contracts = _contracts_for_budget(
            flatten_budget, no_bid, allow_fractional=allow_fractional
        )
        no_contracts = min(no_contracts, net) if net >= Decimal("0.01") else no_contracts
        no_cost = (no_contracts * no_bid).quantize(Decimal("0.01"))
        leftover_for_yes = max(Decimal("0.00"), remaining_budget - no_cost)
        yes_budget = min(
            (quote_dollars / Decimal("2")).quantize(Decimal("0.01"), rounding=ROUND_DOWN),
            leftover_for_yes,
        )
        yes_contracts = _contracts_for_budget(
            yes_budget, yes_bid, allow_fractional=allow_fractional
        )
    elif skew_direction == "flatten_no":
        abs_net = abs(net)
        flatten_budget = min(
            remaining_budget,
            max(quote_dollars, (abs_net * yes_bid).quantize(Decimal("0.01"))),
        )
        yes_contracts = _contracts_for_budget(
            flatten_budget, yes_bid, allow_fractional=allow_fractional
        )
        yes_contracts = (
            min(yes_contracts, abs_net) if abs_net >= Decimal("0.01") else yes_contracts
        )
        yes_cost = (yes_contracts * yes_bid).quantize(Decimal("0.01"))
        leftover_for_no = max(Decimal("0.00"), remaining_budget - yes_cost)
        no_budget = min(
            (quote_dollars / Decimal("2")).quantize(Decimal("0.01"), rounding=ROUND_DOWN),
            leftover_for_no,
        )
        no_contracts = _contracts_for_budget(
            no_budget, no_bid, allow_fractional=allow_fractional
        )
    else:
        per_side_budget = min(
            quote_dollars,
            (remaining_budget / Decimal("2")).quantize(Decimal("0.01"), rounding=ROUND_DOWN),
        )
        yes_contracts = _contracts_for_budget(
            per_side_budget, yes_bid, allow_fractional=allow_fractional
        )
        no_contracts = _contracts_for_budget(
            per_side_budget, no_bid, allow_fractional=allow_fractional
        )

    if yes_contracts <= Decimal("0") and no_contracts <= Decimal("0"):
        return _ineligible("Budget too small for minimum contract size", width_cents)

    yes_fee = (
        exact_kalshi_fee_dollars(
            yes_bid, yes_contracts, coeff=fee_coeff, subcent=subcent_fees
        )
        if yes_contracts > Decimal("0")
        else Decimal("0.00")
    )
    no_fee = (
        exact_kalshi_fee_dollars(
            no_bid, no_contracts, coeff=fee_coeff, subcent=subcent_fees
        )
        if no_contracts > Decimal("0")
        else Decimal("0.00")
    )

    y_unit_actual = (
        (yes_fee / yes_contracts).quantize(Decimal("0.0001"))
        if yes_contracts > Decimal("0")
        else _unit_fee_per_contract(
            yes_bid, ref_qty, fee_coeff=fee_coeff, subcent=subcent_fees
        )
    )
    n_unit_actual = (
        (no_fee / no_contracts).quantize(Decimal("0.0001"))
        if no_contracts > Decimal("0")
        else _unit_fee_per_contract(
            no_bid, ref_qty, fee_coeff=fee_coeff, subcent=subcent_fees
        )
    )
    combined_actual = (yes_bid + no_bid + y_unit_actual + n_unit_actual).quantize(
        Decimal("0.0001")
    )
    if combined_actual > Decimal("0.9900"):
        return _ineligible(
            f"Actual fee-adjusted pair cost ${combined_actual:.4f} > $0.9900",
            width_cents,
        )

    guaranteed_margin = (Decimal("1.0000") - combined_actual).quantize(
        Decimal("0.0001")
    )

    return TwoSidedQuotePlan(
        ticker=ticker,
        eligible=True,
        reason=None,
        yes_bid=yes_bid,
        no_bid=no_bid,
        yes_contracts=yes_contracts,
        no_contracts=no_contracts,
        yes_fee=yes_fee,
        no_fee=no_fee,
        combined_cost_per_pair=combined_actual,
        guaranteed_pair_margin=guaranteed_margin,
        fair_yes=float(fair_yes),
        book_width_cents=width_cents,
        net_inventory=net,
        skew_direction=skew_direction,
    )


class MidpointTracker:
    """Rolling 60-second midpoint history per ticker for toxic-flow / news-jump detection."""

    def __init__(self, window_seconds: float = TOXIC_WINDOW_SECONDS) -> None:
        self.window_seconds = float(window_seconds)
        self._history: dict[str, deque[tuple[datetime, float]]] = {}

    def clear(self, ticker: str | None = None) -> None:
        if ticker is None:
            self._history.clear()
        else:
            self._history.pop(ticker, None)

    def record_and_check(
        self,
        ticker: str,
        yes_bid: float | None,
        yes_ask: float | None,
        *,
        toxic_jump_cents: int = 5,
        now: datetime | None = None,
    ) -> tuple[bool, float]:
        """Record midpoint and return (is_toxic_jump, max_shift_cents_in_window)."""
        if yes_bid is None or yes_ask is None:
            return False, 0.0
        if not (0.0 < yes_bid <= yes_ask < 1.0):
            return False, 0.0

        ref_now = now or datetime.now(UTC)
        mid = (float(yes_bid) + float(yes_ask)) / 2.0
        dq = self._history.setdefault(ticker, deque())

        cutoff = ref_now - timedelta(seconds=self.window_seconds)
        while dq and dq[0][0] < cutoff:
            dq.popleft()

        max_shift_cents = 0.0
        for _, prev_mid in dq:
            shift = abs(mid - prev_mid) * 100.0
            if shift > max_shift_cents:
                max_shift_cents = shift

        dq.append((ref_now, mid))
        is_toxic = max_shift_cents >= float(max(1, int(toxic_jump_cents))) - 1e-9
        return is_toxic, round(max_shift_cents, 2)


class MarketMakerEngine:
    """Stateful coordinator for WS-driven two-sided quoting and circuit breakers."""

    def __init__(self) -> None:
        self.tracker = MidpointTracker()
        self._cooldown_until: dict[str, datetime] = {}
        self.halted_reason: str | None = None

    def reset_state(self) -> None:
        self.tracker.clear()
        self._cooldown_until.clear()
        self.halted_reason = None

    def check_prod_go_live_gate(self) -> tuple[bool, str | None]:
        """Require >= SPREAD_MM_MIN_PAPER_ROUNDTRIPS positive paper round-trips before prod."""
        from spread import kalshi as kalshi_mod

        min_rt = int(kalshi_mod.MM_MIN_PAPER_ROUNDTRIPS)
        gate = analytics.get_mm_paper_go_live_status(min_roundtrips=min_rt)
        if gate["passed"]:
            return True, None
        return (
            False,
            f"Prod MM go-live gate not met: {gate['completed_roundtrips']}/{gate['required_roundtrips']} "
            f"paper round-trips (net P&L ${gate['total_pnl']}, paired ${gate['paired_pnl']})",
        )

    def cancel_ticker_mm_quotes(
        self, mode: str, ticker: str, *, reason: str = ""
    ) -> int:
        from spread.kalshi import kalshi_client

        rows = db.get_resting_mm_orders(mode, ticker=ticker)
        canceled = 0
        for r in rows:
            oid = str(r["id"]) if mode == "paper" else str(r["kalshi_order_id"] or "")
            if not oid:
                continue
            res = kalshi_client.cancel_order(oid, ticker)
            if res.get("ok"):
                canceled += 1
        if canceled > 0:
            logger.info(
                "Canceled %d MM resting quote(s) on %s (%s)",
                canceled,
                ticker,
                reason or "unspecified",
            )
        return canceled

    def cancel_all_mm_quotes(self, mode: str, *, reason: str = "") -> int:
        from spread.kalshi import kalshi_client

        rows = db.get_resting_mm_orders(mode)
        canceled = 0
        for r in rows:
            ticker = str(r["kalshi_ticker"] or "")
            oid = str(r["id"]) if mode == "paper" else str(r["kalshi_order_id"] or "")
            if not oid or not ticker:
                continue
            res = kalshi_client.cancel_order(oid, ticker)
            if res.get("ok"):
                canceled += 1
        if canceled > 0:
            logger.warning(
                "Canceled all %d MM resting quote(s) in %s (%s)",
                canceled,
                mode,
                reason or "kill-switch",
            )
        return canceled

    def check_daily_loss_kill_switch(
        self, mode: str, *, now: datetime | None = None
    ) -> tuple[bool, Decimal]:
        """Halt MM quoting and cancel all resting quotes if daily MM loss breaches cap."""
        from spread import kalshi as kalshi_mod

        utc_date = (now or datetime.now(UTC)).strftime("%Y-%m-%d")
        daily_pnl = db.get_mm_daily_realized_pnl(mode, utc_date=utc_date)
        max_loss = kalshi_mod.MM_MAX_DAILY_LOSS
        if daily_pnl <= -max_loss:
            self.halted_reason = (
                f"Daily MM loss limit breached (${daily_pnl:.2f} <= -${max_loss:.2f})"
            )
            self.cancel_all_mm_quotes(mode, reason=self.halted_reason)
            try:
                alert_manager.notify_safety_event(
                    "mm_daily_loss",
                    f"[{mode.upper()}] MM Daily Loss Halt",
                    self.halted_reason,
                    priority="urgent",
                    dedup_key=f"safety:mm_daily_loss:{mode}:{utc_date}",
                    cooldown_minutes=0,
                    metadata={
                        "mode": mode,
                        "daily_pnl": f"{daily_pnl:.2f}",
                        "max_loss": f"{max_loss:.2f}",
                    },
                )
            except Exception:
                pass
            return True, daily_pnl
        return False, daily_pnl

    def cancel_prestart_mm_quotes(
        self, mode: str | None = None, *, now: datetime | None = None
    ) -> int:
        """Cancel all resting MM quotes inside SPREAD_MM_CUTOFF_MINS of commence_time."""
        from spread import kalshi as kalshi_mod
        from spread.kalshi import kalshi_client

        eff_mode = (mode or kalshi_mod.TRADING_MODE).strip().lower()
        ref_now = now or datetime.now(UTC)
        cutoff = ref_now + timedelta(minutes=max(1, int(kalshi_mod.MM_CUTOFF_MINS)))
        rows = db.get_resting_mm_orders(eff_mode)
        canceled = 0
        for r in rows:
            ticker = str(r["kalshi_ticker"] or "")
            commence_raw = r["commence_time"]
            if not commence_raw:
                edge = db.get_edge(ticker, side="YES") or db.get_edge(ticker, side="NO")
                if edge is not None:
                    commence_raw = edge["commence_time"]
            commence_dt = _parse_utc(str(commence_raw) if commence_raw else None)
            if commence_dt is not None and commence_dt <= cutoff:
                oid = (
                    str(r["id"])
                    if eff_mode == "paper"
                    else str(r["kalshi_order_id"] or "")
                )
                if oid:
                    res = kalshi_client.cancel_order(oid, ticker)
                    if res.get("ok"):
                        canceled += 1
        if canceled > 0:
            logger.info(
                "Canceled %d resting MM quote(s) inside %dm pre-game cutoff",
                canceled,
                kalshi_mod.MM_CUTOFF_MINS,
            )
        return canceled

    def on_ws_disconnect(self, mode: str | None = None) -> int:
        """Disconnect kill-switch: cancel all resting MM quotes and clear stale midpoints."""
        from spread import kalshi as kalshi_mod

        eff_mode = (mode or kalshi_mod.TRADING_MODE).strip().lower()
        self.tracker.clear()
        canceled = self.cancel_all_mm_quotes(eff_mode, reason="ws_disconnect")
        if canceled > 0:
            try:
                alert_manager.notify_safety_event(
                    "mm_ws_disconnect",
                    f"[{eff_mode.upper()}] MM Quotes Canceled (WS Disconnect)",
                    f"Canceled {canceled} resting MM quote(s) due to Kalshi WS disconnect.",
                    priority="high",
                    dedup_key=f"safety:mm_ws_disconnect:{eff_mode}",
                    cooldown_minutes=5,
                    metadata={"mode": eff_mode, "canceled": canceled},
                )
            except Exception:
                pass
        return canceled

    def _resolve_sharp_edge_for_ticker(
        self, ticker: str
    ) -> dict[str, Any] | None:
        yes_edge = db.get_edge(ticker, side="YES")
        if yes_edge is not None and is_sharp_book_source(yes_edge["book_source"]):
            return {
                "fair_yes": float(yes_edge["fair_prob"]),
                "commence_time": str(yes_edge["commence_time"] or ""),
                "book_source": str(yes_edge["book_source"] or ""),
                "updated_at": str(yes_edge["updated_at"] or ""),
                "sport": str(yes_edge["sport"] or ""),
                "market_type": str(yes_edge["market_type"] or ""),
                "matchup": str(yes_edge["matchup"] or ""),
                "team": str(yes_edge["team"] or ""),
            }
        no_edge = db.get_edge(ticker, side="NO")
        if no_edge is not None and is_sharp_book_source(no_edge["book_source"]):
            return {
                "fair_yes": round(1.0 - float(no_edge["fair_prob"]), 6),
                "commence_time": str(no_edge["commence_time"] or ""),
                "book_source": str(no_edge["book_source"] or ""),
                "updated_at": str(no_edge["updated_at"] or ""),
                "sport": str(no_edge["sport"] or ""),
                "market_type": str(no_edge["market_type"] or ""),
                "matchup": str(no_edge["matchup"] or ""),
                "team": str(no_edge["team"] or ""),
            }
        return None

    def get_eligible_mm_tickers(
        self, mode: str | None = None, *, now: datetime | None = None
    ) -> list[str]:
        """Return tickers that should be subscribed on WS for MM quoting/monitoring."""
        from spread import kalshi as kalshi_mod

        eff_mode = (mode or kalshi_mod.TRADING_MODE).strip().lower()
        tickers: set[str] = set(db.get_active_mm_tickers(eff_mode))
        ref_now = now or datetime.now(UTC)
        cutoff = ref_now + timedelta(minutes=max(1, int(kalshi_mod.MM_CUTOFF_MINS)))

        for e in db.get_open_edges("open"):
            ticker = str(e["kalshi_ticker"] or "")
            if not ticker or not _matches_whitelist(ticker, kalshi_mod.MM_WHITELIST):
                continue
            if not is_sharp_book_source(e["book_source"]):
                continue
            commence_dt = _parse_utc(str(e["commence_time"] or ""))
            if commence_dt is not None and commence_dt <= cutoff:
                continue
            tickers.add(ticker)
        return sorted(tickers)

    def on_ticker_update(
        self,
        ticker: str,
        yes_bid: float | None,
        yes_ask: float | None,
        *,
        mode: str | None = None,
        now: datetime | None = None,
        live_quote_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Process a WS ticker tick: enforce kill-switches and sync two-sided quotes."""
        from spread import kalshi as kalshi_mod
        from spread.kalshi import kalshi_client

        eff_mode = (mode or kalshi_mod.TRADING_MODE).strip().lower()
        ref_now = now or datetime.now(UTC)

        if not kalshi_mod.MM_ENABLED:
            return {"action": "disabled", "ticker": ticker}

        if eff_mode == "prod":
            gate_ok, gate_err = self.check_prod_go_live_gate()
            if not gate_ok:
                canceled = self.cancel_all_mm_quotes(eff_mode, reason="prod_gate_unmet")
                try:
                    alert_manager.notify_safety_event(
                        "mm_prod_gate",
                        "[PROD] MM Blocked by Go-Live Gate",
                        gate_err or "Prod go-live gate not met",
                        priority="high",
                        dedup_key=f"safety:mm_prod_gate:{ref_now.strftime('%Y-%m-%d')}",
                        cooldown_minutes=60,
                        metadata={"ticker": ticker, "canceled": canceled},
                    )
                except Exception:
                    pass
                return {
                    "action": "blocked_prod_gate",
                    "ticker": ticker,
                    "error": gate_err,
                    "canceled": canceled,
                }

        # 1. Daily loss kill-switch
        tripped, daily_pnl = self.check_daily_loss_kill_switch(eff_mode, now=ref_now)
        if tripped:
            return {
                "action": "halted_daily_loss",
                "ticker": ticker,
                "daily_pnl": f"{daily_pnl:.2f}",
                "reason": self.halted_reason,
            }

        # 2. Rapid move / toxic flow guard (60s rolling midpoint shift)
        is_toxic, shift_cents = self.tracker.record_and_check(
            ticker,
            yes_bid,
            yes_ask,
            toxic_jump_cents=kalshi_mod.MM_TOXIC_JUMP_CENTS,
            now=ref_now,
        )
        if is_toxic:
            canceled = self.cancel_ticker_mm_quotes(
                eff_mode,
                ticker,
                reason=f"toxic_jump_{shift_cents:.1f}c",
            )
            self._cooldown_until[ticker] = ref_now + timedelta(
                seconds=TOXIC_COOLDOWN_SECONDS
            )
            return {
                "action": "canceled_toxic_jump",
                "ticker": ticker,
                "shift_cents": shift_cents,
                "canceled": canceled,
            }

        # 3. Cooldown check after recent toxic jump
        cd_until = self._cooldown_until.get(ticker)
        if cd_until is not None:
            if ref_now < cd_until:
                return {
                    "action": "cooldown",
                    "ticker": ticker,
                    "until": cd_until.isoformat(),
                }
            self._cooldown_until.pop(ticker, None)

        # 4. Resolve sharp fair value & check pre-game cutoff / eligibility
        edge_info = self._resolve_sharp_edge_for_ticker(ticker)
        if edge_info is None:
            canceled = self.cancel_ticker_mm_quotes(
                eff_mode, ticker, reason="no_sharp_fair"
            )
            return {
                "action": "canceled_no_sharp_fair",
                "ticker": ticker,
                "canceled": canceled,
            }

        commence_dt = _parse_utc(edge_info["commence_time"])
        if commence_dt is not None and commence_dt <= ref_now + timedelta(
            minutes=max(1, int(kalshi_mod.MM_CUTOFF_MINS))
        ):
            canceled = self.cancel_ticker_mm_quotes(
                eff_mode, ticker, reason="pregame_cutoff"
            )
            return {
                "action": "canceled_pregame_cutoff",
                "ticker": ticker,
                "canceled": canceled,
            }

        inv_dict = db.get_mm_inventory(eff_mode, ticker)
        inv = MMInventory.from_db_dict(inv_dict)

        snap = db.get_kalshi_quote(ticker)
        market_frac = bool(
            live_quote_override.get("fractional_enabled")
            if live_quote_override is not None
            else snap.get("fractional_enabled")
        )
        allow_frac = bool(kalshi_mod.ALLOW_FRACTIONAL_CONTRACTS) and market_frac
        subcent = bool(kalshi_mod.SUBCENT_FEES) and allow_frac

        plan = compute_two_sided_quotes(
            ticker=ticker,
            fair_yes=edge_info["fair_yes"],
            market_yes_bid=yes_bid,
            market_yes_ask=yes_ask,
            inventory=inv,
            quote_dollars=kalshi_mod.MM_QUOTE_DOLLARS,
            max_market_dollars=kalshi_mod.MM_MAX_MARKET_DOLLARS,
            min_width_cents=kalshi_mod.MM_MIN_WIDTH_CENTS,
            safety_buffer_cents=kalshi_mod.MM_SAFETY_BUFFER_CENTS,
            target_margin_cents=kalshi_mod.MM_TARGET_MARGIN_CENTS,
            allow_fractional=allow_frac,
            subcent_fees=subcent,
            commence_time=edge_info["commence_time"] or None,
            book_source=edge_info["book_source"],
            fair_updated_at=edge_info["updated_at"] or None,
            cutoff_mins=kalshi_mod.MM_CUTOFF_MINS,
            max_fair_age_mins=kalshi_mod.MM_FAIR_MAX_AGE_MINS,
            whitelist=kalshi_mod.MM_WHITELIST,
            now=ref_now,
        )

        if not plan.eligible:
            canceled = self.cancel_ticker_mm_quotes(
                eff_mode, ticker, reason=plan.reason or "ineligible"
            )
            return {
                "action": "canceled_ineligible",
                "ticker": ticker,
                "reason": plan.reason,
                "canceled": canceled,
            }

        # Sync resting YES and NO quotes with plan
        quote_override = live_quote_override or {
            "bid": yes_bid,
            "ask": yes_ask,
            "no_bid": round(1.0 - float(yes_ask), 4) if yes_ask is not None else None,
            "no_ask": round(1.0 - float(yes_bid), 4) if yes_bid is not None else None,
            "fractional_enabled": market_frac,
        }

        placed: list[str] = []
        kept: list[str] = []
        canceled_count = 0
        errors: list[str] = []

        for side_name, target_price, target_qty, existing_list, side_fair in (
            (
                "YES",
                plan.yes_bid,
                plan.yes_contracts,
                inv_dict["resting_yes_orders"],
                edge_info["fair_yes"],
            ),
            (
                "NO",
                plan.no_bid,
                plan.no_contracts,
                inv_dict["resting_no_orders"],
                round(1.0 - edge_info["fair_yes"], 6),
            ),
        ):
            # If target_qty == 0 or price missing, cancel any resting orders on this side
            if target_price is None or target_qty <= Decimal("0.00"):
                for ex in existing_list:
                    res = kalshi_client.cancel_order(ex["order_id"], ticker)
                    if res.get("ok"):
                        canceled_count += 1
                continue

            # If exactly 1 resting order already matches target price & qty, keep it
            if (
                len(existing_list) == 1
                and existing_list[0]["price"] == target_price
                and existing_list[0]["contracts"] == target_qty
            ):
                kept.append(side_name)
                continue

            # Otherwise cancel stale resting orders on this side before placing fresh quote
            for ex in existing_list:
                res = kalshi_client.cancel_order(ex["order_id"], ticker)
                if res.get("ok"):
                    canceled_count += 1

            place_res = kalshi_client.place_mm_quote_order(
                ticker=ticker,
                side=side_name,
                limit_price=target_price,
                contracts=target_qty,
                fair_prob=side_fair,
                edge_meta={
                    "sport": edge_info["sport"],
                    "market_type": edge_info["market_type"],
                    "matchup": edge_info["matchup"],
                    "commence_time": edge_info["commence_time"],
                    "team": edge_info["team"],
                    "book_source": edge_info["book_source"],
                },
                live_quote_override=quote_override,
            )
            if place_res.get("ok"):
                placed.append(side_name)
            else:
                err_msg = str(place_res.get("error", "failed"))
                errors.append(f"{side_name}: {err_msg}")
                try:
                    alert_manager.notify_safety_event(
                        "mm_order_error",
                        f"[{eff_mode.upper()}] MM Quote Failed: {side_name} {ticker}",
                        f"Failed to place {side_name} MM quote on {ticker}: {err_msg}",
                        priority="high",
                        dedup_key=f"safety:mm_order_err:{eff_mode}:{ticker}:{side_name}",
                        cooldown_minutes=15,
                        metadata={
                            "mode": eff_mode,
                            "ticker": ticker,
                            "side": side_name,
                            "error": err_msg,
                        },
                    )
                except Exception:
                    pass

        return {
            "action": "quoted",
            "ticker": ticker,
            "yes_bid": f"{plan.yes_bid:.2f}" if plan.yes_bid is not None else None,
            "no_bid": f"{plan.no_bid:.2f}" if plan.no_bid is not None else None,
            "skew": plan.skew_direction,
            "placed": placed,
            "kept": kept,
            "canceled": canceled_count,
            "errors": errors,
        }


mm_engine = MarketMakerEngine()
