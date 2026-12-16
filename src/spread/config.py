"""Centralized configuration, validation, and structured logging for Spread."""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

from spread.time_utils import validate_timezone

logger = logging.getLogger(__name__)

DEFAULT_BOOKMAKERS = (
    "pinnacle,circa,lowvig,betonlineag,fanduel,draftkings,betmgm,caesars"
)

# Kalshi splits authenticated order-routing hosts from public/elections market-data hosts.
DEFAULT_KALSHI_TRADING_API_BASE = "https://external-api.kalshi.com/trade-api/v2"
DEFAULT_KALSHI_PUBLIC_API_BASE = "https://api.elections.kalshi.com/trade-api/v2"
DEFAULT_KALSHI_WS_URL = "wss://api.elections.kalshi.com/trade-api/ws/v2"
DEFAULT_KALSHI_WEB_URL = "https://kalshi.com"
DEFAULT_ODDS_API_BASE = "https://api.the-odds-api.com/v4/sports"

VALID_LOG_LEVELS = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"}
VALID_ALERT_PROVIDERS = {"", "ntfy", "discord", "telegram", "webhook"}


def resolve_trading_mode(raw: str | None) -> str:
    """Normalize and validate TRADING_MODE ('paper' or 'prod')."""
    if raw is None or not raw.strip():
        return "paper"
    val = raw.strip().lower()
    if val in ("prod", "paper"):
        return val
    if val == "demo":
        logger.warning(
            "TRADING_MODE='demo' is deprecated; defaulting to 'paper' against live prod feeds."
        )
        return "paper"
    raise ValueError(f"Unsupported TRADING_MODE: {raw!r}; expected 'paper' or 'prod'")


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    val = raw.strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"Invalid boolean setting value: {raw!r}")


def _parse_decimal(
    raw: str | None,
    name: str,
    default: str,
    *,
    min_value: Decimal | None = None,
    strictly_positive: bool = False,
) -> Decimal:
    text = (raw if raw is not None and raw.strip() else default).strip()
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid decimal for {name}: {text!r}") from exc
    if strictly_positive and value <= 0:
        raise ValueError(f"{name} must be > 0 (got {value})")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value} (got {value})")
    return value


def _parse_int(
    raw: str | None,
    name: str,
    default: int,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    text = (raw if raw is not None and raw.strip() else str(default)).strip()
    try:
        value = int(text)
    except ValueError as exc:
        raise ValueError(f"Invalid integer for {name}: {text!r}") from exc
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value} (got {value})")
    if max_value is not None and value > max_value:
        raise ValueError(f"{name} must be <= {max_value} (got {value})")
    return value


def _parse_float(
    raw: str | None,
    name: str,
    default: float,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
    strictly_positive: bool = False,
) -> float:
    text = (raw if raw is not None and raw.strip() else str(default)).strip()
    try:
        value = float(text)
    except ValueError as exc:
        raise ValueError(f"Invalid float for {name}: {text!r}") from exc
    if strictly_positive and value <= 0:
        raise ValueError(f"{name} must be > 0 (got {value})")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value} (got {value})")
    if max_value is not None and value > max_value:
        raise ValueError(f"{name} must be <= {max_value} (got {value})")
    return value


def _normalize_url(raw: str | None, default: str, name: str) -> str:
    value = (raw if raw is not None and raw.strip() else default).strip().rstrip("/")
    if not (
        value.startswith("https://")
        or value.startswith("http://")
        or value.startswith("wss://")
        or value.startswith("ws://")
    ):
        raise ValueError(f"{name} must be a valid http(s) or ws(s) URL (got {value!r})")
    return value


_QUIET_HOURS_RE = re.compile(r"^(\d{2}):(\d{2})-(\d{2}):(\d{2})$")
_HHMM_RE = re.compile(r"^(\d{2}):(\d{2})$")


def validate_hhmm(raw: str | None, name: str = "SPREAD_ALERT_DAILY_SUMMARY_TIME") -> str:
    """Validate optional HH:MM 24-hour clock string; empty string disables."""
    text = (raw or "").strip()
    if not text:
        return ""
    match = _HHMM_RE.match(text)
    if not match:
        raise ValueError(f"{name} must be HH:MM (got {text!r})")
    h, m = (int(g) for g in match.groups())
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(f"{name} contains invalid hour/minute (got {text!r})")
    return f"{h:02d}:{m:02d}"


def validate_quiet_hours(raw: str | None) -> str:
    """Validate optional HH:MM-HH:MM quiet-hours window; empty string disables."""
    text = (raw or "").strip()
    if not text:
        return ""
    match = _QUIET_HOURS_RE.match(text)
    if not match:
        raise ValueError(
            f"SPREAD_ALERT_QUIET_HOURS must be HH:MM-HH:MM (got {text!r})"
        )
    h1, m1, h2, m2 = (int(g) for g in match.groups())
    if not (0 <= h1 <= 23 and 0 <= m1 <= 59 and 0 <= h2 <= 23 and 0 <= m2 <= 59):
        raise ValueError(
            f"SPREAD_ALERT_QUIET_HOURS contains invalid hour/minute (got {text!r})"
        )
    return f"{h1:02d}:{m1:02d}-{h2:02d}:{m2:02d}"


