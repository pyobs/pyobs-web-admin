How modules are managed
########################

This page documents the mechanics behind the Dashboard/module-detail controls described in
:doc:`dashboard` -- what actually happens on disk and at the process level when you click
Start, Stop, or Restart.

Discovery
*********

Every ``*.yaml`` file directly in ``PYOBS_CONFIG_DIR`` is treated as a module, except
``*.shared.yaml`` files, which are listed separately as shared config fragments (see
:doc:`dashboard`). A module's *name* is its filename stem -- ``camera.yaml`` is the module
``camera``.

Activate / deactivate
*********************

Deactivating a module stops it (if running) and renames its config from ``name.yaml`` to
``_name.yaml``; activating renames it back. Deactivated modules are excluded from *Start
All* and *Restart All*, and grouped under their own heading when the dashboard is sorted by
status.

Start
*****

Runs::

    pyobs --pid-file <run>/<name>.pid --log-file <log>/<name>.log --log-level <level> <config>

``pyobs`` daemonises itself (double-fork, via ``python-daemon``) -- this app runs it as a
plain subprocess and doesn't itself manage a long-lived child process. If the effective log
backend is ``"journald"`` (see :doc:`logging`), ``--syslog`` is passed instead of
``--log-file``, and nothing else about the invocation changes.

Stop
****

Asks the module to stop and returns right away: with ``stop`` on its control socket (see below), else with
``SIGTERM``. The module shows as **stopping** until it is gone, which can take long, e.g. while a cooled camera warms
up. While it is stopping, a **Kill** button ends it right away (``SIGKILL``), without waiting.

Restart
*******

A stopped module is just started. A running module with pyobs-core 2.37 or newer restarts itself in the same process:

1. It first checks that it would start again, also after a package update. If it wouldn't, e.g. because of an error in
   its config file, it refuses and goes on running.
2. It shuts down and starts again with the same process ID. A cooled camera whose driver supports it stays cold, all
   others warm up first.

The module page also has **Restart with warm-up** in the menu next to *Restart*: cooled cameras warm up before the
restart, which can take a long time, other modules restart as usual. *Restart All* and the other restart buttons on the
Dashboard keep cameras cold where they can.

A restarted module keeps the options it was started with. A changed ``PYOBS_LOG_LEVEL`` therefore only applies after a
stop and a start.

Other modules (older pyobs-core, not answering, already stopping, or started with another config file) are stopped,
and started once they are gone.

The restart runs as a background job, so the click returns right away. If it fails, the status shows *(restart
failed)*, and the module page the reason, until the next start or restart. A module that accepts the restart and then
doesn't come back just shows as stopped, see its log.

A camera that stays cold over a restart but then fails to open is not controlled by anything until the module runs
again.

Status
******

Checks whether the process for the stored PID is alive via ``os.kill(pid, 0)`` -- a
zero-cost existence probe, not an actual signal delivery. A live process whose module is shutting down shows as
**stopping**, with the time it may still take if it asked for one.

Control socket
**************

A running module with pyobs-core 2.37 or newer answers on a Unix socket, ``<run>/<name>.sock``. web-admin asks all
running modules for their status on it, and takes the loaded package versions and the time of the last start or restart
from it. A **running** module gets a yellow badge with a remark if

- its event loop has been blocked for more than 3 s (*event loop blocked for 2 min*),
- it doesn't answer (*no answer*),
- its state is not ready, followed by its error,
- it has lost the connection to its server (*not connected*).

Modules without a socket (older pyobs-core) work as before, just without these remarks and the features below.

The path of a Unix socket is limited to 107 bytes. With a very long ``PYOBS_RUN_DIR``, modules run without one.

Log level and stacks
********************

Both are on the module page, for a running process with a control socket, and need ``pyobsd`` from pyobs-core 2.37 or
newer on the host (``PYOBSD_EXEC``, see :doc:`../configuration`):

- **Module log level** (Logs tab) changes what the module logs, for all loggers or a single one (e.g. the package of a
  driver), and goes back by itself after the given minutes (default 30). It is not the log filter, which only changes
  what the page shows. The page doesn't show the current level.
- **Show stacks** (Overview tab) shows where every thread and asyncio task of the module is, as files, lines and
  functions without values, e.g. to see where a module hangs. It also works for a module that doesn't answer, with less
  detail.

Resource usage
**************

Uptime (since the last start or restart), CPU%, and RSS memory are read on every status poll, mostly via ``psutil`` (the dashboard's
10 second refresh and the module page's own polling) -- there is no separate, slower
"stats" cadence.

Logs
****

Read from ``PYOBS_LOG_DIR``'s flat files by default, or from the systemd journal via
``journalctl`` if the effective log backend is ``"journald"`` -- see :doc:`logging` for the
full detail. The log viewer and per-level counts work identically either way; nothing above
the read layer (templates, the level/timestamp regexes, filtering) needs to know which
backend produced a given line.

Log counts
**********

Per-level message counts (DEBUG / INFO / WARNING / ERROR / CRITICAL) for the last 24h. On
the file backend this uses a binary search over the log file by byte offset to find the
start of the 24h window, rather than reading the whole file just to count lines.
