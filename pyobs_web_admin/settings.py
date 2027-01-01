from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = "django-insecure-y*5=%i%$(#iy+p8tmpq)ao0hby$7huewxp2^^zmpvb1y1*nbc!"

DEBUG = True

ALLOWED_HOSTS = ["*"]

INSTALLED_APPS = [
    "corsheaders",
    "django.contrib.staticfiles",
    "django.contrib.contenttypes",
    "django.contrib.auth",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.admin",
    "pyobs_auth",
    "pyobs_web_admin.authentication",
    "modules",
]

MIDDLEWARE = [
    # first, so a preflight is answered before any login redirect and 401/403 answers carry the headers
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    # after AuthenticationMiddleware (needs request.user) - re-checks a Keycloak-backed session's
    # authorization once its access token expires, instead of only at next login. See pyobs-auth's
    # docs/source/configuration.rst, "Authorization: claims vs. local is_active".
    "pyobs_auth.middleware.KeycloakSessionRefreshMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.common.CommonMiddleware",
    # Keycloak access tokens (the app): before CSRF and the login gate, which it replaces for a token
    "modules.middleware.BearerAuthMiddleware",
    "modules.middleware.HubTokenMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "modules.middleware.LoginRequiredMiddleware",
    # after the login gate, so unknown host names are not revealed to anyone not logged in
    "modules.middleware.HostParamMiddleware",
    "modules.audit.AuditMiddleware",
]

ROOT_URLCONF = "pyobs_web_admin.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "modules.context_processors.sidebar_modules",
            ],
        },
    },
]

WSGI_APPLICATION = "pyobs_web_admin.wsgi.application"

# SQLite: the Keycloak-linked User table (django.contrib.auth) and, since SESSION_ENGINE is
# database-backed (below), every session - shared admin/password login included.
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
    }
}

# Server-side sessions, backed by the same sqlite3 db as the Keycloak-linked User table above -
# NOT signed_cookies. pyobs-auth's CallbackView stores the Keycloak refresh token in the session
# so it can be silently renewed later; a cookie-backed session would serialize that (a bearer
# credential that can mint fresh access tokens indefinitely) into the browser - signed, but not
# encrypted, so readable by the client. `manage.py migrate` creates the `django_session` table
# (django.contrib.sessions is already in INSTALLED_APPS).
SESSION_ENGINE = "django.contrib.sessions.backends.db"

# Distinct from other pyobs Django apps (e.g. portal) so browser cookies don't
# collide when both are run on localhost at once - cookies are scoped by host, not port.
SESSION_COOKIE_NAME = "web_admin_sessionid"
CSRF_COOKIE_NAME = "web_admin_csrftoken"

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

# Password logins (/login/ and /admin/login/). None: on only where Keycloak (below) is not
# configured. True or False to decide it here. With it off, `manage.py emergency_login` prints a
# one-time login link for when Keycloak is down.
ADMIN_PASSWORD_LOGIN = None
AUTHENTICATION_BACKENDS = ["pyobs_web_admin.authentication.backends.PasswordBackend"]
PYOBS_AUTH_LOGIN_BACKEND = "pyobs_web_admin.authentication.backends.PasswordBackend"
# Where those links are kept until used. None: "emergency_login" next to the database.
EMERGENCY_LOGIN_DIR = None
# Who changed what, one JSON line per action. None: pyobs-web-admin-audit.log in PYOBS_LOG_DIR.
AUDIT_LOG_FILE = None

# Single-user credentials — set ADMIN_PASSWORD_HASH in local_settings.py:
#   uv run python -c "from django.contrib.auth.hashers import make_password; print(make_password('yourpassword'))"
# The password is not used once Keycloak (below) is configured, see ADMIN_PASSWORD_LOGIN. The
# username still names the account that an emergency link logs into.
ADMIN_USERNAME = "admin"
ADMIN_PASSWORD_HASH = ""

# Keycloak login (optional addon on top of the shared admin/password login above, not a
# replacement - leave SERVER_URL unset to disable it entirely; the login page won't show the
# button either). Authorization is the REQUIRED_GROUPS claims gate below (Keycloak group
# membership), not local activation - see pyobs-core's specs/design/shared-authz-keycloak.md.
# The Keycloak admin console is the people-management surface now: granting/revoking access to
# this service is done there (assign/remove someone from the web-admin group), not in this app's
# Django admin. (pyobs-auth's ENFORCE_LOCAL_ACTIVE setting is available if a deployment still
# wants a local, Keycloak-independent per-user kill switch on top of the group gate.)
PYOBS_AUTH = {
    "SERVER_URL": "",
    "REALM": "pyobs",
    "CLIENT_ID": "web-admin",
    "CLIENT_SECRET": "",
    "REDIRECT_URI": "",
    "POST_LOGOUT_REDIRECT_URI": "",
    # Optional one-click IdP login: IDP_HINT is passed to Keycloak as kc_idp_hint (skips its
    # login/IdP-selection page, going straight to that identity provider, e.g. GWDG SSO);
    # IDP_LABEL is the button label on the login page. Both are deployment-specific.
    "IDP_HINT": "",
    "IDP_LABEL": "",
    "USER_RESOLVER": "pyobs_web_admin.authentication.keycloak.resolve_user",
    # Claims-based authorization gate (pyobs-auth >=2.1): membership in this Keycloak group is
    # what authorizes a user to use web-admin at all. Empty disables the gate entirely, so leave
    # this set unless every Keycloak login should be authorized regardless of group membership.
    "REQUIRED_GROUPS": ["/pyobs-web-admin"],
    # Keycloak-independent kill switch, layered on top of REQUIRED_GROUPS above: an admin can
    # deactivate a specific local User (Django admin) regardless of their Keycloak group
    # membership. True preserves this service's pre-2.1 behavior, where is_active was always
    # the gate.
    "ENFORCE_LOCAL_ACTIVE": True,
}

