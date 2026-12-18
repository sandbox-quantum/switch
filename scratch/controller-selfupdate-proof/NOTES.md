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

# Step 2: the start guard, live checks

Run on 18 Dec 2026 on the same sandbox and test host, against the code as
pushed (plan revision 4.1's revert). The controller was a branch build packed
locally with its version stamped `0.33.4-dev.100.gbranch` (in a scratch copy
of package.json, never committed), so that published dev releases rank above
it. It was installed afresh with `proof.sh install <tgz>`. Nobody touched the
host in checks 1 and 2. Check 3 restarts the host on purpose.

## Check 1: the exact case (`proof.sh name 0.33.4`)

- 16:45:48.35 the guard is armed, `current` moves, and the branch build exits 7.
- 16:45:53.59 0.33.4 starts. 16:45:54.09 it exits 2 on
  "Unknown option '--workspace'".
- 16:45:55.09 the guard reverts, with the store kept (same schema).
  16:45:55.13 the service starts on the branch build. 16:45:55.90 it reports
  "0.33.4 was installed but did not start (exit code 2). This device went
  back to 0.33.4-dev.100.gbranch."
- **About 1.0 s from the bad exit to the old release running again.**
- The device page in the sandbox's Console says "Controller: update failed"
  with that sentence. The screenshot is from the first run of this check, on
  the pre-4.1 build: same flow, same message.

## Check 2: the deadline, with a staged WAL write (`proof.sh name 0.33.4-dev.998.gd043cf2`)

- 16:46:32.26 the guard is armed. 16:46:38.17 998 is connected to Switch.
  It never confirms, because published releases don't know the marker.
- 16:46:42.67 `wal-poke.sh write` stands in for a newer release moving the
  store on. Through SQLite in WAL mode it inserts a row and raises
  `user_version` 3 → 4.
- 16:48:34.44 the guard reverts, 122.2 s after it was armed (120 s plus the
  poll).
  - It reads schema 4 > 3 and decides `restore`.
  - It repoints `current`, puts the old set aside, renames the snapshot in,
    and checks the result.
  - 16:48:34.50 the service starts on the branch build. 16:48:35.25 it is
    connected.
- `wal-poke.sh read` afterwards: `user_version` 3, `integrity_check` ok, the
  row gone, and the attempt saved with "did not reach Switch within 120
  seconds", `hold: day`.
- `store-before-revert-<attempt>/` holds `controller.db`, `-wal` and `-shm`.
- Its `-wal` is empty. 998 was stopped cleanly and checkpointed on the way
  out, so the old file itself holds the poke. The case of a killed release
  with a full `-wal` beside the file is covered by unit tests, not live.

## Check 3: a host restart inside the window (`proof.sh name 0.33.4-dev.997.g84b768d`)

- 16:49:26.18 the guard is armed. 16:49:32.16 997 is connected.
- 16:49:41.44 `docker restart spike1-host-opus` (systemd shuts down and
  boots again).
- 16:49:42.71 at boot, the guard unit and the service start together. The
  guard is `Type=simple` and doesn't hold either up. 16:49:43.68 997 is
  connected again.
- 16:51:44.43 the guard reverts, 121.7 s after its own start at boot, which is
  138 s after it was first armed. So the window started again from the guard's
  start, not from the marker's `at`.
- 16:51:45.81 the branch build is connected and reports why.
- Afterwards the guard unit file is gone, along with the marker and the
  snapshot.

## Not run live

- The good case, a new release that confirms, can't run yet: the target must
  be a signed release that has the guard. Unit tests cover it (the confirm
  path, and that no offer is taken before it).
- Three restarts beyond the hand-over, a person stopping the service, and a
  kill of the guard partway through a revert: unit tests only. The revert is
  killed after each of its eight steps and run again.

# Step 5: install-release, live check

Run on 18 Dec 2026, 17:28. The bootstrap was a branch build (packed at
its own 0.1.1), standing in for the bundle Console uploads. Commands are in
`proof.sh install_release`.

- `install-release` of published 0.33.4-dev.1002 into
  `<base>/package-0.33.4-dev.1002.ga99bd0c` took 3.2 s (download, hash,
  signature, npm). It printed the package's `cli.mjs`. `enroll --data-dir
  <base>` and `install-service` from that CLI followed.
- The result matches step 1's hand install: unit
  `switch-agent-controller-bc6343f4` running through
  `<placed>/releases/current`, with `current` pointing at the package. The
  device was online on 1002, `updated_by: self`, about 5.5 s after
  `install-release` started.
- `<base>` holds only `package-<V>`, `workspace-controllers` and
  `enroll.out`. No temporary folder or download is left.
- With a wrong hash it refused: "has SHA-256 0791…, not the 4225… Switch
  named; it was deleted". Nothing under `<base>` but the empty `<base>`
  folder itself, which `install-release` makes for its work folder.
