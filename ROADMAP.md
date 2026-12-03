# Spread — Repository Audit & Improvement Roadmap

> **Target Architecture**
> - **Scope:** Full-stack audit prioritized by financial, security, and correctness risk.
> - **Trading Modes:** Drop `demo` mode; keep **`prod`** (real money) + **`paper`** (read-only live `prod` REST/WS market feeds with real fill & settlement simulation).
> - **Scanning & Automation:** Manual order placement; fix and wire up quota-aware background [`src/spread/watcher.py`](src/spread/watcher.py) + per-sport manual scan controls, strictly protecting the **500 req/month** Odds API quota.
> - **Risk Guardrails:** Strict **fail-closed** pre-trade checks (resting buys + fills in daily spend, duplicate check against live Kalshi orders + positions, server-side `min_net_edge` on fresh quotes, concurrency mutex).
> - **Edge Discovery:** Expand to two-sided (**YES & NO**) scanning and execution, plus fix pagination, team/date matching, and exact Kalshi fee rounding.
> - **Deployment:** **Single-owner publicly hosted web app** (strong login or reverse-proxy SSO, CSRF protection, authenticated/removed webhooks, TLS/ASGI hardening, SQLite WAL + backups).

---

## Executive Summary

| Priority | Category | Headline Issues Found |
| :--- | :--- | :--- |
| **P0** | Financial Safety, Guardrails & Security | Missing auth/CSRF on public endpoints; unauthenticated price-poisoning webhook; XSS in HTML responses; unimplemented `PREVENT_DUPLICATE_TICKER`; 10,000× shard balance unit bug; `paper` mode losing principal on close & hitting `demo` feeds; no order mutex; `amend_order` bypassing daily spend & reserve caps; `spread.db` committed in git. |
| **P1** | Correctness, Odds Quota & DB Reliability | Odds API burns ~12 credits/click & misses `pinnacle`; Kalshi market pagination truncates at 200; broken `watcher.py` & `spread` CLI; SQLite `NOT NULL` schema drift & missing WAL mode; `date_matches` DST bug; fragile team/game matching; stale edges never expire; YES-only scanning misses spread/total `NO` edges. |
| **P2** | Paper Simulator, Streaming & UX | No paper fill or settlement engine; HTMX 10s/15s polling wipes user form inputs; "Scan Now" broken on Positions/Orders tabs; WebSocket never unsubscribes & blocks event loop; N+1 `hydrate_quote()` REST calls; duplicate balance/spend calls on `/` load. |
| **P3** | Architecture, Testing & Ops | Centralized validated config; single-owner production deployment setup (HTTPS, backups, logging cleanup); `pytest` test suite + `ruff` / type checking + `README.md`. |

---

## P0 — Phase 1: Financial Safety, Security & Data-Loss Fixes

Address these before exposing the app publicly or scaling real-money `prod` capital.

### 1. Public Web Security (Auth, CSRF, Webhook Spoofing, XSS, Git Hygiene)
- [x] **Single-owner authentication (`src/spread/security.py`, `src/spread/app.py`):** Protect all routes (except `/healthz` and `/login`) via built-in signed `HttpOnly` session cookie login (`scrypt` password hash) or reverse-proxy SSO (`SPREAD_AUTH_MODE=proxy`), failing closed (`503`) if auth secrets are missing.
- [x] **CSRF protection & security headers:** Enforce `Origin`/`Referer` + `X-CSRF-Token` validation on all mutating `POST`/`PUT`/`PATCH`/`DELETE` requests (wired to HTMX via `hx-headers` on `<body>`), plus `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: same-origin`, and `Cache-Control: no-store`.
- [x] **Remove unauthenticated quote-poisoning webhook:** Delete `POST /webhooks/kalshi` from [`src/spread/app.py`](src/spread/app.py) so untrusted callers cannot overwrite `kalshi_snapshots`.
- [x] **Fix XSS & error leakage in `place_bet`:** Replace f-string `HTMLResponse` interpolation in [`src/spread/app.py`](src/spread/app.py) with auto-escaped Jinja2 rendering (`partials/bet_result.html`), keeping tracebacks in server logs only.
- [x] **Git hygiene (`.gitignore`, `.env.example`, untrack `spread.db`):** Ignore `*.db`, `*.db-journal`, `*.db-wal`, `*.db-shm`, `.venv/`, `.pytest_cache/`, `.ruff_cache/`; run `git rm --cached spread.db` without deleting the local database; document `TRADING_MODE` and auth env vars in [`.env.example`](.env.example).

