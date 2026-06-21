import time
import bcrypt
from collections import defaultdict
from fastapi import Cookie, Request
from fastapi.responses import RedirectResponse
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

from app.config import settings

# ---------------------------------------------------------------------------
# Password verification
# ---------------------------------------------------------------------------

def verify_password(plain: str) -> bool:
    """Compare a plaintext password against the bcrypt hash in settings."""
    return bcrypt.checkpw(
        plain.encode("utf-8"),
        settings.hashed_password.encode("utf-8"),
    )


# ---------------------------------------------------------------------------
# Session token (signed cookie)
# ---------------------------------------------------------------------------

_serializer = URLSafeTimedSerializer(settings.session_secret, salt="yt2pod-session")


def create_session_token() -> str:
    return _serializer.dumps("authenticated")


def validate_session_token(token: str) -> bool:
    try:
        _serializer.loads(
            token,
            max_age=settings.session_ttl_hours * 3600,
        )
        return True
    except (BadSignature, SignatureExpired):
        return False


# ---------------------------------------------------------------------------
# Rate limiter — simple in-memory token bucket (max 5 attempts / 60 s per IP)
# ---------------------------------------------------------------------------

_MAX_ATTEMPTS = 5
_WINDOW_SECONDS = 60

# {ip: [(timestamp, ...), ...]}
_attempt_log: dict[str, list[float]] = defaultdict(list)


def is_rate_limited(ip: str) -> bool:
    now = time.monotonic()
    window_start = now - _WINDOW_SECONDS
    attempts = [t for t in _attempt_log[ip] if t > window_start]
    _attempt_log[ip] = attempts
    return len(attempts) >= _MAX_ATTEMPTS


def record_attempt(ip: str) -> None:
    _attempt_log[ip].append(time.monotonic())


# ---------------------------------------------------------------------------
# FastAPI dependency — require authenticated session
# ---------------------------------------------------------------------------

def require_auth(request: Request, session: str | None = Cookie(default=None)):
    """Redirect to /login if the session cookie is missing or invalid."""
    if session and validate_session_token(session):
        return True
    return RedirectResponse(url="/login", status_code=302)
