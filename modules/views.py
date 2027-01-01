import json
import re
import secrets
import socket
from datetime import datetime, timedelta
from typing import Any

import requests
from django.conf import settings
from django.contrib.auth import login as auth_login
from django.contrib.auth.hashers import check_password
from django.contrib.auth.models import User
from django.http import Http404, HttpResponseRedirect, JsonResponse
from django.shortcuts import redirect, render
from django.urls import get_script_prefix, reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from pyobs_auth.settings import keycloak_configured

from modules import audit, ejabberd, proxy, services
from pyobs_web_admin.authentication import emergency
from pyobs_web_admin.authentication.backends import BACKEND, password_login_enabled

# ── Auth ──────────────────────────────────────────────────────────────────────

def _is_local_url(request, url: str | None) -> bool:
    """Whether a redirect target from the browser stays on this host."""
    return bool(url) and url_has_allowed_host_and_scheme(
        url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    )


def login_view(request):
    error = False
    password_login = password_login_enabled()
    if request.method == "POST" and password_login:
        username = request.POST.get("username", "")
        password = request.POST.get("password", "")
        if (username == settings.ADMIN_USERNAME
                and settings.ADMIN_PASSWORD_HASH
                and check_password(password, settings.ADMIN_PASSWORD_HASH)):
            request.session["authenticated"] = True
            request.session["username"] = username
            # Also a real django.contrib.auth login, so the same shared credential works for
            # /admin/ (is_staff-gated) too, without a second account to create/remember. The
            # matching superuser User is normally already synced by
            # pyobs_web_admin.authentication.admin_sync (post_migrate signal, same mechanism as
            # archive/portal) - get_or_create here is just a safety net for a fresh
            # install that hasn't run `migrate` since ADMIN_PASSWORD_HASH was set.
            admin_user, _ = User.objects.get_or_create(
                username=username,
                defaults={
                    "is_active": True,
                    "is_staff": True,
                    "is_superuser": True,
                    "password": settings.ADMIN_PASSWORD_HASH,
                },
            )
            auth_login(request, admin_user, backend=BACKEND)
            next_url = request.POST.get("next")
            return HttpResponseRedirect(next_url if _is_local_url(request, next_url) else reverse("dashboard"))
        error = True
    return render(request, "registration/login.html", {
        "error": error,
        "next": request.GET.get("next", reverse("dashboard")),
        "password_login": password_login,
    })


@require_http_methods(["GET", "POST"])
def emergency_login_view(request, token: str):
    """The link printed by `manage.py emergency_login`. Only the POST uses it up, so a link
    preview or a scanner fetching the URL doesn't."""
    if request.method == "GET":
        return render(request, "registration/emergency_login.html")
    if not settings.ADMIN_USERNAME or not emergency.consume_token(token):
        return render(request, "registration/emergency_login.html", {"invalid": True}, status=403)

    admin_user, created = User.objects.update_or_create(
        username=settings.ADMIN_USERNAME,
        defaults={"is_active": True, "is_staff": True, "is_superuser": True},
    )
    if created:
        admin_user.set_unusable_password()
        admin_user.save(update_fields=["password"])
    # nothing of an earlier session may carry over, e.g. a Keycloak refresh token
    request.session.flush()
    auth_login(request, admin_user, backend=BACKEND)
    request.session["authenticated"] = True
    request.session["emergency"] = True
    request.session["username"] = admin_user.username
    # a point in time, not "after this long without a request"
    request.session.set_expiry(timezone.now() + timedelta(seconds=emergency.SESSION_LIFETIME_SECONDS))
    audit.write(request, "emergency_login")
    return redirect("dashboard")


def logout_view(request):
    if request.method == "POST":
        request.session.flush()
    return redirect("login")


# ── Hub host selection ────────────────────────────────────────────────────────

def set_host(request, name: str):
    valid = {h["name"] for h in proxy.all_hosts()}
    if name in valid:
        request.session["active_host"] = name
    next_url = request.GET.get("next")
    active = request.session.get("active_host", "localhost")
    # startswith("/") alone also accepts "//other-host/"
    if (_is_local_url(request, next_url) and next_url.startswith("/")
            and _module_page_exists_for_host(next_url, active)):
        return HttpResponseRedirect(next_url)
    return redirect("dashboard")


def _module_page_exists_for_host(next_url: str, host_name: str) -> bool:
    """A "next" redirect target only carries over across a host switch if it points at a
    module page and that module actually exists on the newly active host -- otherwise
    module_detail() 404s (see issue #46: switching host away from a module-specific page
    landed on a 404 instead of falling back to the dashboard)."""
    # next_url comes from the browser, so it carries any URL_PREFIX (FORCE_SCRIPT_NAME)
    prefix = get_script_prefix().rstrip("/")
    path = next_url[len(prefix):] if prefix and next_url.startswith(prefix + "/") else next_url
    match = re.match(r"^/modules/([^/]+)/$", path)
    if not match:
        return True
    module_name = match.group(1)
    host = proxy.get_host_config(host_name)
    if host:
        try:
            data = proxy.call(host, "GET", "/api/statuses/")
        except Exception:
            return False
        return any(m["name"] == module_name for m in data.get("modules", []))
    return module_name in services.list_modules()


# ── App API (the pyobs app, with a token or a session) ─────────────────────

# Bump when a response the app reads changes incompatibly. Phones update late.
APP_API_VERSION = 1


@require_GET
def api_app(request):
    """Public: whether this is a web-admin the app can talk to, and how. No user data."""
    return JsonResponse({
        "api_version": APP_API_VERSION,
        "bearer": keycloak_configured(),
        "features": ["modules", "logs", "all_logs", "state"],
    })


@require_GET
def api_app_me(request):
    """Who is asking, and which hosts they can choose from."""
    hosts = [
        {"name": h["name"], "label": socket.gethostname() if h["name"] == "localhost" else h["name"]}
        for h in proxy.all_hosts()
    ]
    return JsonResponse({"username": audit.identify(request)[0], "hosts": hosts})


# ── Helpers ───────────────────────────────────────────────────────────────────

def _active_host(request) -> dict | None:
    # ?host= (checked by HostParamMiddleware) wins over the session's active host
    name = getattr(request, "_host_name", None) or request.session.get("active_host", "localhost")
    return proxy.get_host_config(name)


def _proxy(host: dict, method: str, path: str, **kwargs) -> JsonResponse:
    try:
        data = proxy.call(host, method, path, **kwargs)
        return JsonResponse(data)
    except requests.exceptions.HTTPError as e:
        # Surface the remote host's own JSON body (e.g. {"success": false, "message": "..."})
        # instead of just stringifying the HTTP status -- callers like gitFetch() read
        # data.message, which is otherwise silently lost behind a generic "Operation failed".
        try:
            return JsonResponse(e.response.json(), status=e.response.status_code)
        except ValueError:
            return JsonResponse({"error": str(e)}, status=502)
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=502)


def _get_module_or_404(name: str) -> str:
    try:
        services.validate_name(name)
    except ValueError:
        raise Http404("Invalid module name")
    if name not in services.list_modules():
        raise Http404(f"Module '{name}' not found")
    return name


def _get_shared_or_404(name: str) -> str:
    try:
        services.validate_shared_name(name)
    except ValueError:
        raise Http404("Invalid shared config name")
    if name not in services.list_shared_configs():
        raise Http404(f"Shared config '{name}' not found")
    return name


# ── Page views ────────────────────────────────────────────────────────────────

def dashboard(request):
    host = _active_host(request)
    # On a remote host the rows are built in the browser from the first api_all_statuses
    # response: asking the host for the names here would block the page on the same full status
    # call the browser makes right after.
    defer_rows = host is not None
    modules = [] if defer_rows else [n for n in services.list_modules() if services._is_valid_module_name(n)]
    return render(request, "modules/dashboard.html", {
        "modules": modules,
        "defer_rows": defer_rows,
        "ejabberd_enabled": getattr(settings, "EJABBERD_ENABLED", False),
    })


def _host_summary(name: str, modules: list[dict]) -> dict:
    running = sum(1 for m in modules if m.get("status") in _ALIVE)
    stopped = len(modules) - running
    cpu = sum(m["stats"]["cpu_percent"] for m in modules if m.get("stats"))
    mem = sum(m["stats"]["memory_mb"] for m in modules if m.get("stats"))
    return {
        "name": name,
        "running": running,
        "stopped": stopped,
        "total": len(modules),
        "cpu_percent": round(cpu, 1),
        "memory_mb": round(mem, 1),
        "dashboard_url": _cross_host_url(name, "dashboard"),
    }