### 2. Shard Balance 10,000× Unit Mismatch
- [x] **Fix cents vs dollars parsing (`src/spread/kalshi.py`):** Standardize `_parse_amount_cents()` so `balance` (cents) and `balance_dollars` (dollars) are never multiplied by `100` twice in `_get_shard_cash_cents()`.

### 3. Strict Fail-Closed Risk Guardrails & Race Conditions
- [x] **Implement `PREVENT_DUPLICATE_TICKER`:** Enforce duplicate-ticker checks against live Kalshi resting orders (`GET /portfolio/orders`) + active positions (`GET /portfolio/positions`) in `prod` (and `paper_orders` in `paper`), failing closed on API errors.
- [x] **Execution mutex:** Guard `check guardrails -> submit order -> persist DB` inside `KalshiClient._order_lock` (always acquired outside `self._lock`) so concurrent requests cannot race past spend, reserve, or duplicate limits.
- [x] **Fail-closed committed daily spend:** Move spend aggregation out of [`src/spread/db.py`](src/spread/db.py) into [`src/spread/kalshi.py`](src/spread/kalshi.py); sum today's buy fills + resting buy exposure, and fail closed (`RuntimeError`) when Kalshi verification fails in `prod`.
- [x] **Enforce server-side `fair_prob`, fresh live quote & `min_net_edge`:** Drop hidden client-submitted `price` and `fair_prob` form fields in [`src/spread/app.py`](src/spread/app.py) and [`src/spread/templates/partials/edges.html`](src/spread/templates/partials/edges.html); fetch `fair_prob` and `commence_time` from SQLite (rejecting started games), fetch a fresh quote from Kalshi pre-trade, compute exact rounded-up Kalshi fees, and reject orders below `StrategyConfig.min_net_edge`.
- [x] **Harden `amend_order` & `close_position`:** Enforce incremental daily spend, cash reserve, and shard funding in `amend_order` (updating local `orders` on success and rejecting fractional qty in `paper`); pass non-zero `required_dollars` when closing a `NO` position in `prod`.

### 4. Drop `demo` Mode & Fix `paper` Accounting / Feed Routing
- [x] **Drop `demo` mode:** Allow only `TRADING_MODE in {"paper", "prod"}` (treating legacy `"demo"` as `"paper"` safely). Route `paper` read-only to live `prod` REST/WS endpoints ([`src/spread/kalshi.py`](src/spread/kalshi.py), [`src/spread/stream.py`](src/spread/stream.py)) with a hard guard blocking all non-`GET` Kalshi calls while `TRADING_MODE != "prod"`.
- [x] **Fix `paper` cash principal-on-close & partial close (`src/spread/db.py`):** Subtract `cost_dollars` in `get_paper_cash()` only for active (`resting`, `filled`) orders while adding realized `settled_pnl_dollars` for `closed`/`settled` rows; add FIFO `contracts` splitting in `close_paper_position()`.

### 5. SQLite Schema Migration, WAL Concurrency & Quota DB Unification
- [x] **SQLite WAL, busy timeout, migration & indexes (`src/spread/db.py`, `src/spread/quota.py`):** Enable `PRAGMA journal_mode=WAL`, `PRAGMA busy_timeout=5000`, `PRAGMA synchronous=NORMAL`; rebuild existing `kalshi_snapshots` tables whose `last_ask` is `NOT NULL` into nullable `last_ask`; add performance indexes; route [`src/spread/quota.py`](src/spread/quota.py) through `db.get_conn()` so it honors `SPREAD_DB_PATH`.