@dataclass(frozen=True)
class Settings:
    """Validated application settings loaded from environment variables."""

    trading_mode: str
    db_path: Path
    paper_starting_cash: Decimal

    max_order_dollars: Decimal
    max_daily_spend_dollars: Decimal
    max_daily_spend_pct: float
    min_cash_reserve_dollars: Decimal
    prevent_duplicate_ticker: bool

    kalshi_api_key_id: str
    kalshi_private_key_path: str
    kalshi_trading_api_base: str
    kalshi_public_api_base: str
    kalshi_ws_url: str
    kalshi_web_url: str
    kalshi_balance_cache_ttl: float
    kalshi_meta_cache_ttl: float
    disable_stream: bool

    odds_api_key: str
    odds_api_base: str
    odds_bookmakers: str
    odds_regions: str
    odds_markets: str
    odds_monthly_budget: int
    odds_daily_max_credits: int

    watcher_enabled: bool
    watcher_interval_seconds: int
    watcher_min_edge: float
    watcher_window_gate_enabled: bool
    watcher_pre_tip_max_hours: float
    watcher_pre_tip_min_mins: int
    auto_trade_enabled: bool
    auto_trade_min_edge: float
    auto_trade_style: str
    auto_trade_sizing: str
    auto_trade_fixed_stake: Decimal
    auto_trade_max_lockup_hours: float
    auto_trade_max_fair_age_mins: int
    auto_trade_max_daily_trades: int
    paper_poll_seconds: int

    host: str
    port: int
    log_level: str
    display_timezone: str
    live_scores_enabled: bool
    schedule_enabled: bool

    backup_dir: Path
    backup_retain: int

    alerts_enabled: bool
    alert_provider: str
    alert_url: str
    public_url: str
    alert_token: str
    alert_telegram_token: str
    alert_telegram_chat_id: str
    alert_min_edge: float
    alert_cooldown_minutes: int
    alert_rearm_delta: float
    alert_edge_max_lockup_hours: float
    alert_cat_edges: bool
    alert_cat_ws_edges: bool
    alert_cat_pairs: bool
    alert_cat_schedule: bool
    alert_cat_fills: bool
    alert_cat_settlements: bool
    alert_cat_safety: bool
    alert_cat_system: bool
    alert_cat_security: bool
    alert_cat_quota: bool
    alert_ws_max_fair_age_mins: int
    alert_quiet_hours: str
    alert_daily_summary_time: str
    alert_tipoff_lead_mins: int
    alert_tipoff_kalshi_only: bool
    schedule_alert_poll_seconds: int
    alert_ws_outage_seconds: int
    alert_loop_error_threshold: int
    alert_login_failure_threshold: int
    pair_watcher_enabled: bool
    pair_watcher_interval_seconds: int
    alert_pair_min_ev: float
    alert_pair_min_volume: float
    alert_pair_max_spread_cents: float
    alert_pair_max_lockup_hours: float
    alert_pair_cooldown_minutes: int
    alert_pair_rearm_delta: float

    kelly_fraction: float
    enforce_taker_depth: bool
    allow_fractional_contracts: bool
    subcent_fees: bool

    auto_scalp_enabled: bool
    scalp_min_profit_cents: int
    scalp_cancel_before_start_mins: int

    mm_enabled: bool
    mm_min_width_cents: int
    mm_safety_buffer_cents: int
    mm_target_margin_cents: int
    mm_max_market_dollars: Decimal
    mm_quote_dollars: Decimal
    mm_max_concurrent_markets: int
    mm_toxic_jump_cents: int
    mm_cutoff_mins: int
    mm_max_daily_loss: Decimal
    mm_fair_max_age_mins: int
    mm_min_paper_roundtrips: int
    mm_whitelist: tuple[str, ...]

    def validate_startup(self) -> list[str]:
        """Run startup consistency checks.

        Raises ValueError on unsafe production configurations and returns
        non-fatal advisory warning strings for operators.
        """
        warnings: list[str] = []

        if self.trading_mode == "prod":
            if not self.kalshi_api_key_id or not self.kalshi_private_key_path:
                raise ValueError(
                    "TRADING_MODE='prod' requires both KALSHI_API_KEY_ID and KALSHI_PRIVATE_KEY_PATH"
                )
            key_path = Path(self.kalshi_private_key_path)
            if not key_path.is_file():
                raise ValueError(
                    f"KALSHI_PRIVATE_KEY_PATH does not exist: {self.kalshi_private_key_path}"
                )
            warnings.append(
                "Running in TRADING_MODE=prod (real money). Guardrails active."
            )

        if not self.odds_api_key:
            msg = "THE_ODDS_API_KEY is not set; manual/watcher Odds API scans will fail."
            warnings.append(msg)

        if self.odds_daily_max_credits > self.odds_monthly_budget:
            warnings.append(
                f"ODDS_DAILY_MAX_CREDITS ({self.odds_daily_max_credits}) exceeds ODDS_MONTHLY_BUDGET ({self.odds_monthly_budget})."
            )

        if self.max_order_dollars > self.max_daily_spend_dollars:
            warnings.append(
                f"MAX_ORDER_DOLLARS ({self.max_order_dollars}) exceeds MAX_DAILY_SPEND_DOLLARS ({self.max_daily_spend_dollars})."
            )

        if self.alerts_enabled:
            if not self.alert_provider:
                warnings.append(
                    "SPREAD_ALERTS_ENABLED=true but SPREAD_ALERT_PROVIDER is empty; alerts will not be sent."
                )
            elif self.alert_provider == "telegram":
                if not self.alert_telegram_token or not self.alert_telegram_chat_id:
                    warnings.append(
                        "SPREAD_ALERT_PROVIDER=telegram requires SPREAD_TELEGRAM_BOT_TOKEN and SPREAD_TELEGRAM_CHAT_ID."
                    )
            elif not self.alert_url:
                warnings.append(
                    f"SPREAD_ALERT_PROVIDER={self.alert_provider} requires SPREAD_ALERT_URL."
                )

        if self.auto_scalp_enabled and self.trading_mode == "prod":
            warnings.append(
                "SPREAD_AUTO_SCALP_ENABLED=true in prod: post-only take-profit sells will rest automatically on sharp-anchored fills."
            )

        if self.mm_enabled and self.trading_mode == "prod":
            warnings.append(
                "SPREAD_MM_ENABLED=true in prod: two-sided quoting requires passing the paper go-live gate and active WS kill-switches."
            )

        if self.mm_quote_dollars > self.mm_max_market_dollars:
            warnings.append(
                f"SPREAD_MM_QUOTE_DOLLARS ({self.mm_quote_dollars}) exceeds SPREAD_MM_MAX_MARKET_DOLLARS ({self.mm_max_market_dollars})."
            )

        return warnings


