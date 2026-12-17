# Install the Kanban dispatch guard

Operator procedure, not an automatic migration. Use an approved maintenance window,
a reviewed full commit ID (`SHA`) and a durable source checkout containing it
(`REPO`). Record both hosts' old release paths, active units, overrides and PIDs.
Save private backups of the settings and hooks you change. Run as the service
owner outside a worker shell, without board, task or DB pins. Use Bash with
`set -euo pipefail` on each host. Stop at the first failed check.

**Quiesce producers, not dispatchers.** On Archie record the active intake
timers (`systemctl --user list-timers --all`), then run
`systemctl --user stop vic-bug-intake.timer`. Wait for any in-flight
`vic-bug-intake.service` to finish; stopping the timer does not stop a run.
Repeat for other active producers (including `vic-recording-intake.timer` if
active). Pause any submitting Hermes cron jobs by ID with `hermes cron pause
<ID>` and agree a no-create window with CLI, dashboard and gateway operators
on both hosts. There is no global admission freeze here. Leave dispatchers
running to drain work and maintain coverage. Record what to resume in step 5.

## 1. EVO first: move the gateway

The gateway serves every active board. An old gateway does not advertise that
coverage, so do not move the callers first. **Restarting cycles Discord.**

This moves **only the gateway**. EVO's CLI and `HERMES_BIN` vault-shim
workers still go through `~/.local/libexec/atlas-guard/hermes-real` (release
`e4c2d514`). The create guard and item E are **not live** for EVO workers or
`ssh evo hermes kanban create` until that launcher moves too. Verify its pin
separately; do not bypass the shim or claim worker coverage from a gateway PID.

Inspect `systemctl --user cat hermes-gateway.service` privately. Check the
arguments, PATH suffix and `vault-shim.conf` match the layout below. Keep the
old release, unit and shim intact. On EVO, stage a fresh checkout with its own
venv, not Archie's shared interpreter. Include any additional enabled gateway
extras in the sync. Stop if the release directory or pin already exists.

```bash
[[ $SHA =~ ^[0-9a-f]{40}$ ]]
dest="$HOME/.local/share/hermes/releases/$SHA"
pin="$HOME/.config/systemd/user/hermes-gateway.service.d/release-pin.conf"
[[ ! -e $dest && ! -L $dest && ! -e $pin && ! -L $pin ]]
git clone --no-local --no-checkout "$REPO" "$dest"
git -C "$dest" switch --detach "$SHA"
test "$(git -C "$dest" rev-parse HEAD)" = "$SHA"
(cd "$dest" && PATH="$HOME/.local/bin:$PATH" UV_PROJECT_ENVIRONMENT="$dest/venv" \
    uv sync --locked --python 3.11 --extra all --extra messaging)
"$dest/venv/bin/python" "$dest/hermes" --version
```

Require the intended revision and import path. The following Bash heredoc
expands `$dest` now; systemd does not expand shell variables in `Environment=`.
Preserve the leading `-` on cleanup and both empty command resets.

```bash
mkdir -p "$(dirname "$pin")"
(set -C; cat >"$pin" <<EOF
[Service]
ExecStart=
ExecStart=$dest/venv/bin/python -m hermes_cli.main gateway run
ExecStopPost=
ExecStopPost=-$dest/venv/bin/python -m gateway.cgroup_cleanup
Environment="PATH=$dest/venv/bin:$HOME/.hermes/node/bin:$HOME/.hermes/node:$HOME/.local/bin:$HOME/go/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
Environment="VIRTUAL_ENV=$dest/venv"
EOF
)
systemctl --user daemon-reload
systemctl --user show hermes-gateway.service -p ExecStart -p ExecStopPost -p DropInPaths
systemctl --user restart hermes-gateway.service
systemctl --user is-active hermes-gateway.service
systemctl --user show hermes-gateway.service -p MainPID
```

Check the new PID's command line, both release paths and Discord reconnection
in the journal. Check the following after startup and again just after another
dispatch interval. Use the unit's actual Kanban root on each host:

```sh
root=${HERMES_KANBAN_HOME:-"$HOME/.hermes"}
lock="$root/kanban/.dispatcher.all.lock"
lslocks -o PID,MODE,PATH | grep -F -- "$lock"
stat -c '%Y %y' "$lock"
date +%s
```

Require the gateway's exclusive lock and an advancing mtime within 300 seconds
of the system clock. A file alone is not coverage. If stale, paused, or held
by another process, stop and check dispatch configuration and the journal.
Never touch or remove a lock to simulate a tick.

## 2. Archie: stage, cut over and restart vic-bugs immediately

Cutover restarts `hermes-kanban-daemon` and active `hermes-kanban-board@*`
units, **not** `hermes-kanban-daemon-vic-bugs.service`. Its
`profile-and-release.conf` already runs `%h/.local/bin/hermes`: no pin change
or daemon-reload is needed. Check that before cutover. Keep intake stopped
through verification. The old process cannot advance the new heartbeat and
the guard will refuse creates on vic-bugs until the new daemon ticks.

```sh
release="$HOME/.agents/skills/hermes-runtime-release/scripts/hermes-release.sh"
"$release" status
"$release" stage "$SHA" --repo "$REPO"
"$release" cutover "$SHA"
systemctl --user restart hermes-kanban-daemon-vic-bugs.service
```

Cutover refuses running cards or unreadable queues. Do not force it. Save the
printed rollback directory (`ROLLBACK_DIR`). If cutover fails after changing
the wrapper, or either restart fails, keep intake stopped and roll back both
together (step 6). Do not leave a mixed release running.