---

## P1 — Phase 2: Odds API Quota Protection, Two-Sided Scanner & Broken Modules

### 6. Protect the 500/Month Odds API Quota
- [x] **Kalshi-first gating (free):** Fetch open Kalshi markets first and skip calling The Odds API for sports with zero upcoming/liquid Kalshi markets.
- [x] **Switch `regions=us` to `bookmakers=`:** Query sharp + US books (`pinnacle,circa,lowvig,betonlineag,fanduel,draftkings,betmgm,caesars`) so Pinnacle (`eu`) is included at single-region credit cost.
- [x] **Per-sport & per-market scan controls + live quota feedback:** Let users pick sports/markets to scan, preview exact credit cost before clicking, and update the header quota pill via HTMX OOB swap after `/scan`.
- [x] **Hard daily credit cap & cooldown enforcement:** Track daily credits spent in SQLite, cap automated scans, add a watcher pause toggle, and require explicit override to rescan inside cooldown.

### 7. Fix Truncation, Matching, DST, Exact Fees & Two-Sided (`YES`/`NO`) Scanning
- [x] **Cursor pagination:** Loop on `cursor` in `fetch_kalshi_markets()`, `/portfolio/orders`, and `/portfolio/positions`.
- [x] **DST timezone fix:** Replace hardcoded `timedelta(hours=5)` in `date_matches()` ([`src/spread/scanner.py`](src/spread/scanner.py)) with `ZoneInfo("America/New_York")`.
- [x] **Robust two-team & multi-word mascot matching:** Fix multi-word mascot splitting (`Trail Blazers`, `Blue Jackets`, `Golden Knights`, etc.) and verify both teams (plus Kalshi ticker codes) on ML, Spreads, and Totals.
- [x] **Two-sided (`YES` & `NO`) scanning and execution:** Evaluate both `YES` (`yes_ask`) and `NO` (`no_ask` / `1 - yes_bid`), key `edges` by `(kalshi_ticker, side)`, and support placing/amending/labeling both `YES` and `NO` orders in [`src/spread/kalshi.py`](src/spread/kalshi.py) and templates ([`src/spread/templates/partials/orders.html`](src/spread/templates/partials/orders.html)).
- [x] **Exact fee rounding & power/Shin devigging:** Use exact cent-rounded-up Kalshi fees for both scanner screening and sizing, and upgrade `devig_two_way()` to power/Shin devigging.
- [x] **Expire stale edges on rescan:** Archive/expire open edges for rescanned sports when they no longer appear in the latest scan.

### 8. Repair Broken Modules (`watcher.py` & `spread` CLI)
- [x] **Fix & wire `src/spread/watcher.py`:** Fix `SPORT_SERIES_MAP` import, `fetch_kalshi_markets(client, series)`, and `db.upsert_kalshi_snapshot()` argument order; cover ML/SPREAD/TOTAL; honor daily quota limits; manage via FastAPI `lifespan`.
- [x] **Implement `spread` CLI entrypoint:** Add `main()` in [`src/spread/__init__.py`](src/spread/__init__.py) matching `pyproject.toml`.

---

## P2 — Phase 3: Paper Simulator, Streaming & Dashboard UX

### 9. Complete Paper Trading Fill & Settlement Simulator
- [x] **Live quote fill engine:** Fill taker paper orders immediately against live ask; transition resting maker paper orders from `resting` to `filled` when live quotes cross order price.
- [x] **Automated settlement & stats:** Poll Kalshi `/markets/{ticker}` for filled paper orders post-`commence_time`, settle finalized markets at `$1.00`/`$0.00`, compute realized PnL / win rate / CLV, and show live mark-to-market paper portfolio value in the KPI bar.