# Web pages that may call /api/ from another origin with a Keycloak token (the central pyobs web
# client), e.g. ["https://app.example.org"]. Never with cookies: a foreign page cannot act as a
# logged-in user. The token's audience is CLIENT_ID above, or PYOBS_AUTH["AUDIENCE"] if set.
CORS_ALLOWED_ORIGINS: list[str] = []
CORS_URLS_REGEX = r"^/api/"
CORS_ALLOW_CREDENTIALS = False

# Hub: list of remote hosts this instance can control
# Each entry: {"name": "obs1", "url": "http://obs1:8765", "token": "shared-secret"}
HUB_HOSTS = []
# Token to accept from a hub instance (allows hub to call this instance's API).
# Deprecated in favour of HUB_CLIENTS below, kept for backwards compatibility --
# equivalent to a HUB_CLIENTS entry named "default".
HUB_TOKEN = ""
# Named tokens for external callers (a hub, a script, another service). Each caller
# gets its own secret so it can be revoked/rotated independently of the others.
# Each entry: {"name": "hub-monets", "token": "shared-secret"}
# Optional: "modules" and "actions" (status, start, stop, restart) limit a token to these, e.g.
# {"name": "handover", "token": "...", "modules": ["camera1"], "actions": ["status", "start", "stop"]}
HUB_CLIENTS = []

# pyobs paths
PYOBS_EXEC = "pyobs"
# only used in pyobsd's systemd mode (pyobsd.mode: systemd in pyobsd's config file), where web-admin calls pyobsd
# for everything instead of starting pyobs itself
PYOBSD_EXEC = "pyobsd"
PYOBS_CONFIG_DIR = "/opt/pyobs/config"
PYOBS_LOG_DIR = "/opt/pyobs/log"
PYOBS_RUN_DIR = "/opt/pyobs/run"
PYOBS_LOG_LEVEL = "info"

# Packages page (see modules/services.py's "Package management" section): what's actually
# installed (via `pip list`) is always the primary source of truth for which pyobs-*
# packages exist and what version they're at. This setting is for things pip's
# installed-environment metadata has no other way to recover, and for packages to install:
#   - Extras: pip never records which extras (if any) a package was originally installed
#     with, so a bare "pyobs-core" upgrade would silently drop a "[full]" extra forever.
#     List "pyobs-core[full]" here and future upgrades keep using that same spec.
#   - Non-"pyobs"-prefixed packages: list a bare name (e.g. "my-custom-driver") to have it
#     show up on the Packages page and be upgradable through it too, alongside the pyobs-*
#     packages it always already covers.
#   - Packages that aren't installed yet: an entry that pip doesn't report as installed is
#     shown on the Packages page as "not installed" with an Install button (pip install of
#     exactly that entry), so this list is also the allow-list of what the page may install.
#     It installs into pyobs's own environment, with that package's dependencies.
#   - Git/URL-installed packages: a PEP 508 direct reference, e.g.
#     "pyobs-iagvt[gui] @ git+https://gitlab.example.org/iagvt/pyobs-iagvt.git", for a
#     package that isn't published on PyPI at all. The Packages page skips the (futile)
#     PyPI version check for these and instead offers a manual "Reinstall" action that
#     re-runs `pip install --upgrade <spec>` to pick up whatever's newest at that URL/ref.
# PYOBS_MANAGED_PACKAGES = [
#     "pyobs-core[full]",
#     "my-custom-driver",
#     "pyobs-iagvt[gui] @ git+https://gitlab.example.org/iagvt/pyobs-iagvt.git",
# ]
PYOBS_MANAGED_PACKAGES = []