def fleet_overview(request):
    """Lightweight fleet-wide overview: one row per host (reachable or not, running/stopped/
    total counts, aggregate CPU/RAM), each linking into that host's own per-host Dashboard.
    Deliberately no per-module rows and no bulk (or even per-module) actions at all -- see
    DEVELOPMENT.md's "Two dashboards" idea for why: Start All/Stop All and per-module quick
    actions belong on the per-host Dashboard, since a fleet-wide "Stop All" from one button
    is a real footgun. Aggregates every configured hub host regardless of which host is
    currently "active" in the session, exactly like acl_matrix/all_logs/xmpp_users -- this
    page's whole point is fleet-wide visibility, not one host at a time.
    """
    local_modules = []
    for name in services.list_modules():
        status = services.get_module_status(name)
        stats = services.get_module_stats(name) if status in _ALIVE else None
        local_modules.append({"name": name, "status": status, "stats": stats})
    hosts = [_host_summary("localhost", local_modules)]
    per_host_packages = [("localhost", services.get_package_overview())]

    unreachable = []
    for host_cfg in getattr(settings, "HUB_HOSTS", []):
        try:
            data = proxy.call(host_cfg, "GET", "/api/statuses/")
            hosts.append(_host_summary(host_cfg["name"], data.get("modules", [])))
        except Exception as e:
            unreachable.append({"name": host_cfg["name"], "error": str(e)})
            continue
        # Only bothers fetching packages for a host already confirmed reachable above --
        # if a host's down, it's already in unreachable_hosts and simply has no column in
        # the package matrix below, rather than doubling every down-host round trip and/or
        # a second, redundant unreachable notice for the same host.
        try:
            pkg_data = proxy.call(host_cfg, "GET", "/api/packages/")
            per_host_packages.append((host_cfg["name"], pkg_data.get("packages", [])))
        except Exception:
            pass

    package_matrix = services.build_package_version_matrix(per_host_packages)

    return render(request, "modules/fleet_overview.html", {
        "active_fleet_overview": True,
        "hosts": hosts,
        "unreachable_hosts": unreachable,
        "package_hosts": package_matrix["hosts"],
        "packages": package_matrix["packages"],
    })


def packages(request):
    """Follows the session's active host, like dashboard/module_detail -- installed
    pyobs-* packages and their pip environment are a per-host thing, so this shows one
    host's full detail (with Update buttons) at a time. See fleet_overview's own
    package-version matrix for the cross-host "is everything on the same version?" view,
    the same Dashboard/Overview split this app already uses for modules (DEVELOPMENT.md's
    "Two dashboards").

    Data itself (installed + latest PyPI versions) is loaded client-side via api_packages,
    since the PyPI lookups are slow enough that rendering them synchronously here would
    block the page load."""
    return render(request, "modules/packages.html", {"active_packages": True})


def git_config_page(request):
    ctx = {"active_git_config": True}

    ctx["git_enabled"] = True
    ctx["config_dir"] = ""

    # Compute git status on whichever host is actually active -- proxy to it when it's a
    # remote host, since this process's own services.git_status() only ever reflects its own
    # local git clone (see issue: git status page showed the hub's own repo/subpath instead
    # of the selected remote host's).
    active_name = request.session.get("active_host", "localhost")
    host_config = proxy.get_host_config(active_name)
    try:
        if host_config:
            ctx["git_status"] = proxy.call(host_config, "GET", "/api/git/status/")
        else:
            ctx["git_status"] = services.git_status()
        ctx["git_repo_exists"] = ctx["git_status"].get("repo_exists", False)
    except Exception:
        ctx["git_status"] = {"branch": "", "ahead": 0, "behind": 0, "clean": True, "dirty": False, "modified_files": [], "new_files": [], "deleted_files": [], "last_commit": "", "last_commit_time": ""}
        ctx["git_repo_exists"] = False

    ctx["pull_disabled"] = not ctx["git_status"]["branch"] or ctx["git_status"]["behind"] == 0
    ctx["push_disabled"] = (
        not ctx["git_status"]["branch"]
        or (ctx["git_status"]["clean"] and ctx["git_status"].get("ahead", 0) == 0)
        # git_push() is a plain `git push`, no force/rebase -- pushing while behind is a
        # guaranteed non-fast-forward rejection, so route through Pull first instead.
        or ctx["git_status"].get("behind", 0) > 0
    )
    ctx["reset_disabled"] = not ctx["git_status"]["dirty"]
    ctx["git_change_count"] = len(ctx["git_status"].get("new_files", [])) + len(ctx["git_status"].get("modified_files", [])) + len(ctx["git_status"].get("deleted_files", []))

    return render(request, "modules/git_config.html", ctx)


def new_module(request):
    """A dedicated page (not a modal -- this app's own established mobile-friendliness
    convention, see ejabberd-user-management.md's Users page) for the one-field "create a
    brand-new module config" form. Follows the session's active host like module_detail
    itself, since this always operates on one host at a time, not fleet-wide."""
    return render(request, "modules/new_module.html", {"active_new_module": True})


def module_detail(request, name: str):
    host = _active_host(request)
    if host:
        try:
            cfg_data = proxy.call(host, "GET", f"/api/modules/{name}/config/")
            config = cfg_data.get("content", "")
        except Exception:
            config = ""
        try:
            statuses = proxy.call(host, "GET", "/api/statuses/")
            other_modules = [m["name"] for m in statuses.get("modules", []) if m["name"] != name]
        except Exception:
            other_modules = []
        return render(request, "modules/detail.html", {
            "module_name": name,
            "config": config,
            "active_module": name,
            "config_dir": "(remote)",
            "log_dir": "(remote)",
            "other_modules": other_modules,
            "ejabberd_enabled": getattr(settings, "EJABBERD_ENABLED", False),
        })
    _get_module_or_404(name)
    config = services.get_config(name)
    return render(request, "modules/detail.html", {
        "module_name": name,
        "config": config or "",
        "active_module": name,
        "config_dir": str(services._config_dir()),
        "log_dir": settings.PYOBS_LOG_DIR,
        "other_modules": [m for m in services.list_modules() if services._is_valid_module_name(m) and m != name],
        "ejabberd_enabled": getattr(settings, "EJABBERD_ENABLED", False),
    })


def shared_detail(request, name: str):
    host = _active_host(request)
    if host:
        try:
            cfg_data = proxy.call(host, "GET", f"/api/shared/{name}/config/")
            config = cfg_data.get("content", "")
        except Exception:
            config = ""
        return render(request, "modules/shared_detail.html", {
            "config_name": name,
            "config": config,
            "active_shared": name,
            "config_dir": "(remote)",
        })
    _get_shared_or_404(name)
    return render(request, "modules/shared_detail.html", {
        "config_name": name,
        "config": services.get_shared_config(name) or "",
        "active_shared": name,
        "config_dir": str(services._config_dir()),
    })


def _resolve_action_host(request, data: dict) -> dict | None:
    """Resolves which host a module-scoped write action should run on. An explicit "host"
    field in the request body takes priority -- used by the Users page, which shows modules
    across every hub host at once and can't rely on "the" session's active host the way a
    single module's own page can (same precedent as api_acl's POST, which trusts an explicit
    "host" field for exactly this reason). Falls back to the session's active host when
    absent, which is what the module page's own calls do -- they never send a "host" field.
    """
    host_name = data.get("host")
    if host_name is not None:
        return proxy.get_host_config(host_name) if host_name != "localhost" else None
    return _active_host(request)


def _cross_host_url(host: str, url_name: str, arg: str | None = None) -> str:
    """A link to another page that's correct regardless of which host is currently
    "active" in the session -- for localhost it's just the plain URL, for a hub host it
    first switches the session's active host (existing set_host view) via its "next"
    redirect, since module_detail/shared_detail/dashboard always operate on the session's
    active host rather than taking one as a URL argument. arg is omitted for URLs that take
    none, e.g. dashboard."""
    target = reverse(url_name, args=[arg] if arg is not None else None)
    if host == "localhost":
        return target
    return f"{reverse('set_host', args=[host])}?next={target}"


def all_logs(request):
    # Aggregates across every configured hub host (see acl_matrix) regardless of which host
    # is currently "active" in the session -- like ACL Matrix, this page's whole point is
    # fleet-wide visibility, not one host at a time.
    per_host = [("localhost", services.list_modules())]
    unreachable = []
    for host_cfg in getattr(settings, "HUB_HOSTS", []):
        try:
            data = proxy.call(host_cfg, "GET", "/api/statuses/")
            per_host.append((host_cfg["name"], [m["name"] for m in data.get("modules", [])]))
        except Exception as e:
            unreachable.append({"name": host_cfg["name"], "error": str(e)})

    return render(request, "modules/all_logs.html", {
        "hosts": [{"name": name, "modules": modules} for name, modules in per_host],
        "has_modules": any(modules for _, modules in per_host),
        "unreachable_hosts": unreachable,
        "show_host_badges": len(per_host) > 1,
        "active_all_logs": True,
    })


