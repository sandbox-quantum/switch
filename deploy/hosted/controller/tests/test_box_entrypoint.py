"""The box image's entrypoint (`deploy/hosted/box/image/entrypoint.sh`): what it does with the controller's exit code.

After a pause and resume, the box's controller ends as revoked (exit 3), and the entrypoint must then keep the
old identity aside and enrol afresh with the code in the box's Secret. With no code it exits, so a revoked box never
loops. Any other exit, such as 2 (a configuration error), is passed on with no re-enrolment. The real script runs
here under `sh`, with stand-ins for the controller's CLI and `node` on PATH, and its fixed code path pointed at a
temporary file. No cluster, no Switch."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ENTRYPOINT = Path(__file__).resolve().parents[2] / "box" / "image" / "entrypoint.sh"
CODE = "swce_SECRET-code-value-0123456789"

CLI = """#!/bin/sh
case "$1" in
  status) exit 0 ;;
  enroll) echo enroll >> "$FAKE_LOG"; exit 0 ;;
esac
exit 9
"""

NODE = """#!/bin/sh
echo "run" >> "$FAKE_LOG"
runs=$(cat "$FAKE_DIR/runs" 2>/dev/null || echo 0)
runs=$((runs + 1))
echo "$runs" > "$FAKE_DIR/runs"
if [ "$runs" = 1 ]; then exit "$FAKE_FIRST_RC"; fi
exit 0
"""


def _tool(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _boot(
    tmp_path: Path, first_rc: int, code: str | None
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _tool(bin_dir / "switch-agent-controller", CLI)
    _tool(bin_dir / "node", NODE)
    code_file = tmp_path / "enrol-code"
    if code is not None:
        code_file.write_text(code)
    script = tmp_path / "entrypoint.sh"
    text = ENTRYPOINT.read_text()
    assert text.count("code_file=/etc/switch/enrol/code") == 1
    script.write_text(text.replace("code_file=/etc/switch/enrol/code", f"code_file={code_file}"))
    base = tmp_path / "data" / "controller"
    (base / "state").mkdir(parents=True)
    (base / "state" / "identity").write_text("the revoked controller's state")
    log = tmp_path / "calls"
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path / "home"),
        "SWITCH_CONTROLLER_DATA_DIR": str(base),
        "SWITCH_SERVER": "https://switch.example.com",
        "SWITCH_MACHINE_NAME": "box",
        "FAKE_LOG": str(log),
        "FAKE_DIR": str(tmp_path),
        "FAKE_FIRST_RC": str(first_rc),
    }
    done = subprocess.run(["sh", str(script)], env=env, capture_output=True, text=True, timeout=30)
    calls = log.read_text().split() if log.exists() else []
    return done, calls


def test_a_revoked_run_with_a_code_keeps_the_old_state_and_enrols_again(tmp_path: Path) -> None:
    done, calls = _boot(tmp_path, first_rc=3, code=CODE)
    assert done.returncode == 0, done.stderr
    assert calls == ["run", "enroll", "run"]
    retired = list((tmp_path / "data" / "controller" / "state" / ".retired").iterdir())
    assert len(retired) == 1 and (retired[0] / "identity").exists()
    assert CODE not in done.stdout + done.stderr


def test_a_revoked_run_with_no_code_exits_without_looping(tmp_path: Path) -> None:
    done, calls = _boot(tmp_path, first_rc=3, code=None)
    assert done.returncode == 3
    assert calls == ["run"]
    assert (tmp_path / "data" / "controller" / "state" / "identity").exists()


@pytest.mark.parametrize("rc", [2, 1])
def test_any_other_exit_is_passed_on_with_no_new_enrolment(tmp_path: Path, rc: int) -> None:
    """Why the controller must end a revoked-and-wiped start with 3, not 2."""
    done, calls = _boot(tmp_path, first_rc=rc, code=CODE)
    assert done.returncode == rc
    assert calls == ["run"]
    assert (tmp_path / "data" / "controller" / "state" / "identity").exists()


def test_every_controller_command_the_entrypoint_runs_is_in_box_mode():
    """The controller refuses to run in a box without --box (box-mode.ts), so every command here passes it."""
    text = ENTRYPOINT.read_text()
    commands = [
        line
        for line in text.splitlines()
        if "switch-agent-controller " in line or '"$cli" run' in line
    ]
    controller_calls = [c for c in commands if not c.lstrip().startswith(("#", "cli="))]
    assert controller_calls, "no controller command found"
    for line in controller_calls:
        assert "--box" in line, line


def test_the_image_carries_the_box_marker_root_owned_and_read_only():
    dockerfile = (ENTRYPOINT.parent / "Dockerfile").read_text()
    assert "> /etc/switch/box" in dockerfile
    assert "chown 0:0 /etc/switch/box && chmod 0444 /etc/switch/box" in dockerfile
    # Made before the image drops to the box's own user, so the user can't own it.
    assert dockerfile.index("/etc/switch/box") < dockerfile.index("USER 2000:2000")


# ---- the first enrol's retry ----

# A controller CLI for a box not yet enrolled: `status` fails until an `enroll` succeeds (or `FAKE_ENROLLED_ON_FAIL`
# says a failed try was taken by Switch after all). Each `enroll` exits with the next code in `FAKE_ENROLL_RCS`, and
# logs the code it was given, so a test sees it re-read the file on every try.
FRESH_CLI = """#!/bin/sh
case "$1" in
  status)
    [ -e "$FAKE_DIR/enrolled" ] && exit 0
    exit 1 ;;
  enroll)
    n=$(cat "$FAKE_DIR/tries" 2>/dev/null || echo 0)
    n=$((n + 1))
    echo "$n" > "$FAKE_DIR/tries"
    code=""
    while [ $# -gt 0 ]; do [ "$1" = "--code" ] && code=$2; shift; done
    echo "enroll:$code" >> "$FAKE_LOG"
    rc=$(echo "$FAKE_ENROLL_RCS" | cut -d, -f"$n")
    rc=${rc:-0}
    if [ "$rc" = 0 ] || [ "${FAKE_ENROLLED_ON_FAIL:-}" = "$n" ]; then : > "$FAKE_DIR/enrolled"; fi
    exit "$rc" ;;
esac
exit 9
"""

RUN_NODE = """#!/bin/sh
echo run >> "$FAKE_LOG"
exit 0
"""

# Waits are logged, not slept, so the tests take no time. A fake clock (`date +%s`) moves on by each wait, and by
# `FAKE_TRY_S` for each enrol try; the code file is swapped on the first wait.
SLEEP = """#!/bin/sh
echo "sleep:$1" >> "$FAKE_LOG"
now=$(cat "$FAKE_DIR/clock")
echo $((now + $1)) > "$FAKE_DIR/clock"
if [ -n "${FAKE_NEXT_CODE:-}" ]; then printf %s "$FAKE_NEXT_CODE" > "$FAKE_CODE_FILE"; fi
"""

DATE = """#!/bin/sh
cat "$FAKE_DIR/clock"
"""

# Runs the real `timeout` on the CLI stand-in, which first spends `FAKE_TRY_S` of fake time, or, for the try numbered
# `FAKE_HANG_ON`, really hangs (`/bin/sleep`), so the per-try cut-off is exercised for real.
TIMEOUT = """#!/bin/sh
now=$(cat "$FAKE_DIR/clock")
echo $((now + ${FAKE_TRY_S:-0})) > "$FAKE_DIR/clock"
n=$(($(cat "$FAKE_DIR/tries" 2>/dev/null || echo 0) + 1))
if [ "${FAKE_HANG_ON:-}" = "$n" ]; then
  echo "$n" > "$FAKE_DIR/tries"
  echo "hang" >> "$FAKE_LOG"
  exec "$REAL_TIMEOUT" "$1" "$2" "$3" "$REAL_SLEEP" 30  # -k <grace> <limit>, then a command that never answers
fi
exec "$REAL_TIMEOUT" "$@"
"""


def _first_boot(
    tmp_path: Path,
    enroll_rcs: list[int],
    *,
    retry_s: int | None = None,
    enrolled_on_fail: int | None = None,
    next_code: str | None = None,
    try_s: int = 0,
    hang_on: int | None = None,
    per_try_s: int | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _tool(bin_dir / "switch-agent-controller", FRESH_CLI)
    _tool(bin_dir / "node", RUN_NODE)
    _tool(bin_dir / "sleep", SLEEP)
    _tool(bin_dir / "date", DATE)
    _tool(bin_dir / "timeout", TIMEOUT)
    (tmp_path / "clock").write_text("1000")
    code_file = tmp_path / "enrol-code"
    code_file.write_text("swce_first")
    script = tmp_path / "entrypoint.sh"
    script.write_text(
        ENTRYPOINT.read_text().replace("code_file=/etc/switch/enrol/code", f"code_file={code_file}")
    )
    log = tmp_path / "calls"
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path / "home"),
        "SWITCH_CONTROLLER_DATA_DIR": str(tmp_path / "data" / "controller"),
        "SWITCH_SERVER": "https://switch.example.com",
        "SWITCH_MACHINE_NAME": "box",
        "FAKE_LOG": str(log),
        "FAKE_DIR": str(tmp_path),
        "FAKE_CODE_FILE": str(code_file),
        "FAKE_ENROLL_RCS": ",".join(str(rc) for rc in enroll_rcs),
        "FAKE_TRY_S": str(try_s),
        "REAL_TIMEOUT": shutil.which("timeout") or "timeout",
        "REAL_SLEEP": shutil.which("sleep") or "sleep",
    }
    if hang_on is not None:
        env["FAKE_HANG_ON"] = str(hang_on)
    if per_try_s is not None:
        env["SWITCH_ENROL_TRY_S"] = str(per_try_s)
    if retry_s is not None:
        env["SWITCH_ENROL_RETRY_S"] = str(retry_s)
    if enrolled_on_fail is not None:
        env["FAKE_ENROLLED_ON_FAIL"] = str(enrolled_on_fail)
    if next_code is not None:
        env["FAKE_NEXT_CODE"] = next_code
    done = subprocess.run(["sh", str(script)], env=env, capture_output=True, text=True, timeout=30)
    calls = log.read_text().split() if log.exists() else []
    return done, calls


def test_a_first_enrol_that_fails_is_tried_again_with_growing_waits(tmp_path: Path) -> None:
    """Squid refusing the new box at first (exit 1) no longer ends the container: it waits and tries again, and the
    controller runs once an enrol goes through."""
    done, calls = _first_boot(tmp_path, [1, 1, 1, 0])
    assert done.returncode == 0, done.stderr
    assert calls == [
        "enroll:swce_first", "sleep:2",
        "enroll:swce_first", "sleep:4",
        "enroll:swce_first", "sleep:8",
        "enroll:swce_first", "run",
    ]  # fmt: skip
    assert done.stderr.count("enrolment failed (exit 1); trying again") == 3


def test_the_code_is_read_again_on_every_try(tmp_path: Path) -> None:
    done, calls = _first_boot(tmp_path, [1, 0], next_code="swce_second")
    assert done.returncode == 0, done.stderr
    assert calls == ["enroll:swce_first", "sleep:2", "enroll:swce_second", "run"]


def test_waits_stop_growing_at_15_seconds_and_it_gives_up_after_the_budget(tmp_path: Path) -> None:
    done, calls = _first_boot(tmp_path, [1] * 20)
    assert done.returncode == 1
    sleeps = [int(c.split(":")[1]) for c in calls if c.startswith("sleep:")]
    assert sleeps[:4] == [2, 4, 8, 15] and set(sleeps[3:]) == {15}
    # About 2 minutes of waiting in all, then one last try, and no controller run.
    assert 120 <= sum(sleeps) < 135
    assert calls[-1].startswith("enroll:") and "run" not in calls
    assert "giving up" in done.stderr


def test_a_refused_code_is_not_tried_again(tmp_path: Path) -> None:
    """Exit 2: Switch refused the code (invalid, expired, used). Waiting won't help, so it ends at once."""
    done, calls = _first_boot(tmp_path, [2])
    assert done.returncode == 2
    assert calls == ["enroll:swce_first"]
    assert "not trying again" in done.stderr


def test_a_failed_try_that_saved_the_identity_is_not_tried_again(tmp_path: Path) -> None:
    """The try saved the box's identity and then failed on a later step: `status` says the box is enrolled, so it
    carries on rather than spending a refused retry on the used code. (A try whose answer never arrived saves
    nothing, so `status` can't see it: that box is refused on its next try, a known gap.)"""
    done, calls = _first_boot(tmp_path, [1], enrolled_on_fail=1)
    assert done.returncode == 0, done.stderr
    assert calls == ["enroll:swce_first", "run"]


def test_the_retry_budget_can_be_set(tmp_path: Path) -> None:
    done, calls = _first_boot(tmp_path, [1, 1, 1], retry_s=5)
    assert done.returncode == 1
    assert [c for c in calls if c.startswith("sleep:")] == ["sleep:2", "sleep:4"]


def test_the_code_is_never_printed_on_a_retry(tmp_path: Path) -> None:
    done, _ = _first_boot(tmp_path, [1, 0])
    assert "swce_first" not in done.stdout + done.stderr


def test_the_budget_is_counted_by_the_clock_including_each_try(tmp_path: Path) -> None:
    """Slow tries count too: with each try taking 40 s, 120 s is spent after three tries and two short waits."""
    done, calls = _first_boot(tmp_path, [1] * 20, try_s=40)
    assert done.returncode == 1
    assert [c for c in calls if c.startswith("sleep:")] == ["sleep:2", "sleep:4"]
    assert "giving up" in done.stderr


def test_a_try_that_hangs_is_cut_off_and_tried_again(tmp_path: Path) -> None:
    """A connection that opens and then stalls never ends the try on its own: `timeout` cuts it off (124) and the
    next try goes ahead."""
    done, calls = _first_boot(tmp_path, [0, 0], hang_on=1, per_try_s=1)
    assert done.returncode == 0, done.stderr
    assert calls[:2] == ["hang", "sleep:2"]
    assert calls[-1] == "run"
    assert "enrolment failed (exit 124)" in done.stderr
