#!/usr/bin/env python3
"""Run a Codemender security scan, fix findings, push a branch, and notify Switch rooms.

⚠️  SECURITY — INDIRECT PROMPT INJECTION

  Running this on an untrusted repository is vulnerable to indirect prompt
  injection. Sandbox is DISABLED and command approval is OFF: agent commands,
  build commands and cm verify exploit scripts run on this machine without
  asking. Code in the scanned repository could steer them. Re-enable the
  sandbox or command approval (drop --yes, or set tools.confirm_commands:
  true) unless you trust the repository.

Codemender sessions:
  FIND session  — scans the codebase, produces multiple findings (one-to-many).
  FIX session   — fixes a single finding (one-to-one).

Intended for scheduled invocation by a Switch Room task. The script is
idempotent: if a Codemender session is already running it exits cleanly.

    python scripts/codemender_scan.py \
        --log-room-id <ROOM_UUID> --pr-room-id <ROOM_UUID>

Switch rooms:
  Log room  — receives every message: progress, errors, the result JSON.
  PR room   — receives only messages a user can act on: the "Create PR"
              link for a pushed fix branch. Each is also posted to the log room.

Switch credentials are read from, in order:
  1. Environment variables: SWITCH_API_ENDPOINT, SWITCH_API_TOKEN, SWITCH_AGENT_ID
  2. A credentials JSON file at --credentials <path>
  3. Auto-discovered from .switch/agents/*.json in the repo root (Console)
     or ~/.local/state/switch/agent-controller/*/agents/*/credentials.json
     (headless agent controller)

Set by this script:
  GOOGLE_APPLICATION_CREDENTIALS  path to the service-account key

Branch lifecycle:

  1. Birth — findings found on main:
     cm report returns open findings → pull latest, create branch
     security/codemender-YYYY-MM-DD, dispatch the first cm fix.

  2. Active — on the fix branch, not yet expired:
     Each invocation: commit any changes left by the previous cm fix,
     check for remaining findings, dispatch the next one. If no findings
     remain, idle (waiting for branch to expire).

  3. Expiration — 05:00 UTC the day after the branch date:
     If expired with commits: push to origin, post a "Create PR" compare
     link and one line per fix commit to the PR room, then git checkout main.
     If expired with no commits: skip the push, just return to main.

  4. Death — back on main:
     The next invocation starts the cycle over: check for findings →
     create a new day's branch, or run a fresh scan if none exist.

  REOPENED findings and merge lag:
     Codemender scans main. If a fix PR takes longer than 24 hours to
     merge, Codemender re-scans main (where the fix hasn't landed yet),
     finds the vulnerability again, and marks it REOPENED. When the PR
     eventually merges, the script may still dispatch a fix run against
     the REOPENED finding. This is harmless: cm fix detects that the
     code is already patched, creates no changes, and marks the finding
     FIXED. The fix run wastes tokens but the working tree stays clean,
     so a PR reviewer never has to review a duplicate fix.

     This no-op behavior was observed during testing with simple
     vulnerabilities that produce "deterministic" fixes. It is unclear
     whether complex vulnerabilities — where an LLM might generate a
     slightly different fix each time — would behave the same way.

  Findings whose fixes always fail:
     A finding can fail every cm fix within seconds with
     "[permission_denied] The caller does not have permission" while fixes
     for other findings succeed. The cause is unconfirmed. In the case seen
     so far the finding came from a find session that failed at the moment
     it reported the finding, and cm stored it anyway, under a locally
     generated ID rather than the one the server reported and without the
     finding's details. Keeping such a record and listing it as OPEN is a
     cm bug. It does not fully explain the error, though: a fix run with
     gemini-3.8-flash got further on the same finding than any run with
     gemini-3.8-flash-cyber.

     cm has no command to dismiss a finding or change its status, so this
     script cannot clear it. It stays in cm report; the failed-fix guard
     below skips it after its second failed fix. Whether a later scan
     replaces it with a fixable finding is unknown — cm may match the new
     result to the old record by fingerprint.

  Guard rails:
  - Abandoned sessions are cancelled first. A session cm lists as active is
    abandoned when no cm process is running (cm leaves a killed session
    marked active in its database), or when it has had no update for 1 hour
    (a hung run, checked while a cm process is running).
  - Other active sessions cause an early exit. Abandoned ones never do, even
    if cancelling them fails.
  - Each calendar day (UTC, anchored at 05:00) gets at most one branch.
  - A finding whose fix has failed twice is skipped permanently. This also
    drops a real finding whose fixes failed for a passing reason (outage,
    quota); the only reset is cm clean, which wipes cm's local history.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_DIR = "/data/code/switch"
SA_KEY_PATH = os.path.expanduser(
    "~/.config/gcloud/switch-security-agent-service-account.json"
)
CM_PROJECT_FILE = os.path.join(REPO_DIR, ".cm_project")
CM_PROJECT_CONTENT = json.dumps(
    {
        "project_id": "ca4ae815-6447-416f-a623-b87404472120",
        "created_at": "2026-11-27T13:55:07Z",
        "name": "Switch Code Audit",
    },
    indent=2,
) + "\n"

SEVERITY_ORDER = ["CRITICAL", "HIGH", "MEDIUM", "LOW"]


PENDING_FIX_FILE = "/tmp/codemender-pending-fix.json"


@dataclass
class InvocationResult:
    return_code: int = 0
    timestamp: str = ""
    dry_run: bool = False
    actions: list[dict[str, str]] = field(default_factory=list)
    branch: str | None = None
    # None until the script queries findings; an early exit leaves them unset.
    findings_total: int | None = None
    findings_fixed: int = 0
    findings_failed: int = 0
    severity_counts: dict[str, int] | None = None
    log_paths: set[str] = field(default_factory=set)
    errors: list[str] = field(default_factory=list)
    scan_log_tail: list[str] = field(default_factory=list)

    def add_action(self, action: str, detail: str = "") -> None:
        self.actions.append({"action": action, "detail": detail})

    def to_json(self) -> str:
        d = asdict(self)
        d["log_paths"] = sorted(d["log_paths"])
        return json.dumps(d, indent=2)


def ensure_cm_project() -> None:
    """Write the .cm_project file to the repo root."""
    with open(CM_PROJECT_FILE, "w") as f:
        f.write(CM_PROJECT_CONTENT)


def remove_cm_project() -> None:
    """Remove the .cm_project file if it exists."""
    try:
        os.remove(CM_PROJECT_FILE)
    except FileNotFoundError:
        pass


@contextlib.contextmanager
def cm_project():
    """Ensure .cm_project exists for a cm command, then remove it."""
    ensure_cm_project()
    try:
        yield
    finally:
        remove_cm_project()


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--log-room-id",
        required=True,
        help="Switch room UUID that receives every message",
    )
    parser.add_argument(
        "--pr-room-id",
        required=True,
        help="Switch room UUID that receives the Create PR messages",
    )
    parser.add_argument(
        "--credentials",
        help="Path to a Switch credentials JSON file (auto-discovered if omitted)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would happen without executing",
    )
    return parser.parse_args(argv)


def _read_credentials_file(path: Path) -> dict[str, str]:
    data = json.loads(path.read_text())
    return data.get("env", {})


def _find_credentials_in(directory: Path) -> Path | None:
    if not directory.is_dir():
        return None
    for candidate in directory.glob("*.json"):
        if candidate.name == ".gitignore":
            continue
        try:
            data = json.loads(candidate.read_text())
            if "env" in data and "SWITCH_API_TOKEN" in data["env"]:
                return candidate
        except (json.JSONDecodeError, OSError):
            continue
    return None


def _discover_credentials_file() -> Path | None:
    # Console writes to <repo>/.switch/agents/<slug>.json
    found = _find_credentials_in(Path(REPO_DIR) / ".switch" / "agents")
    if found:
        return found

    # Agent controller writes to
    # ~/.local/state/switch/agent-controller/*/agents/<id>/credentials.json
    controller_root = Path.home() / ".local" / "state" / "switch" / "agent-controller"
    if controller_root.is_dir():
        for cred in controller_root.glob("*/agents/*/credentials.json"):
            try:
                data = json.loads(cred.read_text())
                if "env" in data and "SWITCH_API_TOKEN" in data["env"]:
                    return cred
            except (json.JSONDecodeError, OSError):
                continue

    return None


def load_switch_env(credentials_path: str | None) -> dict[str, str]:
    required = ["SWITCH_API_ENDPOINT", "SWITCH_API_TOKEN", "SWITCH_AGENT_ID"]

    env: dict[str, str] = {}
    for var in required:
        value = os.environ.get(var)
        if value:
            env[var] = value
    if len(env) == len(required):
        return env

    cred_path: Path | None = None
    if credentials_path:
        cred_path = Path(credentials_path)
    else:
        cred_path = _discover_credentials_file()

    if cred_path:
        file_env = _read_credentials_file(cred_path)
        for var in required:
            if var not in env and var in file_env:
                env[var] = file_env[var]

    missing = [var for var in required if var not in env]
    if missing:
        hint = (
            "Set them in the environment, pass --credentials <path>, "
            "or place a credentials file in .switch/agents/"
        )
        raise RuntimeError(
            f"Missing Switch credentials: {', '.join(missing)}. {hint}"
        )
    return env


def post_to_room(env: dict[str, str], room_id: str, content: str) -> str | None:
    """Post a message to a Switch room. Returns an error string on failure, None on success."""
    url = (
        f"{env['SWITCH_API_ENDPOINT']}/agents/{env['SWITCH_AGENT_ID']}/message"
    )
    payload = json.dumps({"room_id": room_id, "content": content}).encode()
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Authorization": f"Bearer {env['SWITCH_API_TOKEN']}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req) as resp:
            resp.read()
        return None
    except urllib.error.HTTPError as exc:
        return f"{exc} — {_http_error_detail(exc)}"
    except (urllib.error.URLError, OSError) as exc:
        return str(exc)


def _http_error_detail(exc: urllib.error.HTTPError) -> str:
    """The server's explanation from an error response body."""
    try:
        body = exc.read().decode(errors="replace")
    except OSError as read_exc:
        return f"(could not read response body: {read_exc})"
    try:
        detail = json.loads(body).get("detail")
    except (json.JSONDecodeError, AttributeError):
        detail = None
    text = str(detail) if detail else body.strip() or "(empty response body)"
    return text[:300]


