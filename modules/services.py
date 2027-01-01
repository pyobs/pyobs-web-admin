import fcntl
import hashlib
import io
import json
import logging
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

import psutil
import requests
import yaml
from django.conf import settings
from packaging.version import InvalidVersion, Version
from ruamel.yaml import YAML as _RuamelYAML

from modules import control, systemd_mode
from modules.pyobs_config import pre_process_yaml

_logger = logging.getLogger(__name__)

_LOG_LEVEL_RE = re.compile(r'\[(DEBUG|INFO|WARNING|ERROR|CRITICAL)\]')


class LogSearchError(Exception):
    """A log search (file scan or journalctl --grep) failed outright -- distinct from a search
    that ran fine and found nothing, so callers can tell the two apart instead of both looking
    like an empty result."""

# Used only to serialize a *fresh* acl: block for _replace_local_acl_block -- ruamel's
# round-trip dumper reads more like hand-written YAML (indented block sequences, minimal
# quoting) than plain pyyaml's default output. Not used for reading/round-tripping a whole
# config file: the raw file can contain bare {include ...} lines that aren't valid
# standalone YAML (see pyobs_config.pre_process_yaml), so it's never parsed generically.
_ACL_YAML = _RuamelYAML()
_ACL_YAML.indent(mapping=2, sequence=4, offset=2)
_ACL_YAML.default_flow_style = False


def _config_dir() -> Path:
    if getattr(settings, "PYOBS_CONFIG_GIT_ENABLED", False):
        subpath = _git_subpath()
        if subpath:
            repo_dir = _git_repo_dir()
            candidate = repo_dir / subpath
            if candidate.exists():
                return candidate
    return Path(settings.PYOBS_CONFIG_DIR)


def _log_dir() -> Path:
    return Path(settings.PYOBS_LOG_DIR)


def _run_dir() -> Path:
    return Path(settings.PYOBS_RUN_DIR)


def _pyobs_exec() -> str:
    return settings.PYOBS_EXEC


def _git_enabled() -> bool:
    return getattr(settings, "PYOBS_CONFIG_GIT_ENABLED", False)


def _git_root() -> Path | None:
    """Return the explicit git root, or None if not set."""
    root = getattr(settings, "PYOBS_CONFIG_GIT_ROOT", "")
    return Path(root) if root else None


def _git_config_ok() -> tuple[bool, str]:
    """Validate that PYOBS_CONFIG_DIR resolves to a path inside the configured git root.

    Returns (success, error_message). If git is disabled the check is a no-op.
    """
    if not _git_enabled():
        return True, ""

    link_path = Path(settings.PYOBS_CONFIG_DIR)
    repo_dir = _git_repo_dir()

    # Symlink: verify it points inside the repo.
    if link_path.is_symlink():
        resolved = link_path.resolve()
        if resolved.is_relative_to(repo_dir.resolve()):
            return True, ""
        return False, (
            f"PYOBS_CONFIG_DIR ({link_path}) is a symlink pointing to "
            f"{resolved}, which is not inside PYOBS_CONFIG_GIT_ROOT ({repo_dir}). "
            "Configuration files must reside within the git repository tree."
        )

    # No symlink and path doesn't exist: pre-clone state. The clone + _ensure_symlink() will
    # create the proper symlink. Allow through so the admin can reach the "Clone" button.
    if not link_path.exists():
        return True, ""

    # Regular directory (legacy / pre-symlink setup): allow through. The existing dir
    # is where pyobs reads configs, and it works fine. Symlink migration is optional.
    return True, ""


def _git_subpath() -> str:
    return getattr(settings, "PYOBS_CONFIG_GIT_SUBPATH", "")


def _repo_name() -> str:
    """Extract the repo name from PYOBS_CONFIG_GIT_REPO.

    Strips trailing ".git" and takes the last path segment.
    Examples:
        "https://github.com/pyobs/pyobs-config.git" -> "pyobs-config"
        "git@github.com:pyobs/pyobs-config.git" -> "pyobs-config"
        "/absolute/path/to/my-config" -> "my-config"
    """
    repo = getattr(settings, "PYOBS_CONFIG_GIT_REPO", "")
    name = repo.rstrip("/")
    if name.endswith(".git"):
        name = name[:-4]
    return name.rsplit("/", 1)[-1] or name.rsplit(":", 1)[-1]


def _ensure_symlink() -> tuple[bool, str]:
    """Create (or verify) the symlink from PYOBS_CONFIG_DIR to the repo's config subpath.

    Idempotent: no-op if the symlink already exists with the correct target.
    Returns (success, message).
    """
    if not _git_enabled():
        return True, ""

    link_path = Path(settings.PYOBS_CONFIG_DIR)
    subpath = _git_subpath()
    if not subpath:
        return False, "Cannot create symlink: PYOBS_CONFIG_GIT_SUBPATH is not set"

    repo = _git_repo_dir()
    target = repo / subpath

    if not target.exists():
        return False, (
            f"Symlink target does not exist yet: {target}. "
            "Run git clone first, or create the symlink manually."
        )

    if link_path.is_symlink():
        if link_path.resolve() == target.resolve():
            return True, "Symlink already correct"
        return False, (
            f"PYOBS_CONFIG_DIR ({link_path}) is a symlink but points to "
            f"{link_path.resolve()}, expected {target}"
        )

    if link_path.exists():
        return False, (
            f"PYOBS_CONFIG_DIR exists but is not a symlink: {link_path}. "
            "Remove or rename it before cloning."
        )

    link_path.parent.mkdir(parents=True, exist_ok=True)
    link_path.symlink_to(target)
    return True, f"Created symlink {link_path} -> {target}"


def _git_repo_dir() -> Path:
    """Return the directory where .git lives.

    Priority:
    1. Explicit PYOBS_CONFIG_GIT_ROOT when set.
    2. Derived from PYOBS_CONFIG_GIT_SOURCE_DIR / _repo_name().
    3. Fallback: derives from PYOBS_CONFIG_DIR and PYOBS_CONFIG_GIT_SUBPATH.
    """
    explicit = _git_root()
    if explicit:
        return explicit
    if _git_enabled():
        source_dir = getattr(settings, "PYOBS_CONFIG_GIT_SOURCE_DIR", "")
        if source_dir:
            return Path(source_dir) / _repo_name()
    subpath = _git_subpath()
    if subpath:
        parts = Path(subpath).parts
        return Path(settings.PYOBS_CONFIG_DIR).parents[len(parts) - 1]
    return Path(settings.PYOBS_CONFIG_DIR)


