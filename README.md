# Spread

Single-owner Kalshi vs. sportsbook edge scanner, live orderbook streamer, paper trading simulator, and guarded manual execution dashboard built with FastAPI, HTMX, and SQLite (WAL).

## Architecture Overview

- **Trading Modes (`TRADING_MODE`):**
  - `paper` (default): Connects to live read-only `prod` Kalshi public market feeds & WebSocket orderbook deltas, simulates taker/maker fills, settles closed markets, and tracks CLV / win rate / mark-to-market equity in SQLite.
  - `prod`: Places authenticated real-money orders on Kalshi behind strict fail-closed bankroll and risk guardrails. (`demo` is deprecated and resolves to `paper`.)
- **Centralized Config (`spread.config`):** Loads `.env`, validates numeric bounds and URLs, configures structured logging, and runs startup validation checks (`Settings.validate_startup()`).
- **Zero-CDN Styling:** Serves a prebuilt stylesheet at `/static/app.css` (compatible with strict CSP and unauthenticated `/login` rendering).

## Quick Start (Local)

1. Install dependencies with `uv`:
   ```bash
   uv sync
   ```
2. Copy `.env.example` to `.env` and configure secrets:
   ```bash
   cp .env.example .env
   ```
3. Generate signing secret and admin password hash:
   ```bash
   .venv/bin/python -m spread.security generate-secret
   .venv/bin/python -m spread.security hash-password
   ```
   Put those into `SPREAD_SECRET_KEY` and `SPREAD_ADMIN_PASSWORD_HASH` in `.env`.
   For plain `http://127.0.0.1:8000` local testing without TLS, set `SPREAD_COOKIE_SECURE=false`.