# Where module logs live -- see specs/design/journald-logs.md. "file": pyobs writes to PYOBS_LOG_DIR,
# read back with tail. "journald": pyobs is started with --syslog instead of --log-file,
# read back with journalctl. Fleet-wide switch, not per-module -- see that doc's Design
# section for why.
#
# None (the default): auto-detect from pyobsd's own config file instead of requiring this
# set a second time -- pyobsd (pyobs-core's daemon manager) already reads its own global
# config (~/.config/pyobs.yaml, /etc/pyobs.yaml, or /opt/pyobs/storage/pyobs.yaml, first
# found wins) for a "pyobsd: syslog: true/false" key that decides whether *it* starts
# modules with --syslog. Reading that same file here means this can never silently drift
# out of sync with what pyobsd actually does. Set explicitly ("file" or "journald") to
# override auto-detection.
PYOBS_LOG_BACKEND = None

# Git-backed configuration -- see specs/design/git-backed-configuration.md. Off by default: set these to
# enable Git as a persistence backend for configuration files. Configuration writes are
# staged automatically after saves, and the Git card on the dashboard shows status.
# The repo is cloned into PYOBS_CONFIG_GIT_SOURCE_DIR with sparse checkout so only the
# configured subpath is checked out.
#
# PYOBS_CONFIG_GIT_SOURCE_DIR – parent directory for all git repos, e.g. /opt/pyobs/src.
#                               Each repo clones into <source_dir>/<repo_name> (repo name
#                               derived from the last path segment of PYOBS_CONFIG_GIT_REPO).
# PYOBS_CONFIG_GIT_ROOT       – override the derived repo root. Optional; derived from
#                               <source_dir>/<repo_name> when empty.
# PYOBS_CONFIG_GIT_SUBPATH    – sparse checkout path inside the repo, e.g.
#                               configs/south/obs1. The working tree inside this directory
#                               is where pyobs reads and writes its YAML files.
#
# Expected layout after clone (source dir /opt/pyobs/src, repo pyobs-config, subpath configs/south/obs1):
#
#   /opt/pyobs/src/pyobs-config/           # git repo root (contains .git)
#   ├── .git/
#   ├── configs/
#   │   └── south/
#   │       └── obs1/
#   │           ├── modules/
#   │           └── comm.yaml
#
#   /opt/pyobs/config -> .../obs1          # PYOBS_CONFIG_DIR symlink (pyobs reads/writes here)
#
PYOBS_CONFIG_GIT_ENABLED = False
PYOBS_CONFIG_GIT_SOURCE_DIR = "/opt/pyobs/src"
PYOBS_CONFIG_GIT_ROOT = ""
PYOBS_CONFIG_GIT_SUBPATH = ""
PYOBS_CONFIG_GIT_REPO = ""
PYOBS_CONFIG_GIT_BRANCH = "main"

# Author identity for the auto-commits the Push button makes. Git has no fallback identity of
# its own to use, so without these (or a global `git config user.name/user.email` already set
# for whichever system user runs pyobs-web-admin) the commit step fails outright with "Author
# identity unknown". Defaults name the commit as coming from this app rather than a person, so
# it isn't attributed to whichever admin happened to be logged in when auto-commit ran.
PYOBS_CONFIG_GIT_AUTHOR_NAME = "pyobs-web-admin"
PYOBS_CONFIG_GIT_AUTHOR_EMAIL = "pyobs-web-admin@localhost"

# ACL Matrix -- fleet-wide view of which module can call which. Off by default: not all
# fleets need this visibility. Set True to enable the /acl/ page and sidebar entry.
PYOBS_CONFIG_ACL_MATRIX_ENABLED = False

# ejabberd integration -- see specs/design/ejabberd-integration.md. Off by default: not every fleet has
# ejabberd co-located. EJABBERD_HOST names whichever host in HUB_HOSTS (or "localhost")
# actually runs it -- every other host proxies through to that one rather than talking to
# ejabberd's HTTP API directly, which stays loopback-only wherever it's configured.
EJABBERD_ENABLED = False
EJABBERD_HOST = "localhost"
EJABBERD_DOMAIN = ""
EJABBERD_API_URL = "http://127.0.0.1:5281/api"
EJABBERDCTL = "ejabberdctl"

# Serve the app under a sub-path (e.g. URL_PREFIX = "admin" for https://host/admin/) instead of at
# the root of its own (sub)domain. Set it in local_settings.py. The reverse proxy must strip the
# prefix before forwarding; Django then prepends it to every generated URL ({% url %}, redirects)
# and WhiteNoise strips it again for static files. Empty (default) keeps the app at the root, so
# moving back to a subdomain only needs this setting cleared.
URL_PREFIX = ""

# Unhandled exceptions in views (500s) go to stderr, i.e. the journal of the service. Django's own default only
# prints them with DEBUG on, so in production they were lost.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"stderr": {"class": "logging.StreamHandler"}},
    "loggers": {"django.request": {"handlers": ["stderr"], "level": "ERROR", "propagate": False}},
}

try:
    from pyobs_web_admin.local_settings import *  # noqa: F401,F403
except ImportError:
    pass

URL_PREFIX = URL_PREFIX.strip("/")
if URL_PREFIX:
    FORCE_SCRIPT_NAME = "/" + URL_PREFIX
    STATIC_URL = f"/{URL_PREFIX}/static/"
