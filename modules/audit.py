"""Audit log: one JSON line for every state-changing API request, saying who did what, and where.

Everything under /api/ that isn't a read is logged, so a new endpoint is covered without anyone
thinking of it. Request bodies are never logged (some carry passwords).
"""

from __future__ import annotations

import json
import logging
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote

from django.conf import settings

# Sent by a hub to its remote hosts, URL-encoded. Only believed on hub-authenticated requests.
ACTOR_HEADER = "X-Pyobs-Actor"

_logger = logging.getLogger(__name__)


@dataclass
class RequestContext:
    actor: str
    # remote hosts this request sent a write to, filled in by proxy.call
    remote_hosts: list[str] = field(default_factory=list)


current: ContextVar[RequestContext | None] = ContextVar("audit_request", default=None)


def log_file() -> Path:
    configured = getattr(settings, "AUDIT_LOG_FILE", None)
    return Path(configured) if configured else Path(settings.PYOBS_LOG_DIR) / "pyobs-web-admin-audit.log"


def identify(request) -> tuple[str, str]:
    """(actor, how they are authenticated) of a request that got past LoginRequiredMiddleware."""
    if getattr(request, "_hub_authenticated", False):
        return request._hub_client, f"hub:{request._hub_client}"
    if getattr(request, "_bearer_authenticated", False):
        return request.user.username, "keycloak-bearer"
    if request.session.get("authenticated"):
        method = "emergency-link" if request.session.get("emergency") else "shared-login"
        return request.session.get("username", ""), method
    return request.user.username, "keycloak-session"


def _address(request) -> dict:
    remote = request.META.get("REMOTE_ADDR", "")
    entry = {"address": remote}
    # behind the local reverse proxy, the last X-Forwarded-For entry is the one nginx added
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded and remote in ("127.0.0.1", "::1"):
        entry["forwarded_for"] = forwarded.split(",")[-1].strip()
    return entry


def write(request, action: str, **fields) -> None:
    actor, method = identify(request)
    entry = {
        "time": datetime.now(UTC).isoformat(timespec="seconds"),
        "action": action,
        "actor": actor,
        "auth": method,
        **_address(request),
        **fields,
    }
    if getattr(request, "_hub_authenticated", False) and request.headers.get(ACTOR_HEADER):
        entry["on_behalf_of"] = unquote(request.headers[ACTOR_HEADER])
    line = json.dumps(entry)
    try:
        # one short write in append mode, so the gunicorn workers don't need a lock
        with open(log_file(), "a") as f:
            f.write(line + "\n")
    except OSError:
        _logger.exception("Could not write the audit log, entry was: %s", line)


class AuditMiddleware:
    """Last in MIDDLEWARE: only sees requests that LoginRequiredMiddleware let through."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method in ("GET", "HEAD", "OPTIONS") or not request.path_info.startswith("/api/"):
            return self.get_response(request)

        context = RequestContext(actor=identify(request)[0])
        # the module to be created is only named in the body, which has to be read before the view does
        new_module = _body_name(request) if request.path_info == "/api/modules/create/" else None
        reset = current.set(context)
        try:
            response = self.get_response(request)
        finally:
            current.reset(reset)

        match = request.resolver_match
        kwargs = match.kwargs if match else {}
        fields = {
            "target": new_module or kwargs.get("name") or kwargs.get("user"),
            "host": ",".join(dict.fromkeys(context.remote_hosts)) or "localhost",
            "status": response.status_code,
        }
        success = _success(response)
        if success is not None:
            fields["success"] = success
        write(request, (match and match.url_name) or request.path_info, **fields)
        return response


def _body_name(request) -> str | None:
    try:
        name = json.loads(request.body).get("name")
    except (ValueError, AttributeError):
        return None
    return name if isinstance(name, str) else None


def _success(response) -> bool | None:
    """Most actions answer 200 with {"success": false, ...} when they fail."""
    if not response.get("Content-Type", "").startswith("application/json"):
        return None
    try:
        data = json.loads(response.content)
    except ValueError:
        return None
    return data.get("success") if isinstance(data, dict) else None
