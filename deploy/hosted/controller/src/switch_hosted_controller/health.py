from __future__ import annotations

import argparse
import os
import stat
import tempfile
from pathlib import Path
from time import time


def _usable_dir(path: Path) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    return (
        stat.S_ISDIR(st.st_mode)
        and st.st_uid == os.getuid()
        and (st.st_mode & 0o002) == 0
        and os.access(path, os.W_OK | os.X_OK)
    )


def default_health_path() -> Path:
    state_dir = Path("/var/lib/switch-hosted")
    if _usable_dir(state_dir):
        return state_dir / "health"
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if runtime_dir and Path(runtime_dir).is_absolute() and _usable_dir(Path(runtime_dir)):
        return Path(runtime_dir) / "switch-hosted-controller" / "health"
    return Path(tempfile.gettempdir()) / f"switch-hosted-controller-{os.getuid()}" / "health"


DEFAULT_HEALTH_PATH = default_health_path()


def check_health(path: Path, max_age: float) -> int:
    if not 0 < max_age <= 3600:
        raise ValueError("--max-age must be greater than zero and at most 3600 seconds")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return 1
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or (st.st_mode & 0o002):
            return 1
        updated = float(os.read(fd, 64).decode("utf-8").strip())
    except (OSError, UnicodeDecodeError, ValueError):
        return 1
    finally:
        os.close(fd)
    return 0 if 0 <= time() - updated <= max_age else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-age", required=True, type=float)
    args = parser.parse_args()
    try:
        return check_health(DEFAULT_HEALTH_PATH, args.max_age)
    except ValueError as error:
        parser.error(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
