from __future__ import annotations

import argparse
import os
import stat
from pathlib import Path
from time import time

HEALTH_ENV = "SWITCH_HOSTED_CONTROLLER_HEALTH_PATH"
DEFAULT_HEALTH_PATH = Path("/var/lib/switch-hosted/health")


def is_secure_dir(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode) or (st.st_mode & (stat.S_IWOTH | stat.S_ISVTX)):
        return False
    # Accept either a directory owned by the controller user or a root-owned
    # volume mount whose group matches our effective GID (e.g. Kubernetes PVCs
    # mounted with `fsGroup`).
    return st.st_uid == os.geteuid() or (st.st_uid == 0 and st.st_gid == os.getegid())


def ensure_secure_dir(directory: Path) -> None:
    if not directory.is_absolute() or "\x00" in str(directory):
        raise PermissionError(f"insecure health directory: {directory}")
    existing = directory
    while not existing.exists() and not existing.is_symlink() and existing != existing.parent:
        existing = existing.parent
    if not is_secure_dir(existing):
        raise PermissionError(f"insecure health directory: {directory}")
    if existing != directory:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not is_secure_dir(directory):
        raise PermissionError(f"insecure health directory: {directory}")


def default_health_path() -> Path:
    configured = os.environ.get(HEALTH_ENV)
    if configured and "\x00" not in configured:
        candidate_path = Path(configured)
        if candidate_path.is_absolute():
            return candidate_path
    if is_secure_dir(DEFAULT_HEALTH_PATH.parent):
        return DEFAULT_HEALTH_PATH
    for candidate in (os.environ.get("XDG_RUNTIME_DIR"), f"/run/user/{os.geteuid()}"):
        if candidate and "\x00" not in candidate:
            runtime_dir = Path(candidate)
            if runtime_dir.is_absolute() and is_secure_dir(runtime_dir):
                return runtime_dir / "switch-hosted-controller" / "health"
    return DEFAULT_HEALTH_PATH


def check_health(path: Path, max_age: float) -> int:
    if not 0 < max_age <= 3600:
        raise ValueError("--max-age must be greater than zero and at most 3600 seconds")
    if not path.is_absolute() or "\x00" in str(path) or not is_secure_dir(path.parent):
        return 1
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            file_stat = os.fstat(fd)
            if (
                not stat.S_ISREG(file_stat.st_mode)
                or file_stat.st_uid != os.geteuid()
                or file_stat.st_mode & stat.S_IWOTH
            ):
                return 1
            updated = float(os.read(fd, 64).decode("utf-8").strip())
        finally:
            os.close(fd)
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
