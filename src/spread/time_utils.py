"""UTC-first time helpers and user-configurable display timezone formatting."""

from __future__ import annotations

from datetime import UTC, date, datetime, timezone
from datetime import time as dt_time
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_DISPLAY_TIMEZONE = "UTC"

# Kalshi sports ticker date slugs (e.g. KXNBAGAME-26DEC06...) and ESPN scoreboard
# ?dates=YYYYMMDD query parameters follow US Eastern schedule dates (exchange convention),
# never the server host timezone or the user's display timezone.
KALSHI_TICKER_TZ = ZoneInfo("America/New_York")

COMMON_TIMEZONES: tuple[tuple[str, str], ...] = (
    ("UTC", "UTC — Coordinated Universal Time"),
    # Americas
    ("America/New_York", "America/New_York (Eastern — ET)"),
    ("America/Chicago", "America/Chicago (Central — CT)"),
    ("America/Denver", "America/Denver (Mountain — MT)"),
    ("America/Phoenix", "America/Phoenix (Arizona — MST)"),
    ("America/Los_Angeles", "America/Los_Angeles (Pacific — PT)"),
    ("America/Anchorage", "America/Anchorage (Alaska — AKT)"),
    ("Pacific/Honolulu", "Pacific/Honolulu (Hawaii — HST)"),
    ("America/Toronto", "America/Toronto (Eastern — Canada)"),
    ("America/Vancouver", "America/Vancouver (Pacific — Canada)"),
    ("America/Mexico_City", "America/Mexico_City (Central — Mexico)"),
    ("America/Sao_Paulo", "America/Sao_Paulo (Brasilia — BRT)"),
    # Europe
    ("Europe/London", "Europe/London (UK — GMT/BST)"),
    ("Europe/Dublin", "Europe/Dublin (Ireland — GMT/IST)"),
    ("Europe/Paris", "Europe/Paris (Central Europe — CET)"),
    ("Europe/Berlin", "Europe/Berlin (Central Europe — CET)"),
    ("Europe/Amsterdam", "Europe/Amsterdam (Central Europe — CET)"),
    ("Europe/Zurich", "Europe/Zurich (Central Europe — CET)"),
    ("Europe/Athens", "Europe/Athens (Eastern Europe — EET)"),
    # Asia / Pacific
    ("Asia/Dubai", "Asia/Dubai (Gulf — GST)"),
    ("Asia/Kolkata", "Asia/Kolkata (India — IST)"),
    ("Asia/Bangkok", "Asia/Bangkok (Indochina — ICT)"),
    ("Asia/Singapore", "Asia/Singapore (Singapore — SGT)"),
    ("Asia/Hong_Kong", "Asia/Hong_Kong (Hong Kong — HKT)"),
    ("Asia/Tokyo", "Asia/Tokyo (Japan — JST)"),
    ("Asia/Seoul", "Asia/Seoul (Korea — KST)"),
    ("Australia/Sydney", "Australia/Sydney (AEST/AEDT)"),
    ("Australia/Melbourne", "Australia/Melbourne (AEST/AEDT)"),
    ("Pacific/Auckland", "Pacific/Auckland (New Zealand — NZST/NZDT)"),
)


def utc_now() -> datetime:
    """Return current timezone-aware UTC datetime."""
    return datetime.now(UTC)


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(UTC).isoformat()


def utc_today_str(now: datetime | None = None) -> str:
    """Return YYYY-MM-DD in UTC."""
    ref = now or datetime.now(UTC)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=UTC)
    return ref.astimezone(UTC).strftime("%Y-%m-%d")


def utc_day_start(now: datetime | None = None) -> datetime:
    """Return midnight (00:00:00+00:00) of the current UTC day."""
    ref = now or datetime.now(UTC)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=UTC)
    return datetime.combine(ref.astimezone(UTC).date(), dt_time.min, tzinfo=UTC)


