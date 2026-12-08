"""One-time login links, for getting in when Keycloak is down.

`manage.py emergency_login` creates one, so shell access on the server is what proves who you are.
Each is a file named after the token's hash, holding the expiry time. The token itself isn't
stored, and using it deletes the file.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import time
from pathlib import Path

from django.conf import settings

LINK_LIFETIME_SECONDS = 10 * 60
SESSION_LIFETIME_SECONDS = 60 * 60


def token_dir() -> Path:
    configured = getattr(settings, "EMERGENCY_LOGIN_DIR", None)
    if configured:
        return Path(configured)
    return Path(settings.DATABASES["default"]["NAME"]).parent / "emergency_login"


def _token_file(token: str) -> Path:
    return token_dir() / hashlib.sha256(token.encode()).hexdigest()


def _expires_at(path: Path) -> float:
    try:
        return float(path.read_text())
    except ValueError:
        return 0.0


def remove_expired() -> None:
    for path in token_dir().glob("*"):
        try:
            if _expires_at(path) < time.time():
                path.unlink()
        except FileNotFoundError:
            pass


def create_token() -> str:
    token_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
    remove_expired()
    token = secrets.token_urlsafe(32)
    fd = os.open(_token_file(token), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(str(time.time() + LINK_LIFETIME_SECONDS))
    return token


def consume_token(token: str) -> bool:
    """True exactly once for a token that hasn't expired."""
    path = _token_file(token)
    try:
        expires_at = _expires_at(path)
        path.unlink()  # only one of several concurrent requests gets past this
    except FileNotFoundError:
        return False
    return expires_at >= time.time()
