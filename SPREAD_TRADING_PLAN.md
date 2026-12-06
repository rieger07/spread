# Spread — Cross-Market, Scalp & Two-Sided Maker Trading Plan

A structured three-phase roadmap for adding **zero-credit cross-market arbitrage/middles (Phase A)**, **fair-anchored Maker scalping & take-profit recycling (Phase B)**, and **fair-anchored two-sided Maker market making (Phase C)** on top of Spread's existing fractional-contract (`0.01`), sub-cent fee (`$0.0001`), fail-closed guardrail, and paper/prod infrastructure.

> **Core Constraints & Invariants Across All Phases**
> - **Small-Bankroll Friendly:** Phases A and B minimize taker fees, avoid naked adverse-selection risk, and prioritize capital turnover.
> - **Fail-Closed Safety:** All mutating actions remain gated behind `TRADING_MODE` (`paper` vs `prod`), `MAX_ORDER_DOLLARS`, `MAX_DAILY_SPEND_DOLLARS`, `MIN_CASH_RESERVE_DOLLARS`, live quote validation, and the PROD confirmation modal (`index.html`).
> - **Automation Defaults Off:** Any automated quoting or take-profit loop defaults to `false` in config/env and must prove positive net EV in `paper` mode first.
> - **Precision Compatibility:** All new pricing, fee, and settlement paths support `0.01` fractional contract sizing (`SPREAD_ALLOW_FRACTIONAL_CONTRACTS`) and `$0.0001` sub-cent fee math (`SPREAD_SUBCENT_FEES`).
> - **Verification Gate Per Phase:** `.venv/bin/ruff check src tests`, extracted template JS `node --check`, `uv run mypy src`, and `uv run pytest -v` must all pass with 0 errors before moving on.

---

## Sequencing & Overview

| Phase | Capability | Odds API Credits | Primary Risk Profile | Existing Modules Leveraged |
| :--- | :--- | :--- | :--- | :--- |
| **Phase A** | Free Kalshi Cross-Market Arb & Middle Scanner (`ML` parity, `ML` vs `-1.5`, adjacent spread ladder) | **0 credits** | Lowest — paired legs on distinct tickers; manual leg execution | `scanner.py`, `strategy.py`, `db.py`, `kalshi.py`, `app.py` |
| **Phase B** | Fair-Anchored Maker Scalp & Take-Profit Helper (1-click + opt-in auto-exit above fair/entry) | **0 extra credits** | Low — only enters sharp +EV directional bids; recycles capital pre-tip | `strategy.py`, `kalshi.py`, `paper.py`, `stream.py`, `analytics.py` |
| **Phase C** | Fair-Anchored Two-Sided Maker Quoting Engine (YES + NO resting bids, inventory skew, WS kill-switches) | Shared sharp/WS feeds | Highest — short-term leg/news risk if adverse-selection guards are loose | `stream.py`, `kalshi.py`, `db.py`, `analytics.py`, `alerts.py` |

**Why this order works:** Phase A gives immediate zero-credit cross-market opportunities with zero changes to single-ticker risk rules. Phase B builds resting-sell mechanics (`post_only`) and fill-driven follow-up logic while staying safely anchored to sharp sportsbook fair value. Phase C reuses Phase B's quoting/cancel lifecycle, real fill fee reconciliation, and adverse-selection measurement before unlocking automated two-sided quoting.

---

## Phase A — Free Kalshi Cross-Market Arbitrage & Middle Scanner (`0` Credits)

### Goal
Detect guaranteed arbitrages, monotonicity inversions, mirror-ticker savings, and cheap +EV middles using Kalshi's free public market endpoint (`scanner.fetch_kalshi_markets()`) without spending any Odds API credits.

### 1. Pair & Middle Detectors (`src/spread/pairs.py`)
Create a new module `src/spread/pairs.py` that groups open Kalshi markets by sport (`NFL`, `NBA`, `NCAAB`, `NHL`), matchup/event, and kickoff window (`commence_time` / parsed ticker date via `scanner.date_matches()`):

