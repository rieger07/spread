"""Outbound push alerts (ntfy, Discord, Telegram, Webhook) with SQLite deduplication."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from spread import db
from spread.config import settings

logger = logging.getLogger(__name__)

ALERTS_ENABLED = settings.alerts_enabled
ALERT_PROVIDER = settings.alert_provider
ALERT_URL = settings.alert_url
ALERT_TOKEN = settings.alert_token
ALERT_TELEGRAM_TOKEN = settings.alert_telegram_token
ALERT_TELEGRAM_CHAT_ID = settings.alert_telegram_chat_id
ALERT_MIN_EDGE = settings.alert_min_edge
ALERT_COOLDOWN_MINUTES = settings.alert_cooldown_minutes
ALERT_REARM_DELTA = settings.alert_rearm_delta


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


class AlertManager:
    """Manage push alert state, deduplication/cooldown, and provider delivery."""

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

    def toggle(self) -> bool:
        self.enabled = not self.enabled
        return self.enabled

    def status(self) -> dict[str, Any]:
        cfg = self.provider_config()
        return {
            "enabled": self.enabled,
            "configured": self.is_configured(),
            "provider": cfg["provider"],
            "min_edge_pct": round(float(ALERT_MIN_EDGE) * 100.0, 1),
            "last_sent_at": self.last_sent_at,
            "last_error": self.last_error,
        }

    def should_send(
        self,
        dedup_key: str,
        *,
        edge: float | None = None,
        cooldown_minutes: int | None = None,
        rearm_delta: float | None = None,
    ) -> bool:
        row = db.get_alert_log(dedup_key)
        if row is None:
            return True

        eff_cooldown = ALERT_COOLDOWN_MINUTES if cooldown_minutes is None else cooldown_minutes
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
        if eff_cooldown > 0 and (datetime.now(UTC) - prev_dt) >= timedelta(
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
    ) -> None:
        prov = cfg["provider"]
        close_client = False
        client = http_client
        if client is None:
            client = httpx.Client(timeout=5.0)
            close_client = True

        try:
            if prov == "ntfy":
                ntfy_headers: dict[str, str] = {
                    "Title": title,
                    "Priority": "default",
                    "Tags": "chart_with_upwards_trend",
                }
                if cfg["token"]:
                    ntfy_headers["Authorization"] = _auth_header_value(cfg["token"])
                resp = client.post(
                    cfg["url"],
                    content=body.encode("utf-8"),
                    headers=ntfy_headers,
                )
            elif prov == "discord":
                resp = client.post(
                    cfg["url"],
                    json={"content": f"**{title}**\n{body}"},
                )
            elif prov == "telegram":
                tg_url = f"https://api.telegram.org/bot{cfg['telegram_token']}/sendMessage"
                resp = client.post(
                    tg_url,
                    json={
                        "chat_id": cfg["telegram_chat_id"],
                        "text": f"{title}\n{body}",
                    },
                )
            elif prov == "webhook":
                webhook_headers: dict[str, str] = {}
                if cfg["token"]:
                    webhook_headers["Authorization"] = _auth_header_value(cfg["token"])
                resp = client.post(
                    cfg["url"],
                    json={
                        "event": event_type,
                        "title": title,
                        "body": body,
                        "metadata": metadata or {},
                        "sent_at": sent_at,
                    },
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
        dedup_key: str | None = None,
        edge: float | None = None,
        cooldown_minutes: int | None = None,
        metadata: dict[str, Any] | None = None,
        force: bool = False,
        http_client: httpx.Client | None = None,
    ) -> dict[str, Any]:
        if not force and not self.enabled:
            return {"sent": False, "reason": "disabled"}
        if not self.is_configured():
            reason = "Alert provider not configured in .env"
            if force:
                self.last_error = reason
            return {"sent": False, "reason": reason}

        if dedup_key and not force:
            if not self.should_send(
                dedup_key, edge=edge, cooldown_minutes=cooldown_minutes
            ):
                return {"sent": False, "reason": "deduplicated"}

        cfg = self.provider_config()
        now = datetime.now(UTC).isoformat()
        try:
            self._dispatch_http(
                cfg=cfg,
                event_type=event_type,
                title=title,
                body=body,
                metadata=metadata,
                sent_at=now,
                http_client=http_client,
            )
        except Exception as exc:
            logger.warning("Alert delivery failed (%s via %s): %s", event_type, cfg["provider"], exc)
            self.last_error = str(exc)
            return {"sent": False, "reason": str(exc)}

        if dedup_key:
            db.record_alert_log(
                dedup_key=dedup_key,
                event_type=event_type,
                last_edge=edge,
                sent_at=now,
            )
        self.last_sent_at = now
        self.last_error = ""
        return {"sent": True, "provider": cfg["provider"]}

    def notify_edges(
        self, opportunities: list[Any], http_client: httpx.Client | None = None
    ) -> int:
        if not self.enabled or not self.is_configured():
            return 0
        sent = 0
        for opp in opportunities:
            maker_edge_raw = getattr(opp, "maker_net_edge", None)
            has_maker = maker_edge_raw is not None
            edge_val = (
                float(maker_edge_raw)
                if maker_edge_raw is not None
                else float(getattr(opp, "net_edge", 0.0))
            )
            if edge_val < float(ALERT_MIN_EDGE):
                continue
            ticker = str(getattr(opp, "kalshi_ticker", ""))
            side = str(getattr(opp, "side", "YES")).strip().upper()
            ask = float(getattr(opp, "kalshi_ask", 0.0))
            fair = float(getattr(opp, "fair_prob", 0.0))
            sport = str(getattr(opp, "sport", ""))
            mtype = str(getattr(opp, "market_type", "ML"))
            team = str(getattr(opp, "team", ""))
            matchup = str(getattr(opp, "matchup", ""))
            title = f"[{sport} {mtype}] {edge_val * 100:+.1f}% {side}: {team}"
            meta: dict[str, Any] = {
                "ticker": ticker,
                "side": side,
                "sport": sport,
                "market_type": mtype,
                "net_edge": float(getattr(opp, "net_edge", edge_val)),
                "kalshi_ask": ask,
                "fair_prob": fair,
            }
            if has_maker:
                maker_price = max(0.01, round(ask - 0.01, 2))
                body = (
                    f"{matchup}\n"
                    f"BUY {side} {ticker} Maker @ {maker_price * 100:.0f}c "
                    f"(Ask {ask * 100:.0f}c, Fair {fair * 100:.1f}%, Maker Net {edge_val * 100:+.1f}%)"
                )
                meta["maker_net_edge"] = edge_val
                meta["maker_price"] = maker_price
            else:
                body = (
                    f"{matchup}\n"
                    f"BUY {side} {ticker} @ {ask * 100:.0f}c (Fair {fair * 100:.1f}%, "
                    f"Net {edge_val * 100:+.1f}%)"
                )
            res = self.send(
                "edge",
                title,
                body,
                dedup_key=f"edge:{ticker}:{side}",
                edge=edge_val,
                metadata=meta,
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
        res = self.send(
            "fill",
            title,
            body,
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
        res = self.send(
            "settlement",
            title,
            body,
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
        if not self.enabled or not self.is_configured():
            return 0
        day = datetime.now(UTC).strftime("%Y-%m-%d")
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
                        dedup_key=f"quota:daily:{day}:{threshold}",
                        cooldown_minutes=0,
                        metadata={"scope": "daily", "threshold": threshold, **status},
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
                        dedup_key=f"quota:monthly:{month_key}:{threshold}",
                        cooldown_minutes=0,
                        metadata={"scope": "monthly", "threshold": threshold, **status},
                        http_client=http_client,
                    )
                    if res.get("sent"):
                        sent += 1
                    break

        return sent

    def send_test_alert(self, http_client: httpx.Client | None = None) -> dict[str, Any]:
        return self.send(
            "test",
            "Spread Test Alert",
            "Test notification from Spread alert pipeline.",
            force=True,
            http_client=http_client,
        )


alert_manager = AlertManager()
