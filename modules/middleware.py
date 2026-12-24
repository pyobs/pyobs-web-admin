import hmac
import logging

from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import Resolver404, resolve, reverse
from pyobs_auth.bearer import BearerError, authenticate_bearer
from pyobs_auth.settings import keycloak_configured

from modules import proxy
from pyobs_web_admin.authentication.backends import password_login_enabled

_logger = logging.getLogger(__name__)

# What a Keycloak access token may call: what the app needs, nothing that changes configuration,
# packages or users. By URL name, so the list does not depend on how the paths are written.
BEARER_ALLOWED_URL_NAMES = frozenset({
    "api_app_me",
    "api_all_statuses",
    "api_state",
    "api_status",
    "api_start",
    "api_stop",
    "api_restart",
    "api_logs",
    "api_all_logs",
})
# Public: tells a client whether this is a web-admin it can talk to, and how.
PUBLIC_API_PATH = "/api/app/"


def _configured_clients() -> list[dict]:
    """Named external-caller tokens, plus the legacy flat HUB_TOKEN as a "default" client."""
    clients = list(getattr(settings, "HUB_CLIENTS", []))
    legacy = getattr(settings, "HUB_TOKEN", "")
    if legacy:
        clients.append({"name": "default", "token": legacy})
    return clients


class HubTokenMiddleware:
    """Runs before CsrfViewMiddleware — marks hub-authenticated requests so CSRF is skipped."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        token = request.headers.get("X-Hub-Token", "")
        if token:
            for client in _configured_clients():
                if hmac.compare_digest(token, client["token"]):
                    request._dont_enforce_csrf_checks = True
                    request._hub_authenticated = True
                    request._hub_client = client["name"]
                    break
        return self.get_response(request)


def _json_error(message: str, status: int, *, challenge: bool = False) -> JsonResponse:
    response = JsonResponse({"error": message}, status=status)
    if challenge:
        response["WWW-Authenticate"] = "Bearer"
    return response


class BearerAuthMiddleware:
    """Keycloak access tokens in ``Authorization: Bearer`` for the app, instead of a session.

    Runs after AuthenticationMiddleware, before CsrfViewMiddleware and LoginRequiredMiddleware. A
    request with a bearer header is decided here and never falls back to the session or a login
    redirect: a refused token is a 401 or 403 in JSON. Without the header nothing changes.

    Only the endpoints in BEARER_ALLOWED_URL_NAMES are open to a token. CSRF is skipped for a
    validated token only (the browser does not add it by itself), as for the hub token.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        scheme = request.headers.get("Authorization", "").split(" ", 1)[0].lower()
        if scheme != "bearer" or request.path_info == PUBLIC_API_PATH:
            return self.get_response(request)
        if not keycloak_configured():
            return _json_error("Token login is not configured", 401, challenge=True)

        try:
            result = authenticate_bearer(request.headers.get("Authorization"))
        except BearerError as e:
            _logger.warning("Bearer token refused (%s): %s", e.status, e)
            return _json_error(str(e), e.status, challenge=e.status == 401)
        except Exception:
            # e.g. Keycloak not reachable and its keys not cached yet
            _logger.exception("Could not check a bearer token")
            return _json_error("Could not check the token, try again later", 503)
        if result is None:
            # a Bearer header that is not one of ours: still no session fallback
            return _json_error("Invalid token", 401, challenge=True)

        try:
            url_name = resolve(request.path_info).url_name
        except Resolver404:
            url_name = None
        if url_name not in BEARER_ALLOWED_URL_NAMES:
            return _json_error("Not available with a token", 403)

        request.user, request._bearer_claims = result
        request._bearer_authenticated = True
        # Django's CSRF check skips this, only reachable after the token was validated above
        request._dont_enforce_csrf_checks = True
        return self.get_response(request)


class HostParamMiddleware:
    """``?host=<name>`` selects the host for one request, instead of the session's active host.

    A client with a token has no session to remember the host in. Unknown names are refused
    rather than falling back to localhost, which would act on the wrong machine.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        name = request.GET.get("host")
        if name and request.path_info.startswith("/api/"):
            if name not in {h["name"] for h in proxy.all_hosts()}:
                return _json_error("Unknown host", 400)
            request._host_name = name
        return self.get_response(request)


class LoginRequiredMiddleware:
    """Two independent logins share this gate: the shared admin account, by password or emergency
    link (a plain session["authenticated"] flag), and Keycloak (a real django.contrib.auth User, via
    request.user - AuthenticationMiddleware must run before this)."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if getattr(request, "_hub_authenticated", False) or getattr(request, "_bearer_authenticated", False):
            return self.get_response(request)
        if request.path_info == PUBLIC_API_PATH:
            return self.get_response(request)
        # A password session stops counting once password login is turned off. Removed rather
        # than ignored, so it doesn't linger in a session later used for a Keycloak login.
        if (request.session.get("authenticated") and not request.session.get("emergency")
                and not password_login_enabled()):
            del request.session["authenticated"]
            request.session.pop("username", None)
        authenticated = (
            request.session.get("authenticated") or request.user.is_authenticated
        )
        if not authenticated:
            # /admin/ is exempt too - Django's own admin login (is_staff-gated) handles it,
            # not this app's /login/ page, since neither the shared admin/password account nor
            # a plain (non-staff) Keycloak-linked User should get into it.
            exempt = (
                request.path_info.startswith("/login/")
                or request.path_info.startswith("/accounts/keycloak/")
                or request.path_info.startswith("/admin/")
            )
            if not exempt:
                return redirect(f"{reverse('login')}?next={request.path}")
        return self.get_response(request)
