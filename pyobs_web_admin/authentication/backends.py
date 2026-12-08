"""Password logins (the shared admin account, at /login/ and /admin/login/) and whether they're on."""

from __future__ import annotations

from django.conf import settings
from django.contrib.auth.backends import ModelBackend
from pyobs_auth.settings import keycloak_configured

BACKEND = "pyobs_web_admin.authentication.backends.PasswordBackend"


def password_login_enabled() -> bool:
    """ADMIN_PASSWORD_LOGIN, or if that's None: only where Keycloak isn't configured."""
    explicit = getattr(settings, "ADMIN_PASSWORD_LOGIN", None)
    if explicit is None:
        return not keycloak_configured()
    return bool(explicit)


class PasswordBackend(ModelBackend):
    """The only authentication backend. Refuses passwords when password login is off, and loads
    the user of every session, Keycloak and emergency-link ones included.

    Its name differs from ModelBackend's, so sessions from before it existed are anonymous.
    """

    def authenticate(self, request, username=None, password=None, **kwargs):
        if not password_login_enabled():
            return None
        return super().authenticate(request, username=username, password=password, **kwargs)
