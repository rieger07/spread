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
- `MAX_DAILY_SPEND_PCT` (default `0`, range `0`–`100`): Optional percentage-of-bankroll daily spend cap; when `> 0`, the effective daily cap is `min(MAX_DAILY_SPEND_DOLLARS, bankroll * pct / 100)`.
- `MIN_CASH_RESERVE_DOLLARS` (default `10.00`): Minimum Kalshi available cash reserve required after placing an order.
- `PREVENT_DUPLICATE_TICKER` (default `true`): Blocks duplicate open position / resting exposure on the same ticker unless explicitly closing/reducing.
- **Two-Sided Order Placement & Server-Side Edge Floor:** Supports both `YES` and `NO` edges, validates integer contracts server-side, checks current orderbook net edge against exact Kalshi fee formula, and pops a confirmation modal (`#prod-confirm-modal`) before live submission.
- **Fail-Closed Startup:** `TRADING_MODE=prod` requires `KALSHI_API_KEY_ID` and a readable `KALSHI_PRIVATE_KEY_PATH`.

## Protecting the 500 Credits/Month Odds API Quota

- **Kalshi-First Pre-Filter:** Sports without open Kalshi markets skip Odds API requests automatically (costing `0` credits).
- **Bookmaker Filtering & Credit Caps:** Sends targeted `bookmakers=` parameter (`ODDS_BOOKMAKERS`), enforces `ODDS_DAILY_MAX_CREDITS` (default `16`) and `ODDS_MONTHLY_BUDGET` (default `500`), and records actual `x-requests-last` / `x-requests-remaining` usage in SQLite (`odds_credit_usage`).
- **Selective UI Controls:** Filter scans by specific sport (`NBA`, `NFL`, `NCAAB`, `NHL`), market type (`ML`, `SPREAD`, `TOTAL`), and minimum net edge, with real-time estimated credit cost preview.
- **Weekly Schedule Tab (`0` Credits):** 5th top-level **Schedule** tab combining 7-day ESPN slates and open Kalshi market availability (`ML`/`SPREAD`/`TOTAL`), tipoff-wave scan windows, and one-click Scan Now bar loading (`SPREAD_SCHEDULE_ENABLED=true`).
- **Trigger Watcher & Pre-Tip Window Gate:** `SPREAD_WATCHER_ENABLED=false` ensures zero background Odds API calls unless explicitly enabled via config or dashboard toggle. When enabled, the fail-closed **Pre-Tip Window Gate** (`SPREAD_WATCHER_WINDOW_GATE_ENABLED=true`, default `15m`–`4h` before tipoff, tunable in App Settings) blocks out-of-window scans.

## Kalshi API Hosts

- `KALSHI_API_BASE` (default `https://external-api.kalshi.com/trade-api/v2`): Authenticated portfolio/order endpoints.
- `KALSHI_PUBLIC_API_BASE` (default `https://api.elections.kalshi.com/trade-api/v2`): Public read-only market metadata, orderbook depth, and batch quotes.
- `KALSHI_WS_URL` (default `wss://api.elections.kalshi.com/trade-api/ws/v2`): Live orderbook/ticker/fill WebSocket stream.

## Fractional Kelly Sizing & Orderbook Depth

- **Quarter-Kelly Default (`SPREAD_KELLY_FRACTION=0.25`):** Computes fee-adjusted binary Kelly sizing per card (`Maker` vs. `Taker`) against active bankroll, remaining daily budget, and cash reserve above `MIN_CASH_RESERVE_DOLLARS`.
- **On-Demand Book Depth:** Click **Book Depth** on any edge card (`GET /edges/{ticker}/book`) to inspect live top-3 resting bids and mirror asks without extra scan-time requests. Set `SPREAD_ENFORCE_TAKER_DEPTH=true` to block taker orders exceeding available ask liquidity at limit price.

## Outbound Push Alerts

Configure `SPREAD_ALERTS_ENABLED=true` with `SPREAD_ALERT_PROVIDER` (`ntfy`, `discord`, `telegram`, or `webhook`) and toggle, test, or customize categories/thresholds from the dashboard header (`Alerts` / `Config` / `Test`):