def acl_matrix(request):
    if not getattr(settings, "PYOBS_CONFIG_ACL_MATRIX_ENABLED", False):
        raise Http404
    # Aggregates across every configured hub host (see acl-matrix.md, "Hub mode
    # interaction") regardless of which host is currently "active" in the session --
    # unlike the rest of this app's hub-mode views, this page's whole point is to show
    # fleet-wide policy in one place, not to view one host at a time.
    per_host = [("localhost", services.build_acl_matrix())]
    unreachable = []
    for host_cfg in getattr(settings, "HUB_HOSTS", []):
        try:
            per_host.append((host_cfg["name"], proxy.call(host_cfg, "GET", "/api/acl-matrix/")))
        except Exception as e:
            unreachable.append({"name": host_cfg["name"], "error": str(e)})

    matrix = services.merge_acl_matrices(per_host)
    callers = matrix["callers"]

    module_hosts: dict[str, str] = {}
    for row in matrix["targets"]:
        module_hosts.setdefault(row["name"], row["host"])
    caller_headers = [
        {"name": c, "url": _cross_host_url(module_hosts[c], "module_detail", c) if c in module_hosts else None}
        for c in callers
    ]

    source_counts: dict[tuple[str, str], int] = {}
    for row in matrix["targets"]:
        if row["source"]:
            key = (row["host"], row["source"])
            source_counts[key] = source_counts.get(key, 0) + 1

    rows = []
    for row in matrix["targets"]:
        mode = row["acl"].get("mode", "enforce") if row["acl"] else "enforce"
        rows.append({
            **row,
            "mode": mode,
            "source_count": source_counts.get((row["host"], row["source"])) if row["source"] else None,
            "acl_data_id": f"acl-data-{row['host']}-{row['name']}",
            "module_url": _cross_host_url(row["host"], "module_detail", row["name"]),
            # local: jump straight to the Config tab; remote: the set_host detour can't
            # carry a #fragment through the redirect, so this just lands on Overview.
            "module_config_url": (
                reverse("module_detail", args=[row["name"]]) + "#tab-config"
                if row["host"] == "localhost" else _cross_host_url(row["host"], "module_detail", row["name"])
            ),
            # Same #fragment-vs-remote-redirect tradeoff as module_config_url above -- the
            # matrix row's own module-name link goes straight to that module's ACL tab
            # rather than landing on Overview first, since that's what someone clicking a
            # row in *this* page almost always actually wants next.
            "module_acl_url": (
                reverse("module_detail", args=[row["name"]]) + "#tab-acl"
                if row["host"] == "localhost" else _cross_host_url(row["host"], "module_detail", row["name"])
            ),
            "shared_url": _cross_host_url(row["host"], "shared_detail", row["source"]) if row["source"] else None,
            "cell_list": [{"caller": c, **row["cells"][c]} for c in callers],
        })
    return render(request, "modules/acl_matrix.html", {
        "active_acl_matrix": True,
        "targets": rows,
        "callers": callers,
        "caller_headers": caller_headers,
        "unreachable_hosts": unreachable,
        "show_host_badges": len(per_host) > 1,
    })


# ── Status API ────────────────────────────────────────────────────────────────

# statuses with a live process: "stopping" is still running, just shutting down; "starting" (systemd mode) is not
# open yet
_ALIVE = ("running", "starting", "stopping")


def _stop_info(name: str, status: str, control_status: dict | None) -> dict:
    # in systemd mode also mode, restarts, auto_restart and error, see services.get_module_info
    restarting = services.restart_in_progress(name) or bool((control_status or {}).get("restarting"))
    return {
        "stop_deadline": services.get_stop_deadline(name) if status == "stopping" else None,
        "restarting": restarting,
        "remarks": services.get_status_remarks(status, control_status, restarting),
        "restart_error": services.get_restart_error(name, control_status),
        "control": control_status,
        **services.get_module_info(name),
    }


def _installed_pyobs_versions() -> dict[str, str]:
    return {p["name"]: p["version"] for p in services.list_pyobs_packages_cached()}


def _versions_and_outdated(
    name: str, status: str, installed: dict[str, str], control_status: dict | None
) -> tuple[dict[str, str] | None, list[str] | None]:
    if status != "running":
        return None, None
    versions = services.get_module_versions(name, control_status)
    if versions is None:
        return None, None
    return versions, services.stale_packages(versions, installed)


@require_GET
def api_all_statuses(request):
    host = _active_host(request)
    if host:
        return _proxy(host, "GET", "/api/statuses/")
    modules = services.list_modules()
    # Fetched once per request, not per module -- get_module_versions is PID-cached and the
    # `pip list` behind `installed` is TTL-cached (list_pyobs_packages_cached).
    installed = _installed_pyobs_versions()
    statuses = {m: services.get_module_status(m) for m in modules}
    # all at once, see get_control_statuses
    controls = services.get_control_statuses([m for m in modules if statuses[m] in _ALIVE])
    result = []
    for m in modules:
        status = statuses[m]
        control = controls.get(m)
        stats = services.get_module_stats(m, control) if status in _ALIVE else None
        versions, outdated = _versions_and_outdated(m, status, installed, control)
        config_stale = services.config_stale(m, control) if status == "running" else None
        result.append({
            "name": m, "status": status, "stats": stats, "comm_user": services.get_comm_user(m),
            "versions": versions, "outdated": outdated, "config_stale": config_stale, **_stop_info(m, status, control),
        })
    return JsonResponse({"modules": result, "installed": installed})


_INTERFACE_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9]{0,63}$")


@require_GET
def api_state(request):
    """The state that the running modules have published (pyobs-core >= 2.40), read from their control sockets.

    ?interfaces=IMotion,IReady limits it to those interfaces. One entry per module (a config file with several
    modules gives several), with "process" the name of the config file and "status" its status. A module that
    answered has "interfaces" (everything it implements), "states" and "updated" (Unix time, per interface); one that
    is running but did not answer has "error". A module that isn't running only has name, process and status."""
    interfaces = [i for i in request.GET.get("interfaces", "").split(",") if i]
    if len(interfaces) > 50 or not all(_INTERFACE_NAME.match(i) for i in interfaces):
        return JsonResponse({"error": "Invalid interfaces"}, status=400)
    host = _active_host(request)
    if host:
        return _proxy(host, "GET", "/api/state/", params={"interfaces": ",".join(interfaces)} if interfaces else None)
    modules = services.list_modules()
    statuses = {m: services.get_module_status(m) for m in modules}
    replies = services.get_control_states([m for m in modules if statuses[m] in _ALIVE], interfaces or None)
    result = []
    for m in modules:
        reply = replies.get(m)
        base = {"name": m, "process": m, "status": statuses[m]}
        if statuses[m] not in _ALIVE:
            result.append(base)
        elif reply is None:
            result.append({**base, "error": "not available"})
        elif not reply.get("ok"):
            result.append({**base, "error": reply.get("error") or "no answer"})
        else:
            for entry in reply.get("modules", []):
                result.append({**base, **entry})
    return JsonResponse({"modules": result})


@require_GET
def api_status(request, name: str):
    host = _active_host(request)
    if host:
        return _proxy(host, "GET", f"/api/modules/{name}/status/")
    _get_module_or_404(name)
    status = services.get_module_status(name)
    control = services.get_control_status(name) if status in _ALIVE else None
    stats = services.get_module_stats(name, control) if status in _ALIVE else None
    installed = _installed_pyobs_versions()
    versions, outdated = _versions_and_outdated(name, status, installed, control)
    config_stale = services.config_stale(name, control) if status == "running" else None
    return JsonResponse({
        "status": status, "stats": stats, "versions": versions, "outdated": outdated,
        "installed": installed, "config_stale": config_stale, **_stop_info(name, status, control),
    })


# ── Control API ───────────────────────────────────────────────────────────────

@require_POST
def api_start(request, name: str):
    host = _active_host(request)
    if host:
        return _proxy(host, "POST", f"/api/modules/{name}/start/")
    _get_module_or_404(name)
    success, output = services.start_module(name)
    return JsonResponse({"success": success, "output": output})


@require_POST
def api_stop(request, name: str):
    host = _active_host(request)
    if host:
        return _proxy(host, "POST", f"/api/modules/{name}/stop/")
    _get_module_or_404(name)
    success, output = services.stop_module(name)
    return JsonResponse({"success": success, "output": output})


@require_POST
def api_kill(request, name: str):
    host = _active_host(request)
    if host:
        return _proxy(host, "POST", f"/api/modules/{name}/kill/")
    _get_module_or_404(name)
    success, output = services.kill_module(name)
    return JsonResponse({"success": success, "output": output})


@require_POST
def api_restart(request, name: str):
    host = _active_host(request)
    try:
        body = json.loads(request.body or b"{}") if request.content_type == "application/json" else {}
        warmup = body.get("warmup") is True
    except (ValueError, AttributeError):
        return JsonResponse({"success": False, "output": "Invalid request"}, status=400)
    if host:
        kwargs = {"json": {"warmup": True}} if warmup else {}
        return _proxy(host, "POST", f"/api/modules/{name}/restart/", **kwargs)
    _get_module_or_404(name)
    success, output = services.restart_module(name, warmup=warmup)
    return JsonResponse({"success": success, "output": output})


@require_POST
def api_activate(request, name: str):
    host = _active_host(request)
    if host:
        return _proxy(host, "POST", f"/api/modules/{name}/activate/")
    _get_module_or_404(name)
    success, output = services.activate_module(name)
    return JsonResponse({"success": success, "output": output})


@require_POST
def api_deactivate(request, name: str):
    host = _active_host(request)
    if host:
        return _proxy(host, "POST", f"/api/modules/{name}/deactivate/")
    _get_module_or_404(name)
    success, output = services.deactivate_module(name)
    return JsonResponse({"success": success, "output": output})


# ── Diagnostics API ───────────────────────────────────────────────────────────

@require_POST
def api_log_level(request, name: str):
    try:
        data = json.loads(request.body or b"{}")
        if not isinstance(data, dict):
            raise ValueError("Not a JSON object")
    except ValueError:
        return JsonResponse({"success": False, "output": "Invalid request"}, status=400)
    host = _active_host(request)
    if host:
        # longer than the remote host waits for its pyobsd
        return _proxy(host, "POST", f"/api/modules/{name}/log-level/", json=data, timeout=20)
    _get_module_or_404(name)
    try:
        success, output = services.set_log_level(
            name, data.get("level", ""), data.get("logger", ""), data.get("minutes", 30)
        )
    except ValueError as e:
        return JsonResponse({"success": False, "output": str(e)}, status=400)
    return JsonResponse({"success": success, "output": output})


