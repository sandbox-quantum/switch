# SPIKE-1 phase A step 2: self-update proof, notes

Scratch notes, not product docs. Run on 18 Dec 2026 against a sandbox built
from `work/controller-selfupdate` at ff39bfb23c, with `proof.sh` in this folder.
The test host is `Dockerfile` here: Debian with Node 24.24 / npm 11.21, systemd as
PID 1, user `tester` with linger, sshd on 2222. It shares the sandbox desktop's
network, so the controller reaches the server at `http://localhost:8000`.
Every host command ran over SSH as `tester`.

Verdict: **go** for the install order and self-update. One no-go-grade hazard
was found next to it (5 below), and it needs a design answer before the server
names releases to real devices.

## What ran (live)

1. **Install by hand, as Console's steps 5 to 7 would** (`proof.sh install`).
   `npm install --global --ignore-scripts --prefix <base>/package-0.33.4-dev.986.g45cc1e7`
   of the published tgz (sha256 checked with `sha256sum`; signature not checked
   at this step), then `enroll --data-dir <base>`, then `install-service --data-dir <Data:>`.
   - `<base>` = `~/.local/state/switch/agent-controller/server-sandbox`.
   - `enroll` placed it in `<base>/workspace-controllers/localhost-8000/workspace-<id>`.
   - The unit `switch-agent-controller-bc6343f4` runs `<placed>/releases/current/.../cli.mjs run --data-dir <base> --workspace localhost-8000/<id> --releases-dir <placed>/releases`.
     `current` pointed at `<base>/package-986`.
   - The device came up online, version 0.33.4-dev.986, `updated_by: self`.
     Checked in the DB row and in `GET /gateway/management/controllers`.
   - It took about 6 s from download to the service starting (15:24:49.9 → 15:24:55.9),
     and the first report reached the server 2 s later.
2. **Update when the server names a newer release** (`proof.sh name 0.33.4-dev.993.gff39bfb`).
   - The sandbox's switch-core restarted with the three `CONTROLLER_RELEASE_*` settings.
   - Controller log: reconnect 21.51 → "Updating" 21.57 → "Installed … restarting" 25.28
     (download + hash + signature + npm install: 3.7 s) → exit 7 → systemd restart 30.34
     (`RestartSec=5`) → connected 31.35 → server row shows 993 at 32.28.
     **About 11 s from server up to new version reported.**
   - Afterwards: `current` → `<placed>/releases/0.33.4-dev.993.gff39bfb`, and the device API
     shows `release: {wanted: 993, running: 993, current: true}`.
3. **Wrong sha256** (named 995 with 993's hash). Refused 0.4 s after the offer:
   "has SHA-256 d2e3…, not the 4225… Switch named; it was deleted". No `.tgz` was left
   anywhere under the data folder (only npm's cache). The controller kept running 993.
   The DB `status.update` = `{state: failed, target: 995, problem: …}`.
4. **Older release named** (986 while running 993). Refused, reported as
   "older than the 0.33.4-dev.993.gff39bfb this controller runs; … install it yourself".
   Nothing was downloaded.
5. **Stable named to a dev build: device bricked.** Named `0.33.4` (stable,
   published 14 Dec) while running 0.33.4-dev.997 (built 18 Dec).
   - Semver ranks `0.33.4` above every `0.33.4-dev.N`, so the controller treated it as an
     upgrade and installed it.
   - 0.33.4 predates `--workspace` (#2652), which the unit passes, so it exited 2
     ("Unknown option '--workspace'"). The unit has `RestartPreventExitStatus=2 3 4 5 6`,
     so systemd did not restart it, and the device went offline.
   - Nothing recovers it automatically. Fixed by hand: repoint `current` at 997,
     `systemctl --user reset-failed` + restart.
6. **Device-side off switch, env file** (`proof.sh selfupdate off`).
   - `SWITCH_CONTROLLER_SELF_UPDATE=off` in a file passed with `install-service --env-file`
     (the unit then passes `--env-file` to `run`).
   - Named 997: refused with "Self-update is turned off on this machine …", reported in `status.update`.
   - `selfupdate on` (install-service without the file): it updated 993 → 997 at once.
     **12.3 s** from re-running install-service to 997 reported.
7. **After recovery**, named 998: 997 → 998 in about 10 s.

## Only read, not run

- `--no-self-update` on `run` does the same as the env var (`selfUpdateTurnedOff`, `main.ts:853`).
  The env var can also come from the process environment (e.g. a systemd drop-in).
- `--updated-by-console` also turns release-following off and makes the server name none.
- A bad signature is refused and the file deleted (`downloadVerified` → `verifyDownloadedRelease`).
  Not run: it needs an https-hosted package whose hash I control.
- A controller not under a service installs the release but keeps running the old one
  until restarted (`restart_needed`).
- Retry: a failed attempt at a version blocks that version for an hour
  (`RETRY_AFTER_MS`, kept in the store across restarts).

## Surprises

- **5 above.** "Never older" compares semver, and dev builds are named
  `<last stable>-dev.N`, so they rank *below* the stable they come after.
  - Naming a stable to dev-build devices can take them back to older code. That code may
    not understand the unit the newer code wrote, and then the device is down until
    someone fixes it on the machine.
  - The reverse holds too (read, not run): a device on stable 0.33.4 refuses every
    0.33.4-dev.N. That matters for a dev box installed with `install.sh` (stable)
    against a server that names dev builds.
- **Fixing a wrong hash for the same version waits an hour.** Named 995 with the right
  hash after the wrong one:
  - Nothing happened, and the controller logged nothing new.
  - `status.update` still showed the old hash problem.
  - The device API showed only `current: false`, with no reason.
- **Two update mechanisms disagree.** Every start of a dev build logs
  "switch-agent-controller 0.33.4 is available … Install it with: switch-agent-controller update".
  That is the GitHub-stable check, separate from the server's release, and following it
  would hit the same downgrade as 5 (read, not run).
- systemd logs each update as "Main process exited, status=7 … Failed with result
  'exit-code'", then restarts after `RestartSec=5`. Cosmetic, but it is 5 s of every update.
- The hand-installed bootstrap prefix `<base>/package-<V>` stays after the first update.
  It is outside `releases/`, so pruning never touches it. The plan's "Console removes
  spare package-* folders" is needed.
- Sandbox only: the release settings are read at start, so changing them restarts
  switch-core and briefly drops every controller (as a deploy would).

## Commands to reproduce

```bash
./proof.sh host                                   # build + start the test host
./proof.sh install                                # 986 by hand, enroll, install-service
./proof.sh watch > /tmp/journal.log &             # controller journal
./proof.sh name 0.33.4-dev.993.gff39bfb           # update
./proof.sh name 0.33.4-dev.995.g95b3c4e <wrong>   # wrong hash
./proof.sh name 0.33.4-dev.986.g45cc1e7           # older: refused
./proof.sh selfupdate off; ./proof.sh name 0.33.4-dev.997.g84b768d; ./proof.sh selfupdate on
./proof.sh state; ./proof.sh clean
```