1. **Dual-Ticker Moneyline Parity (`ml_parity`):**
   - Kalshi creates two separate market tickers per matchup in `KX*GAME` (one YES/NO market per team, sharing `event_ticker`, e.g., `...-BOS` and `...-LAL`).
   - Evaluate mutually exclusive pairs assuming two-outcome settlement (regulation + OT in NFL/NBA/NCAAB/NHL):
     - **YES + YES parity:** `Team A ML YES` + `Team B ML YES` → exactly one settles to `$1.00`. Strict arb/parity edge if combined cost + fees `< $1.00`.
     - **NO + NO parity:** `Team A ML NO` + `Team B ML NO` → equivalent complementary pair.
     - **Mirror-Side Savings Note:** Surface cases where buying `Team B NO` is strictly cheaper after fees than buying `Team A YES` (or vice versa) on the same game.

2. **Moneyline vs. `-1.5` Monotonicity & 1-Point Middles (`ml_spread_middle`):**
   - Match each `KX*GAME` market with any `KX*SPREAD` market at `-1.5` for the same game and team using `scanner.ticker_matches_game()`, `scanner.team_matches()`, and `scanner._parse_kalshi_spread()`.
   - Construct the monotonic pair: **Leg 1 = `Team A ML YES`** (`P(A wins)`), **Leg 2 = `Team A -1.5 NO`** (`P(A loses or wins by <= 1)`):
     - If Team A loses or wins by 2+: guaranteed **$1.00 floor payout** (`1` winning leg, `1` losing leg).
     - If Team A wins by **exactly 1 point**: **both legs pay `$1.00` = `$2.00` payout** (`+$1.00` bonus above floor).
   - **Classification:**
     - `is_strict_arb = True` if `combined_cost + total_fees < $1.00` (risk-free floor profit plus a free middle).
     - Otherwise compute **Middle EV** using explicit sport-specific exact-1 margin priors (`NBA ~0.035`, `NCAAB ~0.035`, `NFL ~0.035`, `NHL ~0.40` noting regulation OT/shootout frequency — displayed explicitly as *"Historical Margin Prior"* rather than sharp sportsbook devigging).

3. **Adjacent Spread Ladder Middles (`spread_ladder_middle`):**
   - Within the same game & team in `KX*SPREAD`, sort half-point strikes and pair adjacent steps `-X.5` vs `-(X+1).5` (width `1.0` point):
     - **Leg 1 = `Team A -X.5 YES`**, **Leg 2 = `Team A -(X+1).5 NO`**.
     - Guaranteed **$1.00 floor**; hits **$2.00** when Team A wins by the exact integer `X + 1` between the strikes.
   - Annotate high-frequency **key numbers** (especially NFL exact `3` ~14.5%, exact `7` ~9.5%, exact `6` / `10` / `4`, plus NBA `1`–`6` key margins) and flag any strict monotonicity inversion where a tighter handicap costs more than a looser one (`total_cost + fees < $1.00`).

### 2. Data Model & Exact Paired Economics (`src/spread/pairs.py`)
Define `PairOpportunity` dataclass tracking:
- Identity: `pair_key` (`{pair_type}:{leg1_ticker}:{leg1_side}:{leg2_ticker}:{leg2_side}`), `pair_type`, `sport`, `matchup`, `commence_time`, `middle_label` (e.g., `"Team wins by exactly 1"` or `"Wins by exactly 3 (NFL key #)"`), `middle_prior_prob`.
- Per-leg quotes & flags (`leg1_*`, `leg2_*`): `ticker`, `side` (`YES`/`NO`), `label`, `ask`, `maker_price` (`max(0.01, ask - 0.01)`), `fractional_enabled`.
- Taker and Maker pair economics computed at equal matched leg contracts (`1x` reference or dynamic equal-qty scaling with `strategy.exact_kalshi_fee_dollars(..., subcent=...)`):
  - `taker_total_cost`, `taker_total_fee`, `taker_floor_pnl`, `taker_middle_ev`, `is_strict_taker_arb`
  - `maker_total_cost`, `maker_total_fee`, `maker_floor_pnl`, `maker_middle_ev`, `is_strict_maker_arb`

### 3. SQLite Persistence (`src/spread/db.py`)
- Add idempotent table creation in `init_db()`:
  - `pair_opportunities` (`pair_key PRIMARY KEY`, `pair_type`, `sport`, `matchup`, `commence_time`, `leg1_ticker`, `leg1_side`, `leg1_label`, `leg1_ask`, `leg1_maker_price`, `leg1_fractional INTEGER`, `leg2_ticker`, `leg2_side`, `leg2_label`, `leg2_ask`, `leg2_maker_price`, `leg2_fractional INTEGER`, `middle_label`, `middle_prior_prob`, `maker_total_cost`, `maker_total_fee`, `maker_floor_pnl`, `maker_middle_ev`, `taker_total_cost`, `taker_total_fee`, `taker_floor_pnl`, `taker_middle_ev`, `is_strict_arb INTEGER`, `status TEXT DEFAULT 'open'`, `updated_at TEXT`).