4. Launch the server (single worker required):
   ```bash
   .venv/bin/spread --host 127.0.0.1 --port 8000
   ```
   Open [http://127.0.0.1:8000](http://127.0.0.1:8000) and sign in at `/login`.

## Risk Guardrails (`TRADING_MODE=prod`)

- `MAX_ORDER_DOLLARS` (default `5.00`): Maximum notional per single order.
- `MAX_DAILY_SPEND_DOLLARS` (default `15.00`): Daily cumulative spend cap across filled and resting orders.
- `MIN_CASH_RESERVE_DOLLARS` (default `10.00`): Minimum Kalshi available cash reserve required after placing an order.
- `PREVENT_DUPLICATE_TICKER` (default `true`): Blocks duplicate open position / resting exposure on the same ticker unless explicitly closing/reducing.
- **Two-Sided Order Placement & Server-Side Edge Floor:** Supports both `YES` and `NO` edges, validates integer contracts server-side, checks current orderbook net edge against exact Kalshi fee formula, and pops a confirmation modal (`#prod-confirm-modal`) before live submission.
- **Fail-Closed Startup:** `TRADING_MODE=prod` requires `KALSHI_API_KEY_ID` and a readable `KALSHI_PRIVATE_KEY_PATH`.

## Protecting the 500 Credits/Month Odds API Quota

- **Kalshi-First Pre-Filter:** Sports without open Kalshi markets skip Odds API requests automatically (costing `0` credits).
- **Bookmaker Filtering & Credit Caps:** Sends targeted `bookmakers=` parameter (`ODDS_BOOKMAKERS`), enforces `ODDS_DAILY_MAX_CREDITS` (default `16`) and `ODDS_MONTHLY_BUDGET` (default `500`), and records actual `x-requests-last` / `x-requests-remaining` usage in SQLite (`odds_credit_usage`).
- **Selective UI Controls:** Filter scans by specific sport (`NBA`, `NFL`, `NCAAB`, `NHL`), market type (`ML`, `SPREAD`, `TOTAL`), and minimum net edge, with real-time estimated credit cost preview.
- **Trigger Watcher (Default OFF):** `SPREAD_WATCHER_ENABLED=false` ensures zero background Odds API calls unless explicitly enabled via config or dashboard toggle.

## Kalshi API Hosts

- `KALSHI_API_BASE` (default `https://external-api.kalshi.com/trade-api/v2`): Authenticated portfolio/order endpoints.
- `KALSHI_PUBLIC_API_BASE` (default `https://api.elections.kalshi.com/trade-api/v2`): Public read-only market metadata, orderbook depth, and batch quotes.
- `KALSHI_WS_URL` (default `wss://api.elections.kalshi.com/trade-api/ws/v2`): Live orderbook/ticker/fill WebSocket stream.

## Fractional Kelly Sizing & Orderbook Depth

- **Quarter-Kelly Default (`SPREAD_KELLY_FRACTION=0.25`):** Computes fee-adjusted binary Kelly sizing per card (`Maker` vs. `Taker`) against active bankroll, remaining daily budget, and cash reserve above `MIN_CASH_RESERVE_DOLLARS`.
- **On-Demand Book Depth:** Click **Book Depth** on any edge card (`GET /edges/{ticker}/book`) to inspect live top-3 resting bids and mirror asks without extra scan-time requests. Set `SPREAD_ENFORCE_TAKER_DEPTH=true` to block taker orders exceeding available ask liquidity at limit price.

## Outbound Push Alerts

Configure `SPREAD_ALERTS_ENABLED=true` with `SPREAD_ALERT_PROVIDER` (`ntfy`, `discord`, `telegram`, or `webhook`) and toggle/test from the dashboard header:

```ini
SPREAD_ALERTS_ENABLED=true
SPREAD_ALERT_PROVIDER=ntfy
SPREAD_ALERT_URL=https://ntfy.sh/your-private-spread-topic
# SPREAD_ALERT_TOKEN=tk_your_ntfy_access_token
SPREAD_ALERT_MIN_EDGE=0.035
SPREAD_ALERT_COOLDOWN_MINUTES=60
SPREAD_ALERT_REARM_DELTA=0.02
```

- Deduplicates edge alerts by `(kalshi_ticker, side)` with cooldown and edge-improvement re-arm, sends one-shot notifications on fills and settlements, and warns at `80%` / `100%` daily or monthly Odds API quota usage.

## Performance Analytics, Trade Journal & Pre-Game CLV

- Open the **History** tab to inspect realized P&L, ROI %, win rate, fees paid, inline SVG cumulative P&L curve, and breakdowns by Sport, Market, Strategy, and Side across both `paper` and `prod` modes.
- Pre-game closing lines are snapshotted near `commence_time` before settlement, preserving true pre-tipoff CLV. Use **Export CSV** (`/history/export.csv`) for spreadsheet analysis.

## Production Deployment

Spread **must** run with a single worker (`--workers 1`) because SQLite WAL writes, the Kalshi WebSocket stream controller, the trigger watcher, and the paper settlement simulator all coordinate inside one asyncio event loop.

### systemd + Caddy (TLS & Security Headers)

Deployment unit templates live under [deploy/](deploy/):

- [deploy/spread.service](deploy/spread.service): Runs `uvicorn spread.app:app --host 127.0.0.1 --port 8000 --workers 1 --proxy-headers` as non-root user `spread`.
- [deploy/Caddyfile](deploy/Caddyfile): Terminates TLS automatically, proxies to `127.0.0.1:8000`, and adds `Strict-Transport-Security`, `Content-Security-Policy`, `X-Content-Type-Options`, `X-Frame-Options`, and `Referrer-Policy`.
- [deploy/spread-backup.service](deploy/spread-backup.service) and [deploy/spread-backup.timer](deploy/spread-backup.timer): Runs daily online SQLite backups.

Ensure `.env` uses `SPREAD_COOKIE_SECURE=true` (and `SPREAD_AUTH_MODE=password` or `proxy`) behind TLS.

### Docker Compose

Update `reverse_proxy 127.0.0.1:8000` in [deploy/Caddyfile](deploy/Caddyfile) to `reverse_proxy spread:8000` (and set your domain), then run:

```bash
docker compose up -d --build
```

## Hot Online SQLite Backups

Run a hot online backup (`sqlite3.Connection.backup()`, verified with `PRAGMA integrity_check` and pruned by `SPREAD_BACKUP_RETAIN`):

```bash
.venv/bin/python -m spread.backup
# Custom destination & retention:
.venv/bin/python -m spread.backup --db spread.db --dir backups --retain 14
```

## Testing & Linting

Run the full test suite (stdlib `unittest` compatible with or without dev extras):

```bash
.venv/bin/python -m unittest discover -s tests -v
```

With dev dependencies installed (`uv sync --group dev`):

```bash
uv run pytest
uv run ruff check src tests
uv run mypy src
```

## CI/CD & Releases

Workflows under [.github/workflows/](.github/workflows/) implement tag-driven SemVer releases:

- **CI ([ci.yml](.github/workflows/ci.yml)):** Runs on pushes and PRs to `main` (`ruff`, advisory `mypy`, `pytest`, CLI `--help` smoke checks, and Docker build validation).
- **One-Click Bump & Release ([bump.yml](.github/workflows/bump.yml)):** Run via **Actions → Bump & Release → Run workflow** (`patch` / `minor` / `major`, with optional `dry_run` preview). It updates `pyproject.toml` + `uv.lock`, runs `ruff` + `pytest`, pushes `main` + `vX.Y.Z`, and invokes `release.yml`.
- **Manual Tag Release ([release.yml](.github/workflows/release.yml)):** Pushing a `v*.*.*` tag automatically validates `pyproject.toml` version parity, builds wheels/sdists (`uv build`), pushes `ghcr.io/rieger07/spread:<version>` (and `:latest`), and creates a GitHub Release with notes from [.github/release.yml](.github/release.yml):
  ```bash
  git tag -a v0.2.0 -m "Release v0.2.0"
  git push origin main v0.2.0
  ```
- **Dependabot ([dependabot.yml](.github/dependabot.yml)):** Opens weekly grouped PRs on Mondays for Python (`uv`), GitHub Actions (`github-actions`), `Dockerfile` (`docker`), and [docker-compose.yml](docker-compose.yml) (`docker-compose`).
