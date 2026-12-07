import base64
import getpass
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import sys
import time
from collections import deque
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlparse

from fastapi import Request
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from starlette.middleware.base import BaseHTTPMiddleware

SESSION_COOKIE_NAME = "spread_session"
CSRF_COOKIE_NAME = "spread_csrf"
_PROCESS_FALLBACK_SECRET = secrets.token_urlsafe(32)


def hash_password(password: str) -> str:
    """Hash a password using stdlib scrypt with a 16-byte random salt."""
    if not password:
        raise ValueError("Password cannot be empty")
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    salt_b64 = base64.urlsafe_b64encode(salt).decode("ascii")
    dk_b64 = base64.urlsafe_b64encode(dk).decode("ascii")
    return f"scrypt${salt_b64}${dk_b64}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored scrypt$<salt>$<hash> digest."""
    if not password or not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 3 or parts[0] != "scrypt":
        return False
    try:
        salt = base64.urlsafe_b64decode(parts[1].encode("ascii"))
        expected = base64.urlsafe_b64decode(parts[2].encode("ascii"))
    except Exception:
        return False
    actual = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=len(expected)
    )
    return hmac.compare_digest(actual, expected)


def sign_payload(payload: dict[str, Any], secret: str) -> str:
    """Create a compact HMAC-SHA256 signed token."""
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    body = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return f"{body}.{sig_b64}"