## 3. Archie: verify both dispatchers

```sh
"$release" status
systemctl --user show hermes-kanban-daemon{,-vic-bugs}.service -p MainPID -p ActiveState -p WorkingDirectory
```

Verify the wrapper, editable installation and both new processes match the SHA.
Repeat step 1's ownership and advancing heartbeat checks for `.dispatcher.lock`
(default) and `.dispatcher-vic-bugs.lock` (vic-bugs) using the respective PIDs.

## 4. Archie: configure one destination and prove delivery

The capped-wait hook expects a board, not a digest. Install the new script
beside it in an operator-owned hook directory. For example, to keep the
separate atlas-kanban skill checkout untouched, use this pair of local copies:

```sh
hooks="$HOME/.local/libexec/atlas-kanban"
install -d -m 0755 "$hooks"
install -m 0755 "$HOME/.agents/skills/atlas-kanban/scripts/capped_alert_discord.py" "$hooks/"
install -m 0755 "$HOME/.hermes/releases/hermes-agent-$SHA/scripts/stranded_alert_discord.py" "$hooks/"
```

In `~/.config/atlas-kanban/alert-channels.json`, add `"@stranded": "<approved numeric channel ID>"`
without replacing any board mappings. `@` cannot start a board slug; a plain
`stranded` entry belongs to that board's capped alerts. Do not change
`kanban.capped_alert`. Both hooks accept `--channels PATH` and `--relay URL`
(default `http://127.0.0.1:3100`).

Choose a **private operator channel** authorised for IDs from **all** boards,
not a team channel. On team-persona channels moll-e's prose gate can reject
list-shaped digests with HTTP 422 `robotic-dump` even when a prose test works.
With approval for one real Discord post, pipe the release's actual `_digest`
output using synthetic IDs only. Run outside any source checkout:

```bash
"$HOME/.hermes/hermes-agent/venv/bin/python" -I - <<'PY' | "$hooks/stranded_alert_discord.py"
import json
from hermes_cli.kanban_coverage import _digest
rows = [{"board": f"test-only-{i}", "task_id": f"t_test{i}", "status": "ready", "created_at": 1}
        for i in range(1, 6)]
print(json.dumps(_digest(rows)))
PY
```

Require exit 0 and verify one message in the intended channel. The relay's
`messageId` acknowledges delivery. If read-back warns on stderr, check that ID
manually; **do not retry** an acknowledged post. If the POST timed out, check
the channel before trying again. Only after verification, enable the command:

```sh
hermes -p default config set kanban.stranded_alert.command "$hooks/stranded_alert_discord.py"
```

The daemon reads the command on scans (no shell; use absolute paths). Check
its journal for the exit code and last 500 characters of stderr on failure.
The first scan silently baselines existing incidents; check `hermes kanban
diagnostics --stranded` separately. Subsequent scans run every 15 minutes.
Do not delete the receipts database to trigger a test.

## 5. Verify on Archie

Use a known, enabled smoke-test worker (`WORKER`) and a unique temporary board
with **no** dispatcher. Do not use EVO's all-board gateway for the negative test.

```sh
probe="guard-test-$(date +%s)"
hermes kanban boards create "$probe"
hermes kanban --board "$probe" create 'Guard refusal probe' --assignee "$WORKER"
```

Require non-zero status and **no running dispatcher** for that slug. Do not
pass the parking override. Confirm `hermes kanban --board "$probe" list --json`
is empty before archiving with `hermes kanban boards rm "$probe"`. If a card
was created, stop, account for it and investigate coverage instead of retrying.

```sh
hermes kanban --board default create 'Guard smoke test: complete immediately; no external actions or file changes' --assignee "$WORKER" --json
```

Record the returned ID. Check `hermes kanban --board default show "$ID" --json`
for a claim/run by the intended profile within two dispatcher ticks and confirm
completion, not just a successful create. Check diagnostics for `no_dispatcher`
or `missing_skill`. Only after all checks pass, restart previously active
timers (`systemctl --user start vic-bug-intake.timer`), resume just the jobs
paused above (`hermes cron resume <ID>`) and reopen manual submissions.

## 6. Roll back

Repeat the producer stop and drain above. Record the probe results. Undo only
steps that changed state, keeping the old releases available:

1. **Alert:** restore the previous `kanban.stranded_alert.command` with
   `hermes -p default config set`, or `hermes -p default config unset kanban.stranded_alert.command`
   if previously absent. Restore the prior `@stranded` entry and hook files.
   Do not discard receipts or assume a sent message was withdrawn.
2. **Archie and vic-bugs together:** run `"$release" rollback "$ROLLBACK_DIR"`
   using the cutover receipt, then immediately run
   `systemctl --user restart hermes-kanban-daemon-vic-bugs.service`.
   No vic-bugs drop-in changed. Check `"$release" status`, both PIDs, old paths
   and actual dispatch ticks.
3. **EVO last:** remove only the new pin with
   `rm -- "$HOME/.config/systemd/user/hermes-gateway.service.d/release-pin.conf"`.
   Leave `vault-shim.conf` alone. Run `systemctl --user daemon-reload` and
   `systemctl --user restart hermes-gateway.service` (cycles Discord again).
   Check the old revision, gateway dispatch logs and Discord reconnect before
   resuming producers as in step 5. Older versions may not publish the all-board
   heartbeat; do not leave new guarded callers depending on an old gateway.