def load_settings(
    env: Mapping[str, str] | None = None,
    *,
    load_env_file: bool = True,
) -> Settings:
    """Load and validate application settings from environment variables."""
    if env is None:
        if load_env_file:
            load_dotenv(override=False)
        source: Mapping[str, str] = os.environ
    else:
        source = env

    trading_mode = resolve_trading_mode(source.get("TRADING_MODE"))
    db_path = Path((source.get("SPREAD_DB_PATH") or "spread.db").strip())
    paper_starting_cash = _parse_decimal(
        source.get("PAPER_STARTING_CASH"),
        "PAPER_STARTING_CASH",
        "30.00",
        min_value=Decimal("0"),
    )

    max_order_dollars = _parse_decimal(
        source.get("MAX_ORDER_DOLLARS"),
        "MAX_ORDER_DOLLARS",
        "5.00",
        strictly_positive=True,
    )
    max_daily_spend_dollars = _parse_decimal(
        source.get("MAX_DAILY_SPEND_DOLLARS"),
        "MAX_DAILY_SPEND_DOLLARS",
        "15.00",
        strictly_positive=True,
    )
    max_daily_spend_pct = _parse_float(
        source.get("MAX_DAILY_SPEND_PCT"),
        "MAX_DAILY_SPEND_PCT",
        0.0,
        min_value=0.0,
        max_value=100.0,
    )
    min_cash_reserve_dollars = _parse_decimal(
        source.get("MIN_CASH_RESERVE_DOLLARS"),
        "MIN_CASH_RESERVE_DOLLARS",
        "10.00",
        min_value=Decimal("0"),
    )
    prevent_duplicate_ticker = _parse_bool(
        source.get("PREVENT_DUPLICATE_TICKER"),
        True,
    )

    kalshi_api_key_id = (source.get("KALSHI_API_KEY_ID") or "").strip()
    kalshi_private_key_path = (source.get("KALSHI_PRIVATE_KEY_PATH") or "").strip()
    kalshi_trading_api_base = _normalize_url(
        source.get("KALSHI_API_BASE"),
        DEFAULT_KALSHI_TRADING_API_BASE,
        "KALSHI_API_BASE",
    )
    kalshi_public_api_base = _normalize_url(
        source.get("KALSHI_PUBLIC_API_BASE"),
        DEFAULT_KALSHI_PUBLIC_API_BASE,
        "KALSHI_PUBLIC_API_BASE",
    )
    kalshi_ws_url = _normalize_url(
        source.get("KALSHI_WS_URL"),
        DEFAULT_KALSHI_WS_URL,
        "KALSHI_WS_URL",
    )
    kalshi_web_url = _normalize_url(
        source.get("KALSHI_WEB_URL"),
        DEFAULT_KALSHI_WEB_URL,
        "KALSHI_WEB_URL",
    )
    kalshi_balance_cache_ttl = _parse_float(
        source.get("KALSHI_BALANCE_CACHE_TTL"),
        "KALSHI_BALANCE_CACHE_TTL",
        8.0,
        min_value=0.0,
    )
    kalshi_meta_cache_ttl = _parse_float(
        source.get("KALSHI_META_CACHE_TTL"),
        "KALSHI_META_CACHE_TTL",
        300.0,
        min_value=0.0,
    )
    disable_stream = _parse_bool(source.get("SPREAD_DISABLE_STREAM"), False)

    odds_api_key = (source.get("THE_ODDS_API_KEY") or "").strip()
    odds_api_base = _normalize_url(
        source.get("ODDS_API_BASE"),
        DEFAULT_ODDS_API_BASE,
        "ODDS_API_BASE",
    )
    odds_bookmakers = (
        source.get("ODDS_BOOKMAKERS") or DEFAULT_BOOKMAKERS
    ).strip()
    odds_regions = (source.get("ODDS_REGIONS") or "us").strip()
    odds_markets = (source.get("ODDS_MARKETS") or "h2h,spreads,totals").strip()
    odds_monthly_budget = _parse_int(
        source.get("ODDS_MONTHLY_BUDGET"),
        "ODDS_MONTHLY_BUDGET",
        500,
        min_value=1,
    )
    odds_daily_max_credits = _parse_int(
        source.get("ODDS_DAILY_MAX_CREDITS"),
        "ODDS_DAILY_MAX_CREDITS",
        16,
        min_value=1,
    )

    watcher_enabled = _parse_bool(source.get("SPREAD_WATCHER_ENABLED"), False)
    watcher_interval_seconds = max(
        30,
        _parse_int(
            source.get("SPREAD_WATCHER_INTERVAL_SECONDS"),
            "SPREAD_WATCHER_INTERVAL_SECONDS",
            300,
            min_value=1,
        ),
    )
    watcher_min_edge = _parse_float(
        source.get("SPREAD_WATCHER_MIN_EDGE"),
        "SPREAD_WATCHER_MIN_EDGE",
        0.025,
        strictly_positive=True,
        max_value=0.99,
    )
    watcher_window_gate_enabled = _parse_bool(
        source.get("SPREAD_WATCHER_WINDOW_GATE_ENABLED"),
        True,
    )
    watcher_pre_tip_max_hours = _parse_float(
        source.get("SPREAD_WATCHER_PRE_TIP_MAX_HOURS"),
        "SPREAD_WATCHER_PRE_TIP_MAX_HOURS",
        4.0,
        min_value=0.5,
        max_value=168.0,
    )
    watcher_pre_tip_min_mins = _parse_int(
        source.get("SPREAD_WATCHER_PRE_TIP_MIN_MINS"),
        "SPREAD_WATCHER_PRE_TIP_MIN_MINS",
        15,
        min_value=0,
        max_value=180,
    )
    if watcher_pre_tip_min_mins >= int(round(watcher_pre_tip_max_hours * 60.0)):
        raise ValueError(
            "SPREAD_WATCHER_PRE_TIP_MIN_MINS must be less than SPREAD_WATCHER_PRE_TIP_MAX_HOURS * 60"
        )
    auto_trade_enabled = _parse_bool(source.get("SPREAD_AUTO_TRADE_ENABLED"), False)
    auto_trade_min_edge = _parse_float(
        source.get("SPREAD_AUTO_TRADE_MIN_EDGE"),
        "SPREAD_AUTO_TRADE_MIN_EDGE",
        0.04,
        strictly_positive=True,
        max_value=0.99,
    )
    auto_trade_style = (
        (source.get("SPREAD_AUTO_TRADE_STYLE") or "taker").strip().lower()
    )
    if auto_trade_style not in ("taker", "maker"):
        raise ValueError(
            f"Unsupported SPREAD_AUTO_TRADE_STYLE: {auto_trade_style!r}; expected 'taker' or 'maker'"
        )
    auto_trade_sizing = (
        (source.get("SPREAD_AUTO_TRADE_SIZING") or "kelly").strip().lower()
    )
    if auto_trade_sizing not in ("kelly", "fixed"):
        raise ValueError(
            f"Unsupported SPREAD_AUTO_TRADE_SIZING: {auto_trade_sizing!r}; expected 'kelly' or 'fixed'"
        )
    auto_trade_fixed_stake = _parse_decimal(
        source.get("SPREAD_AUTO_TRADE_FIXED_STAKE"),
        "SPREAD_AUTO_TRADE_FIXED_STAKE",
        "2.00",
        strictly_positive=True,
    )
    auto_trade_max_lockup_hours = _parse_float(
        source.get("SPREAD_AUTO_TRADE_MAX_LOCKUP_HOURS"),
        "SPREAD_AUTO_TRADE_MAX_LOCKUP_HOURS",
        48.0,
        min_value=0.0,
    )
    auto_trade_max_fair_age_mins = _parse_int(
        source.get("SPREAD_AUTO_TRADE_MAX_FAIR_AGE_MINS"),
        "SPREAD_AUTO_TRADE_MAX_FAIR_AGE_MINS",
        30,
        min_value=1,
        max_value=1440,
    )
    auto_trade_max_daily_trades = _parse_int(
        source.get("SPREAD_AUTO_TRADE_MAX_DAILY_TRADES"),
        "SPREAD_AUTO_TRADE_MAX_DAILY_TRADES",
        10,
        min_value=0,
        max_value=500,
    )
    paper_poll_seconds = max(
        15,
        _parse_int(
            source.get("SPREAD_PAPER_POLL_SECONDS"),
            "SPREAD_PAPER_POLL_SECONDS",
            60,
            min_value=1,
        ),
    )

    host = (source.get("SPREAD_HOST") or "127.0.0.1").strip()
    port = _parse_int(
        source.get("SPREAD_PORT"),
        "SPREAD_PORT",
        8000,
        min_value=1,
        max_value=65535,
    )
    raw_log_level = (source.get("LOG_LEVEL") or "INFO").strip().upper()
    if raw_log_level not in VALID_LOG_LEVELS:
        raise ValueError(
            f"Unsupported LOG_LEVEL: {raw_log_level!r}; expected one of {sorted(VALID_LOG_LEVELS)}"
        )
    display_timezone = validate_timezone(source.get("SPREAD_DISPLAY_TIMEZONE"))
    live_scores_enabled = _parse_bool(source.get("SPREAD_LIVE_SCORES_ENABLED"), True)
    schedule_enabled = _parse_bool(source.get("SPREAD_SCHEDULE_ENABLED"), True)

    backup_dir = Path((source.get("SPREAD_BACKUP_DIR") or "backups").strip())
    backup_retain = _parse_int(
        source.get("SPREAD_BACKUP_RETAIN"),
        "SPREAD_BACKUP_RETAIN",
        14,
        min_value=1,
    )

    alerts_enabled = _parse_bool(source.get("SPREAD_ALERTS_ENABLED"), False)
    alert_provider = (source.get("SPREAD_ALERT_PROVIDER") or "").strip().lower()
    if alert_provider not in VALID_ALERT_PROVIDERS:
        raise ValueError(
            f"Unsupported SPREAD_ALERT_PROVIDER: {alert_provider!r}; expected one of {sorted(VALID_ALERT_PROVIDERS - {''})}"
        )
    raw_alert_url = (source.get("SPREAD_ALERT_URL") or "").strip()
    if raw_alert_url:
        alert_url = _normalize_url(raw_alert_url, raw_alert_url, "SPREAD_ALERT_URL")
        if not (alert_url.startswith("https://") or alert_url.startswith("http://")):
            raise ValueError(
                f"SPREAD_ALERT_URL must use http:// or https:// (got {alert_url!r})"
            )
    else:
        alert_url = ""
    raw_public_url = (source.get("SPREAD_PUBLIC_URL") or "").strip()
    if raw_public_url:
        public_url = _normalize_url(raw_public_url, raw_public_url, "SPREAD_PUBLIC_URL")
        parsed_pub = urlparse(public_url)
        if parsed_pub.scheme not in ("http", "https") or not parsed_pub.netloc:
            raise ValueError(
                f"SPREAD_PUBLIC_URL must use http:// or https:// (got {public_url!r})"
            )
    else:
        public_url = ""
    alert_token = (source.get("SPREAD_ALERT_TOKEN") or "").strip()
    alert_telegram_token = (source.get("SPREAD_TELEGRAM_BOT_TOKEN") or "").strip()
    alert_telegram_chat_id = (source.get("SPREAD_TELEGRAM_CHAT_ID") or "").strip()
    alert_min_edge = _parse_float(
        source.get("SPREAD_ALERT_MIN_EDGE"),
        "SPREAD_ALERT_MIN_EDGE",
        0.035,
        strictly_positive=True,
        max_value=0.99,
    )
    alert_cooldown_minutes = _parse_int(
        source.get("SPREAD_ALERT_COOLDOWN_MINUTES"),
        "SPREAD_ALERT_COOLDOWN_MINUTES",
        60,
        min_value=0,
        max_value=10080,
    )
    alert_rearm_delta = _parse_float(
        source.get("SPREAD_ALERT_REARM_DELTA"),
        "SPREAD_ALERT_REARM_DELTA",
        0.02,
        min_value=0.0,
        max_value=0.99,
    )
    alert_edge_max_lockup_hours = _parse_float(
        source.get("SPREAD_ALERT_EDGE_MAX_LOCKUP_HOURS"),
        "SPREAD_ALERT_EDGE_MAX_LOCKUP_HOURS",
        48.0,
        min_value=0.0,
    )
    alert_cat_edges = _parse_bool(source.get("SPREAD_ALERT_EDGES_ENABLED"), True)
    alert_cat_ws_edges = _parse_bool(source.get("SPREAD_ALERT_WS_EDGES_ENABLED"), True)
    alert_cat_pairs = _parse_bool(source.get("SPREAD_ALERT_PAIRS_ENABLED"), True)
    alert_cat_schedule = _parse_bool(source.get("SPREAD_ALERT_SCHEDULE_ENABLED"), True)
    alert_cat_fills = _parse_bool(source.get("SPREAD_ALERT_FILLS_ENABLED"), True)
    alert_cat_settlements = _parse_bool(
        source.get("SPREAD_ALERT_SETTLEMENTS_ENABLED"), True
    )
    alert_cat_safety = _parse_bool(source.get("SPREAD_ALERT_SAFETY_ENABLED"), True)
    alert_cat_system = _parse_bool(source.get("SPREAD_ALERT_SYSTEM_ENABLED"), True)
    alert_cat_security = _parse_bool(source.get("SPREAD_ALERT_SECURITY_ENABLED"), True)
    alert_cat_quota = _parse_bool(source.get("SPREAD_ALERT_QUOTA_ENABLED"), True)
    alert_ws_max_fair_age_mins = _parse_int(
        source.get("SPREAD_ALERT_WS_MAX_FAIR_AGE_MINS"),
        "SPREAD_ALERT_WS_MAX_FAIR_AGE_MINS",
        30,
        min_value=1,
        max_value=1440,
    )
    alert_quiet_hours = validate_quiet_hours(source.get("SPREAD_ALERT_QUIET_HOURS"))
    raw_daily_summary_time = source.get("SPREAD_ALERT_DAILY_SUMMARY_TIME")
    alert_daily_summary_time = validate_hhmm(
        "09:00" if raw_daily_summary_time is None else raw_daily_summary_time,
        "SPREAD_ALERT_DAILY_SUMMARY_TIME",
    )
    alert_tipoff_lead_mins = _parse_int(
        source.get("SPREAD_ALERT_TIPOFF_LEAD_MINS"),
        "SPREAD_ALERT_TIPOFF_LEAD_MINS",
        90,
        min_value=0,
        max_value=360,
    )
    alert_tipoff_kalshi_only = _parse_bool(
        source.get("SPREAD_ALERT_TIPOFF_KALSHI_ONLY"),
        True,
    )
    schedule_alert_poll_seconds = max(
        60,
        _parse_int(
            source.get("SPREAD_SCHEDULE_ALERT_POLL_SECONDS"),
            "SPREAD_SCHEDULE_ALERT_POLL_SECONDS",
            300,
            min_value=1,
        ),
    )
    alert_ws_outage_seconds = _parse_int(
        source.get("SPREAD_ALERT_WS_OUTAGE_SECONDS"),
        "SPREAD_ALERT_WS_OUTAGE_SECONDS",
        60,
        min_value=10,
        max_value=3600,
    )
    alert_loop_error_threshold = _parse_int(
        source.get("SPREAD_ALERT_LOOP_ERROR_THRESHOLD"),
        "SPREAD_ALERT_LOOP_ERROR_THRESHOLD",
        3,
        min_value=1,
        max_value=100,
    )
    alert_login_failure_threshold = _parse_int(
        source.get("SPREAD_ALERT_LOGIN_FAILURE_THRESHOLD"),
        "SPREAD_ALERT_LOGIN_FAILURE_THRESHOLD",
        5,
        min_value=1,
        max_value=50,
    )
    pair_watcher_enabled = _parse_bool(
        source.get("SPREAD_PAIR_WATCHER_ENABLED"),
        False,
    )
    pair_watcher_interval_seconds = max(
        30,
        _parse_int(
            source.get("SPREAD_PAIR_WATCHER_INTERVAL_SECONDS"),
            "SPREAD_PAIR_WATCHER_INTERVAL_SECONDS",
            300,
            min_value=1,
        ),
    )
    alert_pair_min_ev = _parse_float(
        source.get("SPREAD_ALERT_PAIR_MIN_EV"),
        "SPREAD_ALERT_PAIR_MIN_EV",
        0.03,
        min_value=0.0,
        max_value=0.99,
    )
    alert_pair_min_volume = _parse_float(
        source.get("SPREAD_ALERT_PAIR_MIN_VOLUME"),
        "SPREAD_ALERT_PAIR_MIN_VOLUME",
        50.0,
        min_value=0.0,
    )
    alert_pair_max_spread_cents = _parse_float(
        source.get("SPREAD_ALERT_PAIR_MAX_SPREAD_CENTS"),
        "SPREAD_ALERT_PAIR_MAX_SPREAD_CENTS",
        10.0,
        min_value=0.0,
    )
    alert_pair_max_lockup_hours = _parse_float(
        source.get("SPREAD_ALERT_PAIR_MAX_LOCKUP_HOURS"),
        "SPREAD_ALERT_PAIR_MAX_LOCKUP_HOURS",
        24.0,
        min_value=0.0,
    )
    alert_pair_cooldown_minutes = _parse_int(
        source.get("SPREAD_ALERT_PAIR_COOLDOWN_MINUTES"),
        "SPREAD_ALERT_PAIR_COOLDOWN_MINUTES",
        360,
        min_value=0,
        max_value=10080,
    )
    alert_pair_rearm_delta = _parse_float(
        source.get("SPREAD_ALERT_PAIR_REARM_DELTA"),
        "SPREAD_ALERT_PAIR_REARM_DELTA",
        0.02,
        min_value=0.0,
        max_value=0.99,
    )

    kelly_fraction = _parse_float(
        source.get("SPREAD_KELLY_FRACTION"),
        "SPREAD_KELLY_FRACTION",
        0.25,
        strictly_positive=True,
        max_value=1.0,
    )
    enforce_taker_depth = _parse_bool(
        source.get("SPREAD_ENFORCE_TAKER_DEPTH"),
        False,
    )
    allow_fractional_contracts = _parse_bool(
        source.get("SPREAD_ALLOW_FRACTIONAL_CONTRACTS"),
        True,
    )
    subcent_fees = _parse_bool(
        source.get("SPREAD_SUBCENT_FEES"),
        True,
    )

    auto_scalp_enabled = _parse_bool(
        source.get("SPREAD_AUTO_SCALP_ENABLED"),
        False,
    )
    scalp_min_profit_cents = _parse_int(
        source.get("SPREAD_SCALP_MIN_PROFIT_CENTS"),
        "SPREAD_SCALP_MIN_PROFIT_CENTS",
        2,
        min_value=1,
        max_value=50,
    )
    scalp_cancel_before_start_mins = _parse_int(
        source.get("SPREAD_SCALP_CANCEL_BEFORE_START_MINS"),
        "SPREAD_SCALP_CANCEL_BEFORE_START_MINS",
        10,
        min_value=0,
        max_value=1440,
    )

    mm_enabled = _parse_bool(source.get("SPREAD_MM_ENABLED"), False)
    mm_min_width_cents = _parse_int(
        source.get("SPREAD_MM_MIN_WIDTH_CENTS"),
        "SPREAD_MM_MIN_WIDTH_CENTS",
        6,
        min_value=2,
        max_value=50,
    )
    mm_safety_buffer_cents = _parse_int(
        source.get("SPREAD_MM_SAFETY_BUFFER_CENTS"),
        "SPREAD_MM_SAFETY_BUFFER_CENTS",
        2,
        min_value=0,
        max_value=25,
    )
    mm_target_margin_cents = _parse_int(
        source.get("SPREAD_MM_TARGET_MARGIN_CENTS"),
        "SPREAD_MM_TARGET_MARGIN_CENTS",
        2,
        min_value=1,
        max_value=25,
    )
    mm_max_market_dollars = _parse_decimal(
        source.get("SPREAD_MM_MAX_MARKET_DOLLARS"),
        "SPREAD_MM_MAX_MARKET_DOLLARS",
        "5.00",
        strictly_positive=True,
    )
    mm_quote_dollars = _parse_decimal(
        source.get("SPREAD_MM_QUOTE_DOLLARS"),
        "SPREAD_MM_QUOTE_DOLLARS",
        "2.00",
        strictly_positive=True,
    )
    mm_max_concurrent_markets = _parse_int(
        source.get("SPREAD_MM_MAX_CONCURRENT_MARKETS"),
        "SPREAD_MM_MAX_CONCURRENT_MARKETS",
        3,
        min_value=1,
        max_value=50,
    )
    mm_toxic_jump_cents = _parse_int(
        source.get("SPREAD_MM_TOXIC_JUMP_CENTS"),
        "SPREAD_MM_TOXIC_JUMP_CENTS",
        5,
        min_value=1,
        max_value=50,
    )
    mm_cutoff_mins = _parse_int(
        source.get("SPREAD_MM_CUTOFF_MINS"),
        "SPREAD_MM_CUTOFF_MINS",
        15,
        min_value=1,
        max_value=1440,
    )
    mm_max_daily_loss = _parse_decimal(
        source.get("SPREAD_MM_MAX_DAILY_LOSS"),
        "SPREAD_MM_MAX_DAILY_LOSS",
        "5.00",
        strictly_positive=True,
    )
    mm_fair_max_age_mins = _parse_int(
        source.get("SPREAD_MM_FAIR_MAX_AGE_MINS"),
        "SPREAD_MM_FAIR_MAX_AGE_MINS",
        30,
        min_value=1,
        max_value=1440,
    )
    mm_min_paper_roundtrips = _parse_int(
        source.get("SPREAD_MM_MIN_PAPER_ROUNDTRIPS"),
        "SPREAD_MM_MIN_PAPER_ROUNDTRIPS",
        100,
        min_value=1,
        max_value=10000,
    )
    raw_mm_whitelist = (source.get("SPREAD_MM_WHITELIST") or "").strip()
    mm_whitelist = tuple(
        item.strip().upper()
        for item in raw_mm_whitelist.split(",")
        if item.strip()
    )

    return Settings(
        trading_mode=trading_mode,
        db_path=db_path,
        paper_starting_cash=paper_starting_cash,
        max_order_dollars=max_order_dollars,
        max_daily_spend_dollars=max_daily_spend_dollars,
        max_daily_spend_pct=max_daily_spend_pct,
        min_cash_reserve_dollars=min_cash_reserve_dollars,
        prevent_duplicate_ticker=prevent_duplicate_ticker,
        kalshi_api_key_id=kalshi_api_key_id,
        kalshi_private_key_path=kalshi_private_key_path,
        kalshi_trading_api_base=kalshi_trading_api_base,
        kalshi_public_api_base=kalshi_public_api_base,
        kalshi_ws_url=kalshi_ws_url,
        kalshi_web_url=kalshi_web_url,
        kalshi_balance_cache_ttl=kalshi_balance_cache_ttl,
        kalshi_meta_cache_ttl=kalshi_meta_cache_ttl,
        disable_stream=disable_stream,
        odds_api_key=odds_api_key,
        odds_api_base=odds_api_base,
        odds_bookmakers=odds_bookmakers,
        odds_regions=odds_regions,
        odds_markets=odds_markets,
        odds_monthly_budget=odds_monthly_budget,
        odds_daily_max_credits=odds_daily_max_credits,
        watcher_enabled=watcher_enabled,
        watcher_interval_seconds=watcher_interval_seconds,
        watcher_min_edge=watcher_min_edge,
        watcher_window_gate_enabled=watcher_window_gate_enabled,
        watcher_pre_tip_max_hours=watcher_pre_tip_max_hours,
        watcher_pre_tip_min_mins=watcher_pre_tip_min_mins,
        auto_trade_enabled=auto_trade_enabled,
        auto_trade_min_edge=auto_trade_min_edge,
        auto_trade_style=auto_trade_style,
        auto_trade_sizing=auto_trade_sizing,
        auto_trade_fixed_stake=auto_trade_fixed_stake,
        auto_trade_max_lockup_hours=auto_trade_max_lockup_hours,
        auto_trade_max_fair_age_mins=auto_trade_max_fair_age_mins,
        auto_trade_max_daily_trades=auto_trade_max_daily_trades,
        paper_poll_seconds=paper_poll_seconds,
        host=host,
        port=port,
        log_level=raw_log_level,
        display_timezone=display_timezone,
        live_scores_enabled=live_scores_enabled,
        schedule_enabled=schedule_enabled,
        backup_dir=backup_dir,
        backup_retain=backup_retain,
        alerts_enabled=alerts_enabled,
        alert_provider=alert_provider,
        alert_url=alert_url,
        public_url=public_url,
        alert_token=alert_token,
        alert_telegram_token=alert_telegram_token,
        alert_telegram_chat_id=alert_telegram_chat_id,
        alert_min_edge=alert_min_edge,
        alert_cooldown_minutes=alert_cooldown_minutes,
        alert_rearm_delta=alert_rearm_delta,
        alert_edge_max_lockup_hours=alert_edge_max_lockup_hours,
        alert_cat_edges=alert_cat_edges,
        alert_cat_ws_edges=alert_cat_ws_edges,
        alert_cat_pairs=alert_cat_pairs,
        alert_cat_schedule=alert_cat_schedule,
        alert_cat_fills=alert_cat_fills,
        alert_cat_settlements=alert_cat_settlements,
        alert_cat_safety=alert_cat_safety,
        alert_cat_system=alert_cat_system,
        alert_cat_security=alert_cat_security,
        alert_cat_quota=alert_cat_quota,
        alert_ws_max_fair_age_mins=alert_ws_max_fair_age_mins,
        alert_quiet_hours=alert_quiet_hours,
        alert_daily_summary_time=alert_daily_summary_time,
        alert_tipoff_lead_mins=alert_tipoff_lead_mins,
        alert_tipoff_kalshi_only=alert_tipoff_kalshi_only,
        schedule_alert_poll_seconds=schedule_alert_poll_seconds,
        alert_ws_outage_seconds=alert_ws_outage_seconds,
        alert_loop_error_threshold=alert_loop_error_threshold,
        alert_login_failure_threshold=alert_login_failure_threshold,
        pair_watcher_enabled=pair_watcher_enabled,
        pair_watcher_interval_seconds=pair_watcher_interval_seconds,
        alert_pair_min_ev=alert_pair_min_ev,
        alert_pair_min_volume=alert_pair_min_volume,
        alert_pair_max_spread_cents=alert_pair_max_spread_cents,
        alert_pair_max_lockup_hours=alert_pair_max_lockup_hours,
        alert_pair_cooldown_minutes=alert_pair_cooldown_minutes,
        alert_pair_rearm_delta=alert_pair_rearm_delta,
        kelly_fraction=kelly_fraction,
        enforce_taker_depth=enforce_taker_depth,
        allow_fractional_contracts=allow_fractional_contracts,
        subcent_fees=subcent_fees,
        auto_scalp_enabled=auto_scalp_enabled,
        scalp_min_profit_cents=scalp_min_profit_cents,
        scalp_cancel_before_start_mins=scalp_cancel_before_start_mins,
        mm_enabled=mm_enabled,
        mm_min_width_cents=mm_min_width_cents,
        mm_safety_buffer_cents=mm_safety_buffer_cents,
        mm_target_margin_cents=mm_target_margin_cents,
        mm_max_market_dollars=mm_max_market_dollars,
        mm_quote_dollars=mm_quote_dollars,
        mm_max_concurrent_markets=mm_max_concurrent_markets,
        mm_toxic_jump_cents=mm_toxic_jump_cents,
        mm_cutoff_mins=mm_cutoff_mins,
        mm_max_daily_loss=mm_max_daily_loss,
        mm_fair_max_age_mins=mm_fair_max_age_mins,
        mm_min_paper_roundtrips=mm_min_paper_roundtrips,
        mm_whitelist=mm_whitelist,
    )