@require_GET
def api_stacks(request, name: str):
    host = _active_host(request)
    if host:
        return _proxy(host, "GET", f"/api/modules/{name}/stacks/", timeout=25)
    _get_module_or_404(name)
    success, output = services.get_stacks(name)
    return JsonResponse({"success": success, "output": output})


# ── Logs API ──────────────────────────────────────────────────────────────────

def _parse_ts(raw: str | None) -> datetime | None:
    """Parses a timestamp query param (an ISO-8601 instant) -- used for `before` (the
    oldest currently-loaded log line's own timestamp, sent by the log windows' scroll-to-top
    "load older logs" fetch), `since` (the time-range start date, sent once a start date is
    set) and `until` (the time-range end date, sent once an end date is set). Malformed/
    missing input is treated as "no cutoff" rather than a 400 -- same tolerance
    api_all_log_stats' acks parsing already gives a per-module timestamp from the
    same frontend-supplied-Date.toISOString() source."""
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


@require_GET
def api_logs(request, name: str):
    host = _active_host(request)
    lines = int(request.GET.get("lines", 300))
    before_raw = request.GET.get("before")
    since_raw = request.GET.get("since")
    until_raw = request.GET.get("until")
    filter_str = request.GET.get("filter", "")
    before = _parse_ts(before_raw)
    since = _parse_ts(since_raw)
    until = _parse_ts(until_raw)
    if host:
        params = {"lines": lines}
        if before_raw:
            params["before"] = before_raw
        if since_raw:
            params["since"] = since_raw
        if until_raw:
            params["until"] = until_raw
        if filter_str:
            params["filter"] = filter_str
        return _proxy(host, "GET", f"/api/modules/{name}/logs/", params=params)
    _get_module_or_404(name)
    try:
        log_lines = services.get_logs(name, lines=min(lines, 2000), filter_str=filter_str, before=before, since=since, until=until)
    except services.LogSearchError as e:
        return JsonResponse({"error": str(e)}, status=502)
    return JsonResponse({"lines": log_lines})


@require_GET
def api_log_stats(request, name: str):
    host = _active_host(request)
    if host:
        return _proxy(host, "GET", f"/api/modules/{name}/log-stats/")
    _get_module_or_404(name)
    return JsonResponse({"stats": services.get_log_stats(name)})


_LOG_TS_PREFIX_RE = re.compile(r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})')
# The file backend's lines have milliseconds (",123", logging's default asctime), journald's don't.
_LOG_TS_LEVEL_PREFIX_RE = re.compile(r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:,\d+)? \[\w+\])')


def _tag_host(line: str, host_name: str) -> str:
    """Inserts a "[host]" tag right after the line's leading "TS [LEVEL]" prefix, so it stays
    parseable by the client-side parseLogLevel regex (all_logs.html/detail.html), which expects
    the "[LEVEL]" tag immediately after the timestamp -- inserting the host tag before it would
    make that regex capture the host name instead of the actual level, silently disabling color
    coding on this fleet-wide view."""
    m = _LOG_TS_LEVEL_PREFIX_RE.match(line)
    if not m:
        return f"[{host_name}] {line}"
    prefix = m.group(1)
    return f"{prefix} [{host_name}]{line[len(prefix):]}"


@require_GET
def api_all_logs(request):
    # Fleet-wide, like acl_matrix -- queries every configured hub host (plus this instance
    # itself), not just whichever host happens to be "active" in the session. Each token in
    # `modules` is "<host>:<module>" so the same module name on two different hosts can be
    # selected independently; a host with zero tokens present is skipped entirely, matching
    # every one of its checkboxes being unchecked in the UI.
    lines = int(request.GET.get("lines", 300))
    filter_str = request.GET.get("filter", "")
    modules_param = request.GET.get("modules")
    before_raw = request.GET.get("before")
    since_raw = request.GET.get("since")
    until_raw = request.GET.get("until")
    before = _parse_ts(before_raw)
    since = _parse_ts(since_raw)
    until = _parse_ts(until_raw)

    all_host_names = ["localhost"] + [h["name"] for h in getattr(settings, "HUB_HOSTS", [])]
    if modules_param is None:
        # No restriction at all -- every configured host, every module on it.
        host_selections: dict[str, list[str] | None] = {name: None for name in all_host_names}
    else:
        host_selections = {}
        for token in modules_param.split(","):
            if ":" not in token:
                continue
            host_name, _, module_name = token.partition(":")
            if not module_name:
                continue
            host_selections.setdefault(host_name, []).append(module_name)

    line_lists = []
    unreachable = []
    for host_name, names in host_selections.items():
        if host_name == "localhost":
            if names is not None:
                for name in names:
                    _get_module_or_404(name)
            try:
                host_lines = services.get_all_logs(names, lines=min(lines, 2000), filter_str=filter_str, before=before, since=since, until=until)
            except services.LogSearchError as e:
                # Reuses unreachable_hosts (same UI path other per-host failures already use)
                # rather than a separate error channel -- "search failed" prefix keeps it from
                # reading as a plain connectivity failure like the other entries there.
                unreachable.append({"name": host_name, "error": f"search failed: {e}"})
                continue
        else:
            host_cfg = proxy.get_host_config(host_name)
            if not host_cfg:
                continue
            try:
                params: dict[str, Any] = {"lines": lines}
                if names is not None:
                    # The remote's own api_all_logs expects "host:module" tokens too, with
                    # "localhost" naming *its* own modules -- not the bare names this
                    # instance uses to key host_selections.
                    params["modules"] = ",".join(f"localhost:{n}" for n in names)
                if filter_str:
                    params["filter"] = filter_str
                if before_raw:
                    params["before"] = before_raw
                if since_raw:
                    params["since"] = since_raw
                if until_raw:
                    params["until"] = until_raw
                data = proxy.call(host_cfg, "GET", "/api/logs/", params=params)
                host_lines = data.get("lines", [])
                # What the remote couldn't read itself, e.g. a failed search (it calls itself
                # "localhost"): without this it would look like "no matching lines" there.
                for problem in data.get("unreachable_hosts", []):
                    unreachable.append({"name": host_name, "error": problem.get("error", "")})
            except Exception as e:
                unreachable.append({"name": host_name, "error": str(e)})
                continue
        multi_host = len(host_selections) > 1
        line_lists.append([_tag_host(line, host_name) for line in host_lines] if multi_host else host_lines)

    log_lines = services.merge_log_lines(line_lists, lines)
    return JsonResponse({"lines": log_lines, "unreachable_hosts": unreachable})


@require_GET
def api_all_log_stats(request):
    # acks: optional JSON object of {module: iso-8601 "last acknowledged" instant}, sent by
    # the dashboard from its own localStorage (the same per-module ack timestamps the Logs
    # tab/All Logs "Acknowledge" button write) -- lets the dashboard's WARNING/ERROR/CRITICAL
    # badges reflect *unacknowledged* issues instead of an acknowledge-blind rolling 24h count.
    raw_acks = request.GET.get("acks")
    host = _active_host(request)
    if host:
        return _proxy(host, "GET", "/api/log-stats/", params={"acks": raw_acks} if raw_acks else None)
    modules = services.list_modules()
    acks: dict[str, datetime] = {}
    if raw_acks:
        try:
            for name, iso in json.loads(raw_acks).items():
                try:
                    acks[name] = datetime.fromisoformat(iso.replace("Z", "+00:00"))
                except (ValueError, AttributeError):
                    continue
        except json.JSONDecodeError:
            pass
    result = {m: services.get_log_stats(m, since=acks.get(m)) for m in modules}
    return JsonResponse({"modules": result})


# ── Config API ────────────────────────────────────────────────────────────────

def api_config(request, name: str):
    host = _active_host(request)
    if host:
        if request.method == "GET":
            return _proxy(host, "GET", f"/api/modules/{name}/config/")
        if request.method == "POST":
            try:
                data = json.loads(request.body)
            except json.JSONDecodeError as e:
                return JsonResponse({"success": False, "error": str(e)}, status=400)
            return _proxy(host, "POST", f"/api/modules/{name}/config/", json=data)
        return JsonResponse({"error": "Method not allowed"}, status=405)
    _get_module_or_404(name)
    if request.method == "GET":
        content = services.get_config(name)
        return JsonResponse({"content": content or ""})
    if request.method == "POST":
        try:
            data = json.loads(request.body)
            services.save_config(name, data.get("content", ""))
            return JsonResponse({"success": True})
        except (json.JSONDecodeError, KeyError) as e:
            return JsonResponse({"success": False, "error": str(e)}, status=400)
        except FileNotFoundError as e:
            return JsonResponse({"success": False, "error": str(e)}, status=404)
        except Exception as e:
            return JsonResponse({"success": False, "error": str(e)}, status=500)
    return JsonResponse({"error": "Method not allowed"}, status=405)


@require_POST
def api_create_module(request):
    """Creates a brand-new module config -- follows the session's active host like
    api_config, since this always operates on one host at a time (the new_module page
    itself), not fleet-wide."""
    host = _active_host(request)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError as e:
        return JsonResponse({"success": False, "error": str(e)}, status=400)
    name = (data.get("name") or "").strip()
    if not name:
        return JsonResponse({"success": False, "error": "Name is required"}, status=400)
    if host:
        return _proxy(host, "POST", "/api/modules/create/", json={"name": name})
    try:
        services.create_module(name)
        return JsonResponse({"success": True, "name": name})
    except ValueError as e:
        return JsonResponse({"success": False, "error": str(e)}, status=400)
    except FileExistsError as e:
        return JsonResponse({"success": False, "error": str(e)}, status=409)
    except OSError as e:
        return JsonResponse({"success": False, "error": str(e)}, status=500)


