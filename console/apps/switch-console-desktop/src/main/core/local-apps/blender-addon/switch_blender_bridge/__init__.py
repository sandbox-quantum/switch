"""Switch Bridge addon for Blender 4.x.

Reverse-connects to Switch Console's Local Tool Broker over loopback WebSocket
and executes incoming tool calls safely on Blender's main thread.
"""

from __future__ import annotations

import os
import queue
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import bpy  # type: ignore[import-not-found]
from bpy.app.handlers import persistent  # type: ignore[import-not-found]

from . import tools
from .ws_client import BrokerConnectionWorker

bl_info = {
    "name": "Switch Console Bridge",
    "author": "Switch",
    "version": (0, 1, 0),
    "blender": (4, 0, 0),
    "location": "View3D > Sidebar > Switch",
    "description": "Connects Blender to Switch Console for AI agent orchestration.",
    "category": "System",
}

PLUGIN_VERSION = "0.1.0"
PROTOCOL_VERSION = 1

_INSTANCE_ID = f"blender-{os.getpid()}-{uuid.uuid4().hex[:6]}"
_WORK_QUEUE: queue.Queue[tuple[str, dict[str, Any], float, int]] = queue.Queue()
_QUEUE_LOCK = threading.Lock()
_CONNECTION_GEN = 0
_WORKER: BrokerConnectionWorker | None = None
_TIMER_REGISTERED = False
_SNAPSHOT_LOCK = threading.Lock()
_REGISTRATION_SNAPSHOT: dict[str, Any] = {}


def _blend_filepath() -> str | None:
    # During addon registration Blender restricts bpy.data to a _RestrictData
    # wrapper without `filepath`, so read it defensively and refresh later
    # from the timer, which runs with full data access.
    try:
        return getattr(bpy.data, "filepath", None) or None
    except Exception:
        return None


def _blend_is_dirty() -> bool:
    try:
        return bool(getattr(bpy.data, "is_dirty", False))
    except Exception:
        return False


def _refresh_registration_snapshot() -> dict[str, Any]:
    """Capture registration metadata safely on Blender's main thread."""
    filepath = _blend_filepath()
    snapshot = {
        "instanceId": _INSTANCE_ID,
        "app": "blender",
        "appVersion": ".".join(str(x) for x in getattr(bpy.app, "version", ())),
        "pluginVersion": PLUGIN_VERSION,
        "protocolVersion": PROTOCOL_VERSION,
        "pid": os.getpid(),
        "mode": "headless" if getattr(bpy.app, "background", False) else "gui",
        "projectPath": filepath,
        "projectName": Path(filepath).name if filepath else None,
        "capabilities": [
            "viewport_capture",
            "render_preview",
            "undo_transactions",
            "python_exec",
        ],
    }
    with _SNAPSHOT_LOCK:
        _REGISTRATION_SNAPSHOT.clear()
        _REGISTRATION_SNAPSHOT.update(snapshot)
    return snapshot


def _build_registration() -> dict[str, Any]:
    """Return the latest main-thread registration snapshot (safe from worker thread)."""
    with _SNAPSHOT_LOCK:
        return dict(_REGISTRATION_SNAPSHOT)


def _clear_work_queue() -> None:
    global _CONNECTION_GEN
    with _QUEUE_LOCK:
        _CONNECTION_GEN += 1
        while True:
            try:
                _WORK_QUEUE.get_nowait()
            except queue.Empty:
                break


def _on_worker_disconnect() -> None:
    _clear_work_queue()


def _enqueue_tool_call(request_id: str, params: dict[str, Any]) -> None:
    try:
        timeout_s = max(0.0, float(params.get("timeoutMs", 30_000)) / 1000.0)
    except (TypeError, ValueError):
        timeout_s = 30.0
    deadline = time.monotonic() + timeout_s
    with _QUEUE_LOCK:
        gen = _CONNECTION_GEN
        _WORK_QUEUE.put((request_id, params, deadline, gen))


