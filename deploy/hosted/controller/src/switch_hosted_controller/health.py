from __future__ import annotations

import argparse
import os
import stat
import tempfile
from pathlib import Path
from time import time

_STATE_DIR = Path("/var/lib/switch-hosted")


def is_safe_health_dir(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        return False
    euid = os.geteuid()
    if info.st_uid != euid and not (info.st_uid == 0 and not (info.st_mode & stat.S_IWOTH)):
        return False
    return os.access(path, os.W_OK | os.X_OK)


def default_health_path() -> Path:
    if is_safe_health_dir(_STATE_DIR):
        return _STATE_DIR / "health"
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if runtime_dir:
        candidate = Path(runtime_dir)
        try:
            rinfo = candidate.lstat()
        except OSError:
            rinfo = None
        if (
            rinfo is not None
            and candidate.is_absolute()
            and stat.S_ISDIR(rinfo.st_mode)
            and rinfo.st_uid == os.geteuid()
            and os.access(candidate, os.W_OK | os.X_OK)
        ):
            return candidate / "switch-hosted-controller" / "health"
    return Path(tempfile.gettempdir()) / f"switch-hosted-controller-{os.geteuid()}" / "health"


def check_health(path: Path, max_age: float) -> int:
    if not 0 < max_age <= 3600:
        raise ValueError("--max-age must be greater than zero and at most 3600 seconds")
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            return 1
        updated = float(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 1
    return 0 if 0 <= time() - updated <= max_age else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-age", required=True, type=float)
    args = parser.parse_args()
    try:
        return check_health(default_health_path(), args.max_age)
    except ValueError as error:
        parser.error(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