@require_GET
def api_shared_configs(request):
    """Shared config names of the active host: proxied when a remote host is active (the
    browser builds a remote host's sidebar from this), local otherwise -- like
    api_all_statuses. A hub calling this on another instance sends no session cookie, so the
    remote side always answers from its own configs."""
    host = _active_host(request)
    if host:
        return _proxy(host, "GET", "/api/shared/")
    return JsonResponse({"shared": services.list_shared_configs()})


def api_shared_config(request, name: str):
    host = _active_host(request)
    if host:
        if request.method == "GET":
            return _proxy(host, "GET", f"/api/shared/{name}/config/")
        if request.method == "POST":
            try:
                data = json.loads(request.body)
            except json.JSONDecodeError as e:
                return JsonResponse({"success": False, "error": str(e)}, status=400)
            return _proxy(host, "POST", f"/api/shared/{name}/config/", json=data)
        return JsonResponse({"error": "Method not allowed"}, status=405)
    _get_shared_or_404(name)
    if request.method == "GET":
        return JsonResponse({"content": services.get_shared_config(name) or ""})
    if request.method == "POST":
        try:
            data = json.loads(request.body)
            services.save_shared_config(name, data.get("content", ""))
            return JsonResponse({"success": True})
        except (json.JSONDecodeError, KeyError) as e:
            return JsonResponse({"success": False, "error": str(e)}, status=400)
        except FileNotFoundError as e:
            return JsonResponse({"success": False, "error": str(e)}, status=404)
        except Exception as e:
            return JsonResponse({"success": False, "error": str(e)}, status=500)
    return JsonResponse({"error": "Method not allowed"}, status=405)


@require_GET
def api_module_classes(request):
    """Every configured module's class: across the whole fleet (issue #65, extended by #68) --
    fleet-aggregating like api_all_logs above, not "always local" anymore: loops
    ["localhost"] + HUB_HOSTS, using proxy.get_host_config + proxy.call for the remote
    branches (same pattern as api_all_logs), and merges with services.merge_module_classes.
    This composes for nested hubs for free -- when a hub instance is asked, whatever
    HUB_HOSTS *it* has configured gets folded in automatically: a remote's own response is
    already host-tagged (it went through this same view), so each row's inner host is kept
    as-is (only its "localhost" tag is rewritten to the outer hub's name) instead of being
    re-flattened into one dict per remote -- otherwise a same-named module on two of a
    remote's own sub-hosts would silently collide one level deeper than the exact failure
    this endpoint exists to eliminate. Authenticated via the existing HUB_CLIENTS
    shared-secret mechanism (modules/middleware.py's HubTokenMiddleware), not a new auth
    scheme. Lets the caller (e.g. pyobs-portal) filter modules by interface (ICamera,
    ITelescope, ...): each host looks up the interfaces of its own classes in its pyobs
    environment (services.get_class_interfaces). "interfaces" is missing if the class can't be
    imported there, or if the host runs a web-admin that doesn't send it yet.

    Response shape (breaking change from the old flat {module_name: class} dict -- see
    module-classes-fleet-aggregation.md):
        {"modules": [{"name": ..., "class": ..., "interfaces": [...], "host": ...}, ...],
         "unreachable_hosts": [{"name": ..., "error": ...}, ...]}
    """
    per_host: list[tuple[str, dict[str, dict]]] = []
    unreachable: list[dict] = []
    for host_name in ["localhost"] + [h["name"] for h in getattr(settings, "HUB_HOSTS", [])]:
        if host_name == "localhost":
            per_host.append((host_name, services.build_module_class_entries()))
            continue
        host_cfg = proxy.get_host_config(host_name)
        if not host_cfg:
            continue
        try:
            data = proxy.call(host_cfg, "GET", "/api/modules/classes/")
        except Exception as e:
            unreachable.append({"name": host_name, "error": str(e)})
            continue
        if "modules" not in data:
            # A HUB_HOSTS remote still on the pre-#68 flat-dict shape (mid-rollout fleet) --
            # surfaced rather than silently contributing nothing, which .get("modules", [])
            # would otherwise do.
            unreachable.append({"name": host_name, "error": "unexpected response shape (host not upgraded?)"})
            continue
        unreachable.extend(data.get("unreachable_hosts", []))
        by_host: dict[str, dict[str, dict]] = {}
        for m in data["modules"]:
            inner_host = m.get("host") or "localhost"
            host = host_name if inner_host == "localhost" else inner_host
            by_host.setdefault(host, {})[m["name"]] = {k: m[k] for k in ("class", "interfaces") if k in m}
        per_host.extend(by_host.items())

    modules = services.merge_module_classes(per_host)
    return JsonResponse({"modules": modules, "unreachable_hosts": unreachable})


@require_GET
def api_acl_matrix(request):
    """Queried by another pyobs-web-admin instance acting as a hub, to fold this
    installation's own local ACL matrix into its fleet-wide view -- see
    services.merge_acl_matrices and acl-matrix.md, "Hub mode interaction"."""
    return JsonResponse(services.build_acl_matrix())


def api_acl(request, name: str):
    """Reads or saves a module's structured acl: edit -- used by both the matrix page's
    per-row modal and module_detail's own ACL tab.

    GET follows the session's active host, like every other module_detail-feeding endpoint
    (api_config, api_logs, ...) -- module_detail only ever shows one host at a time.

    POST instead trusts an explicit "host" field in the request body, defaulting to
    "localhost" when absent. The matrix page aggregates every configured host on one page
    (see acl_matrix), so it can't rely on "the" active host the way GET does; module_detail's
    own ACL tab sends its page's active host explicitly too, for the same reason GET can't
    just be reused for POST here -- a POST with no "host" must mean "localhost" even if the
    session happens to have switched to a remote host elsewhere, since silently consulting
    session state here was a real footgun during the matrix's hub-mode work (see
    acl-matrix.md, Work Plan item 8).
    """
    if request.method == "GET":
        host = _active_host(request)
        if host:
            return _proxy(host, "GET", f"/api/modules/{name}/acl/")
        _get_module_or_404(name)
        acl, source, error = services.resolve_and_validate_acl(name)
        return JsonResponse({"acl": acl, "source": source, "error": error})

    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError as e:
        return JsonResponse({"success": False, "error": str(e)}, status=400)

    host_name = data.get("host") or "localhost"
    if host_name != "localhost":
        host = proxy.get_host_config(host_name)
        if not host:
            return JsonResponse({"success": False, "error": f"Unknown host: {host_name!r}"}, status=400)
        return _proxy(host, "POST", f"/api/modules/{name}/acl/", json={"acl": data.get("acl")})

    _get_module_or_404(name)
    acl = data.get("acl")
    if acl is not None:
        if not isinstance(acl, dict):
            return JsonResponse({"success": False, "error": "acl must be an object or null"}, status=400)
        allow, deny = acl.get("allow"), acl.get("deny")
        if allow is not None and deny is not None:
            return JsonResponse({"success": False, "error": "acl cannot have both allow and deny"}, status=400)
        if allow is not None and not isinstance(allow, dict):
            return JsonResponse({"success": False, "error": "allow must be a mapping of caller -> methods"}, status=400)
        if deny is not None and not isinstance(deny, list):
            return JsonResponse({"success": False, "error": "deny must be a list of callers"}, status=400)
        if acl.get("mode") not in (None, "enforce", "log"):
            return JsonResponse({"success": False, "error": "mode must be 'enforce' or 'log'"}, status=400)

    try:
        services.save_local_acl(name, acl)
        return JsonResponse({"success": True})
    except ValueError as e:
        return JsonResponse({"success": False, "error": str(e)}, status=409)
    except FileNotFoundError as e:
        return JsonResponse({"success": False, "error": str(e)}, status=404)


# ── Package API ───────────────────────────────────────────────────────────────

@require_GET
def api_packages(request):
    host = _active_host(request)
    if host:
        return _proxy(host, "GET", "/api/packages/")
    return JsonResponse({"packages": services.get_package_overview()})


@require_POST
def api_package_update(request, name: str):
    host = _active_host(request)
    if host:
        return _proxy(host, "POST", f"/api/packages/{name}/update/")
    # Only ever allow updating a package this host actually has installed -- guards against
    # an authenticated admin being tricked (e.g. a crafted link) into pip-installing an
    # arbitrary package name via this endpoint. Also gives update_package the installed
    # version it needs to decide whether to allow pre-releases, from the same lookup, rather
    # than a second pip subprocess call to re-derive it.
    installed = {p["name"]: p["version"] for p in services.list_pyobs_packages()}
    if name in installed:
        installed_version = installed[name]
    elif services.is_managed_package(name):
        # Listed in PYOBS_MANAGED_PACKAGES but not installed yet: the Packages page offers Install.
        # The operator-configured list is the allow-list, so this still can't install an arbitrary name.
        installed_version = None
    else:
        return JsonResponse(
            {"ok": False, "error": f"{name!r} is neither an installed pyobs-* package nor listed in PYOBS_MANAGED_PACKAGES"},
            status=404,
        )
    ok, message = services.update_package_start(name, installed_version)
    return JsonResponse({"ok": ok, "message": message})


@require_GET
def api_package_update_status(request):
    host = _active_host(request)
    if host:
        return _proxy(host, "GET", "/api/packages/update/status/")
    return JsonResponse(services.get_package_update_status())


