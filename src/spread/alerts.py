"""Outbound push alerts (ntfy, Discord, Telegram, Webhook) with SQLite deduplication."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx

from spread import db
from spread.config import settings, validate_hhmm, validate_quiet_hours
from spread.strategy import STRATEGIES, kalshi_fee_per_contract
from spread.time_utils import (
    format_countdown_hours,
    get_display_timezone_name,
    get_timezone_abbr,
    get_zoneinfo,
    resolve_event_timing,
)

logger = logging.getLogger(__name__)

ALERTS_ENABLED = settings.alerts_enabled
ALERT_PROVIDER = settings.alert_provider
ALERT_URL = settings.alert_url
PUBLIC_URL = settings.public_url
ALERT_TOKEN = settings.alert_token
ALERT_TELEGRAM_TOKEN = settings.alert_telegram_token
ALERT_TELEGRAM_CHAT_ID = settings.alert_telegram_chat_id
ALERT_MIN_EDGE = settings.alert_min_edge
ALERT_COOLDOWN_MINUTES = settings.alert_cooldown_minutes
ALERT_REARM_DELTA = settings.alert_rearm_delta
ALERT_EDGE_MAX_LOCKUP_HOURS = settings.alert_edge_max_lockup_hours

ALERT_WS_MAX_FAIR_AGE_MINS = settings.alert_ws_max_fair_age_mins
ALERT_QUIET_HOURS = settings.alert_quiet_hours
ALERT_WS_OUTAGE_SECONDS = settings.alert_ws_outage_seconds
ALERT_LOOP_ERROR_THRESHOLD = settings.alert_loop_error_threshold
ALERT_LOGIN_FAILURE_THRESHOLD = settings.alert_login_failure_threshold
ALERT_PAIR_MIN_EV = settings.alert_pair_min_ev
ALERT_PAIR_MIN_VOLUME = settings.alert_pair_min_volume
ALERT_PAIR_MAX_SPREAD_CENTS = settings.alert_pair_max_spread_cents
ALERT_PAIR_MAX_LOCKUP_HOURS = settings.alert_pair_max_lockup_hours
ALERT_PAIR_COOLDOWN_MINUTES = settings.alert_pair_cooldown_minutes
ALERT_PAIR_REARM_DELTA = settings.alert_pair_rearm_delta
ALERT_DAILY_SUMMARY_TIME = settings.alert_daily_summary_time
ALERT_TIPOFF_LEAD_MINS = settings.alert_tipoff_lead_mins
ALERT_TIPOFF_KALSHI_ONLY = settings.alert_tipoff_kalshi_only

VALID_PRIORITIES = ("low", "default", "high", "urgent")

ALERT_CATEGORIES: tuple[dict[str, str], ...] = (
    {
        "key": "edges",
        "label": "Directional Edges",
        "description": "Watcher Odds API scans above min Maker net edge",
        "default_priority": "default",
    },
    {
        "key": "ws_edges",
        "label": "Live WS Edge Spikes",
        "description": "Live WebSocket price improvements with fresh fair prob",
        "default_priority": "default",
    },
    {
        "key": "pairs",
        "label": "0-Credit Pairs & Arbs",
        "description": "Strict taker arbs and liquid +EV maker arbs/middles/condors",
        "default_priority": "high",
    },
    {
        "key": "schedule",
        "label": "Daily Slate & Tipoff Alerts",
        "description": "Morning slate summary and pre-tipoff scan window reminders (0 cr)",
        "default_priority": "default",
    },
    {
        "key": "fills",
        "label": "Fills & External Cancels",
        "description": "Paper/prod fills (WS & REST sync) and external cancels",
        "default_priority": "default",
    },
    {
        "key": "settlements",
        "label": "Settlements",
        "description": "Finalized market outcomes and realized P&L",
        "default_priority": "low",
    },
    {
        "key": "safety",
        "label": "Safety Kill-Switches",
        "description": "MM daily loss halt, WS-disconnect cancels, auto-scalp/MM errors",
        "default_priority": "urgent",
    },
    {
        "key": "system",
        "label": "System Health",
        "description": "Prolonged WS outages, recovery, repeated loop errors, startup",
        "default_priority": "high",
    },
    {
        "key": "security",
        "label": "Auth & Security",
        "description": "Login lockouts, repeated failures, and unrecognized IP logins",
        "default_priority": "urgent",
    },
    {
        "key": "quota",
        "label": "Odds API Quota",
        "description": "80% and 100% daily/monthly Odds API credit warnings",
        "default_priority": "high",
    },
)

DEFAULT_CATEGORY_FLAGS: dict[str, bool] = {
    "edges": settings.alert_cat_edges,
    "ws_edges": settings.alert_cat_ws_edges,
    "pairs": settings.alert_cat_pairs,
    "schedule": settings.alert_cat_schedule,
    "fills": settings.alert_cat_fills,
    "settlements": settings.alert_cat_settlements,
    "safety": settings.alert_cat_safety,
    "system": settings.alert_cat_system,
    "security": settings.alert_cat_security,
    "quota": settings.alert_cat_quota,
}

EVENT_TO_CATEGORY: dict[str, str] = {
    "edge": "edges",
    "ws_edge": "ws_edges",
    "pair": "pairs",
    "schedule_digest": "schedule",
    "schedule_tipoff": "schedule",
    "fill": "fills",
    "order_cancel": "fills",
    "settlement": "settlements",
    "safety": "safety",
    "system": "system",
    "security": "security",
    "quota": "quota",
}

_DEFAULT_TAGS: dict[str, str] = {
    "edge": "chart_with_upwards_trend",
    "ws_edge": "chart_with_upwards_trend",
    "pair": "dart",
    "schedule_digest": "calendar",
    "schedule_tipoff": "alarm_clock",
    "fill": "white_check_mark",
    "order_cancel": "x",
    "settlement": "trophy",
    "safety": "warning",
    "system": "warning",
    "security": "shield",
    "quota": "warning",
    "test": "bell",
}


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt


def _auth_header_value(token: str) -> str:
    raw = token.strip()
    if raw.lower().startswith(("bearer ", "basic ")):
        return raw
    return f"Bearer {raw}"


def _parse_bool_pref(raw: Any, default: bool) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    val = str(raw).strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    return default


def _parse_float_pref(prefs: dict[str, str], key: str, default: float) -> float:
    raw = prefs.get(key)
    if raw is None or not str(raw).strip():
        return float(default)
    try:
        return float(raw)
    except ValueError:
        return float(default)


def _parse_int_pref(prefs: dict[str, str], key: str, default: int) -> int:
    raw = prefs.get(key)
    if raw is None or not str(raw).strip():
        return int(default)
    try:
        return int(float(raw))
    except ValueError:
        return int(default)


def _ascii_header(value: str) -> str:
    """Normalize HTTP header strings to safe single-line ASCII for ntfy."""
    cleaned = (
        str(value or "")
        .replace("·", "|")
        .replace("–", "-")
        .replace("—", "-")
        .replace("¢", "c")
        .replace("’", "'")
        .replace("“", '"')
        .replace("”", '"')
        .replace("\r", " ")
        .replace("\n", " ")
    )
    ascii_text = cleaned.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", ascii_text).strip()


def _sanitize_ntfy_action_label(label: str) -> str:
    """Ensure ntfy Actions button labels contain no header delimiters or non-ASCII."""
    cleaned = _ascii_header(label).replace(",", " ").replace(";", " ")
    return re.sub(r"\s+", " ", cleaned).strip()


def _validate_public_url(raw: str | None) -> str:
    """Validate optional http(s) base URL for deep-linking alerts into Spread."""
    text = str(raw or "").strip().rstrip("/")
    if not text:
        return ""
    if any(ch.isspace() for ch in text) or any(ord(ch) < 32 for ch in text):
        raise ValueError("Spread App URL must be a valid http:// or https:// URL")
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Spread App URL must be a valid http:// or https:// URL")
    return text


def _card_dom_id(raw: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(raw or ""))


def _format_signed_dollars(val: float) -> str:
    return f"+${val:.2f}" if val >= 0 else f"-${abs(val):.2f}"


def _clean_pair_middle_label(
    middle_label: str, prior_pct: float, pair_type: str
) -> str:
    cleaned = re.sub(r"\s+", " ", str(middle_label or "")).strip()
    if pair_type == "ml_parity" or prior_pct <= 0.0:
        return cleaned
    cleaned = (
        cleaned.replace(" · Historical Margin Prior", "")
        .replace("Historical Margin Prior · ", "")
        .replace(" (Historical Margin Prior)", "")
        .replace("(Historical Margin Prior)", "")
    )
    cleaned = re.sub(r"\(\s*\)", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return f"{cleaned} (Prior {prior_pct:.1f}%)" if cleaned else f"Prior {prior_pct:.1f}%"


def _pair_short_kind(
    pair_type: str, *, is_strict_taker: bool, is_strict_maker: bool
) -> str:
    if is_strict_taker:
        return "TAKER ARB"
    if is_strict_maker:
        return "MAKER ARB"
    mapping = {
        "spread_condor": "CONDOR",
        "spread_ladder_middle": "LADDER MIDDLE",
        "ml_spread_middle": "1-PT MIDDLE",
        "ml_parity": "ML PARITY",
    }
    return mapping.get(pair_type, pair_type.replace("_", " ").upper())


def _pair_game_dedup_key(opp: Any) -> str:
    sport = str(getattr(opp, "sport", "") or "").strip().upper()
    leg1_ticker = str(getattr(opp, "leg1_ticker", "") or "").strip()
    gk = ""
    if leg1_ticker and "-" in leg1_ticker:
        from spread.pairs import _extract_game_key

        gk = _extract_game_key({"ticker": leg1_ticker})
    if not gk:
        matchup = str(getattr(opp, "matchup", "") or "").strip().lower()
        gk = matchup or str(getattr(opp, "pair_key", "") or "").strip()
    return f"pair_game:{sport}:{gk}"


def _kalshi_market_url(ticker: str | None) -> str | None:
    clean = str(ticker or "").strip()
    if not clean:
        return None
    from spread.kalshi import build_kalshi_market_url

    return build_kalshi_market_url(clean)


def _compact_vol(val: float) -> str:
    from spread.options import format_compact_number

    return format_compact_number(val)


class AlertManager:
    """Manage push alert state, preferences, priority/quiet-hours, dedup, and delivery."""

    def __init__(self) -> None:
        self.enabled: bool = bool(ALERTS_ENABLED)
        self.last_sent_at: str | None = None
        self.last_error: str = ""

    def provider_config(self) -> dict[str, str]:
        return {
            "provider": str(ALERT_PROVIDER or "").strip().lower(),
            "url": str(ALERT_URL or "").strip(),
            "token": str(ALERT_TOKEN or "").strip(),
            "telegram_token": str(ALERT_TELEGRAM_TOKEN or "").strip(),
            "telegram_chat_id": str(ALERT_TELEGRAM_CHAT_ID or "").strip(),
        }

    def is_configured(self) -> bool:
        cfg = self.provider_config()
        prov = cfg["provider"]
        if prov in ("ntfy", "discord", "webhook"):
            return bool(cfg["url"])
        if prov == "telegram":
            return bool(cfg["telegram_token"] and cfg["telegram_chat_id"])
        return False

    def load_preferences(self) -> None:
        """Apply persisted alert_preferences from SQLite if present."""
        prefs = db.get_alert_preferences()
        if "enabled" in prefs:
            self.enabled = _parse_bool_pref(prefs["enabled"], self.enabled)
        if "pair_watcher_enabled" in prefs:
            from spread.watcher import pair_watcher_controller

            pair_watcher_controller.enabled = _parse_bool_pref(
                prefs["pair_watcher_enabled"], pair_watcher_controller.enabled
            )

    def toggle(self) -> bool:
        self.enabled = not self.enabled
        try:
            db.set_alert_preferences({"enabled": "true" if self.enabled else "false"})
        except Exception:
            pass
        return self.enabled

    def category_enabled(
        self, category: str, *, prefs: dict[str, str] | None = None
    ) -> bool:
        eff_prefs = db.get_alert_preferences() if prefs is None else prefs
        default = DEFAULT_CATEGORY_FLAGS.get(category, True)
        pref_key = f"cat_{category}"
        if pref_key in eff_prefs:
            return _parse_bool_pref(eff_prefs[pref_key], default)
        return default

    def get_min_edge(self, *, prefs: dict[str, str] | None = None) -> float:
        eff = db.get_alert_preferences() if prefs is None else prefs
        return _parse_float_pref(eff, "min_edge", float(ALERT_MIN_EDGE))

    def get_public_url(self, *, prefs: dict[str, str] | None = None) -> str:
        eff = db.get_alert_preferences() if prefs is None else prefs
        raw = eff["public_url"] if "public_url" in eff else PUBLIC_URL
        try:
            return _validate_public_url(raw)
        except ValueError:
            return ""

    def build_app_url(
        self, path_and_query: str = "/", *, prefs: dict[str, str] | None = None
    ) -> str | None:
        base = self.get_public_url(prefs=prefs)
        if not base:
            return None
        path = path_and_query if str(path_and_query).startswith("/") else f"/{path_and_query}"
        return f"{base}{path}"

    def get_cooldown_minutes(self, *, prefs: dict[str, str] | None = None) -> int:
        eff = db.get_alert_preferences() if prefs is None else prefs
        return max(
            0, _parse_int_pref(eff, "cooldown_minutes", int(ALERT_COOLDOWN_MINUTES))
        )

    def get_edge_max_lockup_hours(
        self, *, prefs: dict[str, str] | None = None
    ) -> float:
        eff = db.get_alert_preferences() if prefs is None else prefs
        return max(
            0.0,
            _parse_float_pref(
                eff, "edge_max_lockup_hours", float(ALERT_EDGE_MAX_LOCKUP_HOURS)
            ),
        )

    def get_ws_max_fair_age_mins(self, *, prefs: dict[str, str] | None = None) -> int:
        eff = db.get_alert_preferences() if prefs is None else prefs
        return max(
            1,
            _parse_int_pref(
                eff, "ws_max_fair_age_mins", int(ALERT_WS_MAX_FAIR_AGE_MINS)
            ),
        )

    def get_pair_min_ev(self, *, prefs: dict[str, str] | None = None) -> float:
        eff = db.get_alert_preferences() if prefs is None else prefs
        return _parse_float_pref(eff, "pair_min_ev", float(ALERT_PAIR_MIN_EV))

    def get_pair_min_volume(self, *, prefs: dict[str, str] | None = None) -> float:
        eff = db.get_alert_preferences() if prefs is None else prefs
        return max(
            0.0, _parse_float_pref(eff, "pair_min_volume", float(ALERT_PAIR_MIN_VOLUME))
        )

    def get_pair_max_spread_cents(
        self, *, prefs: dict[str, str] | None = None
    ) -> float:
        eff = db.get_alert_preferences() if prefs is None else prefs
        return max(
            0.0,
            _parse_float_pref(
                eff, "pair_max_spread_cents", float(ALERT_PAIR_MAX_SPREAD_CENTS)
            ),
        )

    def get_pair_max_lockup_hours(
        self, *, prefs: dict[str, str] | None = None
    ) -> float:
        eff = db.get_alert_preferences() if prefs is None else prefs
        return max(
            0.0,
            _parse_float_pref(
                eff, "pair_max_lockup_hours", float(ALERT_PAIR_MAX_LOCKUP_HOURS)
            ),
        )

    def get_pair_cooldown_minutes(
        self, *, prefs: dict[str, str] | None = None
    ) -> int:
        eff = db.get_alert_preferences() if prefs is None else prefs
        return max(
            0,
            _parse_int_pref(
                eff, "pair_cooldown_minutes", int(ALERT_PAIR_COOLDOWN_MINUTES)
            ),
        )

    def get_pair_rearm_delta(self, *, prefs: dict[str, str] | None = None) -> float:
        eff = db.get_alert_preferences() if prefs is None else prefs
        return max(
            0.0,
            _parse_float_pref(eff, "pair_rearm_delta", float(ALERT_PAIR_REARM_DELTA)),
        )

    def get_quiet_hours(self, *, prefs: dict[str, str] | None = None) -> str:
        eff = db.get_alert_preferences() if prefs is None else prefs
        if "quiet_hours" in eff:
            return str(eff["quiet_hours"]).strip()
        return str(ALERT_QUIET_HOURS or "").strip()

    def get_daily_summary_time(self, *, prefs: dict[str, str] | None = None) -> str:
        eff = db.get_alert_preferences() if prefs is None else prefs
        if "daily_summary_time" in eff:
            try:
                return validate_hhmm(eff["daily_summary_time"], "Daily Summary Time")
            except ValueError:
                pass
        try:
            return validate_hhmm(ALERT_DAILY_SUMMARY_TIME, "Daily Summary Time")
        except ValueError:
            return ""

    def get_tipoff_lead_mins(self, *, prefs: dict[str, str] | None = None) -> int:
        eff = db.get_alert_preferences() if prefs is None else prefs
        return max(
            0,
            min(
                360,
                _parse_int_pref(eff, "tipoff_lead_mins", int(ALERT_TIPOFF_LEAD_MINS)),
            ),
        )

    def get_tipoff_kalshi_only(self, *, prefs: dict[str, str] | None = None) -> bool:
        eff = db.get_alert_preferences() if prefs is None else prefs
        if "tipoff_kalshi_only" in eff:
            return _parse_bool_pref(
                eff["tipoff_kalshi_only"], bool(ALERT_TIPOFF_KALSHI_ONLY)
            )
        return bool(ALERT_TIPOFF_KALSHI_ONLY)

    def get_ws_outage_seconds(self, *, prefs: dict[str, str] | None = None) -> int:
        eff = db.get_alert_preferences() if prefs is None else prefs
        return max(
            1, _parse_int_pref(eff, "ws_outage_seconds", int(ALERT_WS_OUTAGE_SECONDS))
        )

    def get_loop_error_threshold(self, *, prefs: dict[str, str] | None = None) -> int:
        eff = db.get_alert_preferences() if prefs is None else prefs
        return max(
            1,
            _parse_int_pref(
                eff, "loop_error_threshold", int(ALERT_LOOP_ERROR_THRESHOLD)
            ),
        )

    def get_login_failure_threshold(
        self, *, prefs: dict[str, str] | None = None
    ) -> int:
        eff = db.get_alert_preferences() if prefs is None else prefs
        return max(
            1,
            _parse_int_pref(
                eff, "login_failure_threshold", int(ALERT_LOGIN_FAILURE_THRESHOLD)
            ),
        )

    def is_quiet_hours(
        self,
        *,
        now: datetime | None = None,
        prefs: dict[str, str] | None = None,
        tz_name: str | None = None,
    ) -> bool:
        raw = self.get_quiet_hours(prefs=prefs)
        if not raw:
            return False
        try:
            clean = validate_quiet_hours(raw)
        except ValueError:
            return False
        if not clean:
            return False
        start_s, end_s = clean.split("-", 1)
        sh, sm = (int(x) for x in start_s.split(":"))
        eh, em = (int(x) for x in end_s.split(":"))
        start_mins = sh * 60 + sm
        end_mins = eh * 60 + em
        if start_mins == end_mins:
            return False

        ref = now or datetime.now(UTC)
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=UTC)
        tz = get_zoneinfo(tz_name if tz_name is not None else get_display_timezone_name())
        local_dt = ref.astimezone(tz)
        cur_mins = local_dt.hour * 60 + local_dt.minute
        if start_mins < end_mins:
            return start_mins <= cur_mins < end_mins
        return cur_mins >= start_mins or cur_mins < end_mins

    def status(self) -> dict[str, Any]:
        cfg = self.provider_config()
        prefs = db.get_alert_preferences()
        tz_name = get_display_timezone_name()
        enabled_cats = sum(
            1 for cat in ALERT_CATEGORIES if self.category_enabled(cat["key"], prefs=prefs)
        )
        return {
            "enabled": self.enabled,
            "configured": self.is_configured(),
            "provider": cfg["provider"],
            "public_url_configured": bool(self.get_public_url(prefs=prefs)),
            "min_edge_pct": round(self.get_min_edge(prefs=prefs) * 100.0, 1),
            "quiet_hours": self.get_quiet_hours(prefs=prefs),
            "display_timezone": tz_name,
            "display_timezone_abbr": get_timezone_abbr(tz_name),
            "enabled_categories_count": enabled_cats,
            "total_categories_count": len(ALERT_CATEGORIES),
            "last_sent_at": self.last_sent_at,
            "last_error": self.last_error,
        }

    def preferences_context(self) -> dict[str, Any]:
        prefs = db.get_alert_preferences()
        tz_name = get_display_timezone_name()
        categories = [
            {
                **cat,
                "enabled": self.category_enabled(cat["key"], prefs=prefs),
            }
            for cat in ALERT_CATEGORIES
        ]
        return {
            "enabled": self.enabled,
            "public_url": self.get_public_url(prefs=prefs),
            "min_edge_pct": round(self.get_min_edge(prefs=prefs) * 100.0, 1),
            "cooldown_minutes": self.get_cooldown_minutes(prefs=prefs),
            "edge_max_lockup_hours": round(
                self.get_edge_max_lockup_hours(prefs=prefs), 1
            ),
            "ws_max_fair_age_mins": self.get_ws_max_fair_age_mins(prefs=prefs),
            "pair_min_ev_pct": round(self.get_pair_min_ev(prefs=prefs) * 100.0, 1),
            "pair_min_volume": int(round(self.get_pair_min_volume(prefs=prefs))),
            "pair_max_spread_cents": round(
                self.get_pair_max_spread_cents(prefs=prefs), 1
            ),
            "pair_max_lockup_hours": round(
                self.get_pair_max_lockup_hours(prefs=prefs), 1
            ),
            "pair_cooldown_minutes": self.get_pair_cooldown_minutes(prefs=prefs),
            "quiet_hours": self.get_quiet_hours(prefs=prefs),
            "daily_summary_time": self.get_daily_summary_time(prefs=prefs),
            "tipoff_lead_mins": self.get_tipoff_lead_mins(prefs=prefs),
            "tipoff_kalshi_only": self.get_tipoff_kalshi_only(prefs=prefs),
            "display_timezone": tz_name,
            "display_timezone_abbr": get_timezone_abbr(tz_name),
            "categories": categories,
            "status": self.status(),
        }

    def update_preferences(self, data: Mapping[str, Any]) -> dict[str, Any]:
        """Validate, persist, and apply updated alert preferences from config UI."""
        updates: dict[str, str] = {}
        new_enabled: bool | None = None
        new_pair_watcher: bool | None = None

        if "enabled" in data:
            new_enabled = _parse_bool_pref(data["enabled"], self.enabled)
            updates["enabled"] = "true" if new_enabled else "false"

        if "pair_watcher_enabled" in data:
            new_pair_watcher = _parse_bool_pref(data["pair_watcher_enabled"], False)
            updates["pair_watcher_enabled"] = "true" if new_pair_watcher else "false"

        for cat in ALERT_CATEGORIES:
            ckey = f"cat_{cat['key']}"
            if ckey in data:
                cval = _parse_bool_pref(
                    data[ckey], DEFAULT_CATEGORY_FLAGS.get(cat["key"], True)
                )
                updates[ckey] = "true" if cval else "false"

        if "public_url" in data:
            updates["public_url"] = _validate_public_url(
                str(data["public_url"]) if data["public_url"] is not None else ""
            )

        if "min_edge_pct" in data:
            try:
                pct = float(str(data["min_edge_pct"]).strip())
            except ValueError as exc:
                raise ValueError("Min Maker Edge % must be a valid number") from exc
            if not (0.1 <= pct <= 99.0):
                raise ValueError("Min Maker Edge % must be between 0.1 and 99.0")
            updates["min_edge"] = f"{pct / 100.0:.6f}"

        if "cooldown_minutes" in data:
            try:
                cd_mins = int(str(data["cooldown_minutes"]).strip())
            except ValueError as exc:
                raise ValueError("Edge Cooldown (mins) must be an integer") from exc
            if not (0 <= cd_mins <= 10080):
                raise ValueError("Edge Cooldown (mins) must be between 0 and 10080")
            updates["cooldown_minutes"] = str(cd_mins)

        if "edge_max_lockup_hours" in data:
            try:
                edge_hrs = float(str(data["edge_max_lockup_hours"]).strip())
            except ValueError as exc:
                raise ValueError("Edge Max Lockup (h) must be a valid number") from exc
            if edge_hrs < 0.0:
                raise ValueError("Edge Max Lockup (h) must be >= 0")
            updates["edge_max_lockup_hours"] = f"{edge_hrs:.2f}"

        if "ws_max_fair_age_mins" in data:
            try:
                mins = int(str(data["ws_max_fair_age_mins"]).strip())
            except ValueError as exc:
                raise ValueError("WS Fair Age Limit must be an integer") from exc
            if not (1 <= mins <= 1440):
                raise ValueError("WS Fair Age Limit must be between 1 and 1440 mins")
            updates["ws_max_fair_age_mins"] = str(mins)

        if "pair_min_ev_pct" in data:
            try:
                ev_pct = float(str(data["pair_min_ev_pct"]).strip())
            except ValueError as exc:
                raise ValueError("Pair Min EV % must be a valid number") from exc
            if not (0.0 <= ev_pct <= 99.0):
                raise ValueError("Pair Min EV % must be between 0.0 and 99.0")
            updates["pair_min_ev"] = f"{ev_pct / 100.0:.6f}"

        if "pair_min_volume" in data:
            try:
                vol = float(str(data["pair_min_volume"]).strip())
            except ValueError as exc:
                raise ValueError("Pair Min Volume must be a valid number") from exc
            if vol < 0.0:
                raise ValueError("Pair Min Volume must be >= 0")
            updates["pair_min_volume"] = f"{vol:.2f}"

        if "pair_max_spread_cents" in data:
            try:
                spd = float(str(data["pair_max_spread_cents"]).strip())
            except ValueError as exc:
                raise ValueError("Pair Max Spread (¢) must be a valid number") from exc
            if spd < 0.0:
                raise ValueError("Pair Max Spread (¢) must be >= 0")
            updates["pair_max_spread_cents"] = f"{spd:.2f}"

        if "pair_max_lockup_hours" in data:
            try:
                hrs = float(str(data["pair_max_lockup_hours"]).strip())
            except ValueError as exc:
                raise ValueError("Pair Max Lockup (h) must be a valid number") from exc
            if hrs < 0.0:
                raise ValueError("Pair Max Lockup (h) must be >= 0")
            updates["pair_max_lockup_hours"] = f"{hrs:.2f}"

        if "pair_cooldown_minutes" in data:
            try:
                pcd_mins = int(str(data["pair_cooldown_minutes"]).strip())
            except ValueError as exc:
                raise ValueError("Pair Cooldown (mins) must be an integer") from exc
            if not (0 <= pcd_mins <= 10080):
                raise ValueError("Pair Cooldown (mins) must be between 0 and 10080")
            updates["pair_cooldown_minutes"] = str(pcd_mins)

        if "quiet_hours" in data:
            updates["quiet_hours"] = validate_quiet_hours(str(data["quiet_hours"]))

        if "daily_summary_time" in data:
            updates["daily_summary_time"] = validate_hhmm(
                str(data["daily_summary_time"]),
                "Daily Summary Time",
            )

        if "tipoff_lead_mins" in data:
            try:
                lead_mins = int(str(data["tipoff_lead_mins"]).strip())
            except ValueError as exc:
                raise ValueError("Tipoff Lead (mins) must be an integer") from exc
            if not (0 <= lead_mins <= 360):
                raise ValueError("Tipoff Lead (mins) must be between 0 and 360")
            updates["tipoff_lead_mins"] = str(lead_mins)

        if "tipoff_kalshi_only" in data:
            k_only = _parse_bool_pref(
                data["tipoff_kalshi_only"], bool(ALERT_TIPOFF_KALSHI_ONLY)
            )
            updates["tipoff_kalshi_only"] = "true" if k_only else "false"

        db.set_alert_preferences(updates)
        if new_enabled is not None:
            self.enabled = new_enabled
        if new_pair_watcher is not None:
            from spread.watcher import pair_watcher_controller

            pair_watcher_controller.enabled = new_pair_watcher

        return self.preferences_context()

    def should_send(
        self,
        dedup_key: str,
        *,
        edge: float | None = None,
        cooldown_minutes: int | None = None,
        rearm_delta: float | None = None,
        now: datetime | None = None,
    ) -> bool:
        row = db.get_alert_log(dedup_key)
        if row is None:
            return True

        eff_cooldown = (
            ALERT_COOLDOWN_MINUTES if cooldown_minutes is None else cooldown_minutes
        )
        if eff_cooldown <= 0 and edge is None:
            return False

        eff_rearm = ALERT_REARM_DELTA if rearm_delta is None else rearm_delta
        last_edge = row["last_edge"]
        if edge is not None and last_edge is not None:
            if (float(edge) - float(last_edge)) >= float(eff_rearm):
                return True

        prev_dt = _parse_iso(row["sent_at"])
        if prev_dt is None:
            return True
        ref_now = now or datetime.now(UTC)
        if eff_cooldown > 0 and (ref_now - prev_dt) >= timedelta(
            minutes=eff_cooldown
        ):
            return True
        return False

    def _dispatch_http(
        self,
        cfg: dict[str, str],
        event_type: str,
        title: str,
        body: str,
        metadata: dict[str, Any] | None,
        sent_at: str,
        http_client: httpx.Client | None,
        *,
        category: str | None = None,
        priority: str = "default",
        tags: str | None = None,
        click_url: str | None = None,
        actions: list[tuple[str, str]] | None = None,
    ) -> None:
        prov = cfg["provider"]
        eff_priority = priority if priority in VALID_PRIORITIES else "default"
        eff_tags = tags or _DEFAULT_TAGS.get(event_type, "chart_with_upwards_trend")
        eff_category = category or EVENT_TO_CATEGORY.get(event_type, event_type)

        close_client = False
        client = http_client
        if client is None:
            client = httpx.Client(timeout=5.0)
            close_client = True

        try:
            if prov == "ntfy":
                ntfy_headers: dict[str, str] = {
                    "Title": _ascii_header(title),
                    "Priority": eff_priority,
                    "Tags": _ascii_header(eff_tags),
                }
                if click_url:
                    clean_click = _ascii_header(click_url)
                    if clean_click:
                        ntfy_headers["Click"] = clean_click
                if actions:
                    action_specs: list[str] = []
                    for act_label, act_url in actions[:3]:
                        clean_lbl = _sanitize_ntfy_action_label(act_label)
                        clean_url = _ascii_header(act_url)
                        if clean_lbl and clean_url:
                            action_specs.append(f"view, {clean_lbl}, {clean_url}")
                    if action_specs:
                        ntfy_headers["Actions"] = "; ".join(action_specs)
                if cfg["token"]:
                    ntfy_headers["Authorization"] = _auth_header_value(cfg["token"])
                resp = client.post(
                    cfg["url"],
                    content=body.encode("utf-8"),
                    headers=ntfy_headers,
                )
            elif prov == "discord":
                if eff_priority == "urgent":
                    content = f"🚨 **[URGENT] {title}**\n{body}"
                elif eff_priority == "high":
                    content = f"⚠️ **{title}**\n{body}"
                else:
                    content = f"**{title}**\n{body}"
                if click_url:
                    content = f"{content}\n[Open in Spread]({click_url})"
                resp = client.post(
                    cfg["url"],
                    json={"content": content},
                )
            elif prov == "telegram":
                if eff_priority == "urgent":
                    text = f"🚨 [URGENT] {title}\n{body}"
                elif eff_priority == "high":
                    text = f"⚠️ {title}\n{body}"
                else:
                    text = f"{title}\n{body}"
                if click_url:
                    text = f"{text}\n{click_url}"
                tg_url = f"https://api.telegram.org/bot{cfg['telegram_token']}/sendMessage"
                resp = client.post(
                    tg_url,
                    json={
                        "chat_id": cfg["telegram_chat_id"],
                        "text": text,
                    },
                )
            elif prov == "webhook":
                webhook_headers: dict[str, str] = {}
                if cfg["token"]:
                    webhook_headers["Authorization"] = _auth_header_value(cfg["token"])
                payload: dict[str, Any] = {
                    "event": event_type,
                    "category": eff_category,
                    "priority": eff_priority,
                    "title": title,
                    "body": body,
                    "metadata": metadata or {},
                    "sent_at": sent_at,
                }
                if click_url:
                    payload["url"] = click_url
                resp = client.post(
                    cfg["url"],
                    json=payload,
                    headers=webhook_headers or None,
                )
            else:
                raise ValueError(f"Unsupported alert provider: {prov!r}")
            resp.raise_for_status()
        finally:
            if close_client:
                client.close()

    def send(
        self,
        event_type: str,
        title: str,
        body: str,
        *,
        category: str | None = None,
        priority: str = "default",
        tags: str | None = None,
        dedup_key: str | None = None,
        edge: float | None = None,
        cooldown_minutes: int | None = None,
        rearm_delta: float | None = None,
        metadata: dict[str, Any] | None = None,
        click_url: str | None = None,
        actions: list[tuple[str, str]] | None = None,
        force: bool = False,
        now: datetime | None = None,
        http_client: httpx.Client | None = None,
    ) -> dict[str, Any]:
        eff_priority = priority if priority in VALID_PRIORITIES else "default"
        eff_category = category or EVENT_TO_CATEGORY.get(event_type)

        if not force:
            if not self.enabled:
                return {"sent": False, "reason": "disabled"}
            if eff_category and not self.category_enabled(eff_category):
                return {"sent": False, "reason": "category_disabled"}
            if eff_priority in ("low", "default") and self.is_quiet_hours(now=now):
                return {"sent": False, "reason": "quiet_hours"}

        if not self.is_configured():
            reason = "Alert provider not configured in .env"
            if force:
                self.last_error = reason
            return {"sent": False, "reason": reason}

        ref_now = now or datetime.now(UTC)
        if dedup_key and not force:
            if not self.should_send(
                dedup_key,
                edge=edge,
                cooldown_minutes=cooldown_minutes,
                rearm_delta=rearm_delta,
                now=ref_now,
            ):
                return {"sent": False, "reason": "deduplicated"}

        cfg = self.provider_config()
        sent_at = ref_now.isoformat()
        try:
            self._dispatch_http(
                cfg=cfg,
                event_type=event_type,
                title=title,
                body=body,
                metadata=metadata,
                sent_at=sent_at,
                http_client=http_client,
                category=eff_category,
                priority=eff_priority,
                tags=tags,
                click_url=click_url,
                actions=actions,
            )
        except Exception as exc:
            logger.warning(
                "Alert delivery failed (%s via %s): %s",
                event_type,
                cfg["provider"],
                exc,
            )
            self.last_error = str(exc)
            return {"sent": False, "reason": str(exc)}

        if dedup_key:
            db.record_alert_log(
                dedup_key=dedup_key,
                event_type=event_type,
                last_edge=edge,
                sent_at=sent_at,
            )
        self.last_sent_at = sent_at
        self.last_error = ""
        return {"sent": True, "provider": cfg["provider"]}

    def notify_edges(
        self,
        opportunities: list[Any],
        *,
        event_type: str = "edge",
        fair_age_mins: int | None = None,
        now: datetime | None = None,
        http_client: httpx.Client | None = None,
    ) -> int:
        eff_category = EVENT_TO_CATEGORY.get(event_type, "edges")
        if (
            not self.enabled
            or not self.category_enabled(eff_category)
            or not self.is_configured()
        ):
            return 0
        prefs = db.get_alert_preferences()
        min_edge = self.get_min_edge(prefs=prefs)
        max_lockup = self.get_edge_max_lockup_hours(prefs=prefs)
        cooldown = self.get_cooldown_minutes(prefs=prefs)
        dismissed_edges = db.get_dismissed_edge_keys()
        ref_now = now or datetime.now(UTC)
        tz_name = get_display_timezone_name()

        sent = 0
        for opp in opportunities:
            maker_edge_raw = getattr(opp, "maker_net_edge", None)
            has_maker = maker_edge_raw is not None
            edge_val = (
                float(maker_edge_raw)
                if maker_edge_raw is not None
                else float(getattr(opp, "net_edge", 0.0))
            )
            if edge_val < min_edge:
                continue
            ticker = str(getattr(opp, "kalshi_ticker", ""))
            side = str(getattr(opp, "side", "YES")).strip().upper()
            if (ticker, side) in dismissed_edges:
                continue

            commence_raw = getattr(opp, "commence_time", None)
            timing = resolve_event_timing(commence_raw, now=ref_now, tz_name=tz_name)
            if timing["is_past"]:
                continue
            hours_until = timing["hours_until"]
            if max_lockup > 0.0 and hours_until is not None and hours_until > max_lockup:
                continue

            ask = float(getattr(opp, "kalshi_ask", 0.0))
            fair = float(getattr(opp, "fair_prob", 0.0))
            sport = str(getattr(opp, "sport", ""))
            mtype = str(getattr(opp, "market_type", "ML"))
            team = str(getattr(opp, "team", ""))
            matchup = str(getattr(opp, "matchup", ""))
            book_source = str(getattr(opp, "book_source", "") or "").strip()
            vol_raw = getattr(opp, "volume", None)
            vol_val = float(vol_raw) if vol_raw is not None else 0.0

            prefix = "[WS] " if event_type == "ws_edge" else ""
            countdown = str(timing["countdown"] or "")
            if countdown == "Live/Soon":
                time_tag = " | Live/Soon"
            elif countdown:
                time_tag = f" | in {countdown}"
            else:
                time_tag = ""
            title = (
                f"{prefix}[{sport} {mtype}{time_tag}] {edge_val * 100:+.1f}% {side}: {team}"
            )

            focus_id = f"card-{_card_dom_id(f'{ticker}-{side}')}"
            click_url = self.build_app_url(
                f"/?{urlencode({'tab': 'leads', 'lead_mode': 'directional', 'focus': focus_id})}",
                prefs=prefs,
            )
            actions: list[tuple[str, str]] = []
            if click_url:
                actions.append(("Open in Spread", click_url))
            k_url = _kalshi_market_url(ticker)
            if k_url:
                actions.append(("Open on Kalshi", k_url))

            meta: dict[str, Any] = {
                "ticker": ticker,
                "side": side,
                "sport": sport,
                "market_type": mtype,
                "net_edge": float(getattr(opp, "net_edge", edge_val)),
                "kalshi_ask": ask,
                "fair_prob": fair,
                "commence_time": str(commence_raw or ""),
                "hours_until": hours_until,
                "click_url": click_url or "",
            }
            header_line = (
                f"{matchup} · {timing['summary']}" if timing["summary"] else matchup
            )
            if has_maker:
                maker_price = max(0.01, round(ask - 0.01, 2))
                price_line = (
                    f"BUY {side} {ticker} Maker @ {maker_price * 100:.0f}c "
                    f"(Ask {ask * 100:.0f}c, Fair {fair * 100:.1f}%, Maker Net {edge_val * 100:+.1f}%)"
                )
                meta["maker_net_edge"] = edge_val
                meta["maker_price"] = maker_price
            else:
                price_line = (
                    f"BUY {side} {ticker} @ {ask * 100:.0f}c (Fair {fair * 100:.1f}%, "
                    f"Net {edge_val * 100:+.1f}%)"
                )
            ctx_parts: list[str] = []
            if book_source:
                ctx_parts.append(f"Source: {book_source}")
            if vol_val > 0.0:
                ctx_parts.append(f"Vol {_compact_vol(vol_val)}")
            if fair_age_mins is not None:
                ctx_parts.append(f"Fair {fair_age_mins}m old")
                meta["fair_age_mins"] = fair_age_mins
            body_lines = [line for line in (header_line, price_line) if line]
            if ctx_parts:
                body_lines.append(" · ".join(ctx_parts))
            body = "\n".join(body_lines)

            res = self.send(
                event_type,
                title,
                body,
                category=eff_category,
                priority="default",
                tags="chart_with_upwards_trend",
                dedup_key=f"edge:{ticker}:{side}",
                edge=edge_val,
                cooldown_minutes=cooldown,
                metadata=meta,
                click_url=click_url,
                actions=actions or None,
                now=ref_now,
                http_client=http_client,
            )
            if res.get("sent"):
                sent += 1
        return sent

    def notify_ws_edge_spike(
        self,
        ticker: str,
        yes_bid: float | None,
        yes_ask: float | None,
        *,
        now: datetime | None = None,
        http_client: httpx.Client | None = None,
    ) -> int:
        """Alert on live WS quote improvements on open edges with fresh sportsbook fair_prob."""
        if (
            not ticker
            or not self.enabled
            or not self.category_enabled("ws_edges")
            or not self.is_configured()
        ):
            return 0

        ref_now = now or datetime.now(UTC)
        rows = db.get_open_edges_for_ticker(ticker, now_iso=ref_now.isoformat())
        if not rows:
            return 0

        from spread import kalshi as kalshi_mod

        max_age_mins = self.get_ws_max_fair_age_mins()
        snap = db.get_kalshi_quote(ticker)
        snap_frac = snap.get("fractional_enabled")
        maker_strat = STRATEGIES["maker_1c_2pct"]
        taker_strat = STRATEGIES["taker_3pct"]

        sent = 0
        for row in rows:
            updated_dt = _parse_iso(str(row["updated_at"] or ""))
            if updated_dt is None:
                continue
            age = ref_now - updated_dt
            if age > timedelta(minutes=max_age_mins):
                continue
            age_mins = max(0, int(age.total_seconds() // 60))

            side = str(row["side"] or "YES").strip().upper()
            if side == "NO":
                side_ask = (
                    round(1.0 - float(yes_bid), 4)
                    if yes_bid is not None and 0.01 <= float(yes_bid) <= 0.99
                    else None
                )
            else:
                side_ask = (
                    float(yes_ask)
                    if yes_ask is not None and 0.01 <= float(yes_ask) <= 0.99
                    else None
                )
            if side_ask is None or not (0.01 <= side_ask <= 0.99):
                continue

            row_keys = set(row.keys())
            row_frac = row["fractional_enabled"] if "fractional_enabled" in row_keys else None
            is_frac = bool(kalshi_mod.ALLOW_FRACTIONAL_CONTRACTS) and bool(
                snap_frac if snap_frac is not None else row_frac
            )
            use_subcent = bool(kalshi_mod.SUBCENT_FEES) and is_frac

            fair_prob = float(row["fair_prob"])
            maker_price = max(
                0.01, round(side_ask - float(maker_strat.maker_price_offset), 2)
            )
            maker_fee = kalshi_fee_per_contract(
                maker_price,
                reference_stake=kalshi_mod.MAX_ORDER_DOLLARS,
                coeff=maker_strat.maker_fee_rate,
                subcent=use_subcent,
            )
            taker_fee = kalshi_fee_per_contract(
                side_ask,
                reference_stake=kalshi_mod.MAX_ORDER_DOLLARS,
                coeff=taker_strat.taker_fee_coeff,
                subcent=use_subcent,
            )
            opp = SimpleNamespace(
                kalshi_ticker=ticker,
                side=side,
                sport=str(row["sport"] or ""),
                market_type=str(row["market_type"] or "ML"),
                team=str(row["team"] or ""),
                matchup=str(row["matchup"] or ""),
                commence_time=str(row["commence_time"] or "")
                if "commence_time" in row_keys
                else "",
                book_source=str(row["book_source"] or "")
                if "book_source" in row_keys
                else "",
                volume=float(row["volume"] or 0.0) if "volume" in row_keys else 0.0,
                kalshi_ask=side_ask,
                fair_prob=fair_prob,
                net_edge=fair_prob - side_ask - taker_fee,
                maker_net_edge=fair_prob - maker_price - maker_fee,
            )
            sent += self.notify_edges(
                [opp],
                event_type="ws_edge",
                fair_age_mins=age_mins,
                now=ref_now,
                http_client=http_client,
            )
        return sent

    def notify_pairs(
        self,
        opportunities: list[Any],
        http_client: httpx.Client | None = None,
        *,
        now: datetime | None = None,
    ) -> int:
        """Alert on strict taker arbs and liquid +EV maker arbs/middles/condors."""
        if (
            not self.enabled
            or not self.category_enabled("pairs")
            or not self.is_configured()
        ):
            return 0

        prefs = db.get_alert_preferences()
        min_ev = self.get_pair_min_ev(prefs=prefs)
        min_vol = self.get_pair_min_volume(prefs=prefs)
        max_spd = self.get_pair_max_spread_cents(prefs=prefs)
        max_lockup = self.get_pair_max_lockup_hours(prefs=prefs)
        rearm = self.get_pair_rearm_delta(prefs=prefs)
        pair_cooldown = self.get_pair_cooldown_minutes(prefs=prefs)
        dismissed_keys = db.get_dismissed_pair_keys()
        ref_now = now or datetime.now(UTC)
        tz_name = get_display_timezone_name()

        # Pass 1: Filter & classify candidates (only strict taker arbs bypass filters)
        taker_candidates: list[dict[str, Any]] = []
        grouped_candidates: dict[str, list[dict[str, Any]]] = {}

        for opp in opportunities:
            pair_key = str(getattr(opp, "pair_key", ""))
            if not pair_key or pair_key in dismissed_keys:
                continue

            is_strict_taker = bool(getattr(opp, "is_strict_taker_arb", False))
            is_strict_maker = bool(getattr(opp, "is_strict_maker_arb", False))
            maker_ev = float(getattr(opp, "maker_middle_ev", 0.0))
            maker_floor = float(getattr(opp, "maker_floor_pnl", 0.0))
            taker_floor = float(getattr(opp, "taker_floor_pnl", 0.0))
            min_vol_val = float(getattr(opp, "min_volume", 0.0))
            max_spd_val = float(getattr(opp, "max_spread_cents", 0.0))
            lockup_val = float(getattr(opp, "lockup_hours", 0.0))

            timing = resolve_event_timing(
                getattr(opp, "commence_time", None),
                fallback_hours=(lockup_val if lockup_val > 0.0 else None),
                now=ref_now,
                tz_name=tz_name,
            )
            if timing["is_past"]:
                continue
            eff_lockup = (
                float(timing["hours_until"])
                if timing["hours_until"] is not None
                else lockup_val
            )

            if is_strict_taker:
                edge_metric = taker_floor
                entry = {
                    "opp": opp,
                    "pair_key": pair_key,
                    "is_strict_taker": True,
                    "is_strict_maker": is_strict_maker,
                    "edge_metric": edge_metric,
                    "priority": "high",
                    "tags": "moneybag",
                    "min_vol": min_vol_val,
                    "max_spd": max_spd_val,
                    "eff_lockup": eff_lockup,
                    "timing": timing,
                    "dedup_key": f"pair:{pair_key}",
                    "extra_count": 0,
                }
                taker_candidates.append(entry)
                continue

            edge_metric = maker_floor if is_strict_maker else maker_ev
            if edge_metric < min_ev:
                continue
            if min_vol_val < min_vol:
                continue
            if max_spd > 0.0 and max_spd_val > max_spd:
                continue
            if max_lockup > 0.0 and eff_lockup > max_lockup:
                continue

            group_key = _pair_game_dedup_key(opp)
            entry = {
                "opp": opp,
                "pair_key": pair_key,
                "is_strict_taker": False,
                "is_strict_maker": is_strict_maker,
                "edge_metric": edge_metric,
                "priority": "default",
                "tags": "moneybag" if is_strict_maker else "dart",
                "min_vol": min_vol_val,
                "max_spd": max_spd_val,
                "eff_lockup": eff_lockup,
                "timing": timing,
                "dedup_key": group_key,
                "extra_count": 0,
            }
            grouped_candidates.setdefault(group_key, []).append(entry)

        # Pass 2: Consolidate non-taker candidates to best 1 per game
        selected: list[dict[str, Any]] = list(taker_candidates)
        for group in grouped_candidates.values():
            group.sort(
                key=lambda item: (
                    -int(item["is_strict_maker"]),
                    -float(item["edge_metric"]),
                    -float(item["min_vol"]),
                    float(item["max_spd"]),
                    str(item["pair_key"]),
                )
            )
            winner = dict(group[0])
            winner["extra_count"] = max(0, len(group) - 1)
            selected.append(winner)

        # Pass 3: Format and deliver
        sent = 0
        for item in selected:
            opp = item["opp"]
            pair_key = item["pair_key"]
            is_strict_taker = item["is_strict_taker"]
            is_strict_maker = item["is_strict_maker"]
            edge_metric = item["edge_metric"]
            min_vol_val = item["min_vol"]
            max_spd_val = item["max_spd"]
            eff_lockup = item["eff_lockup"]
            timing = item["timing"]
            extra_count = item["extra_count"]

            pair_type = str(getattr(opp, "pair_type", "pair"))
            sport = str(getattr(opp, "sport", ""))
            matchup = str(getattr(opp, "matchup", ""))
            l1_ticker = str(getattr(opp, "leg1_ticker", ""))
            l1_lbl = str(getattr(opp, "leg1_label", ""))
            l1_side = str(getattr(opp, "leg1_side", ""))
            l1_maker = float(getattr(opp, "leg1_maker_price", 0.0))
            l1_ask = float(getattr(opp, "leg1_ask", 0.0))
            l2_ticker = str(getattr(opp, "leg2_ticker", ""))
            l2_lbl = str(getattr(opp, "leg2_label", ""))
            l2_side = str(getattr(opp, "leg2_side", ""))
            l2_maker = float(getattr(opp, "leg2_maker_price", 0.0))
            l2_ask = float(getattr(opp, "leg2_ask", 0.0))
            maker_floor = float(getattr(opp, "maker_floor_pnl", 0.0))
            maker_ev = float(getattr(opp, "maker_middle_ev", 0.0))
            taker_floor = float(getattr(opp, "taker_floor_pnl", 0.0))
            mid_lbl = str(getattr(opp, "middle_label", ""))
            prior_pct = float(getattr(opp, "middle_prior_prob", 0.0)) * 100.0
            rr_val = getattr(opp, "rr_ratio", None)

            kind_label = _pair_short_kind(
                pair_type,
                is_strict_taker=is_strict_taker,
                is_strict_maker=is_strict_maker,
            )
            countdown = str(timing["countdown"] or "")
            if countdown == "Live/Soon":
                time_tag = " | Live/Soon"
            elif countdown:
                time_tag = f" | in {countdown}"
            else:
                time_tag = ""

            title = f"[{sport} {kind_label}{time_tag}] {edge_metric * 100:+.1f}%: {matchup}"

            lines: list[str] = []
            if timing["summary"]:
                lines.append(str(timing["summary"]))
            clean_mid = _clean_pair_middle_label(mid_lbl, prior_pct, pair_type)
            if clean_mid:
                lines.append(clean_mid)
            if is_strict_taker:
                lines.append(f"Leg 1: {l1_lbl} {l1_side} @ {l1_ask * 100:.0f}c (Ask)")
                lines.append(f"Leg 2: {l2_lbl} {l2_side} @ {l2_ask * 100:.0f}c (Ask)")
            else:
                lines.append(
                    f"Leg 1: {l1_lbl} {l1_side} Maker @ {l1_maker * 100:.0f}c (Ask {l1_ask * 100:.0f}c)"
                )
                lines.append(
                    f"Leg 2: {l2_lbl} {l2_side} Maker @ {l2_maker * 100:.0f}c (Ask {l2_ask * 100:.0f}c)"
                )

            vol_str = _compact_vol(min_vol_val)
            rr_str = ""
            if rr_val is not None and float(rr_val) > 0:
                rr_f = float(rr_val)
                rr_str = f"R:R {rr_f:.1f}:1" if rr_f < 100 else f"R:R {rr_f:.0f}:1"

            if is_strict_taker:
                metrics = [
                    f"Taker Floor {_format_signed_dollars(taker_floor)}",
                    f"Maker {_format_signed_dollars(maker_floor)}",
                ]
            elif is_strict_maker:
                metrics = [
                    f"Maker Floor {_format_signed_dollars(maker_floor)} (fill risk)",
                    f"Taker {_format_signed_dollars(taker_floor)}",
                ]
            else:
                metrics = [
                    f"Floor {_format_signed_dollars(maker_floor)}",
                    f"EV {_format_signed_dollars(maker_ev)}",
                ]
                if rr_str:
                    metrics.append(rr_str)
            metrics.extend([f"Vol {vol_str}", f"Spd {max_spd_val:.0f}c"])
            lines.append(" | ".join(metrics))

            if extra_count > 0:
                plural = "s" if extra_count > 1 else ""
                lines.append(
                    f"+{extra_count} other pair{plural} on this game in Spread"
                )

            body = "\n".join(lines)

            focus_id = f"pair-card-{_card_dom_id(pair_key)}"
            click_url = self.build_app_url(
                f"/?{urlencode({'tab': 'leads', 'lead_mode': 'pairs', 'focus': focus_id})}",
                prefs=prefs,
            )
            actions: list[tuple[str, str]] = []
            if click_url:
                actions.append(("Open in Spread", click_url))
            k1_url = _kalshi_market_url(l1_ticker)
            k2_url = _kalshi_market_url(l2_ticker)
            if k1_url and k2_url:
                if k1_url == k2_url:
                    actions.append(("Open on Kalshi", k1_url))
                else:
                    actions.append(("Kalshi Leg 1", k1_url))
                    actions.append(("Kalshi Leg 2", k2_url))
            elif k1_url:
                actions.append(("Open on Kalshi", k1_url))
            elif k2_url:
                actions.append(("Open on Kalshi", k2_url))

            res = self.send(
                "pair",
                title,
                body,
                category="pairs",
                priority=item["priority"],
                tags=item["tags"],
                dedup_key=item["dedup_key"],
                edge=edge_metric,
                cooldown_minutes=pair_cooldown,
                rearm_delta=rearm,
                metadata={
                    "pair_key": pair_key,
                    "pair_type": pair_type,
                    "sport": sport,
                    "matchup": matchup,
                    "commence_time": str(getattr(opp, "commence_time", "") or ""),
                    "hours_until": eff_lockup,
                    "is_strict_taker_arb": is_strict_taker,
                    "is_strict_maker_arb": is_strict_maker,
                    "maker_floor_pnl": maker_floor,
                    "maker_middle_ev": maker_ev,
                    "taker_floor_pnl": taker_floor,
                    "min_volume": min_vol_val,
                    "max_spread_cents": max_spd_val,
                    "lockup_hours": float(getattr(opp, "lockup_hours", 0.0)),
                    "consolidated_count": 1 + extra_count,
                    "click_url": click_url or "",
                },
                click_url=click_url,
                actions=actions or None,
                now=ref_now,
                http_client=http_client,
            )
            if res.get("sent"):
                sent += 1
        return sent

    def notify_fill(
        self,
        mode: str,
        order_id: str,
        ticker: str,
        side: str,
        price: str,
        contracts: int | str,
        http_client: httpx.Client | None = None,
    ) -> bool:
        if not order_id:
            return False
        title = f"[{mode.upper()}] Order Filled: {side.upper()} {ticker}"
        body = f"Filled {contracts}x {side.upper()} on {ticker} @ ${price} ({order_id})"
        click_url = self.build_app_url("/?tab=positions")
        actions: list[tuple[str, str]] = []
        if click_url:
            actions.append(("Open Positions", click_url))
        k_url = _kalshi_market_url(ticker)
        if k_url:
            actions.append(("Open on Kalshi", k_url))
        res = self.send(
            "fill",
            title,
            body,
            category="fills",
            priority="default",
            tags="white_check_mark",
            dedup_key=f"fill:{mode.lower()}:{order_id}",
            cooldown_minutes=0,
            metadata={
                "mode": mode.lower(),
                "order_id": order_id,
                "ticker": ticker,
                "side": side.upper(),
                "price": price,
                "contracts": contracts,
            },
            click_url=click_url,
            actions=actions or None,
            http_client=http_client,
        )
        return bool(res.get("sent"))

    def notify_external_cancel(
        self,
        mode: str,
        order_id: str,
        ticker: str,
        side: str,
        action: str,
        status: str,
        http_client: httpx.Client | None = None,
    ) -> bool:
        if not order_id:
            return False
        norm_status = str(status or "canceled").strip().lower()
        title = f"[{mode.upper()}] Order {norm_status.title()}: {action.upper()} {side.upper()} {ticker}"
        body = f"Resting {action.upper()} {side.upper()} on {ticker} became {norm_status} ({order_id})"
        click_url = self.build_app_url("/?tab=orders")
        actions = [("Open Orders", click_url)] if click_url else None
        res = self.send(
            "order_cancel",
            title,
            body,
            category="fills",
            priority="default",
            tags="x",
            dedup_key=f"cancel:{mode.lower()}:{order_id}",
            cooldown_minutes=0,
            metadata={
                "mode": mode.lower(),
                "order_id": order_id,
                "ticker": ticker,
                "side": side.upper(),
                "action": action.lower(),
                "status": norm_status,
            },
            click_url=click_url,
            actions=actions,
            http_client=http_client,
        )
        return bool(res.get("sent"))

    def notify_settlement(
        self,
        mode: str,
        order_id: str,
        ticker: str,
        side: str,
        result: str,
        pnl: str,
        http_client: httpx.Client | None = None,
    ) -> bool:
        if not order_id:
            return False
        title = f"[{mode.upper()}] Settled ({result.upper()}): {ticker}"
        body = f"{side.upper()} on {ticker} settled {result.upper()} | P&L: ${pnl} ({order_id})"
        click_url = self.build_app_url("/?tab=history")
        actions = [("Open History", click_url)] if click_url else None
        res = self.send(
            "settlement",
            title,
            body,
            category="settlements",
            priority="low",
            tags="trophy",
            dedup_key=f"settle:{mode.lower()}:{order_id}",
            cooldown_minutes=0,
            metadata={
                "mode": mode.lower(),
                "order_id": order_id,
                "ticker": ticker,
                "side": side.upper(),
                "result": result,
                "pnl": pnl,
            },
            click_url=click_url,
            actions=actions,
            http_client=http_client,
        )
        return bool(res.get("sent"))

    def notify_quota_status(
        self,
        status: dict[str, Any],
        *,
        monthly_budget: int | None = None,
        http_client: httpx.Client | None = None,
    ) -> int:
        if (
            not self.enabled
            or not self.category_enabled("quota")
            or not self.is_configured()
        ):
            return 0
        day = datetime.now(UTC).strftime("%Y-%m-%d")
        click_url = self.build_app_url("/")
        actions = [("Open Spread", click_url)] if click_url else None
        sent = 0

        daily_cap = int(status.get("daily_cap") or 0)
        daily_used = int(status.get("daily_used") or 0)
        if daily_cap > 0:
            daily_pct = (daily_used / daily_cap) * 100.0
            for threshold in (100, 80):
                if daily_pct >= threshold:
                    res = self.send(
                        "quota",
                        f"Odds API Daily Quota {threshold}% ({daily_used}/{daily_cap})",
                        f"Daily Odds API spend reached {daily_used}/{daily_cap} credits ({daily_pct:.0f}%).",
                        category="quota",
                        priority="high" if threshold == 100 else "default",
                        tags="warning" if threshold == 100 else "hourglass",
                        dedup_key=f"quota:daily:{day}:{threshold}",
                        cooldown_minutes=0,
                        metadata={"scope": "daily", "threshold": threshold, **status},
                        click_url=click_url,
                        actions=actions,
                        http_client=http_client,
                    )
                    if res.get("sent"):
                        sent += 1
                    break

        budget = monthly_budget or settings.odds_monthly_budget
        remaining = status.get("remaining")
        if budget > 0 and remaining is not None:
            used_month = max(0, budget - int(remaining))
            month_pct = (used_month / budget) * 100.0
            month_key = datetime.now(UTC).strftime("%Y-%m")
            for threshold in (100, 80):
                if month_pct >= threshold:
                    res = self.send(
                        "quota",
                        f"Odds API Monthly Quota {threshold}% ({remaining} left)",
                        f"Monthly Odds API quota is at {used_month}/{budget} ({month_pct:.0f}%, {remaining} remaining).",
                        category="quota",
                        priority="high" if threshold == 100 else "default",
                        tags="warning" if threshold == 100 else "hourglass",
                        dedup_key=f"quota:monthly:{month_key}:{threshold}",
                        cooldown_minutes=0,
                        metadata={"scope": "monthly", "threshold": threshold, **status},
                        click_url=click_url,
                        actions=actions,
                        http_client=http_client,
                    )
                    if res.get("sent"):
                        sent += 1
                    break

        return sent

    def notify_safety_event(
        self,
        subtype: str,
        title: str,
        body: str,
        *,
        priority: str = "high",
        dedup_key: str | None = None,
        cooldown_minutes: int | None = 15,
        metadata: dict[str, Any] | None = None,
        http_client: httpx.Client | None = None,
    ) -> bool:
        tags = "rotating_light" if priority == "urgent" else "warning"
        target_path = (
            "/?tab=orders"
            if str(subtype or "").startswith(("mm_", "auto_scalp"))
            else "/"
        )
        click_url = self.build_app_url(target_path)
        actions = [("Open Spread", click_url)] if click_url else None
        res = self.send(
            "safety",
            title,
            body,
            category="safety",
            priority=priority,
            tags=tags,
            dedup_key=dedup_key,
            cooldown_minutes=cooldown_minutes,
            metadata={"subtype": subtype, **(metadata or {})},
            click_url=click_url,
            actions=actions,
            http_client=http_client,
        )
        return bool(res.get("sent"))

    def notify_system_event(
        self,
        subtype: str,
        title: str,
        body: str,
        *,
        priority: str = "default",
        dedup_key: str | None = None,
        cooldown_minutes: int | None = 30,
        tags: str | None = None,
        metadata: dict[str, Any] | None = None,
        http_client: httpx.Client | None = None,
    ) -> bool:
        eff_tags = tags or (
            "white_check_mark"
            if subtype == "ws_recovery"
            else ("rocket" if subtype == "startup" else "warning")
        )
        click_url = self.build_app_url("/")
        actions = [("Open Spread", click_url)] if click_url else None
        res = self.send(
            "system",
            title,
            body,
            category="system",
            priority=priority,
            tags=eff_tags,
            dedup_key=dedup_key,
            cooldown_minutes=cooldown_minutes,
            metadata={"subtype": subtype, **(metadata or {})},
            click_url=click_url,
            actions=actions,
            http_client=http_client,
        )
        return bool(res.get("sent"))

    def notify_startup(
        self,
        mode: str,
        warnings: list[str] | None = None,
        http_client: httpx.Client | None = None,
    ) -> bool:
        warn_list = [w for w in (warnings or []) if w]
        if warn_list:
            body = "Warnings:\n" + "\n".join(f"- {w}" for w in warn_list)
        else:
            body = "Startup checks passed with 0 warnings."
        return self.notify_system_event(
            "startup",
            f"Spread Started ({mode.upper()})",
            body,
            priority="low",
            dedup_key=None,
            tags="rocket",
            metadata={"mode": mode.lower(), "warnings": warn_list},
            http_client=http_client,
        )

    def notify_loop_error(
        self,
        loop_key: str,
        label: str,
        consecutive_errors: int,
        error: str,
        http_client: httpx.Client | None = None,
    ) -> bool:
        if consecutive_errors < self.get_loop_error_threshold():
            return False
        return self.notify_system_event(
            "loop_error",
            f"{label} Failing ({consecutive_errors}x)",
            error,
            priority="default",
            dedup_key=f"sys:loop_err:{loop_key}",
            cooldown_minutes=30,
            metadata={"loop": loop_key, "consecutive_errors": consecutive_errors},
            http_client=http_client,
        )

    def notify_security_event(
        self,
        subtype: str,
        title: str,
        body: str,
        *,
        priority: str = "high",
        dedup_key: str | None = None,
        cooldown_minutes: int | None = 15,
        metadata: dict[str, Any] | None = None,
        http_client: httpx.Client | None = None,
    ) -> bool:
        tags = "rotating_light" if priority == "urgent" else "shield"
        click_url = self.build_app_url("/")
        actions = [("Open Spread", click_url)] if click_url else None
        res = self.send(
            "security",
            title,
            body,
            category="security",
            priority=priority,
            tags=tags,
            dedup_key=dedup_key,
            cooldown_minutes=cooldown_minutes,
            metadata={"subtype": subtype, **(metadata or {})},
            click_url=click_url,
            actions=actions,
            http_client=http_client,
        )
        return bool(res.get("sent"))

    def notify_daily_slate_summary(
        self,
        day_summary: dict[str, Any],
        *,
        quota_status: dict[str, Any] | None = None,
        force: bool = False,
        now: datetime | None = None,
        http_client: httpx.Client | None = None,
    ) -> bool:
        total_games = int(day_summary.get("total_games") or 0)
        if total_games <= 0 and not force:
            return False

        date_iso = str(day_summary.get("date_iso") or "")
        short_day = str(day_summary.get("short_day") or "")
        short_date = str(day_summary.get("short_date") or date_iso)
        kalshi_listed = int(day_summary.get("kalshi_listed_games") or 0)
        sport_counts = day_summary.get("sport_counts") or {}
        kalshi_sport_keys = list(day_summary.get("kalshi_sport_keys") or [])
        active_sport_keys = list(day_summary.get("active_sport_keys") or [])
        est_credits = int(day_summary.get("est_credits") or 0)
        waves = list(day_summary.get("waves") or [])

        sport_breakdown = ", ".join(
            f"{sp} {cnt}" for sp, cnt in sport_counts.items()
        )
        title_date = f"{short_day}, {short_date}".strip(", ")
        title = (
            f"Daily Slate ({title_date}): {total_games} games ({sport_breakdown})"
            if sport_breakdown
            else f"Daily Slate ({title_date}): {total_games} games"
        )

        active_labels = [
            sk.split("_")[-1].upper()
            for sk in (kalshi_sport_keys or active_sport_keys)
        ]
        lines = [
            (
                f"Kalshi Listed: {kalshi_listed}/{total_games} · "
                f"Active: {', '.join(active_labels) or 'None'} (Est. <= {est_credits} cr)"
            )
        ]
        for w in waves[:4]:
            lines.append(
                f"- {w.get('label')} ({w.get('time_range_display')}): "
                f"{w.get('game_count', 0)}g, {w.get('kalshi_listed_count', 0)} on Kalshi · "
                f"Scan {w.get('scan_window_display')}"
            )
        if len(waves) > 4:
            lines.append(f"... +{len(waves) - 4} more wave(s)")
        if quota_status:
            lines.append(
                f"Odds API Quota: {quota_status.get('remaining', '?')} left · "
                f"Today {quota_status.get('daily_used', 0)}/{quota_status.get('daily_cap', '?')} cr "
                f"({quota_status.get('throttle_mode', '')})"
            )

        click_url = self.build_app_url("/?tab=schedule")
        actions = [("Open Schedule", click_url)] if click_url else None
        res = self.send(
            "schedule_digest",
            title,
            "\n".join(lines),
            category="schedule",
            priority="default",
            tags="calendar",
            dedup_key=f"sched:daily:{date_iso}",
            cooldown_minutes=0,
            metadata={
                "date_iso": date_iso,
                "total_games": total_games,
                "kalshi_listed_games": kalshi_listed,
                "est_credits": est_credits,
            },
            click_url=click_url,
            actions=actions,
            force=force,
            now=now,
            http_client=http_client,
        )
        return bool(res.get("sent"))

    def notify_tipoff_wave(
        self,
        wave: dict[str, Any],
        *,
        quota_status: dict[str, Any] | None = None,
        force: bool = False,
        now: datetime | None = None,
        http_client: httpx.Client | None = None,
    ) -> bool:
        wave_id = str(wave.get("wave_id") or "")
        label = str(wave.get("label") or "Tipoff Wave")
        mins_until = float(wave.get("mins_until_first") or 0.0)
        countdown = (
            format_countdown_hours(mins_until / 60.0)
            if mins_until > 0.0
            else "Soon"
        )
        sports = [str(s) for s in (wave.get("sports") or [])]
        sports_csv = ", ".join(sports) or "Sports"
        sport_counts = wave.get("sport_counts") or {}
        time_range = str(wave.get("time_range_display") or "")
        game_count = int(wave.get("game_count") or 0)
        kalshi_listed = int(wave.get("kalshi_listed_count") or 0)
        est_credits = int(wave.get("est_credits") or 0)
        games = list(wave.get("games") or [])

        title = f"Scan Window: {label} in {countdown} ({sports_csv})"
        sport_counts_txt = ", ".join(
            f"{sp} {cnt}" for sp, cnt in sport_counts.items()
        )
        quota_txt = ""
        if quota_status:
            quota_txt = (
                f" · Quota {quota_status.get('daily_used', 0)}/{quota_status.get('daily_cap', '?')} today "
                f"({quota_status.get('remaining', '?')} left)"
            )
        lines = [
            f"Tipoff: {time_range} · {game_count} game(s), {kalshi_listed} on Kalshi",
            f"Targets: {sport_counts_txt or sports_csv} · Est. <= {est_credits} cr{quota_txt}",
        ]
        sample_games = sorted(
            games,
            key=lambda g: (
                not bool(g.get("kalshi_listed")),
                str(g.get("start_time_utc") or ""),
            ),
        )
        for g in sample_games[:4]:
            match_txt = str(g.get("short_matchup") or g.get("matchup") or "")
            time_txt = str(g.get("start_time_short") or "")
            k_tag = " [Kalshi]" if g.get("kalshi_listed") else ""
            lines.append(f"- {match_txt} ({time_txt}){k_tag}")
        if len(games) > 4:
            lines.append(f"+{len(games) - 4} more in wave")

        sched_url = self.build_app_url("/?tab=schedule")
        leads_url = self.build_app_url("/?tab=leads")
        actions: list[tuple[str, str]] = []
        if sched_url:
            actions.append(("Open Schedule", sched_url))
        if leads_url:
            actions.append(("Open Leads", leads_url))

        res = self.send(
            "schedule_tipoff",
            title,
            "\n".join(lines),
            category="schedule",
            priority="default",
            tags="alarm_clock",
            dedup_key=f"sched:tipoff:{wave_id}",
            cooldown_minutes=0,
            metadata={
                "wave_id": wave_id,
                "label": label,
                "game_count": game_count,
                "kalshi_listed_count": kalshi_listed,
                "est_credits": est_credits,
            },
            click_url=sched_url,
            actions=actions or None,
            force=force,
            now=now,
            http_client=http_client,
        )
        return bool(res.get("sent"))

    def send_test_alert(self, http_client: httpx.Client | None = None) -> dict[str, Any]:
        click_url = self.build_app_url("/")
        actions = [("Open Spread", click_url)] if click_url else None
        return self.send(
            "test",
            "Spread Test Alert",
            "Test notification from Spread alert pipeline.",
            priority="default",
            tags="bell",
            click_url=click_url,
            actions=actions,
            force=True,
            http_client=http_client,
        )


alert_manager = AlertManager()