```ini
SPREAD_ALERTS_ENABLED=true
SPREAD_ALERT_PROVIDER=ntfy
SPREAD_ALERT_URL=https://ntfy.sh/your-private-spread-topic
# SPREAD_PUBLIC_URL=https://spread.example.com
# SPREAD_ALERT_TOKEN=tk_your_ntfy_access_token
SPREAD_ALERT_MIN_EDGE=0.035
SPREAD_ALERT_COOLDOWN_MINUTES=60
SPREAD_ALERT_REARM_DELTA=0.02
SPREAD_ALERT_EDGE_MAX_LOCKUP_HOURS=48
# Optional quiet hours (display timezone, HH:MM-HH:MM) — suppresses low/default, bypassed by high/urgent
SPREAD_ALERT_QUIET_HOURS=
# Daily Slate summary & pre-tipoff scan window reminders (0 Odds API credits)
SPREAD_ALERT_SCHEDULE_ENABLED=true
SPREAD_ALERT_DAILY_SUMMARY_TIME=09:00
SPREAD_ALERT_TIPOFF_LEAD_MINS=90
SPREAD_ALERT_TIPOFF_KALSHI_ONLY=true
# Optional background 0-credit Kalshi Pair Watcher (only strict taker arbs bypass filters)
SPREAD_PAIR_WATCHER_ENABLED=false
SPREAD_ALERT_PAIR_MIN_EV=0.03
SPREAD_ALERT_PAIR_MIN_VOLUME=50
SPREAD_ALERT_PAIR_MAX_SPREAD_CENTS=10
SPREAD_ALERT_PAIR_MAX_LOCKUP_HOURS=24
SPREAD_ALERT_PAIR_COOLDOWN_MINUTES=360
```

- **Clickable Deep Links (`SPREAD_PUBLIC_URL` or Config Modal):** When set, notifications include an ntfy `Click` target and `Actions` buttons (`Open in Spread` + Kalshi market link(s), also appended to Discord/Telegram/Webhook alerts). Tapping an alert preserves the target tab/card across `/login` and highlights the focused card in Spread.
- **Priority Tiers (`urgent`, `high`, `default`, `low`):** Mapped across `ntfy` (`Priority` + contextual `Tags`), Discord, Telegram, and JSON webhooks. High/urgent alerts bypass optional quiet hours.
- **Trading & Execution:** Watcher directional edges and live WebSocket edge spikes include start countdowns and display-timezone kickoff times, filter by `SPREAD_ALERT_EDGE_MAX_LOCKUP_HOURS`, and skip dismissed/past-start markets. Daily Slate summaries and Pre-Tipoff wave reminders link directly to `/?tab=schedule` with `alert_log` deduplication. 0-credit Pair Watcher alerts emit only strict taker arbs and liquid/timely maker arbs/middles/condors, consolidated to the highest-EV pair per game with per-game cooldown (`SPREAD_ALERT_PAIR_COOLDOWN_MINUTES`) and dismissed-pair suppression. Paper/prod fills, external cancels, settlements, and 80%/100% Odds API quota warnings are also delivered.
- **Safety, System Health & Security:** Market Maker daily-loss halts (`urgent`), WS-disconnect quote cancels, prod gate blocks, auto-scalp/MM order placement failures, prolonged Kalshi WS outages + recovery (`SPREAD_ALERT_WS_OUTAGE_SECONDS`), repeated background loop failures (`SPREAD_ALERT_LOOP_ERROR_THRESHOLD`), startup notices, login lockouts/failures (`SPREAD_ALERT_LOGIN_FAILURE_THRESHOLD`), and unrecognized IP logins.
- **Dashboard Config Modal (`GET/POST /alerts/config`):** Persists Spread App URL, per-category toggles, edge/pair cooldown & lockup thresholds, quiet hours, and the 0-credit Pair Watcher toggle in SQLite (`alert_preferences`) across restarts.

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

[docker-compose.yml](docker-compose.yml) runs two containers: `spread` (`spread-app`, built from [Dockerfile](Dockerfile) as non-root user `spread` with a single `uvicorn` worker, `/healthz` healthcheck, and a persistent `spread_data` volume at `/data`) and `caddy` (`spread-caddy`, `caddy:2-alpine` handling TLS on ports `80`/`443` with `caddy_data` and `caddy_config` volumes).

Requires Docker Engine with the Compose v2 plugin (`docker compose`; substitute `docker-compose` if using the legacy standalone binary).

#### Production Setup (Spread + Caddy TLS)

1. **Create `.env` from the template** (must exist before running Compose because [docker-compose.yml](docker-compose.yml) loads it via `env_file`):
   ```bash
   cp .env.example .env
   ```
