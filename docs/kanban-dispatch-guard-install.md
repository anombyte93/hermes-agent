# Install the Kanban dispatch guard

Operator procedure, not an automatic migration. Use an approved maintenance window,
a reviewed full commit ID (`SHA`) and a durable source checkout containing it
(`REPO`). Record both hosts' old release paths, active units, overrides and PIDs.
Save private backups of the settings and hooks you change. Hold new submissions
and drain running work first. Run as the service owner outside a worker shell,
without board, task or DB pins. Stop at the first failed check.

## 1. EVO first: move the gateway

The gateway serves every active board. An old gateway does not advertise that
coverage, so do not move the callers first. **Restarting cycles Discord.**

1. Inspect `systemctl --user cat hermes-gateway.service` privately. Record every
   release-qualified path, including the interpreter and entry point. Stage the
   approved source and its matching environment in a fresh
   `$HOME/.local/share/hermes/releases/$SHA` using EVO's gateway release process.
   Check the staged `venv/bin/python` runs that release's `hermes --version` and
   reports the intended revision. Do not reuse Archie's release layout here.
2. Move the gateway pin to the staged release. Replace the old release prefix in
   the effective unit/overrides, preserving the shim, environment, arguments and
   working directory. If overriding `ExecStart`, clear it before supplying the
   replacement. Run `systemctl --user daemon-reload`, then
   `systemctl --user restart hermes-gateway.service`. Check `is-active`, a new
   MainPID running the intended release and Discord reconnection in the journal.
3. Check the following as the service user after startup and again just after
   another dispatch interval. Use the unit's actual Kanban root on each host:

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

## 2. Archie: stage and cut over

```sh
release="$HOME/.agents/skills/hermes-runtime-release/scripts/hermes-release.sh"
"$release" status
"$release" stage "$SHA" --repo "$REPO"
"$release" cutover "$SHA"
"$release" status
```

Cutover refuses running cards or unreadable queues. Do not force it. Resolve
any refusal, drain and retry. Save the printed rollback directory even on a
partial restart failure. Verify the wrapper, editable installation, default
unit and running processes match the new SHA. Repeat the heartbeat check above
on Archie with `.dispatcher.lock` and the default dispatcher PID.

## 3. Archie: re-pin vic-bugs in the same change

`hermes-kanban-daemon-vic-bugs.service` has independent unit settings. Inspect
`systemctl --user cat` for this unit, including `profile-and-release.conf`.
Update any separate release pin to the same SHA. If already using the stable
wrapper, verify it now selects the new SHA and that no older `WorkingDirectory`
or environment override shadows it. Preserve the default profile, `--board
vic-bugs`, the per-board `flock` and existing PID file. Then run:

```sh
systemctl --user daemon-reload
systemctl --user restart hermes-kanban-daemon-vic-bugs.service
systemctl --user show hermes-kanban-daemon-vic-bugs.service -p MainPID -p ActiveState -p WorkingDirectory
```

Check the new process's release and `.dispatcher-vic-bugs.lock` ownership and
advancing heartbeat as in step 1. Do not leave this unit running old code.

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

In `~/.config/atlas-kanban/alert-channels.json`, add `"stranded": "<approved numeric channel ID>"`
without replacing any board mappings. This channel must be authorised for IDs
from **all** boards. The default relay is `http://127.0.0.1:3100`. Both hooks
accept `--channels PATH` and `--relay URL`. Do not change `kanban.capped_alert`.
Configure the standalone default daemon's profile and, with approval for the
real Discord post, run the same command with a synthetic digest:

```sh
hermes -p default config set kanban.stranded_alert.command "$hooks/stranded_alert_discord.py"
printf '%s\n' '{"message":"Kanban delivery test. No action needed.","total":1,"alerts":[{"board":"test","task_id":"test-only"}]}' | "$hooks/stranded_alert_discord.py"
```

Require exit 0, a read-back ID and one message in the intended channel. Inspect
stderr on failure. A read-back failure may follow a successful post; check the
channel before retrying. The daemon reads the command on scans (no shell; use
absolute paths). The first scan silently baselines existing incidents; check
`hermes kanban diagnostics --stranded` separately. Subsequent scans run every
15 minutes. Do not delete the receipts database to trigger a test.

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
or `missing_skill`. Reopen submissions only when all checks pass.

## 6. Roll back

Hold submissions and drain again. Record the probe results. Undo only steps
that changed state, keeping the old releases available:

1. **Alert:** restore the previous `kanban.stranded_alert.command` with
   `hermes -p default config set`, or `hermes -p default config unset kanban.stranded_alert.command`
   if previously absent. Restore the prior channel entry and hook files. Do not
   discard receipts or assume an already sent message was withdrawn.
2. **Archie and vic-bugs together:** restore the saved vic-bugs unit/drop-in,
   run `"$release" rollback "$ROLLBACK_DIR"` using the cutover receipt, then
   `systemctl --user daemon-reload` and restart the vic-bugs unit. Verify
   `"$release" status`, both service PIDs, old paths and actual dispatch ticks.
3. **EVO last:** restore the saved gateway release pins and unit overrides,
   daemon-reload and restart `hermes-gateway.service` (cycles Discord again).
   Check the old revision, gateway dispatch logs and Discord reconnect. Older
   versions may not publish the all-board heartbeat; do not leave new guarded
   callers depending on an old gateway.