class _UtcFormatter(logging.Formatter):
    """Format log record timestamps strictly in UTC."""

    converter = staticmethod(time.gmtime)


def configure_logging(level: str | None = None) -> logging.Logger:
    """Configure clean application logging in UTC without leaking noisy client debug logs."""
    resolved = (level or settings.log_level or "INFO").strip().upper()
    if resolved not in VALID_LOG_LEVELS:
        resolved = "INFO"

    numeric = getattr(logging, resolved, logging.INFO)
    fmt = "%(asctime)sZ %(levelname)s [%(name)s] %(message)s"
    datefmt = "%Y-%m-%dT%H:%M:%S"
    formatter = _UtcFormatter(fmt, datefmt=datefmt)

    root = logging.getLogger()
    if not root.handlers:
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        root.setLevel(numeric)
        root.addHandler(stream_handler)
    else:
        root.setLevel(numeric)
        for existing_handler in root.handlers:
            existing_handler.setFormatter(formatter)

    spread_logger = logging.getLogger("spread")
    spread_logger.setLevel(numeric)

    # Suppress noisy HTTP/async transport debug chatter unless explicit DEBUG is requested.
    noisy_level = logging.INFO if numeric <= logging.DEBUG else logging.WARNING
    for noisy_name in ("httpx", "httpcore", "websockets", "asyncio"):
        logging.getLogger(noisy_name).setLevel(noisy_level)

    return spread_logger


settings = load_settings()