### 10. WebSocket Streaming & Rate-Limit Fixes
- [x] **Managed async WS task:** Replace daemon thread in [`src/spread/stream.py`](src/spread/stream.py) with a managed `asyncio.Task` in FastAPI `lifespan` and offload SQLite operations via `asyncio.to_thread()`.
- [x] **Unsubscribe stale tickers & subscribe fills:** Exclude expired edges, watch active positions, send WS `unsubscribe` messages when tickers leave `desired`, and subscribe to authenticated `fill`/`user_orders` channels in `prod`.
- [x] **Eliminate N+1 `hydrate_quote()` REST storms & coarse HTTP lock:** Cache metadata hydration (`meta_hydrated_at`) / batch `/markets?tickers=...` calls and remove coarse locking around pooled `httpx.Client` requests.
- [x] **Fix double KPI fetch & formatting:** Remove duplicate balance/spend fetch in `dashboard()` ([`src/spread/app.py`](src/spread/app.py)) and ensure consistent `$0.00` formatting.

### 11. Dashboard UX & HTMX Fixes
- [x] **Prevent polling from wiping active inputs:** Pause HTMX polling while form inputs inside `#edge-list`, `#active-positions`, or `#open-orders` have focus (or patch only live quote/PnL values in-place).
- [x] **Fix "Scan Now" across tabs:** Target `#view-content` (switching active tab to `leads`) or move scan controls into the Leads panel.
- [x] **UI polish:** Move `updateEdgeCard()` into `index.html` / static JS, preserve `(bid / ask)` when toggling Maker/Taker, sync `dismissed_count` via OOB swap, sanitize DOM card IDs, and add a confirmation summary before real-money `prod` orders.

---

## P3 — Phase 4: Config, Production Ops, Testing & Docs

### 12. Config, Logging & API Host Hygiene
- [x] **Centralized `config.py`:** Consolidate env parsing & startup validation; clean up leftover `DEBUG` logging; reconcile Kalshi API host/endpoint paths (`external-api.kalshi.com` vs `api.elections.kalshi.com`).

### 13. Single-Owner Public Deployment & Ops
- [x] **Deployment & TLS:** Add Caddy/Nginx reverse-proxy config with TLS, security headers (`HSTS`, `CSP`), and rate limiting; document `uvicorn --workers 1` under `systemd`/Docker.
- [x] **Backups & static assets:** Add automated SQLite online backup (`sqlite3 .backup` / Litestream) and bundle built CSS instead of runtime `cdn.tailwindcss.com`.

### 14. Automated Tests, Linting & Docs
- [x] **Full `pytest` + `ruff` + type-check suite & `README.md`:** Expand tests across guardrails, shard math, scanner matching/devigging/fees, paper simulation, auth/CSRF, and document setup & production ops.

---

## Phase 5: Alerts, Kelly Sizing & Analytics

### 15. Outbound Push Alerts
- [x] **`alerts.py` + `alert_log` deduplication:** Support `ntfy`, `Discord`, `Telegram`, and generic JSON webhooks for high-edge triggers, order fills, settlements, and quota thresholds with cooldown/re-arm logic and header toggle/test UI.

### 16. Fractional Kelly Sizing & Orderbook Depth Preview
- [x] **Bankroll-aware Kelly & Book Depth:** Compute fee-adjusted fractional Kelly stakes & expected dollar EV per strategy card, expose on-demand Kalshi orderbook depth (`/edges/{ticker}/book`), and add opt-in `SPREAD_ENFORCE_TAKER_DEPTH` protection.

### 17. Performance Analytics, Trade Journal & Pre-Game CLV
- [x] **`History` tab, `analytics.py`, & true pre-game CLV:** Capture closing lines prior to `commence_time` across both `paper` and `prod` modes, sync `prod` settlements, render inline SVG equity curves, aggregate segmented ROI/CLV, and export formula-safe CSV.