def verify_payload(token: str, secret: str) -> dict[str, Any] | None:
    """Verify HMAC signature and expiry (`exp`) of a signed token."""
    if not token or not secret or "." not in token:
        return None
    body, sig_b64 = token.split(".", 1)
    expected_sig = hmac.new(
        secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256
    ).digest()
    expected_b64 = base64.urlsafe_b64encode(expected_sig).decode("ascii").rstrip("=")
    if not hmac.compare_digest(sig_b64, expected_b64):
        return None
    padded = body + "=" * (-len(body) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    exp = data.get("exp")
    if exp is not None and float(exp) < time.time():
        return None
    return data


class LoginRateLimiter:
    """Simple sliding-window IP rate limiter for failed logins."""

    def __init__(self, max_attempts: int = 10, window_seconds: int = 900) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._attempts: dict[str, deque[float]] = {}

    def _prune(self, ip: str, now: float) -> deque[float]:
        dq = self._attempts.setdefault(ip, deque())
        cutoff = now - self.window_seconds
        while dq and dq[0] < cutoff:
            dq.popleft()
        return dq

    def is_limited(self, ip: str) -> bool:
        dq = self._prune(ip, time.monotonic())
        return len(dq) >= self.max_attempts

    def record_failure(self, ip: str) -> None:
        now = time.monotonic()
        dq = self._prune(ip, now)
        dq.append(now)

    def reset(self, ip: str) -> None:
        self._attempts.pop(ip, None)

    def failure_count(self, ip: str) -> int:
        return len(self._prune(ip, time.monotonic()))


login_rate_limiter = LoginRateLimiter()


@dataclass(frozen=True)
class AuthSettings:
    mode: str
    secret_key: str
    password_hash: str
    allow_insecure_local: bool
    cookie_secure: bool
    session_ttl: int
    proxy_header: str
    proxy_allowed_user: str

    def config_error(self) -> str | None:
        if self.mode == "password":
            if len(self.secret_key) < 32 or not self.password_hash:
                return (
                    "Authentication is not configured (fail-closed). "
                    "Set SPREAD_SECRET_KEY (>=32 chars) and SPREAD_ADMIN_PASSWORD_HASH in .env. "
                    "Generate them with `python -m spread.security generate-secret` and "
                    "`python -m spread.security hash-password`."
                )
            return None
        if self.mode == "proxy":
            if len(self.secret_key) < 32 or not self.proxy_allowed_user:
                return (
                    "Proxy auth is misconfigured (fail-closed). "
                    "Set SPREAD_SECRET_KEY (>=32 chars) and SPREAD_PROXY_ALLOWED_USER in .env."
                )
            return None
        if self.mode == "disabled":
            if not self.allow_insecure_local:
                return (
                    "SPREAD_AUTH_MODE=disabled requires SPREAD_ALLOW_INSECURE_LOCAL=true "
                    "(fail-closed)."
                )
            return None
        return f"Unsupported SPREAD_AUTH_MODE: {self.mode!r}"

    def csrf_signing_secret(self) -> str:
        return self.secret_key or _PROCESS_FALLBACK_SECRET


def get_auth_settings() -> AuthSettings:
    return AuthSettings(
        mode=os.getenv("SPREAD_AUTH_MODE", "password").strip().lower(),
        secret_key=os.getenv("SPREAD_SECRET_KEY", ""),
        password_hash=os.getenv("SPREAD_ADMIN_PASSWORD_HASH", ""),
        allow_insecure_local=os.getenv("SPREAD_ALLOW_INSECURE_LOCAL", "false")
        .strip()
        .lower()
        in ("1", "true", "yes"),
        cookie_secure=os.getenv("SPREAD_COOKIE_SECURE", "true").strip().lower()
        in ("1", "true", "yes"),
        session_ttl=int(os.getenv("SPREAD_SESSION_TTL_SECONDS", "43200")),
        proxy_header=os.getenv(
            "SPREAD_PROXY_AUTH_HEADER", "Cf-Access-Authenticated-User-Email"
        ),
        proxy_allowed_user=os.getenv("SPREAD_PROXY_ALLOWED_USER", "").strip(),
    )


def get_client_ip(request: Request) -> str:
    return request.client.host if request.client and request.client.host else "unknown"


def get_effective_client_ip(request: Request) -> str:
    """Resolve client IP, honoring X-Forwarded-For only from loopback/private proxies."""
    peer = get_client_ip(request)
    xff = (request.headers.get("x-forwarded-for") or "").strip()
    if xff and peer != "unknown":
        try:
            addr = ipaddress.ip_address(peer)
            if addr.is_loopback or addr.is_private:
                forwarded = xff.split(",", 1)[0].strip()
                if forwarded:
                    return forwarded
        except ValueError:
            pass
    return peer


def _add_security_headers(response: Response) -> Response:
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("Cache-Control", "no-store")
    return response


def _check_origin(request: Request) -> bool:
    expected_hosts: set[str] = set()
    if request.url.hostname:
        expected_hosts.add(request.url.hostname.lower())
    host_header = request.headers.get("host", "")
    if host_header:
        expected_hosts.add(host_header.split(":", 1)[0].strip().lower())
    xf_host = request.headers.get("x-forwarded-host", "")
    if xf_host:
        expected_hosts.add(xf_host.split(",", 1)[0].split(":", 1)[0].strip().lower())

    origin = request.headers.get("origin")
    if origin is not None:
        if origin.strip().lower() == "null":
            return False
        origin_host = urlparse(origin).hostname
        return bool(origin_host and origin_host.lower() in expected_hosts)

    referer = request.headers.get("referer")
    if referer is not None:
        ref_host = urlparse(referer).hostname
        return bool(ref_host and ref_host.lower() in expected_hosts)

    return True


def create_session_token(settings: AuthSettings) -> str:
    now = int(time.time())
    return sign_payload(
        {
            "sub": "owner",
            "csrf": secrets.token_urlsafe(32),
            "iat": now,
            "exp": now + settings.session_ttl,
        },
        settings.secret_key,
    )


def create_csrf_token(settings: AuthSettings, csrf_value: str | None = None) -> tuple[str, str]:
    val = csrf_value or secrets.token_urlsafe(32)
    signed = sign_payload(
        {"csrf": val, "exp": int(time.time()) + settings.session_ttl},
        settings.csrf_signing_secret(),
    )
    return val, signed


def sanitize_next_path(raw: str | None) -> str:
    """Validate an internal relative redirect path, blocking open redirects and control chars."""
    text = (raw or "").strip()
    if (
        not text
        or len(text) > 512
        or any(ch in text for ch in ("\r", "\n", "\x00", "\\"))
        or not text.startswith("/")
        or text.startswith("//")
    ):
        return ""
    parsed = urlparse(text)
    if parsed.scheme or parsed.netloc or not parsed.path.startswith("/"):
        return ""
    if parsed.path in ("/login", "/logout"):
        return ""
    return text


def _unauthorized_response(request: Request) -> Response:
    if request.headers.get("HX-Request") == "true":
        return Response(status_code=401, headers={"HX-Redirect": "/login"})
    if request.method.upper() == "GET":
        raw_target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        safe_next = sanitize_next_path(raw_target)
        if safe_next and safe_next != "/":
            return RedirectResponse(
                f"/login?{urlencode({'next': safe_next})}", status_code=303
            )
    return RedirectResponse("/login", status_code=303)


class SecurityMiddleware(BaseHTTPMiddleware):
    """Enforce single-owner auth, CSRF protection, and security headers fail-closed."""

    async def dispatch(self, request: Request, call_next) -> Response:
        path = request.url.path
        if path == "/healthz":
            return _add_security_headers(await call_next(request))
        if path.startswith("/static/") and request.method.upper() in {"GET", "HEAD"}:
            response = await call_next(request)
            response.headers.setdefault("Cache-Control", "public, max-age=3600")
            return _add_security_headers(response)

        settings = get_auth_settings()
        cfg_err = settings.config_error()
        if cfg_err is not None:
            return _add_security_headers(PlainTextResponse(cfg_err, status_code=503))

        request.state.auth_mode = settings.mode
        is_mutating = request.method.upper() in {"POST", "PUT", "PATCH", "DELETE"}

        if is_mutating and not _check_origin(request):
            return _add_security_headers(
                PlainTextResponse("Forbidden: origin mismatch", status_code=403)
            )

        csrf_cookie_raw = request.cookies.get(CSRF_COOKIE_NAME, "")
        csrf_cookie_data = verify_payload(csrf_cookie_raw, settings.csrf_signing_secret())
        raw_cookie_csrf = csrf_cookie_data.get("csrf") if csrf_cookie_data else None
        cookie_csrf: str | None = (
            raw_cookie_csrf if isinstance(raw_cookie_csrf, str) else None
        )
        has_valid_csrf_cookie = cookie_csrf is not None
        request.state.has_valid_csrf_cookie = has_valid_csrf_cookie

        if path == "/login" and settings.mode == "password":
            if cookie_csrf is not None:
                csrf_val = cookie_csrf
                csrf_signed = None
            else:
                csrf_val, csrf_signed = create_csrf_token(settings)
            request.state.csrf_token = csrf_val

            if is_mutating:
                # If X-CSRF-Token header is provided, verify immediately; otherwise /login verifies form csrf_token
                header_token = request.headers.get("X-CSRF-Token")
                if header_token is not None:
                    if not has_valid_csrf_cookie or not hmac.compare_digest(
                        header_token, csrf_val
                    ):
                        return _add_security_headers(
                            PlainTextResponse("Forbidden: invalid CSRF token", status_code=403)
                        )
            response = await call_next(request)
            if csrf_signed is not None and not is_mutating:
                response.set_cookie(
                    key=CSRF_COOKIE_NAME,
                    value=csrf_signed,
                    httponly=True,
                    samesite="lax",
                    secure=settings.cookie_secure,
                    max_age=settings.session_ttl,
                )
            return _add_security_headers(response)

        # Authenticate non-login routes
        session_csrf: str | None = None
        if settings.mode == "password":
            session_raw = request.cookies.get(SESSION_COOKIE_NAME, "")
            session_data = verify_payload(session_raw, settings.secret_key)
            if not session_data or session_data.get("sub") != "owner" or not session_data.get("csrf"):
                return _add_security_headers(_unauthorized_response(request))
            session_csrf = str(session_data["csrf"])
            request.state.csrf_token = session_csrf
            csrf_signed = None
        elif settings.mode == "proxy":
            user_val = (request.headers.get(settings.proxy_header) or "").strip()
            if not user_val or not hmac.compare_digest(
                user_val.lower(), settings.proxy_allowed_user.lower()
            ):
                return _add_security_headers(
                    PlainTextResponse("Forbidden: proxy identity required", status_code=403)
                )
            if cookie_csrf is not None:
                session_csrf = cookie_csrf
                csrf_signed = None
            else:
                session_csrf, csrf_signed = create_csrf_token(settings)
            request.state.csrf_token = session_csrf
        else:
            # disabled (with SPREAD_ALLOW_INSECURE_LOCAL=true)
            if cookie_csrf is not None:
                session_csrf = cookie_csrf
                csrf_signed = None
            else:
                session_csrf, csrf_signed = create_csrf_token(settings)
            request.state.csrf_token = session_csrf

        if is_mutating:
            submitted = request.headers.get("X-CSRF-Token", "")
            if not session_csrf or not hmac.compare_digest(submitted, session_csrf):
                return _add_security_headers(
                    PlainTextResponse("Forbidden: invalid CSRF token", status_code=403)
                )

        response = await call_next(request)
        if csrf_signed is not None and not is_mutating:
            response.set_cookie(
                key=CSRF_COOKIE_NAME,
                value=csrf_signed,
                httponly=True,
                samesite="lax",
                secure=settings.cookie_secure,
                max_age=settings.session_ttl,
            )
        return _add_security_headers(response)


def _cli() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "generate-secret":
        print(secrets.token_urlsafe(48))
        return 0
    if cmd == "hash-password":
        pw1 = getpass.getpass("Admin password: ")
        pw2 = getpass.getpass("Confirm password: ")
        if pw1 != pw2:
            print("Error: passwords do not match.", file=sys.stderr)
            return 1
        print(hash_password(pw1))
        return 0
    print(
        "Usage: python -m spread.security <generate-secret|hash-password>",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(_cli())