# ── ejabberd hub-mode delegation ────────────────────────────────────────────────

def _ejabberd_host_config() -> dict | None:
    """Resolves EJABBERD_HOST into a proxy host dict -- None means "query this instance's
    own ejabberd.py directly," matching how _active_host resolves the session's active host
    for the rest of this app's hub-mode views. Unlike _active_host, this isn't session
    state -- EJABBERD_HOST is fixed config, since ejabberd is normally one shared server for
    the whole fleet, not something an admin switches between per browser tab."""
    return proxy.get_host_config(getattr(settings, "EJABBERD_HOST", "localhost"))


def _ejabberd_status() -> dict:
    """The fleet's ejabberd snapshot, delegating to wherever EJABBERD_HOST points (see
    ejabberd-integration.md, Hub-mode delegation) -- calls this instance's own ejabberd.py
    directly if EJABBERD_HOST is "localhost", otherwise proxies to that host's own
    api_ejabberd_status. Never calls a remote host's EJABBERD_API_URL directly -- mod_http_api
    stays loopback-only wherever it's configured; only the existing hub-token-authenticated
    proxy mechanism crosses host boundaries."""
    host = _ejabberd_host_config()
    if host:
        return proxy.call(host, "GET", "/api/ejabberd/status/")
    return {
        "node_status": ejabberd.status(),
        "registered_count": ejabberd.stats("registeredusers"),
        "online_count": ejabberd.stats("onlineusers"),
        "connected": ejabberd.connected_users_info(),
    }


def _ejabberd_user(user: str) -> dict:
    """Live ejabberd state for one JID local-part, delegating to wherever EJABBERD_HOST
    points -- this can be a *different* host than whichever one actually runs the module
    this JID belongs to (see ejabberd-integration.md, Hub-mode delegation): a module's
    comm.user is always resolved locally on the host that runs it (services.get_comm_user),
    but the live ejabberd query for that identity always goes through this function
    instead, regardless of which host asked."""
    host = _ejabberd_host_config()
    if host:
        return proxy.call(host, "GET", f"/api/ejabberd/user/{user}/")
    return {
        "comm_user": user,
        "registered": ejabberd.check_account(user),
        "sessions": ejabberd.user_sessions_info(user),
        "last": ejabberd.get_last(user),
        "ban_details": ejabberd.get_ban_details(user),
    }


def _ejabberd_all_users() -> dict:
    """Every registered account's live/ban/last-seen state, for the fleet-wide Users page
    (DEVELOPMENT.md's Ideas). Delegates like _ejabberd_status -- a separate helper rather
    than folding this into _ejabberd_status itself, since this does one call per registered
    account (ban_details, plus get_last for anyone not currently connected) on top of the
    registered/connected lists; _ejabberd_status feeds the dashboard tile on a 10s poll and
    has no reason to pay that per-account cost when it only ever needed counts."""
    host = _ejabberd_host_config()
    if host:
        return proxy.call(host, "GET", "/api/ejabberd/users/")
    users = ejabberd.registered_users()
    connected_by_user = {s["jid"].split("@")[0]: s for s in ejabberd.connected_users_info()}
    result = []
    for user in users:
        session = connected_by_user.get(user)
        entry = {
            "user": user,
            "connected": session is not None,
            "session": session,
            "last": None if session else ejabberd.get_last(user),
            "ban_details": ejabberd.get_ban_details(user),
        }
        result.append(entry)
    return {"users": result}


# ── ejabberd write delegation (ejabberd-user-management.md) ─────────────────────
#
# Same one-hop delegation shape as _ejabberd_status/_ejabberd_user above: call
# modules.ejabberd directly if EJABBERD_HOST is "localhost", otherwise proxy.call() to that
# host's own dumb hub-facing endpoint below. Every one of these raises (propagating
# modules.ejabberd's ValueError, or a proxy.call HTTPError if the remote hop's response was
# an error) rather than returning a success flag -- callers (the module-scoped browser-facing
# views further below) catch broadly and turn whichever exception into a clean JSON error,
# the same pattern api_module_ejabberd already uses around _ejabberd_user.

def _ejabberd_register(user: str, password: str) -> None:
    host = _ejabberd_host_config()
    if host:
        proxy.call(host, "POST", f"/api/ejabberd/user/{user}/register/", json={"password": password})
        return
    ejabberd.register(user, password)


def _ejabberd_change_password(user: str, new_password: str) -> None:
    host = _ejabberd_host_config()
    if host:
        proxy.call(host, "POST", f"/api/ejabberd/user/{user}/change-password/", json={"password": new_password})
        return
    ejabberd.change_password(user, new_password)


def _ejabberd_ban(user: str, reason: str) -> None:
    host = _ejabberd_host_config()
    if host:
        proxy.call(host, "POST", f"/api/ejabberd/user/{user}/ban/", json={"reason": reason})
        return
    ejabberd.ban_account(user, reason)


def _ejabberd_unban(user: str) -> None:
    host = _ejabberd_host_config()
    if host:
        proxy.call(host, "POST", f"/api/ejabberd/user/{user}/unban/")
        return
    ejabberd.unban_account(user)


def _ejabberd_unregister(user: str) -> None:
    host = _ejabberd_host_config()
    if host:
        proxy.call(host, "POST", f"/api/ejabberd/user/{user}/unregister/")
        return
    ejabberd.unregister(user)


def _ejabberd_kick(user: str, resource: str, reason: str) -> None:
    host = _ejabberd_host_config()
    if host:
        proxy.call(host, "POST", f"/api/ejabberd/user/{user}/kick/", json={"resource": resource, "reason": reason})
        return
    ejabberd.kick_session(user, resource, reason)


# ── ejabberd API ──────────────────────────────────────────────────────────────

@require_GET
def api_ejabberd_status(request):
    """This instance's own local ejabberd snapshot -- queried directly when EJABBERD_HOST
    == "localhost" for whichever instance is rendering the dashboard, or by another
    pyobs-web-admin instance acting as a hub when its own EJABBERD_HOST names this host
    (see ejabberd-integration.md, Hub-mode delegation). Always answers using this
    instance's own ejabberd.py calls -- like api_acl_matrix, it has no host-awareness of
    its own; the caller decides, via EJABBERD_HOST, that this is the right instance to ask.
    """
    return JsonResponse({
        "node_status": ejabberd.status(),
        "registered_count": ejabberd.stats("registeredusers"),
        "online_count": ejabberd.stats("onlineusers"),
        "connected": ejabberd.connected_users_info(),
    })


@require_GET
def api_ejabberd_user(request, user: str):
    """Live ejabberd state for one JID local-part -- the delegation target for whichever
    instance actually hosts a module's config once it has resolved that module's
    comm.user (see ejabberd-integration.md, Hub-mode delegation: the module's own host and
    EJABBERD_HOST can be two different hosts entirely). No host-awareness here either, same
    reasoning as api_ejabberd_status."""
    return JsonResponse({
        "comm_user": user,
        "registered": ejabberd.check_account(user),
        "sessions": ejabberd.user_sessions_info(user),
        "last": ejabberd.get_last(user),
        "ban_details": ejabberd.get_ban_details(user),
    })


@require_GET
def api_ejabberd_users(request):
    """Every registered account's live/ban/last-seen state -- the delegation target for
    _ejabberd_all_users, mirroring api_ejabberd_status's "no host-awareness of its own"
    shape. Feeds the fleet-wide Users page."""
    users = ejabberd.registered_users()
    connected_by_user = {s["jid"].split("@")[0]: s for s in ejabberd.connected_users_info()}
    result = []
    for user in users:
        session = connected_by_user.get(user)
        result.append({
            "user": user,
            "connected": session is not None,
            "session": session,
            "last": None if session else ejabberd.get_last(user),
            "ban_details": ejabberd.get_ban_details(user),
        })
    return JsonResponse({"users": result})


# ── ejabberd write API -- hub-facing, "dumb" (ejabberd-user-management.md) ──────
#
# Delegation targets for _ejabberd_register/_ejabberd_change_password/_ejabberd_ban/
# _ejabberd_unban/_ejabberd_unregister above, exactly parallel to api_ejabberd_user -- no
# host-awareness of their own, operate on a bare XMPP username, and always call
# modules.ejabberd directly against this instance's own configured EJABBERD_API_URL/
# EJABBERDCTL. modules.ejabberd's write functions raise ValueError on failure (see that
# module and ejabberd-user-management.md's "Verified live"); caught here and turned into a
# 400 with ejabberd's own message, which a delegating instance's proxy.call surfaces as an
# HTTPError for _ejabberd_* above to catch alongside any local ValueError.

@require_POST
def api_ejabberd_user_register(request, user: str):
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError as e:
        return JsonResponse({"error": str(e)}, status=400)
    try:
        ejabberd.register(user, data.get("password", ""))
        return JsonResponse({"success": True})
    except ValueError as e:
        return JsonResponse({"error": str(e)}, status=400)


@require_POST
def api_ejabberd_user_change_password(request, user: str):
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError as e:
        return JsonResponse({"error": str(e)}, status=400)
    try:
        ejabberd.change_password(user, data.get("password", ""))
        return JsonResponse({"success": True})
    except ValueError as e:
        return JsonResponse({"error": str(e)}, status=400)


@require_POST
def api_ejabberd_user_ban(request, user: str):
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError as e:
        return JsonResponse({"error": str(e)}, status=400)
    try:
        ejabberd.ban_account(user, data.get("reason", ""))
        return JsonResponse({"success": True})
    except ValueError as e:
        return JsonResponse({"error": str(e)}, status=400)