def _git_run(args: list[str]) -> tuple[bool, str]:
    """Run a git command inside the repository root.

    Returns (success, output). If git is not enabled returns (True, "").
    """
    if not _git_enabled():
        return True, ""
    ok, msg = _git_config_ok()
    if not ok:
        return False, msg
    repo_dir = _git_repo_dir()
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        result = subprocess.run(
            ["git"] + args,
            cwd=repo_dir,
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
        return result.returncode == 0, result.stdout + result.stderr
    except FileNotFoundError:
        return False, "git executable not found"
    except subprocess.TimeoutExpired:
        return False, "git command timed out (60s)"


def _git_auto_stage() -> None:
    """Best-effort stage all changes after a config write. Never raises."""
    if not _git_enabled():
        return
    try:
        subprocess.run(
            ["git", "add", "-A", str(_config_dir())],
            cwd=_git_repo_dir(),
            capture_output=True,
            text=True,
            timeout=10,
        )
    except Exception:
        pass


def _log_level() -> str:
    return getattr(settings, "PYOBS_LOG_LEVEL", "info")


_PYOBSD_CONFIG_CANDIDATES = [
    os.path.expanduser(os.path.join("~", ".config", "pyobs.yaml")),
    os.path.join("/", "etc", "pyobs.yaml"),
    os.path.join("/", "opt", "pyobs", "storage", "pyobs.yaml"),
]


def _pyobsd_config() -> dict:
    """Reads pyobsd's own global config file, if one exists -- same candidate paths and
    "first one found wins" order as pyobs-core's own CLI._load_config
    (pyobs-core/pyobs/cli/_cli.py), so this reads exactly the file pyobsd itself would.
    Returns just the "pyobsd" section (PyobsDaemonCLI.CONFIG_SECTION in
    pyobs-core/pyobs/cli/pyobsd.py), {} if no candidate exists or the file doesn't have that
    section. A malformed file is treated the same as a missing one -- this is a convenience
    auto-detection, not something that should ever crash a page load.
    """
    for path in _PYOBSD_CONFIG_CANDIDATES:
        if os.path.exists(path):
            try:
                with open(path) as f:
                    cfg = yaml.safe_load(f)
            except (OSError, yaml.YAMLError):
                return {}
            return (cfg or {}).get("pyobsd") or {}
    return {}


def _systemd_mode() -> bool:
    """Whether this host runs its modules in pyobsd's systemd mode, from the same config file pyobsd reads. Then
    web-admin calls pyobsd for everything instead of managing PID files, see modules/systemd_mode.py."""
    return _pyobsd_config().get("mode") == "systemd"


def _log_backend() -> str:
    """"file" or "journald". An explicit PYOBS_LOG_BACKEND setting always wins (admin
    override); otherwise auto-detected from pyobsd's own config (_pyobsd_config): "journald"
    if its syslog key is true, "file" otherwise -- matching pyobsd's own --syslog default of
    False. Auto-detecting instead of requiring this configured a second time removes the
    risk of PYOBS_LOG_BACKEND silently drifting out of sync with what pyobsd actually starts
    modules with -- see journald-logs.md."""
    configured = getattr(settings, "PYOBS_LOG_BACKEND", None)
    if configured:
        return configured
    return "journald" if _pyobsd_config().get("syslog") else "file"


# journald PRIORITY -> pyobs log level. Not the naively-expected {2: CRITICAL, ...} --
# logging.CRITICAL and logging.FATAL are the same int (50) in Python's logging module, so
# logging_journald.JournaldLogHandler.LEVELS's dict literal silently collapses to
# LEVELS[50] == 0, not 2. Verified live against a real emitted CRITICAL record -- see
# journald-logs.md, Design, for the full trail. 2/1/5 never occur in practice.
_JOURNALD_PRIORITY_TO_LEVEL = {0: "CRITICAL", 3: "ERROR", 4: "WARNING", 6: "INFO", 7: "DEBUG"}


_is_module_name_re = re.compile(r"^[a-zA-Z0-9_-]+$")


def _is_valid_module_name(name: str) -> bool:
    return bool(_is_module_name_re.match(name))


def validate_name(name: str) -> None:
    if not _is_valid_module_name(name):
        raise ValueError(f"Invalid module name: {name!r}")


def validate_shared_name(name: str) -> None:
    if not re.match(r"^[a-zA-Z0-9_.-]+$", name):
        raise ValueError(f"Invalid shared config name: {name!r}")


def _active_name(name: str) -> str:
    """Strip a leading underscore, which marks a module as disabled.

    PID and log files are named after the "active" form of a module, so that
    toggling a module between enabled/disabled (by adding/removing the leading
    underscore on its config file) does not change its PID/log file names.
    """
    return name[1:] if name.startswith("_") else name


def list_shared_configs() -> list[str]:
    d = _config_dir()
    if not d.exists():
        return []
    return sorted(p.stem for p in d.glob("*.shared.yaml"))


def list_modules() -> list[str]:
    d = _config_dir()
    if not d.exists():
        return []
    # exclude *.shared.yaml (shared config fragments, not runnable modules)
    return sorted(p.stem for p in d.glob("*.yaml") if not p.name.endswith(".shared.yaml"))


# ── Package management ───────────────────────────────────────────────────────

def _pip_exec() -> str:
    """pip from the same environment PYOBS_EXEC runs pyobs in (e.g. PYOBS_EXEC
    "/opt/pyobs/venv/bin/pyobs" -> "/opt/pyobs/venv/bin/pip"), so installed versions and
    upgrades reflect what pyobs itself actually imports -- not whatever environment
    pyobs-web-admin happens to run in. Falls back to a bare "pip" (PATH lookup) when
    PYOBS_EXEC has no directory component (the settings.py default, "pyobs") or no sibling
    pip exists there.
    """
    d = os.path.dirname(_pyobs_exec())
    if d:
        pip_path = os.path.join(d, "pip")
        if os.path.exists(pip_path):
            return pip_path
    return "pip"


# Bare "name" or "name[extras]" (PyPI-resolved), optionally followed by a PEP 508 direct
# URL reference -- "name[extras] @ <url>" -- for a package that isn't on PyPI at all
# (e.g. a git-hosted driver: "pyobs-iagvt[gui] @ git+https://gitlab.example.org/...").
# Group 3 is the URL, used by _managed_package_specs to flag the entry as VCS-installed.
_PACKAGE_SPEC_RE = re.compile(r"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)(\[[^\]]*\])?(?:\s*@\s*(\S+))?$")


def _normalize_package_name(name: str) -> str:
    """PEP 503 normalization -- lowercase, runs of "-._" collapsed to a single "-" -- so
    "pyobs-core", "pyobs_core", and "Pyobs.Core" all compare equal, the same as pip/PyPI
    themselves treat package names as equivalent regardless of separator/casing. Used to
    match a bare name from `pip list` (list_pyobs_packages) against a name parsed out of
    settings.PYOBS_MANAGED_PACKAGES (_managed_package_specs), which an operator could have
    spelled either way.
    """
    return re.sub(r"[-_.]+", "-", name).lower()


class _ManagedSpec(NamedTuple):
    spec: str  # full entry, passed to pip as-is
    is_vcs: bool  # True for a PEP 508 direct URL reference (git+, http(s) tarball, etc.) --
    # such a package isn't published on PyPI, so it has no "latest version" to look up there.


def _managed_package_specs() -> dict[str, _ManagedSpec]:
    """Parses settings.PYOBS_MANAGED_PACKAGES (e.g. ["pyobs-core[full]", "my-custom-driver",
    "pyobs-iagvt[gui] @ git+https://gitlab.example.org/iagvt/pyobs-iagvt.git"]) into
    {normalized bare name: _ManagedSpec}. See that setting's own settings.py comment for
    what it's for; both list_pyobs_packages and update_package consult this, not just one of
    them, so a name only shows up on the Packages page if it can also actually be updated
    through it, and vice versa.

    Malformed entries are skipped rather than raising -- a typo in local_settings.py
    shouldn't be able to break the whole Packages page.
    """
    specs: dict[str, _ManagedSpec] = {}
    for entry in getattr(settings, "PYOBS_MANAGED_PACKAGES", []):
        m = _PACKAGE_SPEC_RE.match(entry.strip())
        if not m:
            continue
        specs[_normalize_package_name(m.group(1))] = _ManagedSpec(entry.strip(), is_vcs=m.group(3) is not None)
    return specs


def _install_spec_for(name: str) -> str:
    """The exact string update_package passes to `pip install --upgrade` for a managed
    package -- name itself, unless PYOBS_MANAGED_PACKAGES configures a fuller spec for it
    (e.g. "pyobs-core[full]" or a git URL), in which case that's used instead. Without this,
    a package originally installed with an extra would silently lose it on every future
    upgrade, since pip itself never records anywhere which extra (if any) an install
    originally requested -- confirmed by inspecting a real installed distribution's own
    dist-info: METADATA lists which extras a package *offers* (Provides-Extra), never which
    one was *used*. A git-installed package would fare even worse without this: falling back
    to the bare name would have pip try to resolve it against PyPI instead, which either
    fails outright (not published there) or silently installs an unrelated same-named
    package.
    """
    spec = _managed_package_specs().get(_normalize_package_name(name))
    return spec.spec if spec else name


def _is_vcs_managed(name: str) -> bool:
    """Whether `name` is a PYOBS_MANAGED_PACKAGES entry with a PEP 508 direct URL reference
    (e.g. a git+ URL) rather than a plain PyPI-resolved name -- such a package has no PyPI
    release history, so get_package_overview looks at its git remote instead (see
    _vcs_update_status) rather than reporting a spurious "unknown"/mismatched PyPI result.
    """
    spec = _managed_package_specs().get(_normalize_package_name(name))
    return spec is not None and spec.is_vcs


def _python_exec() -> str:
    """python from the same environment as _pip_exec (sibling binary in the same bin/ dir) --
    needed to introspect an installed distribution's own PEP 610 direct_url.json via
    importlib.metadata (see _vcs_direct_url_info), which no pip subcommand surfaces directly.
    """
    d = os.path.dirname(_pyobs_exec())
    if d:
        python_path = os.path.join(d, "python")
        if os.path.exists(python_path):
            return python_path
    return "python3"


def _vcs_direct_url_info(name: str) -> dict | None:
    """The PEP 610 direct_url.json pip recorded for `name` at install time, read via
    importlib.metadata run through pyobs's own environment (_python_exec) -- not this app's
    own interpreter, which may be a completely different environment. Returns None if the
    package isn't installed there, wasn't installed from git, or the metadata can't be read
    (e.g. an old pip that predates direct_url.json).
    """
    script = (
        "import importlib.metadata, sys\n"
        "try:\n"
        "    print(importlib.metadata.distribution(sys.argv[1]).read_text('direct_url.json') or '')\n"
        "except importlib.metadata.PackageNotFoundError:\n"
        "    pass\n"
    )
    try:
        result = subprocess.run(
            [_python_exec(), "-c", script, name],
            capture_output=True, text=True, timeout=15,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return None
    raw = result.stdout.strip()
    if result.returncode != 0 or not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    vcs_info = data.get("vcs_info")
    if not vcs_info or vcs_info.get("vcs") != "git" or not vcs_info.get("commit_id"):
        return None
    return {"url": data.get("url", ""), "ref": vcs_info.get("requested_revision"), "commit_id": vcs_info["commit_id"]}


def _git_remote_commit(url: str, ref: str | None) -> str | None:
    """The commit SHA `ref` (or the remote's default branch, if no ref was pinned at install
    time) currently points to on `url`, via `git ls-remote` -- doesn't require cloning the
    repo just to check whether a newer commit exists. None on any failure (unreachable remote,
    stale ref, git missing, timeout): same "never fail the whole page over one lookup" policy
    as _pypi_latest_version.
    """
    try:
        result = subprocess.run(
            ["git", "ls-remote", url, ref or "HEAD"],
            capture_output=True, text=True, timeout=10,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return None
    if result.returncode != 0 or not result.stdout.strip():
        return None
    return result.stdout.split()[0]


def _configured_vcs_ref(name: str) -> str | None:
    """The ref (branch/tag/commit) pinned in `name`'s *current* PYOBS_MANAGED_PACKAGES entry,
    e.g. "main" in ".../pyobs-iagvt.git@main" -- the ref a reinstall would actually pull from
    right now. Takes priority over the ref recorded in the already-installed direct_url.json
    (see _vcs_update_status): otherwise, an operator switching branches in config sees no
    update available until the *old* branch itself moves, since the remote lookup would still
    be checking the branch it's no longer configured to track. Returns None if the spec pins
    no ref (pip installs from the remote's default branch) or isn't VCS-managed at all.
    """
    spec = _managed_package_specs().get(_normalize_package_name(name))
    if not spec or not spec.is_vcs:
        return None
    m = _PACKAGE_SPEC_RE.match(spec.spec)
    if not m or not m.group(3):
        return None
    url_part = m.group(3)  # e.g. "git+https://host/path.git@main", "git+ssh://git@host/path.git", ...
    # A ref is a trailing "@ref" on the VCS URL itself, distinct from a "user@host" auth
    # component that can appear before the first "/" of the path (e.g. the "git@" in
    # "ssh://git@host/path.git"). Only an "@" inside the path part can be a ref delimiter --
    # checking the whole string after the scheme would misparse "ssh://git@host/repo.git"
    # (no pinned ref) as if the path itself were the ref, breaking the default-branch lookup.
    scheme_split = url_part.split("://", 1)
    if len(scheme_split) != 2:
        return None
    path = scheme_split[1].split("/", 1)[1] if "/" in scheme_split[1] else ""
    if "@" in path:
        return path.rsplit("@", 1)[1]
    return None


def _vcs_update_status(name: str) -> dict:
    """Compares the commit `name` was installed at (from direct_url.json) against its git
    remote's current commit for the ref it's *currently configured* to track (falling back to
    the ref it was actually installed from, if the config pins none). installed_commit/
    remote_commit are None (and update_available False) whenever either half of that
    comparison isn't available -- e.g. an old pip with no direct_url.json, or an unreachable
    remote -- rather than guessing.
    """
    info = _vcs_direct_url_info(name)
    if not info:
        return {"ref": None, "installed_commit": None, "remote_commit": None, "update_available": False}
    ref = _configured_vcs_ref(name) or info["ref"]
    remote_commit = _git_remote_commit(info["url"], ref)
    return {
        "ref": ref,
        "installed_commit": info["commit_id"],
        "remote_commit": remote_commit,
        "update_available": remote_commit is not None and remote_commit != info["commit_id"],
    }


def list_pyobs_packages() -> list[dict]:
    """Installed pyobs-* packages (name + version), via `pip list --format=json` rather than
    importlib.metadata -- pyobs-web-admin itself may run in a different environment than
    pyobs (see _pip_exec), so introspecting its own imports wouldn't reflect what pyobs
    actually has installed. Also includes any package -- pyobs-prefixed or not -- listed in
    settings.PYOBS_MANAGED_PACKAGES, but only if it's actually installed: this function only
    ever reports what pip reports. Managed packages that aren't installed are added by
    get_package_overview (see _missing_managed_packages) for the Packages page only.
    """
    try:
        result = subprocess.run(
            [_pip_exec(), "list", "--format=json"],
            capture_output=True, text=True, timeout=15,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return []
    if result.returncode != 0:
        return []
    try:
        installed = json.loads(result.stdout)
    except ValueError:
        return []
    managed = _managed_package_specs()
    return sorted(
        (
            {"name": p["name"], "version": p["version"]}
            for p in installed
            if p["name"].lower().startswith("pyobs") or _normalize_package_name(p["name"]) in managed
        ),
        key=lambda p: p["name"].lower(),
    )


def stale_packages(running: dict[str, str], installed: dict[str, str]) -> list[str]:
    """Sorted distribution names where `running` (get_module_versions' result for one module)
    disagrees with `installed` (from list_pyobs_packages) -- "outdated" means "upgraded but
    not restarted" (running vs. installed), not running vs. latest-PyPI, which the Packages
    page already covers.

    Iterates over `running` only, never `installed`: `running` is pyobs-core's
    loaded_pyobs_packages(), which only includes what *this module actually imported* (its
    top-level name present in sys.modules -- pyobs/utils/versions.py), while `installed` is
    the full host-wide `pip list`. A camera module loading pyobs-core+pyobs-fli has no reason
    to import pyobs-telescope or pyobs-iagvt just because they happen to be installed on the
    same host -- unioning the two would flag every such unrelated package as "outdated" and
    make Restart-outdated restart modules that aren't actually stale. A name missing from
    `installed` (a driver the process still has loaded that's since been uninstalled) still
    counts as differing via the `.get(n)` on the installed side.
    """
    return sorted(n for n in running if running[n] != installed.get(n))


_PYOBS_PACKAGES_CACHE_TTL = 15  # seconds
_pyobs_packages_cache: tuple[float, list[dict]] | None = None


def list_pyobs_packages_cached() -> list[dict]:
    """list_pyobs_packages() for the status poll: `pip list` costs 0.2 s warm and about 1 s
    with a cold file cache, which a 10 s poll per open tab should not pay on every request.
    Cached per worker process for _PYOBS_PACKAGES_CACHE_TTL, so after an upgrade the
    "outdated" flags can lag by that long (workers don't share the cache). A failed lookup
    (empty list) is not cached. Tests that need a fresh read reset `_pyobs_packages_cache`.
    """
    global _pyobs_packages_cache
    now = time.time()
    if _pyobs_packages_cache is not None and now - _pyobs_packages_cache[0] < _PYOBS_PACKAGES_CACHE_TTL:
        return _pyobs_packages_cache[1]
    packages = list_pyobs_packages()
    if packages:
        _pyobs_packages_cache = (now, packages)
    return packages


_PYOBS_CORE_VERSION_CACHE_TTL = 60  # seconds
_pyobs_core_version_cache: tuple[float, Version | None] | None = None


def pyobs_core_version() -> Version | None:
    """Installed pyobs-core version in the same environment PYOBS_EXEC runs pyobs in (see
    _pip_exec) -- the version actually producing the logs/behavior this app has to interpret,
    which can differ from host to host and drift out of step with pyobs-web-admin's own
    release. None if pyobs-core isn't listed there or its version string doesn't parse.

    Cached for _PYOBS_CORE_VERSION_CACHE_TTL: this sits on the journald log-fetch hot path
    (polled every few seconds per open browser tab), and list_pyobs_packages() shells out to
    pip each call -- far too slow to redo on every request. Tests that need a fresh read
    should reset the module-level `_pyobs_core_version_cache` global directly.
    """
    global _pyobs_core_version_cache
    now = time.time()
    if _pyobs_core_version_cache is not None and now - _pyobs_core_version_cache[0] < _PYOBS_CORE_VERSION_CACHE_TTL:
        return _pyobs_core_version_cache[1]
    version = None
    for p in list_pyobs_packages():
        if _normalize_package_name(p["name"]) == "pyobs-core":
            try:
                version = Version(p["version"])
            except InvalidVersion:
                version = None
            break
    _pyobs_core_version_cache = (now, version)
    return version


def _is_prerelease(version: str) -> bool:
    try:
        return Version(version).is_prerelease
    except InvalidVersion:
        return False


def _select_latest_version(available: list[str], installed: str) -> str | None:
    """Picks the version _pypi_latest_version reports as "latest" for an `installed`
    version, given every version string PyPI has ever published for the package. Split out
    as a pure, network-free function so this policy has unit test coverage independent of
    PyPI's actual current release history for any real package.

    Mirrors pip's own default pre-release policy for `pip install --upgrade <name>` (no
    version specifier): pre-release candidates are only considered at all if `installed` is
    itself a pre-release -- confirmed live against a real installation via `pip install
    --upgrade --dry-run --report`: for an installed "2.0.0.dev10", pip's resolver reports
    nothing to install at all (not even a "downgrade" to a newer stable "1.54.0") unless
    --pre is passed, in which case it correctly offers a newer "2.0.0.dev13". Just using
    PyPI's own info.version (its "latest stable" field) would report "1.54.0" as latest
    regardless -- wrong in two ways at once: it doesn't surface the real newer prerelease,
    and (before _is_update_available's own PEP 440 comparison) would make an install that's
    actually ahead look like it needs a downgrade. update_package's own --pre gate mirrors
    this exact is_prerelease(installed) check, so the two stay in lockstep -- otherwise the
    UI could advertise an upgrade pip would then silently decline to perform.
    """
    allow_prereleases = _is_prerelease(installed)
    versions = []
    for v in available:
        try:
            parsed = Version(v)
        except InvalidVersion:
            continue
        if parsed.is_prerelease and not allow_prereleases:
            continue
        versions.append(parsed)
    return str(max(versions)) if versions else None


def _pypi_latest_version(name: str, installed: str) -> str | None:
    """None on any failure (package not on PyPI, network error, timeout, bad data) or if no
    comparable version was found -- this only ever feeds a display column, never something
    worth failing the whole page load over. See _select_latest_version for the actual
    "what counts as latest" policy."""
    try:
        resp = requests.get(f"https://pypi.org/pypi/{name}/json", timeout=5)
        resp.raise_for_status()
        releases = resp.json().get("releases", {})
    except Exception:
        return None
    # A version with an empty file list has had every upload deleted/yanked -- nothing left
    # to actually install, so it's not a real candidate.
    available = [v for v, files in releases.items() if files]
    return _select_latest_version(available, installed)


def _is_update_available(installed: str, latest: str | None) -> bool:
    """PEP 440 version comparison, not a plain string inequality -- an installed dev/pre-
    release (e.g. "2.0.0.dev10") can sort *ahead* of PyPI's latest stable release (e.g.
    "1.54.0"), and flagging that as "update available" would invite clicking Update and
    (at best, pip itself still refuses) being confused about why nothing happened. Falls
    back to a plain inequality if either string isn't a version PEP 440 recognizes.
    """
    if latest is None:
        return False
    try:
        return Version(latest) > Version(installed)
    except InvalidVersion:
        return latest != installed


def _package_overview_entry(pkg: dict) -> dict:
    """One get_package_overview() row for an already-installed pkg ({"name", "version"}). Split
    out so the PyPI HTTP call and the git-remote lookup -- both single-package, single-round-trip
    operations -- can be dispatched identically through the same thread pool regardless of which
    kind a given package needs.
    """
    if _is_vcs_managed(pkg["name"]):
        status = _vcs_update_status(pkg["name"])
        return {
            "name": pkg["name"],
            "installed_version": status["installed_commit"][:8] if status["installed_commit"] else pkg["version"],
            "version": pkg["version"],
            "latest_version": status["remote_commit"][:8] if status["remote_commit"] else None,
            "update_available": status["update_available"],
            "vcs": True,
            "installed": True,
        }
    latest = _pypi_latest_version(pkg["name"], pkg["version"])
    return {
        "name": pkg["name"],
        "installed_version": pkg["version"],
        "latest_version": latest,
        "update_available": _is_update_available(pkg["version"], latest),
        "vcs": False,
        "installed": True,
    }


def _managed_bare_name(spec: str) -> str:
    """The package name as the operator spelled it in a PYOBS_MANAGED_PACKAGES entry, without
    extras or URL: "pyobs-core[full]" -> "pyobs-core"."""
    m = _PACKAGE_SPEC_RE.match(spec.strip())
    return m.group(1) if m else spec


def _missing_managed_packages(installed: list[dict]) -> list[tuple[str, bool]]:
    """PYOBS_MANAGED_PACKAGES entries that pip doesn't report as installed, as (name as
    spelled in the setting, is_vcs), in the order they're listed. Names are compared PEP 503-
    normalized, like list_pyobs_packages does, so "pyobs_core[full]" counts as installed when
    pip lists "pyobs-core".
    """
    present = {_normalize_package_name(p["name"]) for p in installed}
    return [
        (_managed_bare_name(spec.spec), spec.is_vcs)
        for key, spec in _managed_package_specs().items()
        if key not in present
    ]


def is_managed_package(name: str) -> bool:
    """Whether `name` is listed in PYOBS_MANAGED_PACKAGES -- the operator-configured allow-list
    that decides which not-yet-installed packages the Packages page may install."""
    return _normalize_package_name(name) in _managed_package_specs()


def _missing_overview_entry(item: tuple[str, bool]) -> dict:
    """One get_package_overview() row for a managed package that isn't installed. A package
    from a git/URL spec gets no latest version (the remote isn't queried for something that was
    never installed); a PyPI one shows PyPI's latest stable release, if the lookup works.
    """
    name, is_vcs = item
    latest = None if is_vcs else _pypi_latest_version(name, "0")
    return {
        "name": name,
        "installed_version": None,
        "latest_version": latest,
        "update_available": False,
        "vcs": is_vcs,
        "installed": False,
    }


def get_package_overview() -> list[dict]:
    """list_pyobs_packages() plus each package's latest available version, fetched in parallel
    since each lookup (a PyPI JSON round-trip, or a `git ls-remote` for a package installed via
    a PYOBS_MANAGED_PACKAGES git/URL spec -- see _is_vcs_managed) is its own network call and
    this page's whole point is showing every pyobs-* package at once.
    """
    installed = list_pyobs_packages()
    missing = _missing_managed_packages(installed)
    if not installed and not missing:
        return []
    with ThreadPoolExecutor(max_workers=min(8, len(installed) + len(missing))) as pool:
        rows = list(pool.map(_package_overview_entry, installed))
        rows += list(pool.map(_missing_overview_entry, missing))
    return rows


def build_package_version_matrix(per_host: list[tuple[str, list[dict]]]) -> dict:
    """Turns get_package_overview()-shaped per-host package lists into a package x host
    matrix for the fleet Overview page -- one row per pyobs-* package name (the union across
    every host), one cell per host in the same order as `hosts`, each either that host's
    get_package_overview() entry for the package or None if that host doesn't have it
    installed at all. Mirrors merge_acl_matrices' row["cells"]-is-a-dict-keyed-by-column
    shape turned into a positional list instead (row["cells"][c] there vs. cells[i] here) --
    Django templates can't do a dict lookup keyed by a {% for %} loop variable, only a
    literal attribute/key, so the per-host values need to already be in column order by the
    time they reach the template (see fleet_overview.html's parallel {% for host in
    package_hosts %} / {% for cell in pkg.cells %} loops).

    latest_version is taken from whichever host happened to report one -- PyPI has no notion
    of "per host", so any host's non-None reading is as good as any other's; a package only
    installed on an unreachable host reports None here, same as get_package_overview()'s own
    "latest lookup failed" case.
    """
    host_names = [name for name, _ in per_host]
    by_package: dict[str, dict[str, dict]] = {}
    for host_name, packages in per_host:
        for pkg in packages:
            if pkg.get("installed", True) is False:
                continue  # listed in PYOBS_MANAGED_PACKAGES but not installed there: absent for this matrix
            by_package.setdefault(pkg["name"], {})[host_name] = pkg

    rows = []
    for name in sorted(by_package, key=str.lower):
        entries = by_package[name]
        latest = next((e["latest_version"] for e in entries.values() if e["latest_version"] is not None), None)
        rows.append({
            "name": name,
            "latest_version": latest,
            "cells": [entries.get(host_name) for host_name in host_names],
        })
    return {"hosts": host_names, "packages": rows}


def _build_update_args(name: str, installed_version: str | None) -> list[str]:
    """Builds the `pip install --upgrade <spec>` argv for `name` in pyobs's own environment
    (_pip_exec), where <spec> is name itself unless PYOBS_MANAGED_PACKAGES configures a fuller
    spec for it (see _install_spec_for). Callers (update_package_start) must already have checked
    name against list_pyobs_packages() -- the name check here is just defense in depth, not the
    primary access control, so that this function alone can never be used to pip-install something
    arbitrary even if a caller forgot that check. Mirrors list_pyobs_packages' own "pyobs-
    prefixed, or explicitly allow-listed via PYOBS_MANAGED_PACKAGES" rule -- a name only
    reachable here if it could also have shown up on the Packages page in the first place.

    Adds --pre when installed_version is itself a pre/dev release, mirroring the exact same
    is_prerelease check _select_latest_version uses to decide what "latest" even means for
    this package -- without it, pip's own resolver leaves an already-installed pre-release
    alone entirely rather than upgrading it, even to a newer pre-release (verified live, see
    _select_latest_version's docstring), so Update would silently do nothing for exactly the
    packages this policy exists to handle. --upgrade-strategy=only-if-needed (pip's own
    default, made explicit here rather than trusted to stay that way under any local pip.conf)
    keeps --pre's effect scoped to resolving *this* package -- already-satisfied dependencies
    aren't re-examined for a newer prerelease of their own just because this install allows
    prereleases in general.

    installed_version is None for a managed package that isn't installed yet: this is then a plain
    install, without --pre and without the --force-reinstall --no-deps a git package gets for a
    refresh (--no-deps would skip the dependencies a first install needs).

    Raises ValueError if name isn't a managed package -- defense in depth, see above.
    """
    if not re.match(r"^pyobs[A-Za-z0-9_.-]*$", name, re.IGNORECASE) and _normalize_package_name(name) not in _managed_package_specs():
        raise ValueError(f"Refusing to update unmanaged package: {name!r}")
    args = [_pip_exec(), "install", "--upgrade", "--upgrade-strategy=only-if-needed", "--no-input"]
    if installed_version is not None and _is_prerelease(installed_version):
        args.append("--pre")
    if installed_version is not None and _is_vcs_managed(name):
        # For a git+ URL, pip's own upgrade check only compares against the version it computed
        # at install time and has no way to notice the remote has moved on -- it silently treats
        # "already installed" as satisfying the requirement, so Update would otherwise no-op
        # even when _vcs_update_status found a newer remote commit. --no-deps confines the
        # forced reinstall to this package alone, not a full dependency re-resolve.
        args += ["--force-reinstall", "--no-deps"]
    args.append(_install_spec_for(name))
    return args


# ── Background package updates ──────────────────────────────────────────────────
#
# A pip install can take far longer than any HTTP request should block for (compiling a package
# with no prebuilt wheel), so the actual `pip install` runs detached from the Django worker, not
# inside update_package_start's request. Job state lives entirely in files under _run_dir(), not
# in worker memory, so a status poll works regardless of which worker handles it and survives a
# web-admin restart mid-install:
#
#   pkg-update.lock  empty file, held via flock() only around the check-then-spawn section of
#                     update_package_start -- makes "is a job already running?" atomic across
#                     concurrent requests hitting different gunicorn workers, not just within one
#   pkg-update.json  metadata: {"name", "pid" (shell pid), "pid_create_time", "started_at"}
#   pkg-update.log   pip's combined stdout+stderr, written live by shell redirection
#   pkg-update.exit  the exit code, written by the spawned shell once pip finishes; its absence
#                     means "still running" (or "interrupted", see get_package_update_status)
#
# Only one job at a time, host-wide (not per-package): concurrent `pip install` invocations
# against the same venv aren't safe (races in dist-info/RECORD), so a second Update while one is
# running is refused rather than queued -- the same thing an admin doing this by hand would do.
#
# pid_create_time (psutil's Process.create_time(), recorded at spawn) guards against PID reuse:
# a bare `_is_alive(pid)` would report an unrelated process as "still running" forever if the
# host rebooted and the OS later handed the tracked pid to something else entirely. Matching the
# recorded creation time against the live process's actual one confirms it's the same process,
# not just the same number -- a wall-clock "how long has this been running" cutoff can't do that
# without guessing at how long a slow compile is allowed to take, which is exactly what this
# whole design avoids doing.

def _pkg_update_lock_flock_file() -> Path:
    return _run_dir() / "pkg-update.lock"


def _pkg_update_lock_file() -> Path:
    return _run_dir() / "pkg-update.json"


def _pkg_update_log_file() -> Path:
    return _run_dir() / "pkg-update.log"


def _pkg_update_exit_file() -> Path:
    return _run_dir() / "pkg-update.exit"


def _pkg_update_tail(max_chars: int = 4000) -> str:
    log_file = _pkg_update_log_file()
    if not log_file.exists():
        return ""
    text = log_file.read_text(errors="replace")
    return text[-max_chars:]


def _pkg_update_process_alive(pid: int, expected_create_time: float | None) -> bool:
    """Whether pid is not just alive, but the same process update_package_start spawned --
    guards against a rebooted host having reused the pid for something unrelated. Falls back to
    plain liveness if expected_create_time is missing (e.g. an older lock file from before this
    field existed).
    """
    if not _is_alive(pid):
        return False
    if expected_create_time is None:
        return True
    try:
        actual = psutil.Process(pid).create_time()
    except psutil.NoSuchProcess:
        return False
    return abs(actual - expected_create_time) < 1.0


def _read_pkg_update_lock() -> dict | None:
    try:
        return json.loads(_pkg_update_lock_file().read_text())
    except (OSError, json.JSONDecodeError):
        return None


def update_package_start(name: str, installed_version: str | None) -> tuple[bool, str]:
    """Starts `pip install --upgrade` for name detached from this request and returns
    immediately (this also installs a managed package that isn't installed yet, with
    installed_version None). See the module comment above for the on-disk job-state design.
    """
    _run_dir().mkdir(parents=True, exist_ok=True)
    flock_fd = os.open(_pkg_update_lock_flock_file(), os.O_CREAT | os.O_RDWR)
    try:
        try:
            fcntl.flock(flock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            # Another request is inside this same critical section right now (started
            # microseconds apart on a different worker) -- by the time it releases the lock it
            # will itself be the "already updating" job, so just report that rather than
            # blocking this request on the flock.
            lock = _read_pkg_update_lock() or {}
            return False, f"Already updating {lock.get('name', 'a package')}"

        lock = _read_pkg_update_lock()
        if lock:
            pid = lock.get("pid")
            if pid and not _pkg_update_exit_file().exists() and _pkg_update_process_alive(pid, lock.get("pid_create_time")):
                return False, f"Already updating {lock.get('name', 'a package')}"

        try:
            args = _build_update_args(name, installed_version)
        except ValueError as e:
            return False, str(e)

        log_file = _pkg_update_log_file()
        exit_file = _pkg_update_exit_file()
        exit_file.unlink(missing_ok=True)

        shell_cmd = f"{shlex.join(args)} > {shlex.quote(str(log_file))} 2>&1; echo $? > {shlex.quote(str(exit_file))}"
        try:
            proc = subprocess.Popen(
                ["sh", "-c", shell_cmd],
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            return False, "sh executable not found"

        try:
            pid_create_time = psutil.Process(proc.pid).create_time()
        except psutil.NoSuchProcess:
            pid_create_time = None
        _pkg_update_lock_file().write_text(
            json.dumps({"name": name, "pid": proc.pid, "pid_create_time": pid_create_time, "started_at": time.time()})
        )
        return True, f"Started updating {name}"
    finally:
        fcntl.flock(flock_fd, fcntl.LOCK_UN)
        os.close(flock_fd)


def get_package_update_status() -> dict:
    """Reports the current/last background update job. See the module comment above
    _pkg_update_lock_flock_file for the on-disk job-state design this reads.
    """
    lock = _read_pkg_update_lock()
    if lock is None:
        return {"active": False}

    name = lock.get("name")
    pid = lock.get("pid")
    exit_file = _pkg_update_exit_file()
    tail = _pkg_update_tail()

    if exit_file.exists():
        try:
            code = int(exit_file.read_text().strip())
        except (OSError, ValueError):
            code = None
        state = "success" if code == 0 else "failed"
        return {"active": False, "name": name, "state": state, "log": tail}

    if pid and _pkg_update_process_alive(pid, lock.get("pid_create_time")):
        return {"active": True, "name": name, "state": "running", "log": tail}

    # Tracked process is gone without ever writing an exit code -- either genuinely gone (host
    # rebooted, `sh` itself got killed) or its pid was reused by an unrelated process after a
    # reboot (see _pkg_update_process_alive). Reported distinctly from "failed" so the admin
    # retries instead of reading pip output that was never produced.
    return {"active": False, "name": name, "state": "interrupted", "log": tail}


# ── PID helpers ───────────────────────────────────────────────────────────────

def _pid_file(name: str) -> Path:
    return _run_dir() / f"{_active_name(name)}.pid"


def _read_pid(name: str) -> int | None:
    pf = _pid_file(name)
    if not pf.exists():
        return None
    try:
        return int(pf.read_text().strip())
    except (ValueError, OSError):
        return None


def _is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


# python-daemon creates the PID file empty and writes the PID a moment later, so an empty file
# younger than this is a start in progress, not a leftover.
_PID_FILE_GRACE_SECONDS = 10


def _clear_stale_pid(name: str) -> None:
    """Delete name's PID file if it can't belong to a live process.

    That covers a dead PID and content that isn't an integer (e.g. an empty file left by a start
    that died mid-write). pyobs silently fails to daemonize against such a file, so it has to go.
    """
    pf = _pid_file(name)
    pid = _read_pid(name)
    if pid is not None:
        if not _is_alive(pid):
            pf.unlink(missing_ok=True)
        return
    try:
        if time.time() - pf.stat().st_mtime < _PID_FILE_GRACE_SECONDS:
            return
    except OSError:
        return
    pf.unlink(missing_ok=True)


# ── Stop file ────────────────────────────────────────────────────────────────
#
# pyobs-core (since 2.29, pyobs.utils.shutdown) writes "<pid file>.stopping" on SIGTERM and removes it at the end
# of its shutdown. It holds the deadline (epoch seconds, a float) until which the module may still take, e.g. while
# a camera warms up. Keep this in sync with pyobs.utils.shutdown.STOP_FILE_SUFFIX and read_stop_deadline().

_STOP_FILE_SUFFIX = ".stopping"


def _stop_file(name: str) -> Path:
    pf = _pid_file(name)
    return pf.with_name(pf.name + _STOP_FILE_SUFFIX)


def _read_stop_deadline(name: str) -> float | None:
    try:
        return float(_stop_file(name).read_text().strip())
    except (OSError, ValueError):
        return None


# ── Control socket ──────────────────────────────────────────────────────────
#
# A running module (pyobs-core >= 2.37) answers on "<run dir>/<name>.sock". It can restart itself in the same process,
# so only its own "start_time" tells a restart apart, the PID and the process's start time don't change.

_CONTROL_TIMEOUT = 1.0


def _control_socket(name: str) -> Path:
    return _run_dir() / f"{_active_name(name)}{control.SOCKET_SUFFIX}"


def get_control_status(name: str) -> dict[str, Any] | None:
    """What a running module says about itself on its control socket. None if it can't be asked (not running, older
    pyobs-core, or no access), {"ok": False, ...} if it doesn't answer."""
    if _systemd_mode():
        return systemd_mode.get_control_status(name)
    pid = _read_pid(name)
    if pid is None or not _is_alive(pid):
        return None
    try:
        return control.request(_control_socket(name), "status", timeout=_CONTROL_TIMEOUT)
    except TimeoutError:
        return {"ok": False, "error": "no answer"}
    except (OSError, ValueError):
        return None


def get_control_statuses(names: list[str]) -> dict[str, dict[str, Any] | None]:
    """get_control_status() for several modules at once, so that modules that don't answer add up to one timeout."""
    if not names:
        return {}
    with ThreadPoolExecutor(max_workers=len(names)) as pool:
        return dict(zip(names, pool.map(get_control_status, names)))


def _get_control_state(name: str, interfaces: list[str] | None) -> dict[str, Any] | None:
    """What a running module says about its published state on its control socket. None if it can't be asked,
    {"ok": False, ...} if it doesn't answer or doesn't know the command (older pyobs-core)."""
    pid = _read_pid(name)
    if pid is None or not _is_alive(pid):
        return None
    options = {"interfaces": interfaces} if interfaces else {}
    try:
        return control.request(_control_socket(name), "state", timeout=_CONTROL_TIMEOUT, **options)
    except TimeoutError:
        return {"ok": False, "error": "no answer"}
    except (OSError, ValueError):
        return None


def get_control_states(names: list[str], interfaces: list[str] | None = None) -> dict[str, dict[str, Any] | None]:
    """The published state of several running modules at once (pyobs-core >= 2.40), by the same rules as
    get_control_statuses()."""
    if not names:
        return {}
    if _systemd_mode():
        return systemd_mode.get_control_states(names, interfaces)
    with ThreadPoolExecutor(max_workers=len(names)) as pool:
        return dict(zip(names, pool.map(lambda name: _get_control_state(name, interfaces), names)))


# an event loop that has not run for this long is worth a remark, the same as for pyobsd
_LOOP_BLOCKED_SECONDS = 3.0


def get_status_remarks(status: str, control_status: dict[str, Any] | None, restarting: bool = False) -> list[str]:
    """What is worth a remark next to the status of a running module, worded like "pyobsd status": no answer, a
    blocked event loop, or per module its state and error, or a lost connection. Nothing while it starts, restarts or
    stops, since all of that is expected then."""
    if status != "running" or restarting or not control_status:
        return []
    if not control_status.get("ok"):
        return [control_status.get("error") or "no answer"]
    blocked = control_status.get("loop_blocked") or 0.0
    if blocked > _LOOP_BLOCKED_SECONDS:
        wait = f"{int(blocked)} s" if blocked < 120 else f"{round(blocked / 60)} min"
        return [f"event loop blocked for {wait}"]
    if control_status.get("stopping"):
        return []
    modules = control_status.get("modules") or []
    remarks = []
    for module in modules:
        if module.get("state") != "ready":
            remark = f"{module.get('state')}: {module['error']}" if module.get("error") else str(module.get("state"))
        elif module.get("connected") is False:
            remark = "not connected"
        else:
            continue
        # one process can run several modules (MultiModule)
        remarks.append(f"{module.get('name')} {remark}" if len(modules) > 1 else remark)
    return remarks


def _start_time_of(control_status: dict[str, Any] | None) -> float | None:
    """Epoch seconds of the module's last start or restart, None if unknown."""
    start_time = (control_status or {}).get("start_time")
    return float(start_time) if isinstance(start_time, int | float) else None


# ── Log level and stacks ─────────────────────────────────────────────────────
#
# From the control socket, too, but via pyobsd (pyobs-core >= 2.37) in both modes: it formats the stacks, and gets
# them by a signal from a module that doesn't answer.

LOG_LEVELS = ("debug", "info", "warning", "error", "critical")

_logger_name_re = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,199}")

# pyobsd waits up to 5 s for the module; less than gunicorn's 30 s for a request
_DIAGNOSTICS_TIMEOUT = 15.0


def set_log_level(name: str, level: str, logger: str = "", minutes: float = 30) -> tuple[bool, str]:
    """Changes the log level of a running module, of all loggers or one of them, until it goes back after minutes.

    Raises:
        ValueError: If one of the values is invalid. They become arguments of pyobsd.
    """
    validate_name(name)
    if level not in LOG_LEVELS:
        raise ValueError(f"Invalid log level: {level!r}")
    if not isinstance(logger, str) or (logger and not _logger_name_re.fullmatch(logger)):
        raise ValueError(f"Invalid logger name: {logger!r}")
    if isinstance(minutes, bool) or not isinstance(minutes, int | float) or not 1 <= minutes <= 1440:
        raise ValueError("Minutes must be between 1 and 1440.")
    options = [f"--minutes={minutes:g}"]
    if logger:
        options.append(f"--logger={logger}")
    # "--", since a module name may start with "-"
    return _run_pyobsd("log-level", *options, "--", name, level)


def get_stacks(name: str) -> tuple[bool, str]:
    """Where every thread and task of a running module is: files, lines and functions, no values."""
    validate_name(name)
    return _run_pyobsd("stacks", "--", name)


def _pid_mode_pyobsd() -> list[str]:
    """pyobsd for modules in PID-file mode, with web-admin's own paths instead of those from pyobsd's config file."""
    executable = settings.PYOBSD_EXEC
    if executable == "pyobsd" and os.path.dirname(_pyobs_exec()):
        # not set, so the one that belongs to PYOBS_EXEC
        sibling = os.path.join(os.path.dirname(_pyobs_exec()), "pyobsd")
        if os.path.exists(sibling):
            executable = sibling
    paths = ["-c", str(_config_dir()), "-r", str(_run_dir()), "-l", str(_log_dir())]
    return [executable, "--mode", "pid", *paths, "--chuid="]


def _run_pyobsd(command: str, *args: str) -> tuple[bool, str]:
    try:
        if _systemd_mode():
            result = systemd_mode.run(command, *args, timeout=_DIAGNOSTICS_TIMEOUT)
        else:
            cmd = [*_pid_mode_pyobsd(), command, *args]
            result = subprocess.run(
                cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=_DIAGNOSTICS_TIMEOUT
            )
    except systemd_mode.PyobsdError as e:
        return False, str(e)
    except FileNotFoundError:
        return False, "pyobsd executable not found, see PYOBSD_EXEC"
    except subprocess.TimeoutExpired:
        return False, f"pyobsd {command} did not return within {_DIAGNOSTICS_TIMEOUT:.0f} s"
    if result.returncode == 0:
        return True, result.stdout.strip()
    if result.returncode == 2 and "invalid choice" in result.stderr:
        return False, "This needs pyobsd from pyobs-core 2.37 or newer."
    return False, (result.stdout + result.stderr).strip()


# ── Config drift ──────────────────────────────────────────────────────────────
#
# Modules load their YAML config once at startup and never hot-reload it, so there's no way to
# ask a running process "does your config still match what's on disk" directly -- unlike package
# versions, it never logs anything to compare against (see get_module_versions). Instead,
# start_module() hashes the config file as it launches and stores that hash next to the PID file;
# config_stale() compares it against the file's current hash lazily, at poll time, mirroring how
# stale_packages() compares running-vs-installed without ever hooking the write side. This means
# no write path (save_config, save_shared_config, git_pull, git_reset, ...) needs to know about
# this feature at all -- a module goes stale on the next poll regardless of which of those touched
# its config, including via a shared {include} fragment none of them named directly.

def _config_hash_file(name: str) -> Path:
    return _run_dir() / f"{_active_name(name)}.config.sha256"


def _hash_config(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def config_stale(name: str, control_status: dict[str, Any] | None = None) -> bool | None:
    """Whether name's on-disk config has changed since the running module last started or restarted.

    None means unknown, not "fresh" -- either the module was never snapshotted (started before
    this feature shipped, or its run dir was cleared) or its config file is currently missing.
    In systemd mode, by the config file's mtime instead (see systemd_mode.config_stale).
    """
    if _systemd_mode():
        return systemd_mode.config_stale(name, _config_dir() / f"{name}.yaml")
    snap_file = _config_hash_file(name)
    if not snap_file.exists():
        return None
    config_file = _config_dir() / f"{name}.yaml"
    if not config_file.exists():
        return None
    try:
        snapshot = snap_file.read_text().strip()
        start_time = _start_time_of(control_status)
        if start_time is not None and start_time > snap_file.stat().st_mtime:
            # the module started again since the snapshot, e.g. by a restart of its own or by pyobsd
            if config_file.stat().st_mtime > start_time:
                return True
            # unchanged since then, so this is the snapshot of that start, and a later touch doesn't count
            snapshot = _hash_config(config_file)
            snap_file.write_text(snapshot)
    except OSError:
        return None
    return snapshot != _hash_config(config_file)


# ── Public API ────────────────────────────────────────────────────────────────

def get_module_status(name: str) -> str:
    """Returns 'running', 'stopping' (got SIGTERM and is still shutting down, see _stop_file), or 'stopped'. In
    systemd mode also 'starting', 'failed' and 'unknown' (pyobsd failed), see systemd_mode.get_module_status."""
    validate_name(name)
    if _systemd_mode():
        return systemd_mode.get_module_status(name)
    pid = _read_pid(name)
    if pid is not None and _is_alive(pid):
        return "stopping" if _stop_file(name).exists() else "running"
    _clear_stale_pid(name)
    _stop_file(name).unlink(missing_ok=True)
    return "stopped"


def get_stop_deadline(name: str) -> float | None:
    """Epoch seconds until which a stopping module may still take to shut down, or None if unknown."""
    if _systemd_mode():
        return systemd_mode.get_stop_deadline(name)
    return _read_stop_deadline(name)


def get_module_info(name: str) -> dict[str, Any]:
    """Fields only the systemd mode has (mode, restarts, auto_restart, error), {} in PID-file mode."""
    if _systemd_mode():
        return systemd_mode.get_module_info(name)
    return {}


def start_module(name: str, _restart_job: bool = False) -> tuple[bool, str]:
    validate_name(name)
    if not _restart_job:
        _restart_error_file(name).unlink(missing_ok=True)
    if _systemd_mode():
        return systemd_mode.start_module(name)

    status = get_module_status(name)
    if status == "running":
        return False, f"{name} is already running"
    if status == "stopping":
        return False, f"{name} is still shutting down"
    if not _restart_job and restart_in_progress(name):
        return False, f"{name} is being restarted"

    _clear_stale_pid(name)

    config_file = _config_dir() / f"{name}.yaml"
    if not config_file.exists():
        return False, f"Config file not found: {config_file}"

    pid_file = _pid_file(name)

    _run_dir().mkdir(parents=True, exist_ok=True)

    args = [_pyobs_exec(), "--pid-file", str(pid_file), "--log-level", _log_level()]
    if _log_backend() == "journald":
        args.append("--syslog")
    else:
        log_file = _log_dir() / f"{_active_name(name)}.log"
        _log_dir().mkdir(parents=True, exist_ok=True)
        args += ["--log-file", str(log_file)]
    args.append(str(config_file))

    try:
        # pyobs daemonizes itself (python-daemon double-fork) when --pid-file is given.
        # The immediate child exits quickly; subprocess.run returns with code 0.
        # stdin from /dev/null: python-daemon doesn't detach if stdin is a socket (it takes that for inetd), and
        # then this call runs into the timeout, which kills the module
        result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
    except subprocess.TimeoutExpired:
        return False, "Timed out waiting for module to start"
    except FileNotFoundError:
        return False, f"pyobs executable not found: {_pyobs_exec()!r}"

    if result.returncode != 0:
        return False, (result.stdout + result.stderr).strip()

    # Daemon writes PID file asynchronously — wait up to 3 s for it
    for _ in range(15):
        pid = _read_pid(name)
        if pid and _is_alive(pid):
            _config_hash_file(name).write_text(_hash_config(config_file))
            return True, f"Started {name} (PID {pid})"
        time.sleep(0.2)

    return False, "Module launched but PID not confirmed — check logs"


# how long a module has to answer a command on its control socket
_COMMAND_TIMEOUT = 5.0


def _request_stop(name: str, pid: int) -> tuple[bool, str]:
    """Asks a module to stop, on its control socket if it has one: that also ends one whose event loop is blocked,
    which ignores SIGTERM."""
    try:
        if control.request(_control_socket(name), "stop", timeout=_COMMAND_TIMEOUT).get("ok"):
            return True, f"Stopping {name}"
    except (OSError, ValueError):
        pass
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError as e:
        return False, str(e)
    return True, f"Stopping {name}"


def stop_module(name: str) -> tuple[bool, str]:
    """Asks the module to stop and returns right away. The module shuts down on its own, which can take long (e.g. a
    cooled camera warming up), and shows as "stopping" until it is gone. Since pyobs-core 2.29, a module whose
    shutdown hangs ends itself after its deadline. kill_module() is for when that can't wait."""
    validate_name(name)
    if _systemd_mode():
        return systemd_mode.stop_module(name)

    pid = _read_pid(name)
    if pid is None or not _is_alive(pid):
        _pid_file(name).unlink(missing_ok=True)
        return False, f"{name} is not running"

    # a second SIGTERM would kill a module with an older pyobs-core in the middle of its shutdown
    if _stop_file(name).exists():
        return True, f"{name} is already shutting down"

    return _request_stop(name, pid)


# how long kill_module() waits for a killed module to be gone
_KILL_WAIT_SECONDS = 5.0


def kill_module(name: str) -> tuple[bool, str]:
    """Sends SIGKILL right away, also to a module that is shutting down. Cuts a camera's warm-up."""
    validate_name(name)
    if _systemd_mode():
        return systemd_mode.kill_module(name)

    pid = _read_pid(name)
    if pid is None or not _is_alive(pid):
        _remove_run_files(name)
        return False, f"{name} is not running"

    try:
        os.kill(pid, signal.SIGKILL)
    except OSError as e:
        return False, str(e)

    # SIGKILL can't end a process stuck in the kernel (e.g. in a USB driver call) until that call returns.
    # Keep the PID file of such a process, so that it doesn't show as stopped and can't be started twice.
    deadline = time.time() + _KILL_WAIT_SECONDS
    while _is_alive(pid):
        if time.time() >= deadline:
            return False, f"{name} (PID {pid}) is still alive after SIGKILL, probably stuck in a driver call"
        time.sleep(0.1)
    _remove_run_files(name)
    return True, f"Killed {name}"


def _remove_run_files(name: str) -> None:
    _pid_file(name).unlink(missing_ok=True)
    _stop_file(name).unlink(missing_ok=True)


_process_cache: dict[str, psutil.Process] = {}


def get_module_stats(name: str, control_status: dict[str, Any] | None = None) -> dict | None:
    if _systemd_mode():
        return systemd_mode.get_module_stats(name)
    pid = _read_pid(name)
    if pid is None or not _is_alive(pid):
        _process_cache.pop(name, None)
        return None
    try:
        proc = _process_cache.get(name)
        if proc is None or proc.pid != pid:
            proc = psutil.Process(pid)
            _process_cache[name] = proc
        cpu = proc.cpu_percent(interval=None)
        mem = proc.memory_info().rss / 1024 / 1024
        uptime = int(time.time() - (_start_time_of(control_status) or proc.create_time()))
        return {"pid": pid, "cpu_percent": round(cpu, 1), "memory_mb": round(mem, 1), "uptime_seconds": uptime}
    except psutil.NoSuchProcess:
        _process_cache.pop(name, None)
        return None


_LOADED_PACKAGES_PREFIX = "Loaded pyobs packages: "


def _parse_loaded_packages_line(line: str) -> dict[str, str]:
    """Parses the `{dist}={version}, ...` remainder of a "Loaded pyobs packages: ..." line
    (pyobs-core's `loaded_pyobs_packages()`, logged at module startup). Versions are
    semver/dev strings with no `,` or `=`, and distribution names are `pyobs-*` with no `=`
    either, so a plain split on ", " then "=" is safe."""
    idx = line.find(_LOADED_PACKAGES_PREFIX)
    if idx == -1:
        return {}
    rest = line[idx + len(_LOADED_PACKAGES_PREFIX):].strip()
    if not rest:
        return {}
    versions = {}
    for pair in rest.split(", "):
        dist, sep, version = pair.partition("=")
        if dist and sep and version:
            versions[dist] = version
    return versions


def _get_module_versions_file(name: str) -> dict[str, str] | None:
    """`tac <logfile> | grep -m1 <prefix>` (no shell, piped subprocesses) -- tac reads from
    the end so the newest occurrence is found without scanning the whole (potentially large,
    rotated) log file."""
    log_file = _log_dir() / f"{_active_name(name)}.log"
    if not log_file.exists():
        return None
    tac = subprocess.Popen(["tac", str(log_file)], stdout=subprocess.PIPE)
    grep = subprocess.Popen(
        ["grep", "-m1", "-F", _LOADED_PACKAGES_PREFIX], stdin=tac.stdout, stdout=subprocess.PIPE, text=True
    )
    assert tac.stdout is not None
    tac.stdout.close()
    stdout, _ = grep.communicate()
    tac.wait()
    line = stdout.strip()
    if not line:
        return None
    return _parse_loaded_packages_line(line) or None


def _get_module_versions_journald(name: str, since_create_time: float) -> dict[str, str] | None:
    """Same substring parse as the file backend, applied to the newest matching journal
    entry's MESSAGE. Bound to `--since @<create_time>` (the module's own psutil
    create_time(), already used by get_module_stats) -- otherwise --grep scans the entire
    retained journal, and for a long-running module the version line is old."""
    since = datetime.fromtimestamp(since_create_time, tz=UTC)
    entries = _journalctl_json([
        "SYSLOG_IDENTIFIER=pyobs", f"PYOBS_MODULE={_journald_module_tag(name)}",
        "--since", f"{since:%Y-%m-%d %H:%M:%S} UTC", "--grep", _LOADED_PACKAGES_PREFIX,
    ])
    if not entries:
        return None
    versions = _parse_loaded_packages_line(entries[-1].get("MESSAGE", ""))
    return versions or None


# per module: (PID, start time from the control socket or None), versions
_module_versions_cache: dict[str, tuple[tuple[int, float | None], dict[str, str]]] = {}


def get_module_versions(name: str, control_status: dict[str, Any] | None = None) -> dict[str, str] | None:
    """{distribution: version} as the module reports them on its control socket, else from the newest "Loaded pyobs
    packages:" line in `name`'s log. None if the module isn't running, or neither has them (yet).

    Cached by PID and start time: the version set is fixed until the next start or restart, so a status poll must not
    re-shell-out to tac/journalctl every time. A stopped module clears its entry.
    """
    create_time: float | None = None
    if _systemd_mode():
        running = systemd_mode.running_pid_and_start(name)
        pid, create_time = running if running else (None, None)
    else:
        pid = _read_pid(name)
        if pid is not None and not _is_alive(pid):
            pid = None
    if pid is None:
        _module_versions_cache.pop(name, None)
        return None
    start_time = _start_time_of(control_status)
    key = (pid, start_time)
    cached = _module_versions_cache.get(name)
    if cached is not None:
        # a module that doesn't answer doesn't tell its start time, so go by the PID alone
        unanswered = control_status is not None and start_time is None
        if cached[0] == key or (unanswered and cached[0][0] == pid):
            return cached[1]
    if start_time is not None:
        # never from the log: until a restarted module has logged its packages, the last line there is the old one
        packages = (control_status or {}).get("packages")
        if not packages:
            return None
        _module_versions_cache[name] = (key, packages)
        return packages
    if _log_backend() == "journald":
        if create_time is None:
            try:
                create_time = psutil.Process(pid).create_time()
            except psutil.NoSuchProcess:
                _module_versions_cache.pop(name, None)
                return None
        versions = _get_module_versions_journald(name, create_time)
    else:
        versions = _get_module_versions_file(name)
    if versions is None:
        return None
    _module_versions_cache[name] = (key, versions)
    return versions


def deactivate_module(name: str) -> tuple[bool, str]:
    validate_name(name)
    if name.startswith("_"):
        return False, f"{name} is already deactivated"
    config = _config_dir() / f"{name}.yaml"
    if not config.exists():
        return False, f"Config not found: {config}"
    # check before stopping, else a failed rename leaves the module stopped but still active
    if not os.access(_config_dir(), os.W_OK):
        return False, f"Cannot deactivate {name}: no write access to {_config_dir()}"
    # in systemd mode, also one that is starting or waiting for an automatic restart
    if get_module_status(name) in ("running", "starting", "failed"):
        stop_module(name)
    try:
        config.rename(_config_dir() / f"_{name}.yaml")
    except OSError as e:
        return False, f"Cannot deactivate {name}: {e}"
    return True, f"Deactivated {name}"


def activate_module(name: str) -> tuple[bool, str]:
    validate_name(name)
    if not name.startswith("_"):
        return False, f"{name} is already active"
    config = _config_dir() / f"{name}.yaml"
    if not config.exists():
        return False, f"Config not found: {config}"
    new_name = name[1:]
    new_config = _config_dir() / f"{new_name}.yaml"
    if new_config.exists():
        return False, f"Config already exists: {new_config}"
    try:
        config.rename(new_config)
    except OSError as e:
        return False, f"Cannot activate {new_name}: {e}"
    return True, f"Activated {new_name}"


def restart_module(name: str, warmup: bool = False) -> tuple[bool, str]:
    """Restarts a module. A stopped one is just started. For a running one, a detached job does it (manage.py
    restart_module, see run_restart()), since that can take long, and this returns right away. If the job fails, e.g.
    because the module refuses to restart, get_restart_error() has the reason.

    A module with a control socket restarts itself in the same process, and cooled cameras that support it stay cold,
    unless warmup is set."""
    validate_name(name)
    _run_dir().mkdir(parents=True, exist_ok=True)
    # the check for a running job and writing the lock must happen in one step, else two requests at the same time
    # both start a job
    flock_fd = os.open(_restart_flock_file(name), os.O_CREAT | os.O_RDWR)
    try:
        try:
            fcntl.flock(flock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False, f"{name} is already being restarted"
        return _restart_module_locked(name, warmup)
    finally:
        os.close(flock_fd)  # also releases the flock


def _restart_module_locked(name: str, warmup: bool) -> tuple[bool, str]:
    if restart_in_progress(name) or (get_control_status(name) or {}).get("restarting"):
        return False, f"{name} is already being restarted"
    status = get_module_status(name)
    if status == "unknown":  # systemd mode, pyobsd fails
        return False, get_module_info(name).get("error", f"Status of {name} is unknown")
    if status == "stopped":
        return start_module(name)

    _restart_error_file(name).unlink(missing_ok=True)
    args = [sys.executable, str(settings.BASE_DIR / "manage.py"), "restart_module", name]
    if warmup:
        args.append("--warmup")
    log_file = _restart_log_file(name)
    try:
        with open(log_file, "w") as log:
            proc = subprocess.Popen(
                args,
                cwd=settings.BASE_DIR,
                start_new_session=True,  # survives this request, and a restart of web-admin (KillMode=process)
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
    except OSError as e:
        return False, f"Could not start restart job: {e}"
    try:
        create_time = psutil.Process(proc.pid).create_time()
    except psutil.NoSuchProcess:
        create_time = None
    _restart_lock_file(name).write_text(json.dumps({"pid": proc.pid, "pid_create_time": create_time}))
    return True, f"Restarting {name}"


def restart_in_progress(name: str) -> bool:
    """Whether a restart job for name is still running."""
    try:
        lock = json.loads(_restart_lock_file(name).read_text())
    except (OSError, ValueError):
        return False
    pid = lock.get("pid")
    if pid and _pkg_update_process_alive(pid, lock.get("pid_create_time")) and not _is_zombie(pid):
        return True
    _restart_lock_file(name).unlink(missing_ok=True)
    return False


def _is_zombie(pid: int) -> bool:
    """The restart job is a child of the gunicorn worker that started it, so once it exits it stays a zombie
    (still "alive" for os.kill(pid, 0)) until that worker happens to reap it."""
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


# how long run_restart() waits for a module that asked for no extra time, before it sends SIGKILL; the same as
# pyobsd's default stop_timeout
_RESTART_STOP_TIMEOUT = 30.0


# how long a module may take to answer "restart": it first checks in a new process that it would start again. The
# same as pyobsd's
_RESTART_REPLY_TIMEOUT = 70.0


def run_restart(name: str, warmup: bool = False) -> tuple[bool, str]:
    """The restart job itself, run detached by restart_module(). Keeps the reason if it fails, see
    get_restart_error()."""
    try:
        validate_name(name)
        if _systemd_mode():
            ok, msg = systemd_mode.restart_module(name, warmup)
        else:
            ok, msg = _run_restart_pid_mode(name, warmup)
        if not ok:
            _run_dir().mkdir(parents=True, exist_ok=True)
            _restart_error_file(name).write_text(msg)
        return ok, msg
    finally:
        _restart_lock_file(name).unlink(missing_ok=True)


def _run_restart_pid_mode(name: str, warmup: bool) -> tuple[bool, str]:
    """Lets the module restart itself. If it can't, stops it, waits until it is gone and starts it again: waits for
    the deadline from the stop file (at least _RESTART_STOP_TIMEOUT) and sends SIGKILL after that, for modules with a
    pyobs-core that doesn't end itself."""
    pid = _read_pid(name)
    if pid is not None and _is_alive(pid):
        if (result := _restart_by_socket(name, pid, warmup)) is not None:
            return result
        if not _stop_file(name).exists():
            ok, msg = _request_stop(name, pid)
            if not ok:
                return False, msg
        default_deadline = time.time() + _RESTART_STOP_TIMEOUT
        # keep the last deadline seen, the module removes its stop file a moment before it exits
        requested: float | None = None
        while _is_alive(pid):
            requested = _read_stop_deadline(name) or requested
            if time.time() >= max(default_deadline, requested or 0.0):
                ok, msg = kill_module(name)
                if not ok:
                    return False, msg
                break
            time.sleep(0.5)
        _remove_run_files(name)
    return start_module(name, _restart_job=True)


def _restart_by_socket(name: str, pid: int, warmup: bool) -> tuple[bool, str] | None:
    """Asks a running module to restart itself. None if it needs a stop and start instead, like with "pyobsd restart":
    it has no control socket or doesn't answer, is already stopping, or was started with another config file (e.g.
    since it was deactivated)."""
    status = get_control_status(name)
    if not status or not status.get("ok") or status.get("stopping") or "start_time" not in status:
        return None
    if not _started_with_config(pid, name):
        return None
    try:
        reply = control.request(_control_socket(name), "restart", timeout=_RESTART_REPLY_TIMEOUT, warmup=warmup)
    except (OSError, ValueError):
        return None
    if reply.get("ok"):
        return True, f"Restarting {name}"
    return False, f"{name} refused to restart and goes on running: {reply.get('error')}"


def _started_with_config(pid: int, name: str) -> bool:
    try:
        return any(os.path.basename(arg) == f"{name}.yaml" for arg in psutil.Process(pid).cmdline())
    except psutil.Error:
        return False


def get_restart_error(name: str, control_status: dict[str, Any] | None = None) -> str | None:
    """Why the last restart failed, None if it didn't or the module has started since."""
    error_file = _restart_error_file(name)
    try:
        written = error_file.stat().st_mtime
        error = error_file.read_text()
    except OSError:
        return None
    start_time = _start_time_of(control_status)
    return None if start_time is not None and start_time > written else error


def _restart_error_file(name: str) -> Path:
    return _run_dir() / f"{_active_name(name)}.restart.error"


def _restart_lock_file(name: str) -> Path:
    return _run_dir() / f"{_active_name(name)}.restart.json"


def _restart_flock_file(name: str) -> Path:
    return _run_dir() / f"{_active_name(name)}.restart.flock"


def _restart_log_file(name: str) -> Path:
    return _run_dir() / f"{_active_name(name)}.restart.log"


# ── journald log backend ─────────────────────────────────────────────────────
#
# pyobs-core 2.0.0.dev41 (commit f3b20627, "log _test.yaml configs as test") started
# stripping leading underscores off the config filename stem before stamping PYOBS_MODULE, so
# a deactivated module started manually for testing (`_startup.yaml`) is tagged "startup" in
# the journal, not "_startup" -- the same normalization the file backend's log filename
# already applies via _active_name(). Older pyobs-core still tags the raw name, underscore
# and all. _journald_module_tag() picks whichever this host's actually-installed pyobs-core
# does, via pyobs_core_version() -- each host's journal only ever holds entries from its own
# local pyobs-core install (see api_all_logs' hub delegation: a remote host's logs are always
# fetched by *that host's own* instance, never read out of its journal directly), so there's
# no cross-host version mixing to worry about within a single journalctl call. See
# journald-logs.md, Current state.
_PYOBS_CORE_STRIPS_MODULE_UNDERSCORE = Version("2.0.0.dev41")


def _journald_module_tag(name: str) -> str:
    version = pyobs_core_version()
    # Unknown version (pip lookup failed, pyobs-core not found, ...): assume current
    # pyobs-core behavior rather than the pre-f3b20627 one, since that's what any fresh
    # install has -- an operator on a genuinely old pyobs-core should have a resolvable
    # version already, at which point this falls back correctly.
    if version is None or version >= _PYOBS_CORE_STRIPS_MODULE_UNDERSCORE:
        return _active_name(name)
    return name


def _journalctl_json(args: list[str], check: bool = False) -> list[dict]:
    """check=True raises LogSearchError on a genuine failure (a denied/malformed --grep, say)
    instead of silently returning whatever partial/empty output came back -- opt-in because the
    existing callers (module-version detection, log stats) already tolerate a quiet empty
    result and shouldn't start raising through call sites that never expected it.

    Verified live on this box: `journalctl --grep <pattern>` with zero matches exits 1 with
    *empty* stderr -- that is the ordinary "no matches" outcome a search must still report as
    an empty list, not an error. A real failure (bad argument, malformed timestamp, etc.) also
    exits non-zero but always writes something to stderr. So the failure signal is "non-zero
    exit AND non-empty stderr", not exit code alone -- checking returncode alone (an earlier
    version of this function did, before this was caught by live-testing rather than the mocked
    unit tests, which default returncode/stderr to values that never exercised this distinction)
    would have raised LogSearchError on every ordinary non-matching search."""
    result = subprocess.run(["journalctl", *args, "-o", "json", "--no-pager"], capture_output=True, text=True)
    if check and result.returncode != 0 and result.stderr.strip():
        raise LogSearchError(result.stderr.strip())
    entries = []
    for raw in result.stdout.splitlines():
        try:
            entries.append(json.loads(raw))
        except ValueError:
            continue
    return entries


_JOURNAL_ROOTS = (Path("/var/log/journal"), Path("/run/log/journal"))
_MACHINE_ID_FILE = Path("/etc/machine-id")
# A file may have got its last line a bit after its modification time.
_JOURNAL_MTIME_MARGIN = timedelta(minutes=10)
# How far back the journal files are read for the newest lines, before all of them are.
_JOURNAL_WINDOWS = (timedelta(days=1), timedelta(days=7))


def _journal_files_since(since: datetime) -> list[str]:
    """journalctl's --file for every journal file written to since then. [] if that is all of them or can't be told:
    then journalctl has to find them itself.

    journalctl looks into every file of the journal, also with --since. On a hard disk, with 3.6 GB of journal that
    aren't in memory, that took more than 40 s (MONET North, 2027-01-01), and 0.6 s with only the newest files. By time
    and not by name: the lines of a module are in the files of the account it runs as (user-1000@...), systemd's in
    system@...
    """
    oldest = (since - _JOURNAL_MTIME_MARGIN).timestamp()
    files: list[str] = []
    skipped = False
    try:
        machine_id = _MACHINE_ID_FILE.read_text().strip()
        if not machine_id:
            return []
        for root in _JOURNAL_ROOTS:
            directory = root / machine_id
            if not directory.is_dir():
                continue
            for entry in os.scandir(directory):
                # "~": not closed properly, e.g. after a power failure
                if not entry.name.endswith((".journal", ".journal~")):
                    continue
                # without "@": being written to
                if "@" in entry.name and entry.stat().st_mtime < oldest:
                    skipped = True
                elif os.access(entry.path, os.R_OK):
                    files.append(f"--file={entry.path}")
    except OSError:
        # e.g. no access, or a file was removed just now
        return []
    return sorted(files) if skipped else []


def _read_journal(args: list[str], lines: int | None = None, since: datetime | None = None, upper: datetime | None = None, check: bool = False) -> list[dict]:
    """_journalctl_json, but from as few journal files as possible, see _journal_files_since. Same result.

    `since`: what `args` has as --since. Else `lines`, what `args` has as -n, for the newest ones (before `upper`): these
    are looked for in the newest files first. Without both, everything is read, e.g. for a search.
    """
    # _get_logs_journald etc. write these as UTC, whatever they are
    since, upper = (t.replace(tzinfo=UTC) if t is not None and t.tzinfo is None else t for t in (since, upper))

    def read(files: list[str]) -> list[dict] | None:
        try:
            return _journalctl_json([*files, *args], check=True)
        except LogSearchError:
            # e.g. a file was removed since. If it is something else, reading all files says so.
            return None

    if since is not None:
        if files := _journal_files_since(since):
            entries = read(files)
            if entries is not None:
                return entries
    elif lines is not None:
        for window in _JOURNAL_WINDOWS:
            start = (upper or datetime.now(UTC)) - window
            files = _journal_files_since(start)
            if not files:
                break
            entries = read(files)
            if entries is None:
                break
            if len(entries) < lines:
                continue
            # Enough lines, but where little is logged they can go back further than `start`, as a file covers weeks then. The
            # files left out may have newer ones than these, but none that matter if last written to before the oldest.
            oldest = datetime.fromtimestamp(min(int(e["__REALTIME_TIMESTAMP"]) for e in entries) / 1_000_000, tz=UTC)
            needed = _journal_files_since(oldest)
            if oldest >= start or needed == files:
                return entries
            if needed:
                entries = read(needed)
                if entries is not None:
                    return entries
            break
    return _journalctl_json(args, check=check)


def _journal_text(value: Any) -> Any:
    """Normalizes a journald JSON field value to text where the field is conceptually text.

    `journalctl -o json` serializes any field containing a non-printable byte -- in practice a
    newline, which every logged exception's traceback has -- as an array of byte values instead
    of a string (systemd's Journal JSON Format). Everything downstream assumes text, so a
    single such entry used to crash the whole fetch: `'list' object has no attribute
    'startswith'` on mastermind's recurring archive-failure traceback (2026-09-19). Byte arrays
    are decoded; every other value is passed through untouched, so int/float `ARGUMENTS_N`
    entries keep the type %-formatting needs.
    """
    if isinstance(value, list):
        return bytes(value).decode("utf-8", "replace")
    return value


def _journal_entry_to_line(entry: dict) -> str:
    # tz=timezone.utc: the reconstructed line's timestamp has no zone marker (matching the
    # file backend's shape), so it must actually *be* UTC regardless of the host OS's local
    # timezone -- the frontend (templates/modules/detail.html, all_logs.html: parseLogTime)
    # assumes exactly that when it parses these lines back out.
    ts = datetime.fromtimestamp(int(entry["__REALTIME_TIMESTAMP"]) / 1_000_000, tz=UTC)
    level = _JOURNALD_PRIORITY_TO_LEVEL.get(int(entry.get("PRIORITY", 6)), "INFO")
    # systemd mode: what the unit has besides pyobs's own lines has no PYOBS_MODULE -- systemd's lines about it
    # (UNIT, e.g. "Main process exited", with systemd's own CODE_FILE) and stderr (_SYSTEMD_UNIT, e.g. a traceback
    # before logging is set up, without CODE_FILE)
    module = entry.get("PYOBS_MODULE") or _module_of_unit(entry.get("UNIT") or entry.get("_SYSTEMD_UNIT") or "")
    # CODE_FILE is logging_journald's record.pathname (a full path), but pyobs's own journal
    # formatter builds MESSAGE's "<module> <file>:<line> " prefix from %(filename)s (just the
    # basename) -- basename() here so the two actually match. Caught live: without this, a
    # real module's log lines doubled up the file:line info instead of stripping it.
    code_file = os.path.basename(entry.get("CODE_FILE", "?"))
    code_line = entry.get("CODE_LINE", "?")
    message = _journal_text(entry.get("MESSAGE"))
    if message is None:
        # Seen live (2026-09-07): a %-style log call whose argument was itself None
        # (`log.error("... %s", e)` with e somehow None) arrived with a JSON-null MESSAGE --
        # crashed this function outright before this fix. MESSAGE_RAW/ARGUMENTS_N are still
        # sent alongside it, so reconstruct from those instead of dropping/crashing.
        raw = _journal_text(entry.get("MESSAGE_RAW"))
        if raw is None:
            message = "<no message>"
        else:
            args = []
            i = 0
            while f"ARGUMENTS_{i}" in entry:
                args.append(_journal_text(entry[f"ARGUMENTS_{i}"]))
                i += 1
            try:
                message = raw % tuple(args) if args else raw
            except Exception:
                message = raw
    if "CODE_FILE" not in entry and "PYOBS_MODULE" not in entry:
        return f"{ts:%Y-%m-%d %H:%M:%S} [{level}] ({module}) {message}"
    prefix = f"{module} {code_file}:{code_line} "
    if message.startswith(prefix):
        message = message[len(prefix):]
    return f"{ts:%Y-%m-%d %H:%M:%S} [{level}] ({module}) {code_file}:{code_line} {message}"


def _module_of_unit(unit: str) -> str:
    """"camera" for "pyobs@camera.service", "" for anything else."""
    if unit.startswith("pyobs@") and unit.endswith(".service"):
        return unit[len("pyobs@"):-len(".service")]
    return ""


def _journal_match(names: list[str]) -> list[str]:
    """journalctl matches for the log lines of these modules. In systemd mode by unit (`-u pyobs@<name>.service`,
    one per module, never a glob: journalctl resolves a glob against every unit name in the journal, which took
    79 s on a 4 GB journal), which also has stderr, systemd's own lines about the unit and the lines filed
    under the comm name. Otherwise by pyobs's own fields."""
    if _systemd_mode():
        units: list[str] = []
        for name in names:
            unit = f"pyobs@{_active_name(name)}.service"
            if unit not in units:
                units.append(unit)
        return [arg for unit in units for arg in ("-u", unit)]
    return ["SYSLOG_IDENTIFIER=pyobs", *[f"PYOBS_MODULE={_journald_module_tag(n)}" for n in names]]


def _get_logs_journald(
    name: str, lines: int, before: datetime | None = None, since: datetime | None = None, until: datetime | None = None, filter_str: str = ""
) -> list[str]:
    args = _journal_match([name])
    if since is not None:
        args += ["--since", f"{since:%Y-%m-%d %H:%M:%S} UTC"]
    upper = _until_bound(before, until)
    if upper is not None:
        args += ["--until", f"{upper:%Y-%m-%d %H:%M:%S} UTC"]
    if filter_str:
        # re.escape keeps this a literal substring match (today's `filter_str.lower() in
        # line.lower()` semantics), not a user-supplied regex; --case-sensitive=false matches
        # the ".lower()" half. "-n" with a --grep filter implies --reverse (see man journalctl),
        # so this already scans backward through the *whole* bounded journal and stops once
        # `lines` matches are found -- full-history search comes for free, no separate code path.
        args += ["--grep", re.escape(filter_str), "--case-sensitive=false"]
    args += ["-n", str(lines)]
    entries = _read_journal(args, None if filter_str else lines, since, upper, check=True)
    return [_journal_entry_to_line(e) for e in entries]


def _get_log_stats_journald(name: str, since: datetime | None = None) -> dict:
    counts = {"DEBUG": 0, "INFO": 0, "WARNING": 0, "ERROR": 0, "CRITICAL": 0}
    # since (e.g. a per-module "last acknowledged" instant from the dashboard) narrows the
    # window when it's more recent than the standard 24h rollup, but never widens it beyond
    # 24h -- an ack from days ago shouldn't suddenly pull that whole history back in.
    if since is not None:
        cutoff = max(since, datetime.now(UTC) - timedelta(hours=24))
        since_arg = f"{cutoff:%Y-%m-%d %H:%M:%S} UTC"
    else:
        cutoff = datetime.now(UTC) - timedelta(hours=24)
        since_arg = "-24h"
    entries = _read_journal([*_journal_match([name]), "--since", since_arg], since=cutoff)
    for entry in entries:
        level = _JOURNALD_PRIORITY_TO_LEVEL.get(int(entry.get("PRIORITY", -1)))
        if level:
            counts[level] += 1
    return counts


def _log_identities(name: str) -> list[str]:
    """Every identity `name`'s log lines may be filed under, for the current backend.

    pyobs-core stamps PYOBS_MODULE two different ways (pyobs/application.py's stem-mismatch
    guard; module.py's execute() and background_task.py's BackgroundTask): ordinary logging
    uses the config file stem, but logging inside execute()/BackgroundTask uses the module's
    own comm-derived name -- for an XMPP comm, the comm.user itself. When those differ,
    querying only the config stem silently misses every execute()/BackgroundTask line
    (issue #59), so the log-fetch paths query the comm identity too and merge the results.
    The file backend names log files after the config stem only, so the comm identity
    usually resolves to a nonexistent file (read back as []); the merge still runs for
    uniformity. Returns [primary identity] alone when the comm user is absent, equals the
    primary identity, or isn't a plain module name (unqueryable via journalctl's
    PYOBS_MODULE match).
    """
    journald = _log_backend() == "journald"
    primary = _journald_module_tag(name) if journald else _active_name(name)
    # matching by unit (systemd mode, see _journal_match) already has the lines filed under the comm name
    if journald and _systemd_mode():
        return [primary]
    comm_user = get_comm_user(name)
    if comm_user is None or comm_user == primary or not _is_valid_module_name(comm_user):
        return [primary]
    return [primary, comm_user]


def get_logs(name: str, lines: int = 300, filter_str: str = "", before: datetime | None = None, since: datetime | None = None, until: datetime | None = None) -> list[str]:
    validate_name(name)
    identities = _log_identities(name)
    if _log_backend() == "journald":
        line_lists = [_get_logs_journald(i, lines, before, since, until, filter_str) for i in identities]
    elif filter_str:
        line_lists = [_search_logs_file(i, lines, filter_str, since, before, until) for i in identities]
    else:
        line_lists = [_get_logs_file(i, lines, since, before, until) for i in identities]
    # A module whose comm user differs from its config name logs under both identities (see
    # _log_identities) -- merge the two tails into one timestamp-ordered stream, trimmed to
    # the overall last `lines`, the same per-module approximation the fleet-wide merge uses.
    return line_lists[0] if len(line_lists) == 1 else merge_log_lines(line_lists, lines)


_TS_RE = re.compile(r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})')


def _file_line_ts(line: str) -> datetime | None:
    """The naive-UTC timestamp of a file-backend log line's leading `YYYY-MM-DD HH:MM:SS`
    prefix, or None if it doesn't parse. Matches get_log_stats' own nested _line_ts; lifted
    here so the file-backend read path can share it."""
    m = _TS_RE.match(line)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _naive_utc(dt: datetime) -> datetime:
    """File-backend timestamps are naive and assumed UTC (see _journal_entry_to_line); convert
    an aware datetime to that same naive-UTC form before comparing against them."""
    return dt.astimezone(UTC).replace(tzinfo=None)


def _until_bound(before: datetime | None, until: datetime | None) -> datetime | None:
    """The window's effective upper bound: the tighter of the page-back cursor (`before`,
    the oldest currently-loaded line) and the time-range end date (`until`). journald takes
    a single --until and the file backend a single `before` cutoff, so the two upper-bound
    sources collapse into one -- `before` never exceeds `until` (the cursor only moves
    backward from the newest loaded line, which is itself within the window)."""
    if before is None:
        return until
    if until is None:
        return before
    return min(before, until)


def _file_offset_of_last_line_before(f, file_size: int, cutoff: datetime) -> int:
    """Binary search: the byte offset within `f` (already open in 'rb') of the last line whose
    timestamp is < `cutoff` (naive UTC), or 0 if the first line already satisfies it. Mirrors
    get_log_stats' own byte-offset search, just parameterized over the cutoff so the file
    read path can reuse it for a `since` boundary."""
    lo, hi = 0, file_size
    while lo < hi - 1:
        mid = (lo + hi) // 2
        f.seek(mid)
        f.readline()  # skip a partial line at the seek point
        line = f.readline().decode("utf-8", errors="replace")
        ts = _file_line_ts(line)
        if ts is not None and ts < cutoff:
            lo = mid
        else:
            hi = mid
    return lo


def _get_logs_file(name: str, lines: int, since: datetime | None, before: datetime | None, until: datetime | None = None) -> list[str]:
    """File-backend read of `name`'s flat log, bounded by [since, until] (both inclusive,
    `until` capped further by the page-back cursor `before`) and trimmed to the last `lines`
    lines -- the same "tail within a window" semantics the journald backend gets from
    `journalctl -n <lines> --since ... --until ...`.

    The common tail/auto-refresh case (`before is None`) stays a plain `tail -n` so the
    every-few-seconds refresh never re-reads a whole day of history: timestamps are monotonic,
    so `tail -n lines` either lies entirely inside [since, until] (when the window holds >=
    lines lines) or already includes the whole window plus some older lines, which the
    since/until filters then collapse to exactly the window. The `before` case (a scroll-to-top
    page-back) reads forward from the first line >= since and stops at the first line >
    before, keeping only the last `lines`. Without a `since` the file backend still can't page
    back -- `tail -n` has no seek/offset concept to page further back with, and reading from
    offset 0 on every scroll would re-read the whole file -- so that returns [] as before (see
    journald-logs.md)."""
    log_file = _log_dir() / f"{_active_name(name)}.log"
    if not log_file.exists():
        return []
    if before is not None and since is None:
        return []
    since_naive = _naive_utc(since) if since is not None else None
    until_naive = _naive_utc(until) if until is not None else None

    if before is None:
        result = subprocess.run(["tail", "-n", str(lines), str(log_file)], capture_output=True, text=True)
        tail_lines = result.stdout.splitlines()
        if since_naive is None and until_naive is None:
            return tail_lines
        return [
            line for line in tail_lines
            if (t := _file_line_ts(line)) is None
            or ((since_naive is None or t >= since_naive) and (until_naive is None or t <= until_naive))
        ]

    # A page-back cursor and an end date are both upper bounds; the earlier one caps the window.
    before_naive = min(_naive_utc(before), until_naive) if until_naive is not None else _naive_utc(before)
    with open(log_file, "rb") as f:
        f.seek(0, 2)
        file_size = f.tell()
        if file_size == 0:
            return []
        start = 0
        if since_naive is not None:
            start = _file_offset_of_last_line_before(f, file_size, since_naive)
            f.seek(start)
            if start > 0:
                f.readline()  # skip the (possibly partial) last line < since
        buf = deque(maxlen=lines)
        for raw in f:
            line = raw.decode("utf-8", errors="replace").rstrip("\n")
            t = _file_line_ts(line)
            if since_naive is not None and t is not None and t < since_naive:
                continue
            if t is not None and t > before_naive:
                break
            buf.append(line)
        return list(buf)


def _search_logs_file(
    name: str, lines: int, filter_str: str, since: datetime | None, before: datetime | None, until: datetime | None = None
) -> list[str]:
    """Streamed substring search over `name`'s whole flat log (or from `since`'s byte offset, if
    given), the file-backend counterpart of journald's `--grep`. Same case-insensitive
    `filter_str.lower() in line.lower()` semantics as the old post-hoc filter this replaces --
    just applied while scanning the file instead of after truncating to a `tail -n` window, so a
    match beyond the newest `lines` lines is actually found. Returns at most the last `lines`
    matches; unlike `_get_logs_file`, a `before` without `since` does not early-return [] here --
    a search has no cheap `tail -n` fast path to protect, so it always scans from `since`'s
    offset (or byte 0) forward regardless of whether `before` is also set.
    """
    log_file = _log_dir() / f"{_active_name(name)}.log"
    if not log_file.exists():
        return []
    since_naive = _naive_utc(since) if since is not None else None
    upper = _until_bound(before, until)
    upper_naive = _naive_utc(upper) if upper is not None else None

    with open(log_file, "rb") as f:
        start = 0
        if since_naive is not None:
            f.seek(0, 2)
            file_size = f.tell()
            if file_size == 0:
                return []
            start = _file_offset_of_last_line_before(f, file_size, since_naive)
        f.seek(start)
        if start > 0:
            f.readline()  # skip the (possibly partial) line at the seek point
        buf: deque[str] = deque(maxlen=lines)
        for raw in f:
            line = raw.decode("utf-8", errors="replace").rstrip("\n")
            t = _file_line_ts(line)
            if since_naive is not None and t is not None and t < since_naive:
                continue
            if upper_naive is not None and t is not None and t > upper_naive:
                break
            if filter_str.lower() in line.lower():
                buf.append(line)
        return list(buf)


def _get_all_logs_journald(
    names: list[str] | None, lines: int, before: datetime | None = None, since: datetime | None = None, until: datetime | None = None, filter_str: str = ""
) -> list[str]:
    # names is None means "no PYOBS_MODULE restriction at all" -- broader than "every
    # currently configured module," since it also surfaces entries from a module whose
    # config has since been removed/renamed. names == [] means the caller explicitly
    # deselected every module, which must yield nothing, not fall back to unrestricted.
    if names is not None and not names:
        return []
    if _systemd_mode():
        if names is None:
            # "all" by unit needs the units: every module pyobsd lists (configs and running units). Not the
            # glob, see _journal_match. A unit whose config is gone and that doesn't run isn't in it then.
            try:
                names = list(systemd_mode.status_all())
            except systemd_mode.PyobsdError:
                names = list_modules()
            if not names:
                return []
        args = _journal_match(names)
    else:
        # Repeating a field name is journalctl's own OR syntax -- combined with the
        # SYSLOG_IDENTIFIER term via implicit AND, this matches any of the given modules.
        args = _journal_match(names) if names else ["SYSLOG_IDENTIFIER=pyobs"]
    if since is not None:
        args += ["--since", f"{since:%Y-%m-%d %H:%M:%S} UTC"]
    upper = _until_bound(before, until)
    if upper is not None:
        args += ["--until", f"{upper:%Y-%m-%d %H:%M:%S} UTC"]
    if filter_str:
        # See _get_logs_journald for why this already searches full history.
        args += ["--grep", re.escape(filter_str), "--case-sensitive=false"]
    args += ["-n", str(lines)]
    entries = _read_journal(args, None if filter_str else lines, since, upper, check=True)
    return [_journal_entry_to_line(e) for e in entries]


def merge_log_lines(line_lists: list[list[str]], lines: int) -> list[str]:
    """Merges several already-formatted, already-oldest-first-ordered log line lists into one
    list ordered by each line's own leading timestamp, trimmed to the overall last `lines`.

    Used both for the file backend's per-module tail merge (_get_all_logs_file) and, in
    views.py, for combining each hub host's own already-merged fleet-wide result into one
    cross-host view -- same "no shared time index, so merge-and-trim after the fact" shape
    either way, just one level up in the second case.
    """
    entries: list[tuple[datetime, int, int, str]] = []
    for list_index, line_list in enumerate(line_lists):
        for order, line in enumerate(line_list):
            m = _TS_RE.match(line)
            ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S") if m else datetime.min
            entries.append((ts, list_index, order, line))
    entries.sort(key=lambda e: (e[0], e[1], e[2]))
    return [line for _, _, _, line in entries[-lines:]]


def _get_all_logs_file(
    names: list[str], lines: int, since: datetime | None, before: datetime | None, until: datetime | None = None, filter_str: str = ""
) -> list[str]:
    # Each module's own file has no cross-module time index, so the merge reads the windowed
    # tail from every file independently, then sorts the union by each line's own leading
    # timestamp and trims to the overall last `lines` -- an approximation (a module with
    # much higher log volume could in principle push another's tail out of the merged
    # window) rather than a true global tail, but matches this app's existing "good enough,
    # not a from-scratch index" tolerance for the file backend (see get_log_stats' binary
    # search comment).
    line_lists = []
    for name in names:
        if filter_str:
            line_lists.append(_search_logs_file(name, lines, filter_str, since, before, until))
        else:
            line_lists.append(_get_logs_file(name, lines, since, before, until))
    return merge_log_lines(line_lists, lines)


def get_all_logs(
    names: list[str] | None = None, lines: int = 300, filter_str: str = "", before: datetime | None = None, since: datetime | None = None, until: datetime | None = None
) -> list[str]:
    if names is not None:
        for name in names:
            validate_name(name)
    if names is not None and names:
        # Expand each selected module to every identity its log lines may be filed under
        # (config stem + comm user, see _log_identities), deduped so two modules sharing one
        # comm user (a documented real case) add that identity once, not once per module --
        # harmless for journalctl's OR either way, but prevents the file backend from reading
        # the same comm log twice into the merge.
        expanded: list[str] = []
        for name in names:
            for ident in _log_identities(name):
                if ident not in expanded:
                    expanded.append(ident)
        names = expanded
    if _log_backend() == "journald":
        return _get_all_logs_journald(names, lines, before, since, until, filter_str)
    return _get_all_logs_file(names if names is not None else list_modules(), lines, since, before, until, filter_str)


def _get_log_stats_file(name: str, since: datetime | None = None) -> dict:
    """File-backend log stats for a single log identity: per-level counts within a 24h
    window, narrowed (never widened) by a per-module `since` ack instant, via a binary
    search for the window's start byte so a day of history isn't re-read from byte 0 on
    every dashboard poll. get_log_stats sums this across all of a module's identities."""
    counts = {"DEBUG": 0, "INFO": 0, "WARNING": 0, "ERROR": 0, "CRITICAL": 0}
    log_file = _log_dir() / f"{_active_name(name)}.log"
    if not log_file.exists():
        return counts

    cutoff = datetime.now() - timedelta(hours=24)
    if since is not None:
        # File-backend timestamps are naive and assumed UTC (see _journal_entry_to_line);
        # convert the aware `since` the same way before comparing, and only narrow the
        # window, never widen it beyond the standard 24h rollup.
        since_naive = since.astimezone(UTC).replace(tzinfo=None)
        cutoff = max(cutoff, since_naive)

    def _line_ts(line: str) -> datetime | None:
        m = _TS_RE.match(line)
        if not m:
            return None
        try:
            return datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None

    with open(log_file, "rb") as f:
        f.seek(0, 2)
        file_size = f.tell()
        if file_size == 0:
            return counts

        # Binary search for the byte offset of the first line within the 24 h window.
        lo, hi = 0, file_size
        while lo < hi - 1:
            mid = (lo + hi) // 2
            f.seek(mid)
            f.readline()  # skip partial line at seek point
            line = f.readline().decode("utf-8", errors="replace")
            ts = _line_ts(line)
            if ts is not None and ts < cutoff:
                lo = mid
            else:
                hi = mid

        # Read from the found offset and count matching lines.
        f.seek(lo)
        if lo > 0:
            f.readline()  # skip partial line
        for raw in f:
            line = raw.decode("utf-8", errors="replace")
            ts = _line_ts(line)
            if ts is not None and ts < cutoff:
                continue
            m = _LOG_LEVEL_RE.search(line)
            if m:
                counts[m.group(1)] += 1

    return counts


def get_log_stats(name: str, since: datetime | None = None) -> dict:
    validate_name(name)
    identities = _log_identities(name)
    if _log_backend() == "journald":
        counts = _get_log_stats_journald(identities[0], since)
        for extra in identities[1:]:
            for level, n in _get_log_stats_journald(extra, since).items():
                counts[level] += n
        return counts
    counts = {"DEBUG": 0, "INFO": 0, "WARNING": 0, "ERROR": 0, "CRITICAL": 0}
    for ident in identities:
        for level, n in _get_log_stats_file(ident, since).items():
            counts[level] += n
    return counts


def get_shared_config(name: str) -> str | None:
    validate_shared_name(name)
    f = _config_dir() / f"{name}.yaml"
    return f.read_text() if f.exists() else None


def save_shared_config(name: str, content: str) -> None:
    validate_shared_name(name)
    f = _config_dir() / f"{name}.yaml"
    if not f.exists():
        raise FileNotFoundError(f"Shared config not found: {f}")
    f.write_text(content)
    _git_auto_stage()


def get_config(name: str) -> str | None:
    validate_name(name)
    config_file = _config_dir() / f"{name}.yaml"
    if not config_file.exists():
        return None
    return config_file.read_text()


def save_config(name: str, content: str) -> None:
    validate_name(name)
    config_file = _config_dir() / f"{name}.yaml"
    if not config_file.exists():
        raise FileNotFoundError(f"Config file not found: {config_file}")
    config_file.write_text(content)
    _git_auto_stage()


_NEW_MODULE_TEMPLATE = (
    "# class: pyobs.modules.<package>.<ClassName> -- see other modules' configs, or\n"
    "# pyobs-core's own docs, for the class path\n"
    "class: \n"
)


def create_module(name: str) -> None:
    """Creates a brand-new module config with minimal starter YAML -- unlike save_config,
    which refuses to write a file that doesn't exist yet, this is the one path that's
    allowed to. Refuses if a config with this name already exists, same as it would if
    someone tried to hand-create a file that's already there."""
    validate_name(name)
    config_file = _config_dir() / f"{name}.yaml"
    if config_file.exists():
        raise FileExistsError(f"Module {name!r} already exists")
    _config_dir().mkdir(parents=True, exist_ok=True)
    config_file.write_text(_NEW_MODULE_TEMPLATE)
    _git_auto_stage()


# ── Git-backed config ───────────────────────────────────────────────────────────


def git_repo_exists() -> bool:
    """Check whether a Git working tree exists at the configured repository root."""
    if not _git_enabled():
        return False
    return (_git_repo_dir() / ".git").is_dir()


def git_clone() -> tuple[bool, str]:
    """Clone the configured repository, set up sparse checkout, and create config symlink.

    The clone target is the repository root (`_git_repo_dir()`), never
    `PYOBS_CONFIG_DIR`. Refuses to clone if that directory already
    contains a Git working tree or non-empty contents.

    After a successful clone, creates a symlink from `PYOBS_CONFIG_DIR` to
    `<repo_dir>/<subpath>` so pyobs can read configs via its standard path.

    Returns (success, message).
    """
    repo_dir = _git_repo_dir()
    repo = settings.PYOBS_CONFIG_GIT_REPO
    branch = getattr(settings, "PYOBS_CONFIG_GIT_BRANCH", "main")
    subpath = _git_subpath()

    if not repo:
        return False, "PYOBS_CONFIG_GIT_REPO is not set"
    if git_repo_exists():
        return False, "Repository already exists"
    if repo_dir.exists() and any(repo_dir.iterdir()):
        return False, "Repository root is not empty"

    ok, msg = _git_config_ok()
    if not ok:
        return False, msg

    try:
        repo_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return False, f"Cannot create repository directory {repo_dir}: {e}"
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"

    try:
        result = subprocess.run(
            ["git", "clone", "--branch", branch, repo, str(repo_dir)],
            cwd=str(repo_dir.parent),
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
        )
    except FileNotFoundError:
        return False, "git executable not found"
    except subprocess.TimeoutExpired:
        return False, "git clone timed out (120s)"

    if result.returncode != 0:
        return False, (result.stdout + result.stderr).strip()

    if subpath:
        sp = subprocess.run(
            ["git", "sparse-checkout", "init", "--cone"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )
        if sp.returncode != 0:
            import shutil
            shutil.rmtree(repo_dir, ignore_errors=True)
            return False, sp.stderr.strip()

        ss = subprocess.run(
            ["git", "sparse-checkout", "set", subpath],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )
        if ss.returncode != 0:
            shutil.rmtree(repo_dir, ignore_errors=True)
            return False, ss.stderr.strip()

    # Create symlink from PYOBS_CONFIG_DIR -> repo_dir/subpath
    ok, msg = _ensure_symlink()
    if not ok:
        import shutil
        shutil.rmtree(repo_dir, ignore_errors=True)
        return False, f"Failed to create config symlink: {msg}"

    return True, "Repository cloned successfully"


def git_fetch() -> tuple[bool, str]:
    """Fetch remote updates without modifying the working tree.

    Uses --force on tags: these are deployment checkouts that never create their own tags, so a
    local tag diverging from origin (e.g. a re-cut release) should always lose to origin rather
    than blocking the whole fetch with a "would clobber existing tag" rejection.
    """
    return _git_run(["fetch", "--tags", "--force"])


def git_status() -> dict:
    """Get repository status.

    Includes repo_exists (git_repo_exists()) so a proxied call (see api_git_status) carries
    the *target* host's repo presence along with its status in one round trip -- git_config_page
    needs both and, when the active host is remote, has no other way to reach that host's
    git_repo_exists() short of a second proxied endpoint.
    """
    status: dict[str, object] = {
        "repo_exists": git_repo_exists(),
        "branch": "",
        "remote": "origin",
        "ahead": 0,
        "behind": 0,
        "clean": True,
        "dirty": False,
        "modified_files": [],
        "new_files": [],
        "deleted_files": [],
        "last_commit": "",
        "last_commit_time": "",
    }

    success, branch = _git_run(["rev-parse", "--abbrev-ref", "HEAD"])
    if success and branch:
        status["branch"] = branch.strip()
        local = branch.strip()
        remote_ref = f"origin/{local}"
        # "A..B" counts commits reachable from B but not A -- ahead is local's own unpushed
        # commits (in local, not in remote_ref), behind is what the remote has that local
        # doesn't (in remote_ref, not in local).
        success, ahead = _git_run(["rev-list", "--count", f"{remote_ref}..{local}"])
        success, behind = _git_run(["rev-list", "--count", f"{local}..{remote_ref}"])
        try:
            status["ahead"] = int(ahead.strip())
        except (ValueError, AttributeError):
            pass
        try:
            status["behind"] = int(behind.strip())
        except (ValueError, AttributeError):
            pass

    success, hash_out = _git_run(["rev-parse", "--short", "HEAD"])
    if success and hash_out:
        status["last_commit"] = hash_out.strip()

    success, time_out = _git_run(["log", "-1", "--format=%ci"])
    if success and time_out:
        status["last_commit_time"] = time_out.strip()

    success, porcelain = _git_run(["status", "--porcelain=v2", "--branch"])
    if success and porcelain:
        modified_files: list[str] = []
        new_files: list[str] = []
        deleted_files: list[str] = []
        subpath = _git_subpath()
        for line in porcelain.splitlines():
            if not line.strip() or line.startswith("#") or line.startswith("##"):
                continue
            parts = line.split()
            if len(parts) < 3:
                continue
            x, y = parts[1], parts[2]
            raw_path = parts[-1].strip('"').strip("'")
            if not raw_path:
                continue
            # Strip the git subpath prefix so paths are relative to _config_dir()
            filepath = raw_path
            if subpath and subpath != "/":
                sep = os.sep
                prefix = subpath + sep
                if filepath == subpath or filepath.startswith(prefix):
                    filepath = filepath[len(subpath):].lstrip(sep)
            if not filepath:
                continue
            # y ? = untracked → "new"
            if y == "?":
                new_files.append(filepath)
            # x has D = deleted from git tracking → "deleted"
            elif x.startswith("D"):
                deleted_files.append(filepath)
            # x has A or R = newly added/renamed to git tracking → "new"
            elif x.startswith(("A", "R")):
                new_files.append(filepath)
            # everything else = modified
            elif x != " ":
                modified_files.append(filepath)
        status["modified_files"] = modified_files
        status["new_files"] = new_files
        status["deleted_files"] = deleted_files
        status["dirty"] = bool(modified_files or new_files or deleted_files)
        status["clean"] = not status["dirty"]

    return status


def git_stage_all() -> tuple[bool, str]:
    """Stage all changes."""
    return _git_run(["add", "-A", str(_config_dir())])


def git_commit(message: str) -> tuple[bool, str]:
    """Commit all staged changes.

    Passes an explicit author identity via -c rather than relying on a global `git config
    user.name/user.email` already being set for whichever system user runs pyobs-web-admin --
    without it, git refuses the commit outright with "Author identity unknown" (this is
    exactly what PYOBS_CONFIG_GIT_AUTHOR_NAME/EMAIL exist to avoid), and -c only overrides it
    for this one invocation rather than mutating the repo's/user's actual git config.
    """
    if not message:
        message = "Auto-commit config changes before pull"
    author_name = getattr(settings, "PYOBS_CONFIG_GIT_AUTHOR_NAME", "pyobs-web-admin")
    author_email = getattr(settings, "PYOBS_CONFIG_GIT_AUTHOR_EMAIL", "pyobs-web-admin@localhost")
    return _git_run([
        "-c", f"user.name={author_name}",
        "-c", f"user.email={author_email}",
        "commit", "-m", message, "--allow-empty",
    ])


def git_pull() -> tuple[bool, str]:
    """Pull from origin.

    Passes -c pull.rebase=false explicitly rather than relying on the managed repo's/system's
    git config already setting a reconcile strategy -- without it, git refuses divergent
    branches outright ("Need to specify how to reconcile divergent branches"). A merge from
    diverged branches also creates a merge commit, so the author identity is passed the same
    way git_commit() does -- without it, git refuses with "empty ident name" on a system where
    no global git identity is configured (e.g. the service user on iagvtsrv).

    Auto-stashes uncommitted changes around the pull (seen live on astro159): git refuses to
    merge over ANY uncommitted change to a file the incoming commits also touch, even when the
    two edits are in non-overlapping regions of that file ("local changes ... would be
    overwritten by merge") -- unlike the CONFLICT case below, that happens before a merge is
    even attempted, so there's nothing to abort and no way to retry without first getting the
    working tree clean. Stashing first (a clean tree just stashes nothing -- "No local changes
    to save") and popping back after lets a normal 3-way merge reconcile non-overlapping edits
    automatically, same as it would for two independently committed changes.
    """
    if not _git_enabled():
        return True, ""

    author_name = getattr(settings, "PYOBS_CONFIG_GIT_AUTHOR_NAME", "pyobs-web-admin")
    author_email = getattr(settings, "PYOBS_CONFIG_GIT_AUTHOR_EMAIL", "pyobs-web-admin@localhost")

    stash_ok, stash_msg = _git_run(["stash", "push", "-u", "-m", "pyobs-web-admin: auto-stash before pull"])
    if not stash_ok:
        return False, f"Failed to stash local changes before pull: {stash_msg}"
    stashed = "No local changes to save" not in stash_msg

    ok, msg = _git_run([
        "-c", f"user.name={author_name}",
        "-c", f"user.email={author_email}",
        "-c", "pull.rebase=false",
        "pull",
    ])
    if not ok and "CONFLICT" in msg:
        # web-admin has no conflict-resolution UI, so a failed merge would otherwise leave the
        # repo stuck mid-merge with unmerged paths, breaking every later git operation (status,
        # commit, push) until someone resolves it by hand. Abort back to the last clean state
        # and tell the admin the conflict needs resolving on the host directly.
        _git_run(["merge", "--abort"])
        msg += "\n\nMerge aborted; repository restored to its previous state. Resolve the conflict manually via SSH on the host, then retry the pull."
        if stashed:
            msg += " Your uncommitted changes were stashed before this attempt (not lost); recover them via SSH with `git stash list` / `git stash pop` once the conflict above is resolved."
        return False, msg
    if not ok:
        if stashed:
            msg += "\n\nYour uncommitted changes were stashed before this attempt (not lost); recover them via SSH with `git stash pop`."
        return False, msg

    if stashed:
        pop_ok, pop_msg = _git_run(["stash", "pop"])
        if not pop_ok:
            # git leaves the stash entry in place when popping conflicts, so nothing is lost --
            # same "resolve manually, nothing lost" story as the CONFLICT branch above.
            return False, (
                f"Pull succeeded, but re-applying your uncommitted local changes failed: {pop_msg}\n\n"
                "Your changes are safe in the stash (not lost); resolve manually via SSH with "
                "`git stash list` / `git stash pop`."
            )

    return ok, msg


def git_push() -> tuple[bool, str]:
    """Push current branch to origin."""
    return _git_run(["push"])


def git_init_if_needed() -> tuple[bool, str]:
    """Lazy init: clone if the repository doesn't exist yet."""
    if not git_repo_exists():
        return git_clone()
    return True, "Repository already exists"


def git_reset() -> tuple[bool, str]:
    """Discard all uncommitted changes (reset working tree to HEAD)."""
    return _git_run(["reset", "--hard", "HEAD"])


# ── ACL resolution ────────────────────────────────────────────────────────────

_TOP_LEVEL_KEY_RE = re.compile(r"^(\S+):(.*)$")
_INCLUDE_RE = re.compile(r"{include (\S+)(?: (\S+))?}")


def _shared_name(filename: str) -> str:
    """Turns an {include ...}'d filename (e.g. "acl.shared.yaml") into the name
    list_shared_configs()/get_shared_config() use (e.g. "acl.shared")."""
    return filename[: -len(".yaml")] if filename.endswith(".yaml") else filename


def _block_source_file(raw: str, key: str) -> str | None:
    """Given a module's raw (unprocessed) config text, determines whether its `<key>:` key's
    value is defined directly in the module's own file or pulled in from a shared fragment
    via {include}. Returns the shared fragment's name (as used by list_shared_configs()),
    or None if the block (if any) is defined locally. Generalized from what used to be
    acl:-only (`_acl_source_file`) so `get_resolved_comm` can reuse the exact same
    detection for `comm:` -- see ejabberd-user-management.md's config write-back, which needs
    the same "is this locally editable or does it live in a shared fragment" answer for
    comm.password that get_resolved_acl already gives for acl:.

    Only recognizes the two patterns pyobs-web-admin's own editor can produce (see
    acl-matrix.md, "Editing from the matrix"): a bare top-level `{include x.shared.yaml}`
    whose target's own top-level content defines `<key>:`, or a `<key>:` key whose entire
    value is a single `{include x.shared.yaml}`. A more deeply nested include structure
    (e.g. an include reaching into a dotted sub-key of a larger fragment) falls back to
    being reported as "own file" -- a conservative default: such a rule just isn't routed
    to a shared-fragment edit yet, and is edited in the module's own file instead.
    """
    lines = raw.splitlines()
    key_block: list[str] | None = None
    bare_includes: list[str] = []

    i = 0
    while i < len(lines):
        line = lines[i]
        if line and not line[0].isspace():
            m = _TOP_LEVEL_KEY_RE.match(line)
            if m and m.group(1) == key:
                block = [line]
                i += 1
                while i < len(lines) and (lines[i] == "" or lines[i][0].isspace()):
                    block.append(lines[i])
                    i += 1
                key_block = block
                continue
            inc = _INCLUDE_RE.fullmatch(line.strip())
            if inc:
                bare_includes.append(inc.group(1))
        i += 1

    if key_block is not None:
        inline_value = key_block[0].split(":", 1)[1].strip()
        body = "\n".join(key_block[1:]).strip() or inline_value
        inc = _INCLUDE_RE.fullmatch(body)
        return _shared_name(inc.group(1)) if inc else None

    for filename in bare_includes:
        included = _config_dir() / filename
        if included.exists() and re.search(rf"(?m)^{key}:", included.read_text()):
            return _shared_name(filename)
    return None


def get_resolved_acl(name: str) -> tuple[dict | None, str | None]:
    """Returns (acl_block, source) for a module's *effective* acl: config, resolving any
    {include} the same way pyobs-core does.

    acl_block is the raw "acl:" dict (with "allow"/"deny"/"mode" keys) or None if the
    module has no acl: key at all (fully open access). source is None if the block is
    defined directly in the module's own config file, or the shared fragment's name (as
    used by list_shared_configs()/get_shared_config()) if pulled in via {include}.
    """
    validate_name(name)
    config_file = _config_dir() / f"{name}.yaml"
    if not config_file.exists():
        return None, None
    try:
        resolved = yaml.safe_load(pre_process_yaml(str(config_file))) or {}
    except (OSError, yaml.YAMLError):
        return None, None
    acl = resolved.get("acl")
    if acl is None:
        return None, None
    return acl, _block_source_file(config_file.read_text(), "acl")


def get_module_class(name: str) -> str | None:
    """Returns a module's configured top-level `class:` (fully-qualified class name),
    resolved the same way get_resolved_acl resolves acl: -- via pre_process_yaml +
    yaml.safe_load, since class: can equally arrive through a YAML anchor/merge key, not
    just be written directly. None if the config doesn't exist, doesn't parse, or has no
    top-level "class:" key.
    """
    validate_name(name)
    config_file = _config_dir() / f"{name}.yaml"
    if not config_file.exists():
        return None
    try:
        resolved = yaml.safe_load(pre_process_yaml(str(config_file))) or {}
    except (OSError, yaml.YAMLError):
        return None
    cls = resolved.get("class")
    return cls if isinstance(cls, str) and cls else None


def build_module_classes() -> dict[str, str]:
    """Maps every local module name to its configured class: (e.g.
    "pyobs.modules.camera.BaseCamera") -- feeds api/modules/classes/ (issue #65), together
    with the interfaces of each class from get_class_interfaces().

    A module whose config can't be resolved, or that has no top-level "class:" key, is
    simply omitted -- not included with a None/error value -- since the caller only cares
    about modules it can actually resolve to a class.
    """
    result: dict[str, str] = {}
    for name in list_modules():
        cls = get_module_class(name)
        if cls:
            result[name] = cls
    return result


# Run by pyobs's own python (_python_exec). Reports null for a class that can't be imported. An import may print
# something itself, so the result is on a line of its own, behind a marker.
_INTERFACES_MARKER = "pyobs-web-admin-interfaces:"
_INTERFACES_SCRIPT = f"""
import inspect, json, sys
from pyobs.interfaces.interface import registered_interfaces
from pyobs.object import get_class_from_string

result = {{}}
for name in sys.argv[1:]:
    try:
        cls = get_class_from_string(name)
    except (Exception, SystemExit) as e:
        print(f"{{name}}: {{e!r}}", file=sys.stderr)
        cls = None
    if inspect.isclass(cls):
        result[name] = sorted(n for n, i in registered_interfaces().items() if issubclass(cls, i))
    else:
        result[name] = None
print("\\n{_INTERFACES_MARKER}" + json.dumps(result), flush=True)
"""

# Long, because the imports can take a while from a hard disk if the files aren't in memory.
_INTERFACES_TIMEOUT = 60  # seconds
# How long a request waits for it. Shorter than proxy.call's timeout: a hub would otherwise report this host as
# unreachable and lose its modules.
_INTERFACES_WAIT = 8  # seconds
_INTERFACES_CACHE_TTL = 600  # seconds
_INTERFACES_FAILED_CACHE_TTL = 60  # seconds
# by class: when to look it up again, and its interfaces (None if unknown)
_interfaces_cache: dict[str, tuple[float, list[str] | None]] = {}
_interfaces_lock = threading.Lock()
_interfaces_thread: threading.Thread | None = None


def _lookup_class_interfaces(classes: list[str]) -> dict[str, list[str] | None]:
    """The interfaces of each class, None for one that can't be imported. Empty if the lookup itself failed."""
    try:
        result = subprocess.run(
            [_python_exec(), "-c", _INTERFACES_SCRIPT, *classes],
            # not web-admin's own directory, which "-c" would put on the import path
            cwd="/",
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=_INTERFACES_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        _logger.warning("Could not look up the interfaces of the module classes in %d s.", _INTERFACES_TIMEOUT)
        return {}
    except OSError as e:
        _logger.warning("Could not look up the interfaces of the module classes: %s", e)
        return {}
    for line in reversed(result.stdout.splitlines()):
        if line.startswith(_INTERFACES_MARKER):
            interfaces = json.loads(line.removeprefix(_INTERFACES_MARKER))
            failed = sorted(name for name, i in interfaces.items() if i is None)
            if failed:
                _logger.warning("Could not import %s: %s", ", ".join(failed), result.stderr.strip()[-2000:])
            return interfaces
    _logger.warning("Could not look up the interfaces of the module classes: %s", result.stderr.strip()[-2000:])
    return {}


def _update_interfaces_cache(classes: list[str]) -> None:
    """Looks up the classes and caches the result. If the lookup itself fails, what was known before is kept."""
    try:
        found = _lookup_class_interfaces(classes)
    except Exception:
        _logger.exception("Could not look up the interfaces of the module classes.")
        found = {}
    now = time.time()
    for c in classes:
        interfaces = found[c] if c in found else _interfaces_cache.get(c, (0, None))[1]
        ttl = _INTERFACES_CACHE_TTL if found.get(c) is not None else _INTERFACES_FAILED_CACHE_TTL
        _interfaces_cache[c] = (now + ttl, interfaces)


def get_class_interfaces(classes: Iterable[str]) -> dict[str, list[str]]:
    """Names of the pyobs interfaces that each class implements, found by importing it in pyobs's own environment
    (_python_exec), since this app doesn't depend on pyobs-core or on any driver package. A class that can't be
    imported there is omitted, which is not the same as an empty list.

    The imports take seconds, so they run in a background thread, one at a time, and the result is cached per worker
    process. Only a class that was never looked up before is waited for, at most _INTERFACES_WAIT, and omitted if that
    isn't enough. For all others, the last result is returned while it is refreshed, which is due after
    _INTERFACES_CACHE_TTL (so it can lag behind a package update) or _INTERFACES_FAILED_CACHE_TTL.
    """
    global _interfaces_thread
    names = sorted(set(classes))
    deadline = time.monotonic() + _INTERFACES_WAIT
    while True:
        with _interfaces_lock:
            now = time.time()
            due = [c for c in names if c not in _interfaces_cache or _interfaces_cache[c][0] <= now]
            if due and (_interfaces_thread is None or not _interfaces_thread.is_alive()):
                _interfaces_thread = threading.Thread(target=_update_interfaces_cache, args=(due,), daemon=True)
                _interfaces_thread.start()
            thread = _interfaces_thread
        remaining = deadline - time.monotonic()
        if thread is None or remaining <= 0 or all(c in _interfaces_cache for c in names):
            break
        thread.join(remaining)
    known = {c: _interfaces_cache[c][1] for c in names if c in _interfaces_cache}
    return {c: interfaces for c, interfaces in known.items() if interfaces is not None}


def build_module_class_entries() -> dict[str, dict[str, Any]]:
    """Maps every local module name to {"class": ..., "interfaces": [...]}, without "interfaces" if they are unknown."""
    classes = build_module_classes()
    interfaces = get_class_interfaces(classes.values())
    return {
        name: {"class": cls, "interfaces": interfaces[cls]} if cls in interfaces else {"class": cls}
        for name, cls in classes.items()
    }


def get_resolved_comm(name: str) -> tuple[str | None, str | None, str | None]:
    """Returns (comm_user, comm_password, source) for a module's *effective* comm: block --
    the same resolution get_resolved_acl uses for acl:, via pre_process_yaml +
    yaml.safe_load, since comm: can equally arrive via {include} or a YAML anchor/merge key
    (a real config uses `comm: {<<: *comm, user: camera, password: pyobs}`).

    comm_user/comm_password are None if the module has no comm: block at all (confirmed real
    example: HttpFileCache) or the respective sub-key is missing -- not an error, just "this
    module was never expected to have an XMPP identity" (see ejabberd-integration.md, "Where
    it surfaces"). source is None if comm: is defined directly in the module's own file, or
    the shared fragment's name if pulled in via {include}.

    The password is needed (not just user) for ejabberd-user-management.md's register
    action: it registers a new XMPP account using whatever password the module's config
    *already* declares, rather than prompting for a new one -- the whole point is making an
    existing comm.user/comm.password config actually work, not choosing a fresh credential.
    source is needed for that same doc's config write-back (change_password), which must
    refuse to edit comm.password: when it resolves to a shared fragment, exactly the guard
    save_local_acl already applies to acl:.

    Also returns all-None if resolution itself fails -- e.g. an {include}'d fragment that no
    longer exists -- the same as "no comm: block", rather than raising. Unlike get_resolved_acl
    (whose only caller, resolve_and_validate_acl, already catches this), get_resolved_comm is
    called directly from several views (dashboard status polling, module ejabberd endpoints,
    the Users page), so one module's broken include must not crash the whole fleet view.
    """
    validate_name(name)
    config_file = _config_dir() / f"{name}.yaml"
    if not config_file.exists():
        return None, None, None
    try:
        resolved = yaml.safe_load(pre_process_yaml(str(config_file))) or {}
    except (OSError, yaml.YAMLError):
        return None, None, None
    comm = resolved.get("comm")
    if not isinstance(comm, dict):
        return None, None, None
    user = comm.get("user")
    password = comm.get("password")
    return (
        user if isinstance(user, str) else None,
        password if isinstance(password, str) else None,
        _block_source_file(config_file.read_text(), "comm"),
    )


def get_comm_user(name: str) -> str | None:
    """Resolves a module's own XMPP identity -- its comm.user, e.g. "camera" in
    comm: {user: camera, ...}. Display-only convenience wrapper around get_resolved_comm,
    dropping the password/source -- most callers (dashboard, module page) only ever show
    this value, they don't edit it or need its credential. See get_resolved_comm for the
    fuller resolution ejabberd-user-management.md's write actions need.
    """
    return get_resolved_comm(name)[0]


def find_modules_sharing_comm_user(user: str) -> list[str]:
    """Every locally-configured module whose resolved comm.user equals user.

    Needed because ejabberd-user-management.md's write actions (register/change_password/
    ban_account/unban_account/unregister) affect *every* module sharing an XMPP identity,
    not just whichever module's page an action was triggered from -- ejabberd-integration.md's
    own "third bug" documents _test and camera sharing one comm.user for real, in this exact
    fleet, not a hypothetical edge case.
    """
    return [name for name in list_modules() if get_comm_user(name) == user]


def build_comm_user_map() -> dict[str, list[str]]:
    """Maps every local module's resolved comm.user to the list of module names using it --
    the reverse direction of find_modules_sharing_comm_user, built once across all of
    list_modules() rather than queried one identity at a time.

    Feeds the fleet-wide Users page (DEVELOPMENT.md's Ideas -> promoted here): unlike the
    module page's own XMPP row, that page needs "for every registered ejabberd account,
    which module(s) if any use it" -- the reverse lookup, not "for this one identity, which
    modules share it."
    """
    mapping: dict[str, list[str]] = {}
    for name in list_modules():
        user = get_comm_user(name)
        if user:
            mapping.setdefault(user, []).append(name)
    return mapping


def _yaml_scalar(value: str) -> str:
    """Renders value as a single-line YAML scalar suitable for splicing directly after
    "key: " in raw config text -- reuses PyYAML's own quoting rules (handles colons, quotes,
    leading/trailing whitespace, etc. correctly) via a throwaway single-key dict dump,
    rather than hand-rolling escaping logic for a config value as sensitive as a password."""
    dumped = yaml.safe_dump({"_": value}, default_flow_style=False).strip()
    return dumped.split(": ", 1)[1]


def _replace_comm_password(raw: str, new_password: str) -> str:
    """Replaces just the password: sub-value inside a module's top-level comm: block,
    leaving every other line in that block -- including a `<<: *comm` anchor merge key,
    `user:`, or anything else -- byte-for-byte untouched.

    Unlike _replace_local_acl_block, which re-serializes its whole block fresh, comm: can't
    be treated that way without destroying an anchor-merge reference: a real config's actual
    shape is `comm: {<<: *comm, user: telescope, password: pyobs}` in block style (confirmed
    against this box's own telescope.yaml) -- re-dumping the resolved dict from scratch would
    expand `<<: *comm` into a flat copy of every merged-in key instead of preserving the
    merge-key shorthand, a much more destructive change than acl:'s "comments are lost"
    tradeoff.

    Only valid to call when comm: is known to be defined directly in this file (source is
    None, see get_resolved_comm) and already has its own password: sub-key. Raises
    ValueError if no top-level comm: block or no password: sub-key is found -- this doesn't
    handle adding a password: key that doesn't exist yet, matching this feature's scope of
    managing an *existing* comm.user (see ejabberd-user-management.md, "Modules with no
    comm: block").
    """
    lines = raw.splitlines()
    block_start = block_end = None
    i = 0
    while i < len(lines):
        line = lines[i]
        if line and not line[0].isspace():
            m = _TOP_LEVEL_KEY_RE.match(line)
            if m and m.group(1) == "comm":
                block_start = i
                i += 1
                while i < len(lines) and lines[i] != "" and lines[i][0].isspace():
                    i += 1
                block_end = i
                break
        i += 1

    if block_start is None or block_end is None:
        raise ValueError("no top-level comm: block found")

    password_re = re.compile(r"^(\s*)password\s*:\s*.*$")
    for j in range(block_start, block_end):
        m = password_re.match(lines[j])
        if m:
            lines[j] = f"{m.group(1)}password: {_yaml_scalar(new_password)}"
            return "\n".join(lines) + "\n"

    raise ValueError("comm: block has no password: sub-key to replace")


def save_comm_password(user: str, new_password: str) -> list[str]:
    """Writes new_password into comm.password: for every local module whose comm.user
    resolves to user, splicing just that sub-key (_replace_comm_password). Returns the list
    of module names updated.

    All-or-nothing: if *any* matching module's comm: resolves to a shared fragment, raises
    before writing to *any* of them -- a partial write (some modules updated, others left
    with a now-stale password) would be a worse outcome than not writing at all, exactly the
    risk ejabberd-user-management.md's Design section calls out for a shared comm.user. If
    verification fails partway through (some files written, a later one doesn't check out),
    rolls back every file this call itself wrote, mirroring save_local_acl's safety net but
    extended across the whole matching set.
    """
    names = find_modules_sharing_comm_user(user)
    if not names:
        raise ValueError(f'no local module has comm.user "{user}"')

    originals: dict[str, str] = {}
    for name in names:
        _, _, source = get_resolved_comm(name)
        if source is not None:
            raise ValueError(
                f'comm: for "{name}" (comm.user "{user}") comes from shared fragment '
                f'"{source}" -- edit it there instead'
            )
        original = get_config(name)
        if original is None:
            raise FileNotFoundError(f"Config file not found for module: {name}")
        originals[name] = original

    written: list[str] = []
    try:
        for name in names:
            save_config(name, _replace_comm_password(originals[name], new_password))
            written.append(name)

        for name in names:
            resolved_user, resolved_password, _ = get_resolved_comm(name)
            if resolved_user != user or resolved_password != new_password:
                raise ValueError(f'could not verify the comm.password: edit for "{name}" after writing')
    except Exception:
        for name in written:
            save_config(name, originals[name])
        raise

    return names


def _dump_acl_block(acl: dict) -> list[str]:
    """Serializes {"acl": acl} via ruamel.yaml into the lines spliced into a module's raw
    config text by _replace_local_acl_block. This only ever generates a *fresh* acl: block
    from scratch -- it isn't a round-trip of the file's previous acl: content, so any
    comments a human had written inside the old block are lost on save (comments elsewhere
    in the file are untouched, since the splice never rewrites those lines)."""
    buf = io.StringIO()
    _ACL_YAML.dump({"acl": acl}, buf)
    return buf.getvalue().rstrip("\n").splitlines()


def _replace_local_acl_block(raw: str, acl: dict | None) -> str:
    """Replaces (or adds, or removes) a module's top-level "acl:" block in its raw config
    text, leaving every other line -- other keys, {include ...} directives, comments, blank
    lines -- byte-for-byte untouched. Only valid to call when the acl: block is known to be
    defined directly in this file rather than pulled in via {include} (callers must check
    get_resolved_acl's source is None first -- see acl-matrix.md, "Editing from the
    matrix", for why writing through a shared fragment must never happen silently).

    Locates the block the same way _block_source_file does (walk top-level keys, a "acl:"
    line plus every following blank-or-indented line is the block), except a blank line
    ends the block here rather than being absorbed into it -- a simplifying assumption
    (an acl: block with an intentional blank line in the middle of it, e.g. between "mode:"
    and "allow:", would confuse this). save_local_acl re-resolves the acl: after writing
    and rolls back on mismatch, which catches this rather than silently corrupting the file.
    """
    lines = raw.splitlines()
    start = end = None
    i = 0
    while i < len(lines):
        line = lines[i]
        if line and not line[0].isspace():
            m = _TOP_LEVEL_KEY_RE.match(line)
            if m and m.group(1) == "acl":
                start = i
                i += 1
                while i < len(lines) and lines[i] != "" and lines[i][0].isspace():
                    i += 1
                end = i
                break
        i += 1

    new_block = _dump_acl_block(acl) if acl else []

    if start is not None:
        result = lines[:start] + new_block + lines[end:]
    elif new_block:
        result = lines + ([""] if lines and lines[-1] != "" else []) + new_block
    else:
        return raw

    return "\n".join(result) + "\n"


def save_local_acl(name: str, acl: dict | None) -> None:
    """Writes a structured acl: edit (from the matrix's per-target edit form) into a
    module's own raw config file.

    Splices just the acl: block into the raw text (_replace_local_acl_block) rather than
    doing a full YAML round-trip of the whole file, since the raw file can contain bare
    {include ...} lines that aren't valid standalone YAML on their own (see
    pyobs_config.pre_process_yaml) -- a generic YAML parser can't load it directly.

    Refuses to write if the module's acl: currently comes from a shared fragment; callers
    must route that edit to the fragment's own file instead (get_resolved_acl's source).
    After writing, re-resolves the module's acl: and rolls back to the original content if
    it doesn't match what was requested -- seeing acl-matrix.md's note on the splice's
    simplifying assumption, this is the safety net against a silent bad write rather than
    trying to make the splice logic exhaustively correct up front.
    """
    validate_name(name)
    _, source = get_resolved_acl(name)
    if source is not None:
        raise ValueError(f'acl: for "{name}" comes from shared fragment "{source}" -- edit it there instead')

    original = get_config(name)
    if original is None:
        raise FileNotFoundError(f"Config file not found for module: {name}")

    save_config(name, _replace_local_acl_block(original, acl))

    resolved, new_source = get_resolved_acl(name)
    if new_source is not None or (resolved or None) != (acl or None):
        save_config(name, original)
        raise ValueError("could not verify the acl: edit after writing -- rolled back, no changes made")


# ── ACL matrix ────────────────────────────────────────────────────────────────

_INTERFACE_NAME_RE = re.compile(r"^I[A-Z]\w*$")


def _is_interface_name(entry: str) -> bool:
    """Heuristic for telling an interface-name shorthand entry (e.g. "ICamera") in an acl
    allow list apart from a plain method name, without importing pyobs-core's own
    pyobs.interfaces to check against (see acl-matrix.md, "Interface-name shorthand").
    Relies on pyobs's own naming convention: interfaces are always IPascalCase, method
    names are always snake_case, so the two can never collide.
    """
    return bool(_INTERFACE_NAME_RE.match(entry))


def _acl_cell(acl: dict | None, caller: str) -> dict:
    """Computes one (target, caller) cell's value from the target's resolved acl: block,
    per the table in acl-matrix.md, "What the matrix shows"."""
    if not acl:
        return {"kind": "open", "methods": None, "mode": "enforce"}

    mode = acl.get("mode", "enforce")
    allow: dict[str, Any] | None = acl.get("allow")
    deny = acl.get("deny")

    if allow is not None:
        entries = allow.get(caller)
        if entries is None:
            kind, methods = "denied", None
        elif entries == "*":
            kind, methods = "all", None
        else:
            kind, methods = "methods", [
                {"name": e, "is_interface": _is_interface_name(e)} for e in entries
            ]
    elif deny is not None:
        kind, methods = ("denied", None) if caller in deny else ("all", None)
    else:
        # acl: present but neither allow nor deny set -- pyobs-core's Module._acl_denied()
        # treats this the same as no acl block at all (nothing to check against).
        kind, methods = "all", None

    return {"kind": kind, "methods": methods, "mode": mode}


def resolve_and_validate_acl(name: str) -> tuple[dict | None, str | None, str | None]:
    """Like get_resolved_acl, but also validates the acl:'s shape (allow must be a mapping,
    deny must be a list) and catches any resolution error (bad YAML, broken {include}, ...)
    into a returned message instead of raising. Returns (acl, source, error) -- acl and
    source are None whenever error is set. Shared by build_acl_matrix (one row's error
    shouldn't abort the whole fleet-wide scan) and the single-module ACL tab endpoint
    (api_acl's GET), which need the identical error-handling contract.
    """
    try:
        acl, source = get_resolved_acl(name)
        if acl is not None:
            allow = acl.get("allow")
            deny = acl.get("deny")
            if allow is not None and not isinstance(allow, dict):
                raise ValueError(f'acl "allow" must be a mapping of caller -> methods, got {type(allow).__name__}')
            if deny is not None and not isinstance(deny, list):
                raise ValueError(f'acl "deny" must be a list of callers, got {type(deny).__name__}')
        return acl, source, None
    except Exception as e:
        return None, None, str(e)


def build_acl_matrix() -> dict:
    """Builds the fleet-wide (target x caller) ACL matrix.

    Rows are every module list_modules() returns; columns are that same full module list
    *plus* every caller name mentioned in any module's resolved acl: block ("allow" keys or
    "deny" entries) that isn't itself a managed module (e.g. a human/external caller like
    "scheduler" if it has no config of its own) -- every module is always a column, whether
    or not it's ever actually referenced as a caller anywhere, so "could A reach B" is
    answerable for any pair, not just pairs where B happens to already appear in some acl:
    block. A module whose config/acl can't be resolved (bad YAML, broken {include}, ...) is
    still included as a row, with its "error" set, rather than aborting the whole scan.
    """
    targets = list_modules()
    acls: dict[str, dict | None] = {}
    sources: dict[str, str | None] = {}
    errors: dict[str, str] = {}
    callers: set[str] = set(targets)

    for name in targets:
        acl, source, error = resolve_and_validate_acl(name)
        acls[name] = acl
        sources[name] = source
        if error:
            errors[name] = error
        if acl:
            allow = acl.get("allow")
            deny = acl.get("deny")
            if isinstance(allow, dict):
                callers.update(allow.keys())
            if isinstance(deny, list):
                callers.update(deny)

    caller_names = sorted(callers)
    rows = [
        {
            "name": name,
            "acl": acls[name],
            "source": sources[name],
            "open": acls[name] is None and name not in errors,
            "error": errors.get(name),
            "cells": {caller: _acl_cell(acls[name], caller) for caller in caller_names},
        }
        for name in targets
    ]

    return {"targets": rows, "callers": caller_names}


def merge_module_classes(per_host: list[tuple[str, dict[str, dict[str, Any]]]]) -> list[dict[str, Any]]:
    """Combines each host's build_module_class_entries()-shaped result into one fleet-wide
    list, tagged by host -- see module-classes-fleet-aggregation.md. per_host is a list of
    (host_name, entries) pairs, e.g. [("localhost", build_module_class_entries()), ("MONETS",
    <that host's own dict, fetched via the hub proxy>), ...].

    No collision arbitration: a same-named module on two hosts becomes two distinct rows,
    disambiguated by host, rather than one overwriting the other -- the same choice
    merge_acl_matrices makes for ACL rows.
    """
    return [
        {"name": name, **entry, "host": host_name}
        for host_name, entries in per_host
        for name, entry in entries.items()
    ]


def merge_acl_matrices(per_host: list[tuple[str, dict]]) -> dict:
    """Combines each host's build_acl_matrix()-shaped result into one fleet-wide matrix --
    see acl-matrix.md, "Hub mode interaction". per_host is a list of (host_name, matrix)
    pairs, e.g. [("localhost", build_acl_matrix()), ("MONETS", <that host's own matrix,
    fetched via the hub proxy>), ...].

    Each host only knows about the callers its own modules' acl: blocks reference, so a
    row fetched from one host is missing cells for callers that only appear on some other
    host. Cells are therefore recomputed here against the union of every host's callers,
    reusing _acl_cell (a pure function of a target's acl: dict + a caller name -- safe to
    call again outside the host that originally resolved that acl:) rather than trusting
    each host's own host-local cells.
    """
    caller_names = sorted({c for _, matrix in per_host for c in matrix["callers"]})
    rows = [
        {**row, "host": host_name, "cells": {c: _acl_cell(row["acl"], c) for c in caller_names}}
        for host_name, matrix in per_host
        for row in matrix["targets"]
    ]
    return {"targets": rows, "callers": caller_names}
