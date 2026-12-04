# Module control: status, stop, kill, restart, log level and stacks

## Status

Implemented. The stop file and the module's own watchdog need pyobs-core >= 2.29 on the host, see
`pyobs-core/specs/plans/2026-11-25-pyobsd-systemd-mode.md`. Restart in place, remarks, log level and stacks need
2.37 (the control socket, `pyobs-core/specs/plans/2026-12-03-module-control-socket.md`). The systemd mode has its own
plan, `../plans/2026-11-26-pyobsd-systemd-mode.md`.

## Motivation

A module's shutdown can take long: a cooled camera warms up in `close()` (`CoolingRampMixin`), 37 min was seen on a
camera host. web-admin used to send SIGTERM, wait 5 s and then SIGKILL, which cut the warm-up. Restart called stop and
then start right away, so with a long stop the start failed with "already running".

## Current state before this

- `stop_module`: SIGTERM, 5 s, SIGKILL.
- `restart_module`: `stop_module` then `start_module`, in the request.
- `get_module_status`: `running` or `stopped`.

## Design

pyobs-core (since 2.29, `pyobs.utils.shutdown`) writes `<pid file>.stopping` on the first signal and removes it at
the end of its shutdown. The file holds a deadline (epoch seconds, float) until which the module may still take.
On the first signal the module also starts a watchdog that ends the process after that deadline (or 30 s,
`--stop-timeout`), plus 5 s. Further signals are ignored. web-admin reads that file and otherwise needs no waiting:

- **Status**: live PID + stop file = `stopping`. The status APIs add `stop_deadline` and `restarting`. `stopping`
  counts as running for stats, the dashboard counters, the fleet overview and the sidebar order.
- **Control socket**: `<run>/<name>.sock`, client in `modules/control.py`. In PID-file mode, web-admin asks all live
  modules in parallel with a 1 s timeout; in systemd mode, the reply is the field `control` of `pyobsd status --json`.
  The status APIs pass it on as `control`. Uptime is taken from its `start_time`, and the package versions from its
  `packages`, never from the log, since right after a restart the last line there is still the old one. Both are needed
  because a module keeps its PID over a restart. Config drift in PID-file mode: if the module started after the stored
  hash was written, it changed if the file is newer than the start, else the hash is stored anew.
- **Remarks**: for a running module with a control socket, the status APIs add `remarks`, worded like `pyobsd status`:
  no answer, event loop blocked for more than 3 s, a module state other than ready with its error, not connected.
  None while it starts, restarts or stops. The UI shows the badge in yellow then.
- **Stop**: `stop` on the module's control socket (pyobs-core >= 2.37), which also ends a module with a blocked event
  loop. SIGTERM if there is no socket or it doesn't answer. Then return. Neither if the stop file already exists (a
  module with an older pyobs-core would get killed by a second SIGTERM).
- **Kill**: SIGKILL right away, also while stopping. Waits up to 5 s; a process that survives (stuck in a driver
  call) keeps its PID file, so it can't be started twice. The UI shows the button only while stopping, with a
  confirmation.
- **Restart**: a stopped module is just started. Otherwise a detached job, `manage.py restart_module <name>
  [--warmup]` (`services.run_restart`), does it, in both modes. It runs in its own session and survives a restart of
  web-admin (`KillMode=process`). Its lock is `<run>/<name>.restart.json` (PID and create time, a zombie counts as
  done), its output goes to `<run>/<name>.restart.log`. `restart_module` checks for a running job and writes the lock
  under an flock on `<run>/<name>.restart.flock`, so two requests at the same moment can't both start a job. A manual
  `pyobsd restart` doesn't know this lock.
  - PID-file mode: the job sends `restart` on the control socket. The module checks that it would start again and
    restarts in the same process, cooled cameras that support it stay cold. If it refuses, it goes on running. Without
    a socket, without an answer within 70 s, while already stopping, or if it was started with another config file, the
    job stops it, waits until it is gone and starts it. It waits for the deadline from the stop file, at least 30 s,
    then sends SIGKILL, as a fallback for modules without the watchdog.
  - systemd mode: the job calls `pyobsd restart --no-wait`. A job, since the module's check takes longer than a request
    may on a slow host.
  - If the job fails, the reason goes into `<run>/<name>.restart.error`, which the status API returns as
    `restart_error` until the next start or restart.
- **Start** is refused while a module is stopping or a restart job runs. It runs pyobs with stdin from
  `/dev/null`: python-daemon doesn't detach if stdin is a socket (e.g. under `manage.py runserver`), and the
  start then runs into its 10 s timeout, which also kills the module.

- **Log level and stacks**: `pyobsd log-level` and `pyobsd stacks` in both modes, since pyobsd formats the stacks and
  can get them by a signal from a module that doesn't answer. PID-file mode passes
  `--mode pid -c -r -l --chuid=` and uses the `pyobsd` next to `PYOBS_EXEC` if `PYOBSD_EXEC` isn't set. Level, minutes
  and logger are checked before they become arguments. The page offers both for every live process with a socket, also
  one that doesn't answer or hangs while stopping.

The stop file format is shared with pyobs-core (`STOP_FILE_SUFFIX`, `read_stop_deadline`). If it changes there,
`services._stop_file`/`_read_stop_deadline` have to follow.

Why status, stop and restart don't call `pyobsd` in PID-file mode: there, pyobsd reads its own config file for paths and the user to switch to, which
can differ from web-admin's settings, so every call would need `-c/-r/-l --chuid ""`. With the module's own
watchdog, a stop needs no waiter anymore, so there is little to share, and the control socket's protocol is small. The
systemd mode calls `pyobsd`.

The control socket's path and protocol are shared with pyobs-core (`pyobs.utils.control`), too.

## Open questions

None currently.
