"""Pure stdlib client wrapping a warm `fondue serve` subprocess (protocol v1).

Features:
- Performs `ping` with `protocol_version: 1` handshake on startup.
- Dedicated reader thread + queue for deterministic per-RPC timeouts.
- Child stderr drained to a TemporaryFile so `fondue serve` never blocks on pipe buffers.
- Automatic restart + re-handshake + single retry on child crash, EOF, or timeout.
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any


def resolve_default_fondue_bin() -> Path:
    env_bin = os.environ.get("FONDUE_BIN")
    if env_bin:
        return Path(env_bin)
    on_path = shutil.which("fondue")
    if on_path:
        return Path(on_path)
    sibling = (
        Path(__file__).resolve().parents[3]
        / "hoot"
        / "services"
        / "aispm"
        / "inventory"
        / "fondue"
        / "target"
        / "release"
        / "fondue"
    )
    return sibling


DEFAULT_FONDUE_BIN = resolve_default_fondue_bin()
PROTOCOL_VERSION = 1


class FondueError(RuntimeError):
    """Raised when `fondue serve` returns an RPC error or fails unrecoverably."""


class FondueClient:
    """Thread-safe newline-delimited JSON-RPC client for `fondue serve`."""

    def __init__(
        self,
        fondue_bin: str | Path = DEFAULT_FONDUE_BIN,
        *,
        timeout_s: float = 15.0,
        cache_path: str | Path | None = None,
    ) -> None:
        self.fondue_bin = str(fondue_bin)
        self.timeout_s = timeout_s
        self.cache_path = str(cache_path) if cache_path is not None else None
        self.restart_count = 0
        self._lock = threading.Lock()
        self._next_id = 1
        self._proc: subprocess.Popen[str] | None = None
        self._stderr_file: Any = None
        self._resp_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._reader_thread: threading.Thread | None = None
        self._closed = False
        self._start_locked()

    def __enter__(self) -> FondueClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @property
    def pid(self) -> int | None:
        with self._lock:
            return self._proc.pid if self._proc is not None else None

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._stop_locked()

    def _stop_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass
            except OSError:
                pass
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
        if self._stderr_file is not None:
            try:
                self._stderr_file.close()
            except OSError:
                pass
            self._stderr_file = None

    def _reader_loop(
        self,
        stdout: Any,
        resp_queue: queue.Queue[dict[str, Any] | None],
    ) -> None:
        try:
            for line in stdout:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    resp_queue.put(json.loads(raw))
                except json.JSONDecodeError as exc:
                    resp_queue.put(
                        {
                            "id": None,
                            "ok": False,
                            "error": f"invalid JSON from fondue serve: {exc}: {raw[:200]}",
                        }
                    )
        except (OSError, ValueError):
            pass
        finally:
            resp_queue.put(None)

    def _start_locked(self) -> None:
        self._stop_locked()
        stderr_file = tempfile.TemporaryFile(mode="w+b")
        resp_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
        proc = subprocess.Popen(
            [self.fondue_bin, "serve"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr_file,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        reader = threading.Thread(
            target=self._reader_loop,
            args=(proc.stdout, resp_queue),
            daemon=True,
            name="fondue-serve-reader",
        )
        reader.start()
        self._proc = proc
        self._stderr_file = stderr_file
        self._resp_queue = resp_queue
        self._reader_thread = reader

        # Protocol v1 handshake.
        result = self._rpc_once_locked(
            "ping",
            {"protocol_version": PROTOCOL_VERSION},
            timeout_s=self.timeout_s,
        )
        if result.get("protocol_version") != PROTOCOL_VERSION:
            self._stop_locked()
            raise FondueError(
                f"unexpected fondue protocol_version: {result!r} (expected {PROTOCOL_VERSION})"
            )

    def _read_stderr_tail_locked(self, limit: int = 1000) -> str:
        if self._stderr_file is None:
            return ""
        try:
            self._stderr_file.flush()
            self._stderr_file.seek(0)
            data = self._stderr_file.read()
            return data.decode("utf-8", errors="replace")[-limit:]
        except OSError:
            return ""

    def _drain_stale_locked(self) -> None:
        while True:
            try:
                self._resp_queue.get_nowait()
            except queue.Empty:
                break

    def _rpc_once_locked(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout_s: float,
    ) -> dict[str, Any]:
        proc = self._proc
        if proc is None or proc.poll() is not None or proc.stdin is None:
            tail = self._read_stderr_tail_locked()
            raise BrokenPipeError(f"fondue serve is not running (stderr={tail!r})")

        self._drain_stale_locked()
        req_id = self._next_id
        self._next_id += 1
        payload = json.dumps({"id": req_id, "method": method, "params": params})
        try:
            proc.stdin.write(payload + "\n")
            proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as exc:
            tail = self._read_stderr_tail_locked()
            raise BrokenPipeError(
                f"failed writing to fondue serve: {exc} (stderr={tail!r})"
            ) from exc

        deadline = time.monotonic() + timeout_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"fondue RPC {method!r} timed out after {timeout_s:.2f}s"
                )
            try:
                resp = self._resp_queue.get(timeout=remaining)
            except queue.Empty as exc:
                raise TimeoutError(
                    f"fondue RPC {method!r} timed out after {timeout_s:.2f}s"
                ) from exc
            if resp is None:
                tail = self._read_stderr_tail_locked()
                raise BrokenPipeError(
                    f"fondue serve exited unexpectedly (stderr={tail!r})"
                )
            if resp.get("id") not in (None, req_id):
                # Discard out-of-order stale response from an earlier timed-out call.
                continue
            if not resp.get("ok", False):
                raise FondueError(f"fondue RPC {method!r} error: {resp.get('error')}")
            result = resp.get("result")
            return result if isinstance(result, dict) else {"value": result}

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Execute an RPC against `fondue serve`, restarting once on crash/timeout."""
        effective_timeout = self.timeout_s if timeout_s is None else timeout_s
        req_params = dict(params or {})
        with self._lock:
            if self._closed:
                raise FondueError("FondueClient is closed")
            try:
                return self._rpc_once_locked(
                    method,
                    req_params,
                    timeout_s=effective_timeout,
                )
            except (BrokenPipeError, TimeoutError, OSError) as first_err:
                self.restart_count += 1
                self._start_locked()
                try:
                    return self._rpc_once_locked(
                        method,
                        req_params,
                        timeout_s=effective_timeout,
                    )
                except (BrokenPipeError, TimeoutError, OSError) as second_err:
                    raise FondueError(
                        f"fondue RPC {method!r} failed after restart "
                        f"(first={first_err}; second={second_err})"
                    ) from second_err

    def _with_cache(
        self, params: dict[str, Any], cache_path: str | Path | None
    ) -> dict[str, Any]:
        effective = str(cache_path) if cache_path is not None else self.cache_path
        if effective is not None:
            params["cache_path"] = effective
        return params

    def ping(self, protocol_version: int = PROTOCOL_VERSION) -> dict[str, Any]:
        return self.call("ping", {"protocol_version": protocol_version})

    def guard_check(
        self,
        code: str,
        *,
        language: str = "python",
        tool_policies: list[dict[str, Any]] | None = None,
        limits: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "language": language,
            "code": code,
            "tool_policies": tool_policies or [],
        }
        if limits is not None:
            params["limits"] = limits
        return self.call("guard_check", params)

    def index_update(
        self,
        repo_root: str | Path,
        *,
        files: list[str] | None = None,
        graph_sha: str | None = None,
        cache_path: str | Path | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"repo_root": str(repo_root)}
        if files is not None:
            params["files"] = files
        if graph_sha is not None:
            params["graph_sha"] = graph_sha
        return self.call("index_update", self._with_cache(params, cache_path))

    def index_meta(
        self,
        repo_root: str | Path,
        *,
        graph_sha: str | None = None,
        cache_path: str | Path | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"repo_root": str(repo_root)}
        if graph_sha is not None:
            params["graph_sha"] = graph_sha
        return self.call("index_meta", self._with_cache(params, cache_path))

    def index_subsystem_map(
        self,
        repo_root: str | Path,
        *,
        max_tokens: int = 1000,
        cache_path: str | Path | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"repo_root": str(repo_root), "max_tokens": max_tokens}
        return self.call("index_subsystem_map", self._with_cache(params, cache_path))

    def index_neighbors(
        self,
        repo_root: str | Path,
        file: str,
        *,
        direction: str = "both",
        max_hops: int = 1,
        cache_path: str | Path | None = None,
    ) -> dict[str, Any]:
        # Accept friendly aliases while emitting canonical fondue wire values.
        dir_map = {"imported_by": "incoming", "imports": "outgoing"}
        canonical_dir = dir_map.get(direction, direction)
        params: dict[str, Any] = {
            "repo_root": str(repo_root),
            "file": file,
            "direction": canonical_dir,
            "max_hops": max_hops,
        }
        return self.call("index_neighbors", self._with_cache(params, cache_path))

    def index_symbols(
        self,
        repo_root: str | Path,
        *,
        file: str | None = None,
        query: str | None = None,
        kind: str | None = None,
        limit: int = 50,
        cache_path: str | Path | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"repo_root": str(repo_root), "limit": limit}
        if file is not None:
            params["file"] = file
        if query is not None:
            params["query"] = query
        if kind is not None:
            params["kind"] = kind
        return self.call("index_symbols", self._with_cache(params, cache_path))

    def index_hops(
        self,
        repo_root: str | Path,
        read_files: list[str],
        edited_files: list[str],
        *,
        max_hops: int = 6,
        cache_path: str | Path | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "repo_root": str(repo_root),
            "read_files": read_files,
            "edited_files": edited_files,
            "max_hops": max_hops,
        }
        res = self.call("index_hops", self._with_cache(params, cache_path))
        if isinstance(res, list):
            return res
        val = res.get("value")
        return val if isinstance(val, list) else []