- Add CRUD helpers:
  - `upsert_pair_opportunities(opps, scanned_sports=...)` (marks unreturned `open` rows for scanned sports `expired`, preserves `placed`/`dismissed` if still appropriate or expires past-start rows).
  - `get_open_pairs(status="open")`, `get_pair(pair_key)`, `set_pair_status(pair_key, status)`.

### 4. Execution & Guardrails (`src/spread/kalshi.py`)
- **Zero Duplicate-Ticker Compromise:** Because every Phase A pair involves **two distinct Kalshi tickers**, `PREVENT_DUPLICATE_TICKER=true` stays strictly enforced on every order without exception.
- **Leg-by-Leg Manual Placement:**
  - Provide `KalshiClient.place_pair_leg_order(pair_key, leg_num, contracts_or_stake, strategy_name)` (or extend `place_guarded_order()` cleanly with an optional explicit `fair_prob` + `skip_edge_lookup` / `edge_meta` override so pair legs don't require a row in directional `edges`).
  - Keep all existing fail-closed guardrails intact on each leg: `MAX_ORDER_DOLLARS`, `MAX_DAILY_SPEND_DOLLARS`, `MIN_CASH_RESERVE_DOLLARS`, duplicate-ticker check, fresh `get_live_market_quote()`, post-only cross check (`maker_price < live_ask`), `0.01`-contract / `$0.0001` sub-cent fee checks, and PROD confirmation modal (`data-confirm-trade="true"`).
  - Prefer manual leg-by-leg execution (with optional helper showing matched contract quantity `Q` for the second leg based on Leg 1) rather than blind unguarded dual-POST submission, preventing unmonitored half-filled leg risk.

### 5. UI, Routes & Styling (`src/spread/app.py`, `src/spread/templates/`, `src/spread/static/app.css`)
- Keep the 4 top-level tabs (`Leads`, `Positions`, `Orders`, `History`) uncluttered by adding a sub-mode switcher inside the `Leads` header (`Directional (Odds API)` vs `Pairs & Middles (0 cr)`) plus a **"Scan Pairs (0 cr)"** button (`POST /pairs/scan`).
- Add routes in `src/spread/app.py`:
  - `GET /pairs` → renders `partials/pairs.html`
  - `POST /pairs/scan` → runs `pairs.scan_kalshi_pairs()` (no `quota_manager` credit deduction!), persists to `pair_opportunities`, returns refreshed `partials/pairs.html`.
  - `POST /pairs/{pair_key}/leg/{leg_num}/bet` → executes `leg 1` or `leg 2` safely in `paper` or `prod`.
  - `POST /pairs/{pair_key}/dismiss` and `POST /pairs/{pair_key}/restore`.
- Render compact Pair Cards in `src/spread/templates/partials/pairs.html`:
  - Badges: Pair Type (`Strict Arb`, `1-Pt Middle`, `Key # Middle`, `ML Parity`), Sport, and `0 Odds Cr`.
  - Leg 1 & Leg 2 rows showing team/strike, `BUY YES`/`NO`, Maker price (`49¢`) / Ask (`50¢`), and fractional badge if enabled.
  - Pair Economics grid: **Maker Cost + Fees**, **Guaranteed Floor P&L**, **Middle Bonus & Prior %**, and **Maker Middle EV**.
  - Per-leg **Place Maker Leg 1** and **Place Maker Leg 2** buttons wired through `index.html`'s PROD confirmation modal.
- Verify every template CSS class exists in `src/spread/static/app.css` (and `test_http_alerts_book_depth_history_and_css_completeness` passes).

### 6. Phase A Implementation Checklist
- [x] Create `src/spread/pairs.py` (`PairOpportunity`, `ml_parity`, `ml_spread_middle`, `spread_ladder_middle`, `scan_kalshi_pairs`).
- [x] Add `pair_opportunities` schema & helpers in `src/spread/db.py`.
- [x] Add guarded pair-leg execution in `src/spread/kalshi.py` preserving all `prod`/`paper` safety checks.
- [x] Add `/pairs`, `/pairs/scan`, `/pairs/{pair_key}/leg/{leg_num}/bet`, `/pairs/{pair_key}/dismiss|restore` in `src/spread/app.py`.
- [x] Add `src/spread/templates/partials/pairs.html`, Leads toggle + scan button in `index.html`, and any missing utilities in `app.css`.
- [x] Add `tests/test_phase6_pairs.py` covering 0-credit guarantee (assert Odds API client never called), ML parity arb, ML vs `-1.5` inversion + NBA/NFL 1-pt middle math, NFL 3-pt ladder middle, fractional `$0.0001` fee math, DB persistence/expiry, and HTTP routes/modal checks.
- [x] Run `ruff`, `node --check`, `mypy`, and full `pytest -v`.

---

## Phase B — Fair-Anchored Maker Scalp / Take-Profit Helper

### Goal
Capture bid-ask spread and accelerate small-bankroll turnover **without** taking blind two-sided inventory risk, by entering sharp +EV directional Maker bids and resting a Maker sell above both entry cost and sharp fair value.

### Core Design
1. **Fair-Anchored Scalp Calculator (`src/spread/strategy.py`):**
   - Add `compute_scalp_target(entry_price, contracts, fair_prob, current_bid, current_ask, min_profit_cents=2, fee_coeff=..., subcent=...)`:
     - Suggests a `post_only` limit sell price on the active side: e.g., `max(entry + 0.02, fair_prob + 0.01)` clamped below competing asks (`ask - 0.01`) unless book already sits higher.
     - Computes exact entry + exit Kalshi fees (whole-cent or `$0.0001`) and displays net locked scalp profit (`+$X.XX` and ROI %).
2. **Resting Maker Sell Support (`src/spread/kalshi.py`, `src/spread/paper.py`):**
   - Extend `KalshiClient.close_position(..., post_only: bool = False)` to include `"post_only": True` on prod limit exits when requested, record exit intent cleanly, and validate against crossing live best bid on the outcome side.
   - Add **paper-mode resting sell simulation** in `db.py` / `paper.py`: allow resting `SELL` paper orders (`order_action = 'sell'`) that fill asynchronously via `try_fill_resting_paper_orders_for_quote()` and `settle_paper_markets()` whenever live market bid reaches/exceeds the exit limit, computing realized round-trip P&L (`exit_proceeds - entry_cost - entry_fee - exit_fee`).
3. **1-Click Position UI & Opt-In Auto-Scalp (`positions.html`, `stream.py`, `config.py`):**
   - Upgrade `src/spread/templates/partials/positions.html` with a **"List Maker Exit (+X¢)"** quick-fill / submit control showing net round-trip profit after entry + exit fees.
   - Add opt-in config settings (all disabled by default):
     - `SPREAD_AUTO_SCALP_ENABLED=false`
     - `SPREAD_SCALP_MIN_PROFIT_CENTS=2`
     - `SPREAD_SCALP_CANCEL_BEFORE_START_MINS=10` (optional guard to cancel unfilled take-profits before live variance begins and hold the +EV ticket to settlement instead).
   - Hook fill events in `stream.py::_process_ws_payload()` (`prod`) and `paper.py` (`paper`) so an automated take-profit order is only submitted after a sharp-anchored entry fills and satisfies minimum net scalp profit.
4. **Scalp vs. Hold Analytics (`src/spread/analytics.py`, `history.html`):**
   - Split History diagnostics into **Scalped (`closed`)** vs **Held (`settled`)** cohorts: compare realized ROI, annualized/weekly capital turnover, average lockup hours, and realized scalp P&L vs original held `Expected EV`.

### Phase B Implementation Checklist
- [ ] Add `compute_scalp_target()` and round-trip fee helper in `src/spread/strategy.py`.
- [ ] Add `post_only` exit option in `kalshi.py::close_position()` and resting paper sell order handling in `db.py` & `paper.py`.
- [ ] Add scalp config flags (`SPREAD_AUTO_SCALP_ENABLED=false`, etc.) in `src/spread/config.py` & `.env.example`.
- [ ] Wire 1-click **"List Maker Exit"** in `positions.html` / `app.py`, plus opt-in fill-triggered auto-scalp & pre-start cancel check in `stream.py` / `paper.py`.
- [ ] Add Scalped vs Held breakdown metrics in `analytics.py` & `history.html`.
- [ ] Add comprehensive unit + paper/prod simulation tests and pass `ruff`, `node --check`, `mypy`, and `pytest`.

---

## Phase C — Fair-Anchored Two-Sided Maker Quoting Engine

### Goal
Continuously quote **both sides** (`YES bid` + `NO bid`) on wide, liquid Kalshi sports markets, anchored strictly to sharp sportsbook fair value with real-time inventory skewing and automated kill-switches against news/stale-quote adverse selection.

### Core Design
1. **Fair-Anchored Quoting & Inventory Skew (`src/spread/quoter.py`):**
   - For configured eligible markets (`book_width >= SPREAD_MM_MIN_WIDTH_CENTS`, sufficient time before `commence_time`, fresh sharp `fair_prob`):
     - Compute `yes_bid` and `no_bid` strictly inside the spread such that:
       1. `yes_bid + no_bid + combined_maker_fees <= $0.99` (positive guaranteed pair margin when both legs fill).
       2. Neither single quote sits above `fair_prob - safety_buffer`, so even a one-sided fill remains tolerable relative to sharp consensus.
     - **Inventory Skewing:** Track net directional inventory (`net_yes - net_no`). When YES fills first, widen/lower `yes_bid` and tighten `no_bid` toward `1.00 - avg_yes_entry - target_margin` to flatten the pair into a locked `$1.00` settlement without chasing negative-EV fills.
2. **Scoped Exception to `PREVENT_DUPLICATE_TICKER` (`src/spread/kalshi.py`, `src/spread/db.py`):**
   - Keep `PREVENT_DUPLICATE_TICKER=true` unchanged for all directional & Phase A/B orders.
   - Add an explicit quote-manager guardrail path allowing at most **1 active YES resting quote and 1 active NO resting quote** per whitelisted market, strictly capped by `SPREAD_MM_MAX_MARKET_DOLLARS`, `SPREAD_MM_MAX_CONCURRENT_MARKETS`, and existing portfolio cash reserve / daily spend limits.
3. **WebSocket Kill-Switches & Requote Loop (`src/spread/stream.py`, `src/spread/config.py`):**
   - Subscribe quoted markets on Kalshi WS (`stream.py`) and enforce non-negotiable circuit breakers:
     - **Rapid Move / Toxic Flow Guard:** Cancel both resting quotes immediately if market midpoint shifts `>= SPREAD_MM_TOXIC_JUMP_CENTS` within `60s`.
     - **Pre-Game Cutoff:** Automatically cancel all unhedged/resting MM quotes `SPREAD_MM_CUTOFF_MINS` before `commence_time`.
     - **Disconnect & Daily Loss Kill-Switch:** Cancel resting quotes on WS drop/reconnect stale state, and halt quoting if daily MM loss breaches `SPREAD_MM_MAX_DAILY_LOSS`.
4. **Telemetry & Mandatory Paper Validation (`src/spread/analytics.py`):**
   - Tag MM orders distinctly (`strategy = 'mm_twosided'`) and decompose realized P&L into **Paired Spread Capture** vs **Unpaired/Skewed Inventory P&L**.
   - **Go-Live Gate:** Keep `SPREAD_MM_ENABLED=false` by default; require ≥ 100 simulated `paper` round-trips showing positive net spread capture after adverse-selection losses before enabling in `prod`.

### Phase C Implementation Checklist
- [ ] Create `src/spread/quoter.py` (fair-anchored two-sided quote pricing, skew logic, market eligibility filters).
- [ ] Add `SPREAD_MM_*` risk caps and kill-switch settings in `src/spread/config.py` & `.env.example` (all defaulting to off/safe caps).
- [ ] Add scoped two-sided quote accounting and hard per-market exposure caps in `src/spread/kalshi.py` & `src/spread/db.py`.
- [ ] Wire WS tick-driven requote & kill-switches (rapid move cancel, pre-game cancel, disconnect cancel, daily stop) in `src/spread/stream.py`.
- [ ] Add paired vs unpaired MM attribution in `src/spread/analytics.py` & `history.html`.
- [ ] Validate across simulated paper tick streams (including adverse news jump scenarios) and pass `ruff`, `node --check`, `mypy`, and `pytest`.
