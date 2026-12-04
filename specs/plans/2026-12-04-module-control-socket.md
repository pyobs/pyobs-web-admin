# Plan: use the modules' control socket

Status: implemented, not released yet. The behavior is described in `../design/module-shutdown.md`. Not checked on a
host in systemd mode, and the duration of "Restart all" on a small host is not measured.
Repos: pyobs-web-admin, pyobs-core

The web-admin side of `../../../pyobs-core/specs/plans/2026-12-03-module-control-socket.md`, which has the design of the
socket and of the restart. Needs pyobs-core 2.37.2 on the host for the full behavior. No change to pyobs-core is planned.

## Summary

Since pyobs-core 2.37, a running module answers on a Unix socket and can restart in the same process, so a cooled camera
can stay cold. web-admin gets:

1. a restart that keeps cameras cold in both modes, with an option to warm up first
2. module errors, a lost connection and a blocked event loop in the status
3. log level and stacks on the module page

## Problems today

Found by reading the code, not reproduced yet unless noted.

- **Outdated packages stay flagged after a restart.** `get_module_versions()` caches by PID, and a module now keeps its
  PID over a restart (tested). So after "Restart outdated", the module still shows as outdated until web-admin restarts.
  Affects hosts in systemd mode with pyobs-core >= 2.37, and `pyobsd restart` from a shell in both modes.
- **PID-file mode:** the restart is a stop and a start, so cameras warm up. After a `pyobsd restart` from a shell, the
  uptime and the "config changed" flag are still those of the first start.
- **systemd mode:** the restart request waits while the module checks its config in a new Python process. That takes 0.5 s
  on a desktop and up to 60 s on a slow host. A hub gives up after 10 s, web-admin and gunicorn after 30 s. Then the page
  shows an error although the module restarts.
- **PID-file mode, blocked event loop:** Stop only sends SIGTERM, which the module ignores. It keeps showing as "running",
  and the Kill button only appears while a module is stopping.

## Decisions

- **Cold restart by default, like `pyobsd restart`.** This also applies to the "Restart all/outdated/config" buttons.
- **The restart always runs as a detached job**, in both modes. The request returns right away, so no timeout applies.
- **PID-file mode talks to the socket directly** for status, stop and restart. The protocol is one line of JSON each way,
  and calling `pyobsd` for every poll would be slow. web-admin does not depend on pyobs-core, so it gets its own small
  client.
- **Log level and stacks call `pyobsd` in both modes.** It already formats the stacks and has the fallback for a module
  that does not answer. In PID-file mode the call needs `--mode pid -c ... -r ... -l ... --chuid=` (tested).
- **Status values stay the same** (`running`, `stopping`, ...), since other programs read the API. New information goes into
  new fields.
- **Without a socket** (older pyobs-core), everything works as today.

## Design

### Control status

- New module `modules/control.py`: `request(path, command, timeout, **options)`. Socket path: `<run>/<name>.sock`, with
  the active name, like the PID file.
- `services.get_control_status(name)`: from the socket in PID-file mode, from the field `control` of
  `pyobsd status --json` in systemd mode. `None` if there is no socket.
- `api_all_statuses` asks all sockets in parallel with a 1 s timeout, so several hanging modules cost one timeout.
- From that status:
  - **Versions:** cached by PID and start time instead of PID. Taken from `packages`. Without a socket from the log as
    today. With a socket never from the log: after a restart, its last line is still the old one until the module logs.
  - **Uptime:** from `start_time`.
  - **Config changed (PID-file mode):** if the module started after the stored hash was written: changed if the file is
    newer than `start_time`, else the hash is stored anew, so that a later touch doesn't count.

### Restart

- `restart_module(name, warmup=False)` starts the existing job (`manage.py restart_module`) in both modes.
- **PID-file mode:** the job sends `restart` on the socket and waits up to 70 s for the reply.
  - accepted: done, the module restarts by itself
  - refused, e.g. because of an error in the config: the module goes on running, the job stores the reason
  - no socket, no answer, or already stopping: stop and start as today