@require_POST
def api_ejabberd_user_unban(request, user: str):
    try:
        ejabberd.unban_account(user)
        return JsonResponse({"success": True})
    except ValueError as e:
        return JsonResponse({"error": str(e)}, status=400)


@require_POST
def api_ejabberd_user_unregister(request, user: str):
    try:
        ejabberd.unregister(user)
        return JsonResponse({"success": True})
    except ValueError as e:
        return JsonResponse({"error": str(e)}, status=400)


@require_POST
def api_ejabberd_user_kick(request, user: str):
    try:
        data = json.loads(request.body) if request.body else {}
    except json.JSONDecodeError as e:
        return JsonResponse({"error": str(e)}, status=400)
    resource = data.get("resource") or ""
    if not resource:
        return JsonResponse({"error": "resource is required"}, status=400)
    reason = data.get("reason") or "Kicked via pyobs-web-admin"
    try:
        ejabberd.kick_session(user, resource, reason)
        return JsonResponse({"success": True})
    except ValueError as e:
        return JsonResponse({"error": str(e)}, status=400)


# ── ejabberd browser-facing API ─────────────────────────────────────────────────
#
# Unlike api_ejabberd_status/api_ejabberd_user above (dumb, hub-facing, always local), these
# two are what the dashboard/module page's own JS calls directly -- they delegate per
# EJABBERD_HOST via _ejabberd_status/_ejabberd_user, so they're correct to call regardless
# of where ejabberd actually lives (see ejabberd-integration.md, Hub-mode delegation).

@require_GET
def api_ejabberd_summary(request):
    """Fleet-wide ejabberd summary for the dashboard's tile + per-module indicator. Not
    host-aware via _active_host like most of this app's other API views -- ejabberd is
    normally one shared server for the whole fleet (see ejabberd-integration.md), so this
    answers the same regardless of which host's dashboard is currently being viewed."""
    if not getattr(settings, "EJABBERD_ENABLED", False):
        return JsonResponse({"enabled": False})
    try:
        return JsonResponse({"enabled": True, **_ejabberd_status()})
    except Exception as e:
        return JsonResponse({"enabled": True, "error": str(e)}, status=502)


@require_GET
def api_xmpp_users(request):
    """Every registered ejabberd account's live/ban/last-seen state, for the Users page.
    Same "fleet-shared, not host-aware via _active_host" shape as api_ejabberd_summary --
    delegates via _ejabberd_all_users (EJABBERD_HOST resolution), independent of which
    host's Users page happened to be loaded."""
    if not getattr(settings, "EJABBERD_ENABLED", False):
        return JsonResponse({"enabled": False})
    try:
        return JsonResponse({"enabled": True, **_ejabberd_all_users()})
    except Exception as e:
        return JsonResponse({"enabled": True, "error": str(e)}, status=502)


@require_GET
def api_comm_user_map(request):
    """This instance's own comm.user -> [{"name", "status"}] map -- queried by another
    pyobs-web-admin instance acting as a hub to fold this installation's modules into its
    own fleet-wide Users page, mirroring api_acl_matrix's role for the ACL matrix. Includes
    each module's running status so the Users page can mark which of several modules
    sharing one identity is actually the one running -- the exact same ambiguity
    ejabberd-integration.md's "third bug" already had to resolve for the per-module page."""
    mapping = services.build_comm_user_map()
    result = {
        user: [{"name": name, "status": services.get_module_status(name)} for name in names]
        for user, names in mapping.items()
    }
    return JsonResponse({"map": result})


def xmpp_users(request):
    """Fleet-wide XMPP account listing: every module's comm.user, cross-referenced against
    every registered ejabberd account (including ones no module claims, e.g. an "admin"
    account used by a human, not pyobs) -- aggregates every configured hub host (like
    acl_matrix/all_logs) for the module-ownership side, since a comm.user can be configured
    on any host in the fleet, all normally pointing at the same one shared ejabberd instance
    (see ejabberd-integration.md, Hub-mode delegation -- ejabberd itself is queried once via
    api_xmpp_users, not per host).

    Deliberately read-only: ejabberd-user-management.md's write actions (register/reset
    password/ban/unregister) stay on the module page that owns each identity -- this page
    links there rather than duplicating those actions, since several of them (register's
    "use the module's own configured password", the config write-back) are only meaningful
    in a module's own context, and some registered accounts here have no owning module at
    all to route a write to.
    """
    local_map = {
        user: [{"name": name, "status": services.get_module_status(name)} for name in names]
        for user, names in services.build_comm_user_map().items()
    }
    per_host = [("localhost", local_map)]
    unreachable = []
    for host_cfg in getattr(settings, "HUB_HOSTS", []):
        try:
            data = proxy.call(host_cfg, "GET", "/api/comm-user-map/")
            per_host.append((host_cfg["name"], data["map"]))
        except Exception as e:
            unreachable.append({"name": host_cfg["name"], "error": str(e)})

    modules_by_user: dict[str, list[dict]] = {}
    for host_name, mapping in per_host:
        for user, entries in mapping.items():
            for entry in entries:
                modules_by_user.setdefault(user, []).append({
                    "host": host_name,
                    "name": entry["name"],
                    "status": entry["status"],
                    "url": _cross_host_url(host_name, "module_detail", entry["name"]),
                })

    return render(request, "modules/xmpp_users.html", {
        "modules_by_user": modules_by_user,
        "unreachable_hosts": unreachable,
        "show_host_badges": len(per_host) > 1,
        "active_xmpp_users": True,
    })


@require_GET
def api_module_ejabberd(request, name: str):
    """Per-module ejabberd state for the module page's Overview tab. Host-aware in two
    separate layers: which instance actually runs module `name` (session's active host,
    like every other module_detail-feeding endpoint -- proxies the whole request there if
    remote), and, once resolved locally, which host ejabberd itself lives on (EJABBERD_HOST,
    via _ejabberd_user) -- these can be two different hosts entirely. A module with no
    comm.user answers {"comm_user": None} without attempting any ejabberd query at all.

    Also reports module_running (this module's own process, via get_module_status) -- two
    modules can share the same comm.user (e.g. a "_test" copy reusing a real module's
    identity), so a live *session* for that JID doesn't necessarily belong to *this* module;
    the caller must not present sessions/last as "this module's connection" unless this
    module is actually the one running. registered/ban_details are account-level facts, not
    session state, so unlike sessions/last they're queried and returned regardless of
    module_running -- registering/resetting/banning an account for a module that isn't
    running yet (or anymore) is a real, intended use case (ejabberd-user-management.md), not
    something that should require starting the module first.

    shared_with (ejabberd-user-management.md) lists every *other* local module resolving to
    the same comm.user -- a config fact, independent of ejabberd/running state, so it's
    always included once comm_user resolves. Feeds the write actions' confirmation UI, which
    must show this before a ban/unregister goes through (see that doc's Design)."""
    host = _active_host(request)
    if host:
        return _proxy(host, "GET", f"/api/modules/{name}/ejabberd/")
    _get_module_or_404(name)
    comm_user = services.get_comm_user(name)
    if comm_user is None:
        return JsonResponse({"comm_user": None})
    shared_with = [n for n in services.find_modules_sharing_comm_user(comm_user) if n != name]
    running = services.get_module_status(name) in _ALIVE
    try:
        state = _ejabberd_user(comm_user)
    except Exception as e:
        return JsonResponse(
            {"comm_user": comm_user, "module_running": running, "shared_with": shared_with, "error": str(e)},
            status=502,
        )
    result = {
        "comm_user": comm_user,
        "module_running": running,
        "shared_with": shared_with,
        "registered": state["registered"],
        "ban_details": state["ban_details"],
    }
    if running:
        result["sessions"] = state["sessions"]
        result["last"] = state["last"]
    return JsonResponse(result)


# ── ejabberd write API -- module-scoped, browser-facing ─────────────────────────
#
# Resolve comm_user from the module name first (local config, always this instance's own
# services.get_comm_user regardless of where ejabberd lives), then delegate the actual
# ejabberd command via _ejabberd_register/_ejabberd_change_password/_ejabberd_ban/
# _ejabberd_unban/_ejabberd_unregister, which handle the *separate* EJABBERD_HOST hop --
# same two-layer shape api_module_ejabberd already uses for reads.

@require_POST
def api_module_ejabberd_register(request, name: str):
    """Registers module name's comm.user as a new XMPP account, using the password its own
    config already declares -- no password is read from the request body at all. The point
    is making an existing comm.user/comm.password config actually work, not choosing a fresh
    credential (see ejabberd-user-management.md, Design).

    Accepts an explicit "host" in the body (see _resolve_action_host) so the Users page can
    target a specific module regardless of the session's active host; the module page's own
    call omits it and falls back to session state as before."""
    try:
        data = json.loads(request.body) if request.body else {}
    except json.JSONDecodeError as e:
        return JsonResponse({"success": False, "error": str(e)}, status=400)
    host = _resolve_action_host(request, data)
    if host:
        return _proxy(host, "POST", f"/api/modules/{name}/ejabberd/register/")
    _get_module_or_404(name)
    comm_user, comm_password, _ = services.get_resolved_comm(name)
    if comm_user is None:
        return JsonResponse({"success": False, "error": "Module has no comm.user"}, status=400)
    if not comm_password:
        return JsonResponse(
            {"success": False, "error": "Module's comm: has no password: to register with"}, status=400
        )
    try:
        _ejabberd_register(comm_user, comm_password)
        return JsonResponse({"success": True})
    except Exception as e:
        return JsonResponse({"success": False, "error": str(e)}, status=502)