def _drain_work_queue() -> float | None:
    if _WORKER is None:
        return None
    previous_path = _REGISTRATION_SNAPSHOT.get("projectPath")
    snapshot = _refresh_registration_snapshot()
    if snapshot["projectPath"] != previous_path and _WORKER.connected:
        _WORKER.send_state_changed(
            {
                "instanceId": _INSTANCE_ID,
                "projectPath": snapshot["projectPath"],
                "projectName": snapshot["projectName"],
                "dirty": _blend_is_dirty(),
            }
        )
    while True:
        try:
            request_id, params, deadline, gen = _WORK_QUEUE.get_nowait()
        except queue.Empty:
            break
        with _QUEUE_LOCK:
            current_gen = _CONNECTION_GEN
        if gen != current_gen:
            continue
        if time.monotonic() > deadline:
            _WORKER.send_tool_result(
                request_id,
                {
                    "ok": False,
                    "errorCode": "MAIN_THREAD_TIMEOUT",
                    "errorMessage": "Tool call expired before executing on Blender main thread.",
                },
            )
            continue
        try:
            tool_name = str(params.get("name", ""))
            args = params.get("args") or {}
            result = tools.dispatch_tool_call(tool_name, args, params)
            _WORKER.send_tool_result(request_id, result)
        except Exception as exc:
            _WORKER.send_tool_result(
                request_id,
                {
                    "ok": False,
                    "errorCode": "EXECUTION_ERROR",
                    "errorMessage": f"Unhandled bridge error: {exc}",
                },
            )
    return 0.05


@persistent
def _on_file_changed(_dummy: Any = None) -> None:
    snapshot = _refresh_registration_snapshot()
    if _WORKER is None or not _WORKER.connected:
        return
    _WORKER.send_state_changed(
        {
            "instanceId": _INSTANCE_ID,
            "projectPath": snapshot["projectPath"],
            "projectName": snapshot["projectName"],
            "dirty": bool(bpy.data.is_dirty),
        }
    )


def _start_bridge() -> None:
    global _WORKER, _TIMER_REGISTERED
    if getattr(bpy.app, "background", False):
        return
    _refresh_registration_snapshot()
    if _WORKER is None:
        _WORKER = BrokerConnectionWorker(
            build_registration=_build_registration,
            on_tool_call=_enqueue_tool_call,
            on_disconnect=_on_worker_disconnect,
        )
    _WORKER.start()
    if not _TIMER_REGISTERED:
        bpy.app.timers.register(_drain_work_queue, persistent=True)
        _TIMER_REGISTERED = True


def _stop_bridge() -> None:
    global _WORKER, _TIMER_REGISTERED
    if _TIMER_REGISTERED:
        try:
            bpy.app.timers.unregister(_drain_work_queue)
        except Exception:
            pass
        _TIMER_REGISTERED = False
    if _WORKER is not None:
        _WORKER.stop()
        _WORKER = None
    _clear_work_queue()


class SWITCH_OT_reconnect(bpy.types.Operator):
    bl_idname = "switch_bridge.reconnect"
    bl_label = "Reconnect to Switch Console"

    def execute(self, _context: Any) -> set[str]:
        _stop_bridge()
        _start_bridge()
        return {"FINISHED"}


class VIEW3D_PT_switch_bridge(bpy.types.Panel):
    bl_label = "Switch Bridge"
    bl_idname = "VIEW3D_PT_switch_bridge"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Switch"

    def draw(self, _context: Any) -> None:
        layout = self.layout
        connected = _WORKER.connected if _WORKER else False
        status = _WORKER.status_text if _WORKER else "Stopped"
        layout.label(
            text=f"Status: {status}", icon="LINKED" if connected else "UNLINKED"
        )
        layout.label(text=f"Instance: {_INSTANCE_ID}")
        layout.operator("switch_bridge.reconnect", icon="FILE_REFRESH")


_CLASSES = (SWITCH_OT_reconnect, VIEW3D_PT_switch_bridge)


def register() -> None:
    for cls in _CLASSES:
        bpy.utils.register_class(cls)
    if _on_file_changed not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_on_file_changed)
    if _on_file_changed not in bpy.app.handlers.save_post:
        bpy.app.handlers.save_post.append(_on_file_changed)
    _start_bridge()


def unregister() -> None:
    _stop_bridge()
    if _on_file_changed in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_file_changed)
    if _on_file_changed in bpy.app.handlers.save_post:
        bpy.app.handlers.save_post.remove(_on_file_changed)
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)