- **systemd mode:** the job calls `pyobsd restart --no-wait <name>` and stores its output if it fails.
- The reason goes into the status API as `restart_error`, until the next start or restart. Today, an error in the job only
  goes into `<name>.restart.log`.
- `restarting` is true while the job runs or while the socket says so.
- **Stop (PID-file mode):** `stop` on the socket first, SIGTERM only if that fails. A module with a blocked event loop then
  shows as "stopping" and ends itself.
- **Restart with warm-up:** a menu entry next to Restart on the module page, for every module with a socket, since
  web-admin can't tell which modules can stay cold. It asks first: "Cooled cameras warm up before the restart, which can
  take a long time. Other modules restart as usual." Sends `warmup`, or `pyobsd restart --warmup`. The dashboard has no
  such option. This needs the field `control` in the status API, see "Status display".
- **Showing a failed restart:** "(restart failed)" on the badge, the reason as its tooltip on the dashboard and in a box on
  the module page.

### Status display

Dashboard and module page, same wording as `pyobsd status`:

| situation | shown as |
|---|---|
| event loop blocked for more than 3 s | "event loop blocked for 2 min" |
| module state is not "ready" | state and error text |
| `connected` is false | "not connected" |
| socket does not answer | "no answer" |

- The badge of a running module turns yellow in these cases. For a `MultiModule`, the text names the sub-module.
- While a module is starting, restarting or stopping, only that is shown.
- The status API has the field `control` with the socket's reply (since step 2) and `remarks` with the texts of the table.
  A hub has to cope with hosts that don't send them.
- A badge cuts a remark after 60 characters. The tooltip on the dashboard and a box on the module page have it in full.
  The dots in the sidebar don't change.

### Log level and stacks

On the module page, for every running process with a socket, also one that doesn't answer, is starting or hangs while
stopping, since stacks are of most use then:

- **Log level** (Logs tab): level, optional logger, minutes (default 30). The module goes back by itself. The socket does not
  report the current level, so the page only confirms the change. The log filter of the page is independent of it.
- **Stacks** (Overview tab): a button shows the text in a dialog with a Copy button. It contains files, lines and functions,
  no values.
- Endpoints: `POST /api/modules/<name>/log-level/` and `GET /api/modules/<name>/stacks/`, also via a hub, with a 25 s
  timeout for the stacks.
- Level, minutes (1 to 1440) and logger are checked before they become arguments of `pyobsd`, so that a logger name can't be
  an option. In PID-file mode, without `PYOBSD_EXEC` set, the `pyobsd` next to `PYOBS_EXEC` is used.

## Steps

Each step is one PR.

- [x] **1. Control status, versions after a restart.** The bug with the outdated packages, so it comes first and can be
  released on its own. Tests: same PID with a new start time, no socket, hanging socket.
- [x] **2. Restart and stop.** Tests: accepted, refused, no socket, job already running, `warmup`, blocked event loop.
  By hand: both modes with a `DummyCamera`, and through a hub.
- [x] **3. Status display.**
- [x] **4. Log level and stacks.** Tests: arguments in both modes, invalid input, `pyobsd` too old or missing.
- [x] **5. Docs:** `docs/source`, changelog, `specs/design/module-shutdown.md` (restart and stop).

## Risks

- **A camera that fails to open after a cold restart stays cold with nothing controlling it.** The same holds for `pyobsd
  restart`. Step 3 makes it visible. "Restart all" makes it more likely that nobody is watching that camera.
- **"Restart all" starts one config check per module**, 1 s apart. On a small host (e.g. a Raspberry Pi), these overlap and
  each takes longer. To be measured in step 2.
- **The options of a module stay the same over a restart.** A changed `PYOBS_LOG_LEVEL` needs a stop and a start. Today, a
  restart in PID-file mode applies it.

## Not in this plan

- Showing the current log level (needs a new field in pyobs-core).
- Restarting modules automatically, e.g. when the event loop is blocked.