@require_POST
def api_module_ejabberd_change_password(request, name: str):
    """Resets module name's comm.user's XMPP password to a freshly generated random value,
    then writes it into comm.password: for every *local* module sharing that identity
    (services.save_comm_password) -- cross-host shared identities aren't handled, matching
    this app's usual "hub mode aggregates only when a feature explicitly needs it" model
    (see DEVELOPMENT.md's Wide conventions).

    Accepts an explicit "host" in the body, same as api_module_ejabberd_register -- see
    _resolve_action_host."""
    try:
        data = json.loads(request.body) if request.body else {}
    except json.JSONDecodeError as e:
        return JsonResponse({"success": False, "error": str(e)}, status=400)
    host = _resolve_action_host(request, data)
    if host:
        return _proxy(host, "POST", f"/api/modules/{name}/ejabberd/change-password/")
    _get_module_or_404(name)
    comm_user = services.get_comm_user(name)
    if comm_user is None:
        return JsonResponse({"success": False, "error": "Module has no comm.user"}, status=400)
    new_password = secrets.token_urlsafe(18)
    try:
        _ejabberd_change_password(comm_user, new_password)
    except Exception as e:
        return JsonResponse({"success": False, "error": str(e)}, status=502)
    try:
        updated = services.save_comm_password(comm_user, new_password)
    except Exception as e:
        # The ejabberd-side password *was* already changed at this point -- say so distinctly
        # rather than let the operator assume nothing happened, since config is now out of
        # sync with the real account until fixed manually.
        return JsonResponse({
            "success": False,
            "error": (
                f"ejabberd account password was changed, but writing it back into config "
                f"failed: {e}. The module's config is now out of sync with the real "
                f"account -- fix manually."
            ),
        }, status=500)
    return JsonResponse({"success": True, "updated_modules": updated})


@require_POST
def api_module_ejabberd_ban(request, name: str):
    try:
        data = json.loads(request.body) if request.body else {}
    except json.JSONDecodeError as e:
        return JsonResponse({"success": False, "error": str(e)}, status=400)
    reason = data.get("reason") or f"Banned via pyobs-web-admin ({name})"

    host = _active_host(request)
    if host:
        return _proxy(host, "POST", f"/api/modules/{name}/ejabberd/ban/", json={"reason": reason})
    _get_module_or_404(name)
    comm_user = services.get_comm_user(name)
    if comm_user is None:
        return JsonResponse({"success": False, "error": "Module has no comm.user"}, status=400)
    try:
        _ejabberd_ban(comm_user, reason)
        return JsonResponse({"success": True})
    except Exception as e:
        return JsonResponse({"success": False, "error": str(e)}, status=502)


@require_POST
def api_module_ejabberd_unban(request, name: str):
    host = _active_host(request)
    if host:
        return _proxy(host, "POST", f"/api/modules/{name}/ejabberd/unban/")
    _get_module_or_404(name)
    comm_user = services.get_comm_user(name)
    if comm_user is None:
        return JsonResponse({"success": False, "error": "Module has no comm.user"}, status=400)
    try:
        _ejabberd_unban(comm_user)
        return JsonResponse({"success": True})
    except Exception as e:
        return JsonResponse({"success": False, "error": str(e)}, status=502)


@require_POST
def api_module_ejabberd_unregister(request, name: str):
    host = _active_host(request)
    if host:
        return _proxy(host, "POST", f"/api/modules/{name}/ejabberd/unregister/")
    _get_module_or_404(name)
    comm_user = services.get_comm_user(name)
    if comm_user is None:
        return JsonResponse({"success": False, "error": "Module has no comm.user"}, status=400)
    try:
        _ejabberd_unregister(comm_user)
        return JsonResponse({"success": True})
    except Exception as e:
        return JsonResponse({"success": False, "error": str(e)}, status=502)


# ── ejabberd write API -- bare-user-scoped, browser-facing (Users page) ─────────
#
# Unlike the module-scoped write actions above, these operate on a bare XMPP username with
# no module context at all -- needed because the Users page shows accounts no module owns
# (e.g. "admin"), and ban/unban/unregister don't need one: they only care about which host
# actually runs ejabberd (EJABBERD_HOST, already handled by _ejabberd_ban/_ejabberd_unban/
# _ejabberd_unregister), not which host runs some particular module. The per-module register
# button (above) reads its password from that module's own comm.password: -- this one is
# for the case that can't cover at all: a module running somewhere entirely outside this
# fleet (not in HUB_HOSTS, no config this app can see), whose account still needs to exist.
# The operator types the password directly and is responsible for configuring the same
# credential into that external module themselves -- there's no config here to write it
# into, unlike change_password's fleet-wide write-back.

@require_POST
def api_ejabberd_users_register(request, user: str):
    try:
        data = json.loads(request.body) if request.body else {}
    except json.JSONDecodeError as e:
        return JsonResponse({"success": False, "error": str(e)}, status=400)
    password = data.get("password") or ""
    if not password:
        return JsonResponse({"success": False, "error": "Password is required"}, status=400)
    try:
        _ejabberd_register(user, password)
        return JsonResponse({"success": True})
    except Exception as e:
        return JsonResponse({"success": False, "error": str(e)}, status=502)


@require_POST
def api_ejabberd_users_ban(request, user: str):
    try:
        data = json.loads(request.body) if request.body else {}
    except json.JSONDecodeError as e:
        return JsonResponse({"success": False, "error": str(e)}, status=400)
    reason = data.get("reason") or "Banned via pyobs-web-admin (Users page)"
    try:
        _ejabberd_ban(user, reason)
        return JsonResponse({"success": True})
    except Exception as e:
        return JsonResponse({"success": False, "error": str(e)}, status=502)


@require_POST
def api_ejabberd_users_unban(request, user: str):
    try:
        _ejabberd_unban(user)
        return JsonResponse({"success": True})
    except Exception as e:
        return JsonResponse({"success": False, "error": str(e)}, status=502)


@require_POST
def api_ejabberd_users_unregister(request, user: str):
    try:
        _ejabberd_unregister(user)
        return JsonResponse({"success": True})
    except Exception as e:
        return JsonResponse({"success": False, "error": str(e)}, status=502)


@require_POST
def api_ejabberd_users_kick(request, user: str):
    """Force-disconnects one session of user (identified by its XMPP resource, supplied by
    the caller -- the Users page already has it from the live session data it's already
    displaying) without touching the account itself (still registered, same password) --
    distinct from ban (which also blocks new logins) and unregister (which deletes the
    account). Useful for a stuck/duplicate session. Uses kick_session with a fixed,
    greppable reason rather than kick_user's reason-less generic disconnect, so the module
    side can tell an intentional admin kick apart from any other disconnect cause."""
    try:
        data = json.loads(request.body) if request.body else {}
    except json.JSONDecodeError as e:
        return JsonResponse({"success": False, "error": str(e)}, status=400)
    resource = data.get("resource") or ""
    if not resource:
        return JsonResponse({"success": False, "error": "resource is required"}, status=400)
    try:
        _ejabberd_kick(user, resource, "Kicked via pyobs-web-admin")
        return JsonResponse({"success": True})
    except Exception as e:
        return JsonResponse({"success": False, "error": str(e)}, status=502)


# ── Git-backed config API ───────────────────────────────────────────────────────

def api_git_status(request):
    host = _active_host(request)
    if host:
        return _proxy(host, "GET", "/api/git/status/")
    return JsonResponse(services.git_status())


@require_POST
def api_git_clone(request):
    host = _active_host(request)
    if host:
        return _proxy(host, "POST", "/api/git/clone/")
    success, message = services.git_clone()
    if success:
        return JsonResponse({"success": True, "message": message})
    return JsonResponse({"success": False, "message": message}, status=409)


@require_POST
def api_git_fetch(request):
    host = _active_host(request)
    if host:
        return _proxy(host, "POST", "/api/git/fetch/")
    success, message = services.git_fetch()
    if success:
        return JsonResponse({"success": True})
    return JsonResponse({"success": False, "message": message}, status=502)


@require_POST
def api_git_pull(request):
    host = _active_host(request)
    if host:
        return _proxy(host, "POST", "/api/git/pull/")
    success, message = services.git_pull()
    if success:
        return JsonResponse({"success": True})
    return JsonResponse({"success": False, "message": message}, status=502)


@require_POST
def api_git_push(request):
    host = _active_host(request)
    if host:
        return _proxy(host, "POST", "/api/git/push/")
    # Auto-stage + commit, then push
    success, message = services.git_stage_all()
    if success:
        success, message = services.git_commit("Auto-commit config changes before push")
        # "nothing to commit" is fine
        if not success:
            lower = message.lower()
            if "nothing to commit" not in lower and "no changes" not in lower:
                return JsonResponse({"success": False, "message": message}, status=502)
        success, message = services.git_push()
    if success:
        return JsonResponse({"success": True})
    return JsonResponse({"success": False, "message": message}, status=502)


@require_POST
def api_git_reset(request):
    host = _active_host(request)
    if host:
        return _proxy(host, "POST", "/api/git/reset/")
    success, message = services.git_reset()
    if success:
        return JsonResponse({"success": True})
    return JsonResponse({"success": False, "message": message}, status=502)