def parse_utc_dt(raw: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp or datetime object into an aware UTC datetime."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        dt = raw
    else:
        text = str(raw).strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def to_utc_iso(raw: Any) -> str | None:
    """Normalize an ISO-8601 timestamp or datetime into a canonical UTC ISO string."""
    dt = parse_utc_dt(raw)
    return dt.isoformat() if dt is not None else None


def validate_timezone(raw: str | None) -> str:
    """Validate an IANA timezone name (empty defaults to 'UTC')."""
    text = (raw or "").strip()
    if not text:
        return DEFAULT_DISPLAY_TIMEZONE
    if text.upper() == "UTC":
        return "UTC"
    if len(text) > 64 or ".." in text or text.startswith("/"):
        raise ValueError(f"Unsupported IANA timezone: {text!r}")
    try:
        ZoneInfo(text)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise ValueError(f"Unsupported IANA timezone: {text!r}") from exc
    return text


def get_zoneinfo(tz_name: str | None) -> ZoneInfo | timezone:
    """Return a tzinfo object for tz_name, falling back safely to UTC."""
    text = (tz_name or "").strip()
    if not text or text.upper() == "UTC":
        return UTC
    try:
        return ZoneInfo(text)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return UTC


def get_display_timezone_name() -> str:
    """Resolve the active display timezone from SQLite app_settings, or env config default."""
    from spread import config, db

    stored = db.get_app_setting("display_timezone")
    if stored:
        try:
            return validate_timezone(stored)
        except ValueError:
            pass
    try:
        return validate_timezone(config.settings.display_timezone)
    except ValueError:
        return DEFAULT_DISPLAY_TIMEZONE


def get_display_tz(tz_name: str | None = None) -> ZoneInfo | timezone:
    """Return the tzinfo for the explicit tz_name or active display timezone."""
    name = tz_name if tz_name is not None else get_display_timezone_name()
    return get_zoneinfo(name)


def get_timezone_abbr(
    tz_name: str | None = None, now: datetime | None = None
) -> str:
    """Return the short timezone abbreviation (e.g. UTC, EST, PST, JST) at `now`."""
    name = tz_name if tz_name is not None else get_display_timezone_name()
    if not name or name.upper() == "UTC":
        return "UTC"
    tz = get_zoneinfo(name)
    ref = now or datetime.now(UTC)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=UTC)
    abbr = ref.astimezone(tz).tzname()
    return abbr or name


def get_timezone_offset_label(
    tz_name: str | None = None, now: datetime | None = None
) -> str:
    """Return formatted UTC offset string such as 'UTC+00:00' or 'UTC-05:00'."""
    tz = get_display_tz(tz_name)
    ref = now or datetime.now(UTC)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=UTC)
    offset = ref.astimezone(tz).utcoffset()
    if offset is None:
        return "UTC+00:00"
    total_mins = int(offset.total_seconds() // 60)
    sign = "+" if total_mins >= 0 else "-"
    hrs, mins = divmod(abs(total_mins), 60)
    return f"UTC{sign}{hrs:02d}:{mins:02d}"


def format_display_event_dt(raw: Any, tz_name: str | None = None) -> str:
    """Format an event timestamp for leads/pairs/positions cards in the display timezone."""
    dt_utc = parse_utc_dt(raw)
    if dt_utc is None:
        return ""
    tz = get_display_tz(tz_name)
    return dt_utc.astimezone(tz).strftime("%a, %b %-d · %-I:%M %p %Z")


def format_display_short_ts(raw: Any, tz_name: str | None = None) -> str:
    """Format a compact timestamp (e.g. journal / settings) in the display timezone."""
    dt_utc = parse_utc_dt(raw)
    if dt_utc is None:
        return ""
    tz = get_display_tz(tz_name)
    return dt_utc.astimezone(tz).strftime("%b %-d, %-I:%M %p %Z")


def display_date_of(raw: Any, tz_name: str | None = None) -> date | None:
    """Return the calendar date of `raw` in the display timezone."""
    dt_utc = parse_utc_dt(raw)
    if dt_utc is None:
        return None
    tz = get_display_tz(tz_name)
    return dt_utc.astimezone(tz).date()


def timezone_options_for_select(selected: str) -> list[tuple[str, str]]:
    """Return timezone dropdown options, including a custom valid zone if outside curated list."""
    options = list(COMMON_TIMEZONES)
    known = {val for val, _ in options}
    clean = (selected or "").strip()
    if clean and clean not in known:
        try:
            validated = validate_timezone(clean)
            if validated not in known:
                options.insert(1, (validated, f"{validated} (Custom)"))
        except ValueError:
            pass
    return options