2. **Generate auth secrets and edit `.env`** (runs directly in the container, no local Python/`uv` needed):
   ```bash
   docker compose build spread
   docker compose run --rm --no-deps spread python -m spread.security generate-secret
   docker compose run --rm --no-deps spread python -m spread.security hash-password
   ```
   Set the generated values and API keys in `.env`:
   ```ini
   SPREAD_SECRET_KEY=<generated-secret>
   SPREAD_ADMIN_PASSWORD_HASH='scrypt$<salt>$<hash>'
   SPREAD_COOKIE_SECURE=true
   THE_ODDS_API_KEY=<your-odds-api-key>
   ```
   > **Note:** Wrap `SPREAD_ADMIN_PASSWORD_HASH` in **single quotes** (`'scrypt$...'`) in `.env` so Docker Compose does not interpolate the `$` segments. Leave `SPREAD_HOST`, `SPREAD_PORT`, `SPREAD_DB_PATH`, and `SPREAD_BACKUP_DIR` alone—[docker-compose.yml](docker-compose.yml) overrides them inside the container to bind `0.0.0.0:8000` and store `spread.db` and backups under `/data` (`spread_data`).
3. **Update [deploy/Caddyfile](deploy/Caddyfile) for your domain and Docker networking:**
   - Replace `spread.example.com` with your domain (with DNS pointed to this host and ports `80`/`443` reachable for automatic TLS).
   - Change `reverse_proxy 127.0.0.1:8000` to `reverse_proxy spread:8000`.
4. **Start the stack and verify health:**
   ```bash
   docker compose up -d --build
   docker compose ps
   docker compose logs -f spread
   ```
   Once `spread-app` reports `(healthy)`, open `https://<your-domain>` and sign in at `/login`.

#### Optional Configurations

- **Prebuilt GHCR Image:** To skip local builds, replace `build: .` in [docker-compose.yml](docker-compose.yml) with `image: ghcr.io/rieger07/spread:latest` (or a pinned release tag such as `ghcr.io/rieger07/spread:1.1.0`), then deploy with:
  ```bash
  docker compose pull && docker compose up -d
  ```
- **Live Trading (`TRADING_MODE=prod`) with Kalshi API Keys:** Mount your `.pem` private key read-only into the `spread` service (in [docker-compose.yml](docker-compose.yml) or a `docker-compose.override.yml`):
  ```yaml
  services:
    spread:
      volumes:
        - ./kalshi_private_key.pem:/run/secrets/kalshi_private_key.pem:ro
  ```
  Set `TRADING_MODE=prod`, `KALSHI_API_KEY_ID=<your-uuid-key-id>`, and `KALSHI_PRIVATE_KEY_PATH=/run/secrets/kalshi_private_key.pem` in `.env`. Because the container runs as the non-root `spread` user, ensure the host key file is readable by that UID/GID (check with `docker compose run --rm --no-deps spread id`).
- **Local HTTP Testing (Without Caddy / TLS):** To run locally on `http://127.0.0.1:8000` without ports `80`/`443` or a domain, set `SPREAD_COOKIE_SECURE=false` in `.env`, add a temporary `docker-compose.override.yml`:
  ```yaml
  services:
    spread:
      ports:
        - "127.0.0.1:8000:8000"
  ```
  and start only `spread`:
  ```bash
  docker compose up -d --build spread
  ```
  Open [http://127.0.0.1:8000](http://127.0.0.1:8000). Remove `docker-compose.override.yml` and restore `SPREAD_COOKIE_SECURE=true` before exposing behind Caddy TLS.

#### Common Operations

- **Hot online SQLite backup (and optional copy to host):**
  ```bash
  docker compose exec spread python -m spread.backup
  mkdir -p backups && docker compose cp spread:/data/backups/. ./backups/
  ```
- **Reload Caddy after editing [deploy/Caddyfile](deploy/Caddyfile):**
  ```bash
  docker compose exec caddy caddy reload --config /etc/caddy/Caddyfile
  ```
- **Update & rebuild:**
  ```bash
  git pull && docker compose up -d --build
  ```
  *(Or `docker compose pull && docker compose up -d` when using the GHCR image.)*
- **Stop containers (preserving SQLite data & TLS certs):**
  ```bash
  docker compose down
  ```
  Do **not** pass `-v` (`docker compose down -v`) unless you intend to delete the `spread_data`, `caddy_data`, and `caddy_config` volumes (including `spread.db` and backups).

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