@dataclass
class Notifier:
    """Posts to the log room (everything) and the PR room (actionable PRs only)."""

    env: dict[str, str]
    log_room_id: str
    pr_room_id: str
    dry_run: bool
    result: InvocationResult

    def log(self, content: str) -> None:
        if self.dry_run:
            print("[dry-run] Would post to the log room")
            return
        err = post_to_room(self.env, self.log_room_id, content)
        if err:
            self.result.errors.append(f"failed to post to log room: {err}")
            print(f"ERROR: failed to post to log room: {err}", file=sys.stderr)

    def pr(self, content: str) -> None:
        if self.dry_run:
            print("[dry-run] Would post to the PR room and the log room")
            return
        err = post_to_room(self.env, self.pr_room_id, content)
        if err is None:
            self.log(content)
            return
        self.result.errors.append(f"failed to post to PR room: {err}")
        self.result.return_code = max(self.result.return_code, 1)
        print(f"ERROR: failed to post to PR room: {err}", file=sys.stderr)
        self.log(
            f"⚠️ **Could not post to the PR room** (`{self.pr_room_id}`): {err}\n"
            "Nobody in the PR room was notified — create the PR from the link below.\n\n"
            f"{content}"
        )


def run_cmd(
    cmd: list[str],
    *,
    capture: bool = True,
    check: bool = True,
    cwd: str | None = None,
    env_override: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if env_override:
        env.update(env_override)
    return subprocess.run(
        cmd, capture_output=capture, text=True, check=check, cwd=cwd, env=env
    )


CM_LOG_DIR = Path.home() / ".codemender" / "logs"


def _extract_log_path(result: subprocess.CompletedProcess[str]) -> str | None:
    for output in (result.stdout, result.stderr):
        if not output:
            continue
        for line in output.splitlines():
            if "Session log:" in line:
                return line.split("Session log:", 1)[1].strip()
    return None


def _latest_cm_log() -> str | None:
    if not CM_LOG_DIR.is_dir():
        return None
    logs = sorted(CM_LOG_DIR.glob("*.log"), key=lambda p: p.stat().st_mtime)
    return str(logs[-1]) if logs else None


def run_cm(cmd: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
    """Run a cm CLI command with .cm_project temporarily in place."""
    with cm_project():
        return run_cmd(cmd, **kwargs)


ACTIVE_STATUSES = {"queued", "running", "pending", "waiting_for_tool", "in_progress"}

# cm session list truncates session IDs to 8 characters, which can cause
# "ambiguous session ID prefix" errors on cancel/resume. This is a cm bug.
# We read full IDs from the local state database instead.
CM_STATE_DB = Path.home() / ".codemender" / "state.db"

ACTIVE_STATUSES_SQL = tuple(s.upper() for s in ACTIVE_STATUSES)


STALE_THRESHOLD_SECONDS = 3600


@dataclass
class SessionInfo:
    session_id: str
    session_type: str
    status: str
    target: str
    created_at: str
    updated_at: str

    def is_active(self) -> bool:
        return self.status.lower() in ACTIVE_STATUSES

    def is_stale(self) -> bool:
        if not self.is_active():
            return False
        try:
            updated = datetime.fromisoformat(self.updated_at.replace("Z", "+00:00"))
            age = (datetime.now(timezone.utc) - updated).total_seconds()
            return age > STALE_THRESHOLD_SECONDS
        except (ValueError, TypeError):
            return False


def query_sessions(
    *,
    statuses: tuple[str, ...] | None = None,
    session_type: str | None = None,
) -> list[SessionInfo]:
    """Query sessions from the cm state database with full (untruncated) IDs.

    cm session list truncates IDs to 8 chars, which causes "ambiguous session ID
    prefix" errors when two full IDs share that prefix.  This is a cm bug — the
    CLI should never hand out IDs it cannot resolve back.  We work around it by
    reading the local SQLite state database directly.
    """
    if not CM_STATE_DB.is_file():
        return []
    conn = sqlite3.connect(f"{CM_STATE_DB.as_uri()}?mode=ro", uri=True)
    try:
        clauses: list[str] = []
        params: list[str] = []
        if statuses:
            placeholders = ", ".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            params.extend(statuses)
        if session_type:
            clauses.append("session_type = ?")
            params.append(session_type)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cursor = conn.execute(
            f"SELECT session_id, session_type, status, target, created_at, updated_at "
            f"FROM sessions {where} ORDER BY created_at DESC",
            params,
        )
        return [
            SessionInfo(
                session_id=row[0],
                session_type=row[1],
                status=row[2],
                target=row[3],
                created_at=row[4],
                updated_at=row[5],
            )
            for row in cursor.fetchall()
        ]
    finally:
        conn.close()


@dataclass
class CancelResult:
    cancelled: list[str] = field(default_factory=list)
    failed: list[dict[str, str]] = field(default_factory=list)


def cm_process_running() -> bool:
    """Whether any live (non-zombie) cm process exists on this machine.

    cm leaves a killed session marked active in state.db. cm session list
    shows such sessions as "expired", but by a cutoff that is built into cm
    and not documented, so this script checks for a process instead: every
    cm find and cm fix it starts is a cm process until it ends.
    """
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            if (proc / "comm").read_text().strip() != "cm":
                continue
            stat = (proc / "stat").read_text()
        except OSError:
            continue
        if stat.rsplit(")", 1)[1].split()[0] != "Z":
            return True
    return False


ABANDONED_NO_PROCESS = "no cm process running"
ABANDONED_NO_UPDATE = "no update for 1 hour"


@dataclass
class ActiveSessions:
    live: list[SessionInfo]
    abandoned: list[tuple[SessionInfo, str]]


def classify_active_sessions(dry_run: bool) -> ActiveSessions:
    """Split the sessions cm lists as active into live and abandoned ones."""
    if dry_run:
        print("[dry-run] Would check for running and abandoned Codemender sessions")
        return ActiveSessions(live=[], abandoned=[])
    sessions = query_sessions(statuses=ACTIVE_STATUSES_SQL)
    if not sessions:
        return ActiveSessions(live=[], abandoned=[])
    if not cm_process_running():
        return ActiveSessions(
            live=[], abandoned=[(s, ABANDONED_NO_PROCESS) for s in sessions]
        )
    return ActiveSessions(
        live=[s for s in sessions if not s.is_stale()],
        abandoned=[(s, ABANDONED_NO_UPDATE) for s in sessions if s.is_stale()],
    )


def cancel_abandoned_sessions(
    abandoned: list[tuple[SessionInfo, str]], notifier: Notifier
) -> CancelResult:
    cr = CancelResult()
    for s, reason in abandoned:
        cancel = run_cm(
            ["cm", "session", "cancel", s.session_id], check=False
        )
        if cancel.returncode == 0:
            cr.cancelled.append(s.session_id)
            print(f"Cancelled abandoned session ({reason}): {s.session_id}")
        else:
            error = cancel.stderr.strip()[:200]
            cr.failed.append({"id": s.session_id, "error": error})
            print(
                f"ERROR: failed to cancel abandoned session {s.session_id}: {error}",
                file=sys.stderr,
            )
    if cr.cancelled or cr.failed:
        reasons = {s.session_id: reason for s, reason in abandoned}
        parts = []
        if cr.cancelled:
            ids = ", ".join(f"`{i}` ({reasons[i]})" for i in cr.cancelled)
            parts.append(f"Cancelled {len(cr.cancelled)} abandoned session(s): {ids}")
        if cr.failed:
            failed_ids = ", ".join(f"`{f['id']}` ({reasons[f['id']]})" for f in cr.failed)
            parts.append(
                f"Failed to cancel: {failed_ids}. They no longer block this script."
            )
        notifier.log("\n".join(parts))
    return cr


MAX_FIX_FAILURES = 2


def fix_failure_counts() -> dict[str, int]:
    """Count failed fix sessions per finding ID, across all of cm's history.

    Some findings fail every fix (see "Findings whose fixes always fail" in
    the module docstring), and cm offers no way to dismiss them. Counting
    failures lets the script skip them.
    """
    counts: dict[str, int] = {}
    for s in query_sessions(statuses=("FAILED",), session_type="FIX"):
        counts[s.target] = counts.get(s.target, 0) + 1
    return counts


def split_blocked_findings(
    findings: list[dict[str, str]],
) -> tuple[list[dict[str, str]], list[tuple[dict[str, str], int]]]:
    """Split findings into fixable ones (sorted by severity) and blocked ones.

    A finding is blocked once its fix has failed MAX_FIX_FAILURES times.
    """
    if not findings:
        return [], []
    failures = fix_failure_counts()
    fixable: list[dict[str, str]] = []
    blocked: list[tuple[dict[str, str], int]] = []
    for f in sorted(findings, key=severity_key):
        count = failures.get(finding_id(f), 0)
        if count >= MAX_FIX_FAILURES:
            blocked.append((f, count))
        else:
            fixable.append(f)
    return fixable, blocked


def record_blocked_findings(
    result: InvocationResult, blocked: list[tuple[dict[str, str], int]]
) -> None:
    if not blocked:
        return
    result.add_action(
        "skip_failed_findings",
        ", ".join(f"{finding_id(f)} ({count} failed fixes)" for f, count in blocked),
    )


def record_fixable_findings(
    result: InvocationResult, fixable: list[dict[str, str]]
) -> dict[str, int]:
    counts: dict[str, int] = {}
    for f in fixable:
        sev = f.get("severity", "UNKNOWN").upper()
        counts[sev] = counts.get(sev, 0) + 1
    result.findings_total = len(fixable)
    result.severity_counts = counts
    return counts


def report_failed_fix(notifier: Notifier, result: InvocationResult) -> None:
    """Report, once, a dispatched fix that ended without changes.

    commit_completed_fix removes the pending-fix file only when the fix left
    changes behind, so a file still present here belongs to a fix that changed
    nothing. Removing it afterwards keeps the report to one per fix.
    """
    try:
        pending = json.loads(Path(PENDING_FIX_FILE).read_text())
    except FileNotFoundError:
        return
    fid = pending["finding_id"]
    latest = next(
        (s for s in query_sessions(session_type="FIX") if s.target == fid), None
    )
    status = latest.status.upper() if latest else "UNKNOWN (no fix session found)"
    if status == "FAILED":
        count = fix_failure_counts().get(fid, 0)
        if count >= MAX_FIX_FAILURES:
            outcome = (
                "skipping it permanently (see \"Findings whose fixes always "
                "fail\" in the script's docstring)."
            )
        else:
            outcome = "it will be retried."
        msg = f"Fix for `{fid}` failed ({count}/{MAX_FIX_FAILURES}) — {outcome}"
        result.findings_failed += 1
        result.errors.append(msg)
        result.add_action("fix_failed", fid)
        print(msg, file=sys.stderr)
        notifier.log(msg)
    elif status != "COMPLETED":
        msg = f"Fix for `{fid}` ended with status {status} and no changes."
        result.errors.append(msg)
        print(msg, file=sys.stderr)
        notifier.log(msg)
    os.remove(PENDING_FIX_FILE)


def pull_latest(dry_run: bool) -> None:
    if dry_run:
        print("[dry-run] Would pull latest code from origin/main")
        return
    run_cmd(["git", "fetch", "origin", "main"], cwd=REPO_DIR)
    run_cmd(["git", "checkout", "main"], cwd=REPO_DIR)
    run_cmd(["git", "reset", "--hard", "origin/main"], cwd=REPO_DIR)


CM_SCAN_LOG = "/tmp/codemender-scan.log"

_BATCH_RE = re.compile(r"\[(\d+)/(\d+) batches\]")


def scan_progress() -> str | None:
    """Parse the scan log for the last batch progress line.

    Returns e.g. '1200/3115 batches completed' or None if no progress found.
    """
    try:
        with open(CM_SCAN_LOG, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            # Read the tail — batch lines are short, 4 KB is plenty.
            f.seek(max(0, size - 4096))
            tail = f.read().decode(errors="replace")
    except FileNotFoundError:
        return None
    matches = _BATCH_RE.findall(tail)
    if not matches:
        return None
    done, total = matches[-1]
    return f"{done}/{total} batches completed"


def run_scan(dry_run: bool) -> str | None:
    """Launch cm find in the background and return the session log path.

    Output is appended to /tmp/codemender-scan.log (tail -f to follow).
    """
    if dry_run:
        print("[dry-run] Would start: cm --sandbox=false --format json --model gemini-3.8-flash-cyber find --yes .")
        return None
    ensure_cm_project()
    before = _latest_cm_log()
    env = os.environ.copy()
    env["GOOGLE_APPLICATION_CREDENTIALS"] = SA_KEY_PATH
    log = open(CM_SCAN_LOG, "a")
    log.write(f"\n--- scan started {datetime.now(timezone.utc).isoformat()} ---\n")
    log.flush()
    subprocess.Popen(
        [
            "cm",
            "--sandbox=false",
            "--format", "json",
            "--model", "gemini-3.8-flash-cyber",
            "find",
            "--yes",
            ".",
        ],
        cwd=REPO_DIR,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=log,
        start_new_session=True,
    )
    after = _latest_cm_log()
    return after if after != before else None



FINDING_STATUSES = ["OPEN", "VERIFIED", "REOPENED"]


def get_findings(dry_run: bool) -> tuple[list[dict[str, str]], str | None]:
    if dry_run:
        print("[dry-run] Would get findings from project report")
        return [], None
    cm_env = {"GOOGLE_APPLICATION_CREDENTIALS": SA_KEY_PATH}
    all_findings: list[dict[str, str]] = []
    last_log: str | None = None
    seen_ids: set[str] = set()
    for status in FINDING_STATUSES:
        result = run_cm(
            [
                "cm", "report",
                "--format", "json",
                "--status", status,
                "--sort", "severity",
            ],
            check=False,
            cwd=REPO_DIR,
            env_override=cm_env,
        )
        log = _extract_log_path(result)
        if log:
            last_log = log
        if result.returncode != 0:
            print(f"WARNING: cm report --status {status} failed: {result.stderr}", file=sys.stderr)
            continue
        try:
            data = json.loads(result.stdout)
            findings: list[dict[str, str]] = []
            if isinstance(data, list):
                findings = data
            elif isinstance(data, dict) and "findings" in data:
                findings = data["findings"]
            for f in findings:
                fid = f.get("finding_id", f.get("id", ""))
                if fid not in seen_ids:
                    seen_ids.add(fid)
                    all_findings.append(f)
        except (json.JSONDecodeError, TypeError):
            continue
    return all_findings, last_log


def finding_id(finding: dict[str, str]) -> str:
    return finding.get("id", finding.get("finding_id", "unknown"))


def severity_key(finding: dict[str, str]) -> int:
    sev = finding.get("severity", "LOW").upper()
    if sev in SEVERITY_ORDER:
        return SEVERITY_ORDER.index(sev)
    return len(SEVERITY_ORDER)


BRANCH_PREFIX = "security/codemender-"


def today_branch_name() -> str:
    now = datetime.now(timezone.utc)
    day = now if now.hour >= PUSH_HOUR_UTC else now - timedelta(days=1)
    return f"{BRANCH_PREFIX}{day.strftime('%Y-%m-%d')}"


def is_fix_branch(branch: str) -> bool:
    return branch.startswith(BRANCH_PREFIX)


PUSH_HOUR_UTC = 5


def is_branch_expired(branch: str) -> bool:
    """A fix branch is expired when it was created before today's 05:00 UTC cutoff."""
    if not is_fix_branch(branch):
        return False
    date_part = branch[len(BRANCH_PREFIX):]
    try:
        branch_date = datetime.strptime(date_part, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    now = datetime.now(timezone.utc)
    today_cutoff = now.replace(hour=PUSH_HOUR_UTC, minute=0, second=0, microsecond=0)
    if now.hour < PUSH_HOUR_UTC:
        today_cutoff -= timedelta(days=1)
    return branch_date < today_cutoff.replace(hour=0, minute=0, second=0, microsecond=0)


def create_branch(dry_run: bool) -> str:
    branch = today_branch_name()
    if dry_run:
        print(f"[dry-run] Would create branch: {branch}")
        return branch
    run_cmd(["git", "checkout", "-b", branch], cwd=REPO_DIR)
    return branch


def current_branch(dry_run: bool) -> str:
    if dry_run:
        return "main"
    result = run_cmd(["git", "branch", "--show-current"], cwd=REPO_DIR)
    return result.stdout.strip()


NEVER_COMMIT_PATHS = {".cm_project"}


def find_uncommittable_changes() -> list[str]:
    """Return changed paths that must not be committed.

    These are gitignored paths (build output, bundled dependencies) that a fix
    reached anyway, e.g. by force-adding them, plus cm's own project file.
    """
    diff = run_cmd(["git", "diff", "--name-only", "-z", "HEAD"], cwd=REPO_DIR)
    untracked = run_cmd(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"], cwd=REPO_DIR
    )
    changed = sorted(
        {p for p in (diff.stdout + untracked.stdout).split("\0") if p}
    )
    if not changed:
        return []
    check = subprocess.run(
        ["git", "check-ignore", "--no-index", "--stdin", "-z"],
        input="\0".join(changed) + "\0",
        capture_output=True,
        text=True,
        cwd=REPO_DIR,
    )
    if check.returncode not in (0, 1):
        raise RuntimeError(f"git check-ignore failed: {check.stderr.strip()}")
    ignored = {p for p in check.stdout.split("\0") if p}
    return [p for p in changed if p in ignored or p in NEVER_COMMIT_PATHS]


def commit_completed_fix(dry_run: bool) -> tuple[str | None, list[str]]:
    """Commit pending changes from a completed fix.

    Returns the commit message (None if nothing was committed) and the changed
    paths that were left out because they must not be committed.
    """
    if dry_run:
        return None, []
    status = run_cmd(["git", "status", "--porcelain"], cwd=REPO_DIR)
    if not status.stdout.strip():
        return None, []

    scope = "security"
    title = "codemender auto-fix"
    try:
        data = json.loads(Path(PENDING_FIX_FILE).read_text())
        title = data.get("title", title)
        scope = data.get("scope", scope)
    except (FileNotFoundError, json.JSONDecodeError):
        pass

    excluded = find_uncommittable_changes()
    run_cmd(["git", "add", "-A"], cwd=REPO_DIR)
    if excluded:
        in_head = run_cmd(
            ["git", "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", *excluded],
            cwd=REPO_DIR,
        )
        tracked = [p for p in in_head.stdout.split("\0") if p]
        untracked = [p for p in excluded if p not in tracked]
        # Tracked ones are restored so they don't resurface on every run;
        # new ones are only unstaged and stay on disk, hidden by .gitignore.
        if tracked:
            run_cmd(
                ["git", "restore", "--source=HEAD", "--staged", "--worktree", "--", *tracked],
                cwd=REPO_DIR,
            )
        if untracked:
            run_cmd(["git", "reset", "-q", "HEAD", "--", *untracked], cwd=REPO_DIR)

    try:
        os.remove(PENDING_FIX_FILE)
    except FileNotFoundError:
        pass

    skipped = [p for p in excluded if p not in NEVER_COMMIT_PATHS]
    staged = run_cmd(["git", "diff", "--cached", "--quiet"], cwd=REPO_DIR, check=False)
    if staged.returncode == 0:
        return None, skipped

    commit_msg = f"fix({scope}): {title}"
    if len(commit_msg) > 72:
        commit_msg = commit_msg[:69] + "..."
    run_cmd(["git", "commit", "-m", commit_msg], cwd=REPO_DIR)
    return commit_msg, skipped


def dispatch_fix(finding: dict[str, str], dry_run: bool) -> str | None:
    """Start cm fix for one finding in the background. Returns session log path."""
    fid = finding_id(finding)
    severity = finding.get("severity", "UNKNOWN").upper()
    title = finding.get("title", finding.get("summary", "unknown finding"))
    scope = finding.get("file", finding.get("location", "security"))
    scope = Path(scope).stem if scope and scope != "security" else "security"

    if dry_run:
        print(f"[dry-run] Would dispatch fix for {fid} ({severity}): {title}")
        return None

    Path(PENDING_FIX_FILE).write_text(json.dumps({
        "finding_id": fid,
        "severity": severity,
        "title": title,
        "scope": scope,
    }))

    ensure_cm_project()
    before = _latest_cm_log()
    env = os.environ.copy()
    env["GOOGLE_APPLICATION_CREDENTIALS"] = SA_KEY_PATH
    log = open(CM_SCAN_LOG, "a")
    log.write(f"\n--- fix {fid} started {datetime.now(timezone.utc).isoformat()} ---\n")
    log.flush()
    subprocess.Popen(
        [
            "cm",
            "--sandbox=false",
            "--model", "gemini-4-argon-cyber-permissive",
            "fix",
            "--yes",
            "--bypass-warning",
            "--allow-all-commands",
            fid,
        ],
        cwd=REPO_DIR,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=log,
        start_new_session=True,
    )
    after = _latest_cm_log()
    return after if after != before else None


def push_branch(branch: str, dry_run: bool) -> bool:
    if dry_run:
        print(f"[dry-run] Would push branch {branch}")
        return True
    result = run_cmd(
        ["git", "push", "-u", "origin", branch], cwd=REPO_DIR, check=False
    )
    if result.returncode != 0:
        print(f"ERROR: git push failed: {result.stderr}", file=sys.stderr)
        return False
    return True


def format_scan_notification(
    total: int, severity_counts: dict[str, int]
) -> str:
    parts = []
    for sev in SEVERITY_ORDER:
        count = severity_counts.get(sev, 0)
        if count:
            parts.append(f"{count} {sev.lower()}")
    breakdown = ", ".join(parts) if parts else "0"
    return f"Codemender scan complete — {total} finding(s) found ({breakdown})."


def _run_scan_workflow(
    args: argparse.Namespace, notifier: Notifier, result: InvocationResult
) -> None:
    # 0. Cancel abandoned sessions (no cm process, or no update for 1 hour).
    sessions = classify_active_sessions(args.dry_run)
    cr = cancel_abandoned_sessions(sessions.abandoned, notifier)
    if cr.cancelled or cr.failed:
        parts = []
        if cr.cancelled:
            parts.append(f"cancelled {len(cr.cancelled)}: {', '.join(cr.cancelled)}")
        if cr.failed:
            failed_ids = ", ".join(f["id"] for f in cr.failed)
            parts.append(f"failed to cancel: {failed_ids}")
            for f in cr.failed:
                result.errors.append(f"failed to cancel session {f['id']}: {f['error']}")
        result.add_action("cancel_abandoned_sessions", "; ".join(parts))
    else:
        result.add_action("cancel_abandoned_sessions", "none found")

    # 1. If a live session is still running, exit early. Abandoned sessions
    # never block, even when cancelling them failed.
    if sessions.live:
        ids = ", ".join(s.session_id for s in sessions.live)
        progress = scan_progress()
        detail = f"active: {ids}"
        if progress:
            detail += f" — {progress}"
        result.add_action("check_running_sessions", detail)
        msg = "Code audit still running"
        if progress:
            msg += f" ({progress})"
        msg += " — will check back next invocation."
        print(msg)
        notifier.log(msg)
        return

    result.add_action("check_running_sessions", "no active sessions")

    # 2. If on a fix branch, handle completed fix and continue.
    branch = current_branch(args.dry_run)
    result.branch = branch

    if is_fix_branch(branch):
        committed, skipped = commit_completed_fix(args.dry_run)
        if committed:
            result.add_action("commit_fix", committed)
            result.findings_fixed += 1
        if skipped:
            paths = ", ".join(skipped)
            result.add_action("skip_ignored_changes", paths)
            result.errors.append(f"fix changed gitignored paths, not committed: {paths}")
            listed = "\n".join(f"- `{p}`" for p in skipped)
            notifier.log(
                "Codemender: the last fix changed gitignored files (build output or "
                f"bundled dependencies). They were not committed:\n{listed}",
            )
        if not args.dry_run:
            report_failed_fix(notifier, result)

        # If the branch is from a previous day, push it and return to main.
        if is_branch_expired(branch):
            log_result = run_cmd(
                ["git", "log", "--reverse", "--format=%s", f"main..{branch}"],
                cwd=REPO_DIR,
            )
            fix_subjects = log_result.stdout.splitlines()
            fixed_count = len(fix_subjects)
            result.findings_fixed = fixed_count

            if fixed_count == 0:
                result.add_action("push_branch", "skipped — no fix commits")
                run_cmd(["git", "checkout", "main"], cwd=REPO_DIR)
                result.add_action("checkout_main", "expired branch had no commits")
                return

            pushed = push_branch(branch, args.dry_run)
            if pushed:
                result.add_action("push_branch", branch)
            else:
                result.add_action("push_branch", "failed")
                result.errors.append(f"git push failed for {branch}")
                result.return_code = 1
                notifier.log(f"Codemender: fixed {fixed_count} finding(s) but push failed.")
                return

            compare_url = (
                f"https://github.com/sandbox-quantum/switch/compare/main...{branch}?expand=1"
            )
            fix_lines = "\n".join(fix_subjects)
            msg = (
                f"**Codemender fix results:** {fixed_count} finding(s) fixed.\n\n"
                f"```\n{fix_lines}\n```\n\n"
                "These fixes were auto-generated by a Gemini Cyber model. "
                "Please review the PR and merge it today.\n\n"
                f"[Create PR]({compare_url})\n\n"
                "Thank you! 🙏"
            )
            print(msg)
            notifier.pr(msg)

            run_cmd(["git", "checkout", "main"], cwd=REPO_DIR)
            result.add_action("checkout_main", "daily branch pushed")
            return

        # Branch is still today — dispatch the next fix if findings remain.
        findings, report_log = get_findings(args.dry_run)
        if report_log:
            result.log_paths.add(report_log)
        fixable, blocked = split_blocked_findings(findings)
        record_blocked_findings(result, blocked)
        record_fixable_findings(result, fixable)
        remaining = len(fixable)

        if remaining > 0:
            next_finding = fixable[0]
            fid = finding_id(next_finding)
            sev = next_finding.get("severity", "UNKNOWN")
            title = next_finding.get("title", next_finding.get("summary", ""))

            fix_log = dispatch_fix(next_finding, args.dry_run)
            if fix_log:
                result.log_paths.add(fix_log)
            result.add_action("dispatch_fix", f"{fid} ({sev}): {title}")

            msg = f"Fixing: `{fid}` ({sev}) — {remaining} finding(s) remaining."
            if blocked:
                msg += f" {len(blocked)} skipped after repeated fix failures."
            if fix_log:
                msg += f"\nSession log: `{fix_log}`"
            print(msg)
            notifier.log(msg)
            return

        # No more findings for today — stay on the branch, nothing to do.
        result.add_action("get_findings", "no open findings — waiting for branch to expire")
        return

    # 3. On main — check for open findings.
    findings, report_log = get_findings(args.dry_run)
    if report_log:
        result.log_paths.add(report_log)
    fixable, blocked = split_blocked_findings(findings)
    record_blocked_findings(result, blocked)
    severity_counts = record_fixable_findings(result, fixable)
    total = len(fixable)

    if total > 0:
        result.add_action("get_findings", f"{total} open finding(s)")

        scan_msg = format_scan_notification(total, severity_counts)
        if report_log:
            scan_msg += f"\nSession log: `{report_log}`"
        print(scan_msg)
        notifier.log(scan_msg)

        pull_latest(args.dry_run)
        result.add_action("pull_latest", "reset to origin/main")

        branch = create_branch(args.dry_run)
        result.branch = branch
        result.add_action("create_branch", branch)

        first_finding = fixable[0]
        fid = finding_id(first_finding)
        sev = first_finding.get("severity", "UNKNOWN")
        title = first_finding.get("title", first_finding.get("summary", ""))

        fix_log = dispatch_fix(first_finding, args.dry_run)
        if fix_log:
            result.log_paths.add(fix_log)
        result.add_action("dispatch_fix", f"{fid} ({sev}): {title}")
        return

    # 4. No fixable findings — start a new scan.
    if blocked:
        result.add_action(
            "get_findings",
            f"no fixable findings ({len(blocked)} skipped after repeated fix failures)",
        )
    else:
        result.add_action("get_findings", "no open findings")
    pull_latest(args.dry_run)
    result.add_action("pull_latest", "reset to origin/main")

    scan_log = run_scan(args.dry_run)
    if scan_log:
        result.log_paths.add(scan_log)
    result.add_action("run_scan", "started background scan")

    msg = "Code audit started — results will be picked up on the next invocation."
    if scan_log:
        msg += f"\nSession log: `{scan_log}`"
    print(msg)
    notifier.log(msg)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    result = InvocationResult(
        timestamp=datetime.now(timezone.utc).isoformat(),
        dry_run=args.dry_run,
    )

    env: dict[str, str] | None = None
    try:
        env = load_switch_env(args.credentials)
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = SA_KEY_PATH
        notifier = Notifier(
            env=env,
            log_room_id=args.log_room_id,
            pr_room_id=args.pr_room_id,
            dry_run=args.dry_run,
            result=result,
        )
        _run_scan_workflow(args, notifier, result)
    except Exception as exc:
        result.return_code = 2
        result.errors.append(str(exc))

    try:
        with open(CM_SCAN_LOG) as f:
            result.scan_log_tail = f.readlines()[-15:]
            result.scan_log_tail = [l.rstrip("\n") for l in result.scan_log_tail]
    except FileNotFoundError:
        pass

    result_json = result.to_json()

    if env and not args.dry_run:
        err = post_to_room(env, args.log_room_id, f"```{result_json}```")
        if err:
            print(result_json)
            print(f"ERROR: failed to post results to log room: {err}", file=sys.stderr)
    else:
        print(result_json)

    print(f"exit {result.return_code}")
    return result.return_code


if __name__ == "__main__":
    sys.exit(main())
