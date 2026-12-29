"""Blender v1 tool handlers executed on Blender's main thread."""

from __future__ import annotations

import contextlib
import io
import json
import math
import shutil
import subprocess
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import bmesh  # type: ignore[import-not-found]
import bpy  # type: ignore[import-not-found]


def _blend_filepath() -> str | None:
    try:
        return getattr(bpy.data, "filepath", None) or None
    except Exception:
        return None


def _vec3(v: Any) -> list[float]:
    return [round(float(v[0]), 6), round(float(v[1]), 6), round(float(v[2]), 6)]


def _mesh_tri_count(obj: Any) -> int | None:
    if obj.type != "MESH" or obj.data is None:
        return None
    obj.data.calc_loop_triangles()
    return len(obj.data.loop_triangles)


def _push_undo(label: str | None) -> None:
    if not label:
        return
    try:
        bpy.ops.ed.undo_push(message=label)
    except Exception:
        pass


def handle_get_state(_args: dict[str, Any], _ctx: dict[str, Any]) -> dict[str, Any]:
    scene = bpy.context.scene
    return {
        "ok": True,
        "data": {
            "blendPath": _blend_filepath(),
            "dirty": bool(bpy.data.is_dirty),
            "blenderVersion": bpy.app.version_string,
            "sceneName": scene.name if scene else None,
            "mode": getattr(bpy.context, "mode", "OBJECT"),
            "renderEngine": scene.render.engine if scene else None,
            "frameRange": [scene.frame_start, scene.frame_end] if scene else None,
            "currentFrame": scene.frame_current if scene else None,
        },
    }


def handle_get_scene_tree(args: dict[str, Any], _ctx: dict[str, Any]) -> dict[str, Any]:
    scene = bpy.context.scene
    max_objects = int(args.get("maxObjects", 200))
    collection_filter = args.get("collection")

    if collection_filter:
        col = bpy.data.collections.get(collection_filter)
        if col is None:
            return {
                "ok": False,
                "errorCode": "INVALID_PARAMS",
                "errorMessage": f"Collection not found: {collection_filter}",
            }
        source_objects = list(col.all_objects)
    else:
        source_objects = list(scene.objects) if scene else []

    items = []
    for obj in source_objects[:max_objects]:
        items.append(
            {
                "name": obj.name,
                "type": obj.type,
                "parent": obj.parent.name if obj.parent else None,
                "collections": [c.name for c in obj.users_collection],
                "location": _vec3(obj.location),
                "rotationEuler": _vec3(obj.rotation_euler),
                "scale": _vec3(obj.scale),
                "triangles": _mesh_tri_count(obj),
                "materials": [m.name for m in obj.data.materials if m]
                if getattr(obj.data, "materials", None)
                else [],
                "modifiers": [{"name": m.name, "type": m.type} for m in obj.modifiers],
            }
        )

    return {
        "ok": True,
        "data": {
            "scene": scene.name if scene else None,
            "totalObjects": len(source_objects),
            "truncated": len(source_objects) > max_objects,
            "objects": items,
        },
    }


def handle_get_selection(_args: dict[str, Any], _ctx: dict[str, Any]) -> dict[str, Any]:
    active = bpy.context.active_object
    selected = list(bpy.context.selected_objects)
    return {
        "ok": True,
        "data": {
            "mode": getattr(bpy.context, "mode", "OBJECT"),
            "activeObject": active.name if active else None,
            "selectedObjects": [{"name": o.name, "type": o.type} for o in selected],
        },
    }


def handle_inspect_object(args: dict[str, Any], _ctx: dict[str, Any]) -> dict[str, Any]:
    name = args.get("name")
    obj = bpy.data.objects.get(name) if isinstance(name, str) else None
    if obj is None:
        return {
            "ok": False,
            "errorCode": "INVALID_PARAMS",
            "errorMessage": f"Object not found: {name}",
        }

    uv_layers = (
        [uv.name for uv in obj.data.uv_layers]
        if obj.type == "MESH" and obj.data is not None
        else []
    )
    return {
        "ok": True,
        "data": {
            "name": obj.name,
            "type": obj.type,
            "parent": obj.parent.name if obj.parent else None,
            "location": _vec3(obj.location),
            "rotationEuler": _vec3(obj.rotation_euler),
            "scale": _vec3(obj.scale),
            "dimensions": _vec3(obj.dimensions),
            "triangles": _mesh_tri_count(obj),
            "vertices": len(obj.data.vertices)
            if obj.type == "MESH" and obj.data
            else None,
            "uvLayers": uv_layers,
            "materials": [
                slot.material.name if slot.material else None
                for slot in obj.material_slots
            ],
            "modifiers": [{"name": m.name, "type": m.type} for m in obj.modifiers],
            "action": obj.animation_data.action.name
            if obj.animation_data and obj.animation_data.action
            else None,
        },
    }


def _resolve_render_engine(requested: str) -> str:
    """Resolve EEVEE engine identifier across Blender 4.0/4.1, 4.2-4.x, and 5.x."""
    valid = {
        item.identifier
        for item in bpy.types.RenderSettings.bl_rna.properties["engine"].enum_items
    }
    if requested in valid:
        return requested
    if requested in ("BLENDER_EEVEE_NEXT", "BLENDER_EEVEE", "EEVEE"):
        for candidate in ("BLENDER_EEVEE_NEXT", "BLENDER_EEVEE"):
            if candidate in valid:
                return candidate
    return bpy.context.scene.render.engine


def _composite_grid_png(
    tile_paths: list[Path], out_path: Path, cols: int, rows: int
) -> tuple[int, int]:
    """Stitch equal-sized PNG tiles into a cols x rows grid using Blender's
    built-in `bpy.data.images` pixel buffers (zero external dependencies)."""
    loaded = [bpy.data.images.load(str(p), check_existing=False) for p in tile_paths]
    try:
        tile_w, tile_h = loaded[0].size[0], loaded[0].size[1]
        out_w, out_h = tile_w * cols, tile_h * rows
        canvas = bpy.data.images.new(
            name="switch_composite", width=out_w, height=out_h, alpha=True
        )
        try:
            out_pixels = [0.0] * (out_w * out_h * 4)
            for idx, img in enumerate(loaded):
                col = idx % cols
                row_from_top = idx // cols
                # Blender image pixel arrays are bottom-to-top.
                row_from_bottom = (rows - 1) - row_from_top
                src_w, src_h = img.size[0], img.size[1]
                src = list(img.pixels[:])
                copy_w = min(src_w, tile_w)
                copy_h = min(src_h, tile_h)
                for y in range(copy_h):
                    dst_y = row_from_bottom * tile_h + y
                    dst_offset = (dst_y * out_w + col * tile_w) * 4
                    src_offset = (y * src_w) * 4
                    out_pixels[dst_offset : dst_offset + copy_w * 4] = src[
                        src_offset : src_offset + copy_w * 4
                    ]
            canvas.pixels.foreach_set(out_pixels)
            canvas.filepath_raw = str(out_path)
            canvas.file_format = "PNG"
            canvas.save()
        finally:
            bpy.data.images.remove(canvas)
        return out_w, out_h
    finally:
        for img in loaded:
            bpy.data.images.remove(img)


def _encode_turntable_ffmpeg(frame_pattern: Path, out_path: Path, fmt: str) -> None:
    """Encode sequential PNG frames into MP4 or GIF using `ffmpeg` on PATH."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError(
            "ffmpeg is required on PATH to encode turntable captures, but was not found."
        )
    if fmt == "gif":
        cmd = [
            ffmpeg,
            "-y",
            "-framerate",
            "12",
            "-i",
            str(frame_pattern),
            "-vf",
            "fps=12,scale=640:-1:flags=lanczos",
            str(out_path),
        ]
    else:
        cmd = [
            ffmpeg,
            "-y",
            "-framerate",
            "12",
            "-i",
            str(frame_pattern),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(out_path),
        ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            f"ffmpeg turntable encoding failed (exit {proc.returncode}): {proc.stderr.strip()}"
        )


def handle_capture_viewport(
    args: dict[str, Any], ctx: dict[str, Any]
) -> dict[str, Any]:
    artifact_dir = Path(ctx.get("artifactDir") or bpy.app.tempdir)
    artifact_dir.mkdir(parents=True, exist_ok=True)
    mode = str(args.get("mode") or "single")
    out_path = artifact_dir / "viewport.png"

    scene = bpy.context.scene
    prev_path = scene.render.filepath
    prev_x = scene.render.resolution_x
    prev_y = scene.render.resolution_y
    prev_pct = scene.render.resolution_percentage
    prev_file_format = scene.render.image_settings.file_format
    prev_use_compositing = scene.render.use_compositing
    prev_selected = [o.name for o in bpy.context.selected_objects]
    prev_active = (
        bpy.context.view_layer.objects.active.name
        if bpy.context.view_layer.objects.active
        else None
    )

    area_3d = None
    space_3d = None
    region_3d = None
    prev_shading = None
    prev_view_matrix = None
    prev_view_distance = None
    prev_view_location = None

    for area in bpy.context.screen.areas if bpy.context.screen else []:
        if area.type == "VIEW_3D":
            area_3d = area
            for space in area.spaces:
                if space.type == "VIEW_3D":
                    space_3d = space
                    region_3d = space.region_3d
                    break
            break

    if space_3d is not None:
        prev_shading = space_3d.shading.type
    if region_3d is not None:
        prev_view_matrix = region_3d.view_matrix.copy()
        prev_view_distance = region_3d.view_distance
        prev_view_location = region_3d.view_location.copy()

    try:
        scene.render.image_settings.file_format = "PNG"
        scene.render.resolution_x = int(args.get("width", 1024))
        scene.render.resolution_y = int(args.get("height", 768))
        scene.render.resolution_percentage = 100
        scene.render.filepath = str(out_path)

        target_names = args.get("targetObjects") or []
        if target_names:
            bpy.ops.object.select_all(action="DESELECT")
            for tname in target_names:
                obj = bpy.data.objects.get(tname)
                if obj:
                    obj.select_set(True)

        shading = args.get("shading", "MATERIAL")

        def _target_bounds() -> tuple[tuple[float, float, float], float]:
            objs = (
                [bpy.data.objects.get(n) for n in target_names]
                if target_names
                else [o for o in bpy.data.objects if o.type == "MESH"]
            )
            objs = [o for o in objs if o is not None]
            if not objs:
                return (0.0, 0.0, 0.0), 3.0
            xs: list[float] = []
            ys: list[float] = []
            zs: list[float] = []
            for obj in objs:
                for corner in obj.bound_box:
                    w = obj.matrix_world @ obj.matrix_world.to_translation().__class__(
                        corner
                    )
                    xs.append(float(w[0]))
                    ys.append(float(w[1]))
                    zs.append(float(w[2]))
            cx = (min(xs) + max(xs)) / 2.0
            cy = (min(ys) + max(ys)) / 2.0
            cz = (min(zs) + max(zs)) / 2.0
            radius = max(
                0.5,
                math.sqrt(
                    ((max(xs) - min(xs)) / 2.0) ** 2
                    + ((max(ys) - min(ys)) / 2.0) ** 2
                    + ((max(zs) - min(zs)) / 2.0) ** 2
                ),
            )
            return (cx, cy, cz), radius

        def _position_bg_camera(
            cam_obj: Any,
            center: tuple[float, float, float],
            distance: float,
            azimuth_rad: float,
            elevation_rad: float,
        ) -> None:
            from mathutils import Vector  # type: ignore[import-not-found]

            cx, cy, cz = center
            px = cx + distance * math.cos(elevation_rad) * math.cos(azimuth_rad)
            py = cy + distance * math.cos(elevation_rad) * math.sin(azimuth_rad)
            pz = cz + distance * math.sin(elevation_rad)
            cam_obj.location = Vector((px, py, pz))
            direction = Vector((cx - px, cy - py, cz - pz))
            cam_obj.rotation_euler = direction.to_track_quat("-Z", "Y").to_euler()

        def _capture_to(
            dest: Path,
            view_shading: str,
            view_axis: str | None = None,
            bg_camera: Any = None,
            bg_angle: tuple[float, float] | None = None,
        ) -> None:
            scene.render.filepath = str(dest)
            if area_3d is not None and space_3d is not None:
                space_3d.shading.type = view_shading
                with bpy.context.temp_override(area=area_3d):
                    if view_axis:
                        try:
                            bpy.ops.view3d.view_axis(type=view_axis)
                        except Exception:
                            pass
                    if target_names:
                        try:
                            bpy.ops.view3d.view_selected()
                        except Exception:
                            pass
                    bpy.ops.render.opengl(write_still=True)
            else:
                scene.render.use_compositing = False
                prev_cam = scene.camera
                prev_engine = scene.render.engine
                try:
                    if bg_camera is not None and bg_angle is not None:
                        center, radius = _target_bounds()
                        _position_bg_camera(
                            bg_camera, center, radius * 2.8, bg_angle[0], bg_angle[1]
                        )
                        scene.camera = bg_camera
                    if view_shading == "WIREFRAME":
                        scene.render.engine = "BLENDER_WORKBENCH"
                        if hasattr(scene.display, "shading"):
                            scene.display.shading.light = "FLAT"
                    bpy.ops.render.render(write_still=True)
                finally:
                    scene.camera = prev_cam
                    scene.render.engine = prev_engine

        if mode == "contact_sheet":
            tile_w = max(128, int(args.get("width", 1024)) // 2)
            tile_h = max(128, int(args.get("height", 768)) // 2)
            scene.render.resolution_x = tile_w
            scene.render.resolution_y = tile_h
            views = [
                (
                    "three_quarter",
                    shading,
                    None,
                    (math.radians(45.0), math.radians(25.0)),
                ),
                ("front", shading, "FRONT", (math.radians(-90.0), 0.0)),
                ("side", shading, "RIGHT", (0.0, 0.0)),
                (
                    "wireframe",
                    "WIREFRAME",
                    None,
                    (math.radians(135.0), math.radians(25.0)),
                ),
            ]
            bg_cam_data = None
            bg_cam_obj = None
            if area_3d is None:
                bg_cam_data = bpy.data.cameras.new("SwitchBgCam")
                bg_cam_obj = bpy.data.objects.new("SwitchBgCam", bg_cam_data)
                scene.collection.objects.link(bg_cam_obj)
            try:
                tiles: list[Path] = []
                for label, v_shading, v_axis, bg_angle in views:
                    tile_path = artifact_dir / f"tile_{label}.png"
                    _capture_to(tile_path, v_shading, v_axis, bg_cam_obj, bg_angle)
                    tiles.append(tile_path)
            finally:
                if bg_cam_obj is not None:
                    bpy.data.objects.remove(bg_cam_obj, do_unlink=True)
                if bg_cam_data is not None:
                    bpy.data.cameras.remove(bg_cam_data)
            sheet_path = artifact_dir / "contact_sheet.png"
            out_w, out_h = _composite_grid_png(tiles, sheet_path, cols=2, rows=2)
            return {
                "ok": True,
                "data": {
                    "path": str(sheet_path),
                    "mode": mode,
                    "width": out_w,
                    "height": out_h,
                },
                "artifacts": [
                    {
                        "kind": "image/png",
                        "path": str(sheet_path),
                        "label": "Contact Sheet (3/4, Front, Side, Wireframe)",
                    }
                ],
            }

        if mode == "before_after":
            before_raw = args.get("beforeImagePath")
            if not isinstance(before_raw, str) or not Path(before_raw).exists():
                return {
                    "ok": False,
                    "errorCode": "INVALID_PARAMS",
                    "errorMessage": "before_after mode requires an existing beforeImagePath PNG.",
                }
            after_path = artifact_dir / "after.png"
            _capture_to(after_path, shading)
            diff_path = artifact_dir / "before_after.png"
            out_w, out_h = _composite_grid_png(
                [Path(before_raw), after_path], diff_path, cols=2, rows=1
            )
            return {
                "ok": True,
                "data": {
                    "path": str(diff_path),
                    "mode": mode,
                    "width": out_w,
                    "height": out_h,
                },
                "artifacts": [
                    {
                        "kind": "image/png",
                        "path": str(diff_path),
                        "label": "Before / After Comparison",
                    }
                ],
            }

        if mode == "turntable":
            frames = max(8, min(48, int(args.get("frames", 20))))
            fmt = str(args.get("format") or "mp4").lower()
            if fmt not in ("mp4", "gif"):
                fmt = "mp4"
            if not shutil.which("ffmpeg"):
                return {
                    "ok": False,
                    "errorCode": "EXECUTION_ERROR",
                    "errorMessage": "ffmpeg is required on PATH to encode turntable captures, but was not found.",
                }
            step_rad = (2.0 * math.pi) / frames
            bg_cam_data = None
            bg_cam_obj = None
            if area_3d is None:
                bg_cam_data = bpy.data.cameras.new("SwitchBgTurntableCam")
                bg_cam_obj = bpy.data.objects.new("SwitchBgTurntableCam", bg_cam_data)
                scene.collection.objects.link(bg_cam_obj)
            try:
                for i in range(frames):
                    frame_path = artifact_dir / f"frame_{i:03d}.png"
                    if region_3d is not None:
                        try:
                            from mathutils import Euler  # type: ignore[import-not-found]

                            rot = Euler((0.0, 0.0, step_rad), "XYZ").to_quaternion()
                            region_3d.view_rotation = rot @ region_3d.view_rotation
                        except Exception:
                            pass
                        _capture_to(frame_path, shading)
                    else:
                        _capture_to(
                            frame_path,
                            shading,
                            bg_camera=bg_cam_obj,
                            bg_angle=(i * step_rad, math.radians(20.0)),
                        )
            finally:
                if bg_cam_obj is not None:
                    bpy.data.objects.remove(bg_cam_obj, do_unlink=True)
                if bg_cam_data is not None:
                    bpy.data.cameras.remove(bg_cam_data)
            turntable_path = artifact_dir / f"turntable.{fmt}"
            _encode_turntable_ffmpeg(
                artifact_dir / "frame_%03d.png", turntable_path, fmt
            )
            mime = "image/gif" if fmt == "gif" else "video/mp4"
            return {
                "ok": True,
                "data": {
                    "path": str(turntable_path),
                    "mode": mode,
                    "frames": frames,
                    "format": fmt,
                    "width": scene.render.resolution_x,
                    "height": scene.render.resolution_y,
                },
                "artifacts": [
                    {
                        "kind": mime,
                        "path": str(turntable_path),
                        "label": f"Turntable ({frames} frames, {fmt.upper()})",
                    }
                ],
            }

        _capture_to(out_path, shading)

        return {
            "ok": True,
            "data": {
                "path": str(out_path),
                "mode": "single",
                "width": scene.render.resolution_x,
                "height": scene.render.resolution_y,
            },
            "artifacts": [
                {
                    "kind": "image/png",
                    "path": str(out_path),
                    "label": f"Viewport ({shading})",
                }
            ],
        }
    finally:
        scene.render.filepath = prev_path
        scene.render.resolution_x = prev_x
        scene.render.resolution_y = prev_y
        scene.render.resolution_percentage = prev_pct
        scene.render.image_settings.file_format = prev_file_format
        scene.render.use_compositing = prev_use_compositing
        if space_3d is not None and prev_shading is not None:
            space_3d.shading.type = prev_shading
        if region_3d is not None and prev_view_matrix is not None:
            region_3d.view_matrix = prev_view_matrix
            if prev_view_distance is not None:
                region_3d.view_distance = prev_view_distance
            if prev_view_location is not None:
                region_3d.view_location = prev_view_location
        if args.get("targetObjects"):
            bpy.ops.object.select_all(action="DESELECT")
            for name in prev_selected:
                obj = bpy.data.objects.get(name)
                if obj:
                    obj.select_set(True)
            if prev_active:
                active_obj = bpy.data.objects.get(prev_active)
                if active_obj:
                    bpy.context.view_layer.objects.active = active_obj


def handle_render_preview(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    artifact_dir = Path(ctx.get("artifactDir") or bpy.app.tempdir)
    artifact_dir.mkdir(parents=True, exist_ok=True)
    out_path = artifact_dir / "render_preview.png"

    scene = bpy.context.scene
    prev_engine = scene.render.engine
    prev_path = scene.render.filepath
    prev_x = scene.render.resolution_x
    prev_y = scene.render.resolution_y
    prev_pct = scene.render.resolution_percentage
    prev_file_format = scene.render.image_settings.file_format
    prev_use_compositing = scene.render.use_compositing
    prev_cycles_samples = scene.cycles.samples if hasattr(scene, "cycles") else None
    prev_eevee_samples = (
        scene.eevee.taa_render_samples
        if hasattr(scene, "eevee") and hasattr(scene.eevee, "taa_render_samples")
        else None
    )

    try:
        engine = _resolve_render_engine(str(args.get("engine", "BLENDER_EEVEE_NEXT")))
        scene.render.engine = engine
        scene.render.image_settings.file_format = "PNG"
        scene.render.use_compositing = False
        samples = int(args.get("samples", 16))
        if engine == "CYCLES":
            scene.cycles.samples = samples
        elif hasattr(scene, "eevee") and hasattr(scene.eevee, "taa_render_samples"):
            scene.eevee.taa_render_samples = samples

        scene.render.resolution_x = int(args.get("width", 1024))
        scene.render.resolution_y = int(args.get("height", 768))
        scene.render.resolution_percentage = 100
        scene.render.filepath = str(out_path)

        bpy.ops.render.render(write_still=True)
        return {
            "ok": True,
            "data": {"path": str(out_path), "engine": engine, "samples": samples},
            "artifacts": [
                {
                    "kind": "image/png",
                    "path": str(out_path),
                    "label": f"Render ({engine})",
                }
            ],
        }
    finally:
        scene.render.engine = prev_engine
        scene.render.filepath = prev_path
        scene.render.resolution_x = prev_x
        scene.render.resolution_y = prev_y
        scene.render.resolution_percentage = prev_pct
        scene.render.image_settings.file_format = prev_file_format
        scene.render.use_compositing = prev_use_compositing
        if prev_cycles_samples is not None and hasattr(scene, "cycles"):
            scene.cycles.samples = prev_cycles_samples
        if (
            prev_eevee_samples is not None
            and hasattr(scene, "eevee")
            and hasattr(scene.eevee, "taa_render_samples")
        ):
            scene.eevee.taa_render_samples = prev_eevee_samples


def handle_manage_objects(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    action = args.get("action")
    undo_label = ctx.get("undoLabel") or f"Switch: blender_manage_objects ({action})"

    if action == "create_primitive":
        prim = args.get("primitive", "cube")
        loc = tuple(args.get("location") or (0.0, 0.0, 0.0))
        if prim == "cube":
            bpy.ops.mesh.primitive_cube_add(location=loc)
        elif prim == "sphere":
            bpy.ops.mesh.primitive_uv_sphere_add(location=loc)
        elif prim == "cylinder":
            bpy.ops.mesh.primitive_cylinder_add(location=loc)
        elif prim == "plane":
            bpy.ops.mesh.primitive_plane_add(location=loc)
        elif prim == "cone":
            bpy.ops.mesh.primitive_cone_add(location=loc)
        elif prim == "torus":
            bpy.ops.mesh.primitive_torus_add(location=loc)
        elif prim == "empty":
            bpy.ops.object.empty_add(location=loc)
        else:
            return {
                "ok": False,
                "errorCode": "INVALID_PARAMS",
                "errorMessage": f"Unknown primitive: {prim}",
            }

        obj = bpy.context.active_object
        if args.get("name"):
            obj.name = str(args["name"])
        if args.get("rotationEuler"):
            obj.rotation_euler = tuple(args["rotationEuler"])
        if args.get("scale"):
            obj.scale = tuple(args["scale"])
        return {"ok": True, "data": {"created": obj.name}, "undoLabel": undo_label}

    targets = [bpy.data.objects.get(n) for n in (args.get("targets") or [])]
    resolved = [o for o in targets if o is not None]
    if not resolved:
        return {
            "ok": False,
            "errorCode": "INVALID_PARAMS",
            "errorMessage": "No matching target objects found.",
        }

    if action == "transform":
        for obj in resolved:
            if args.get("location"):
                obj.location = tuple(args["location"])
            if args.get("rotationEuler"):
                obj.rotation_euler = tuple(args["rotationEuler"])
            if args.get("scale"):
                obj.scale = tuple(args["scale"])
        return {
            "ok": True,
            "data": {"updated": [o.name for o in resolved]},
            "undoLabel": undo_label,
        }

    if action == "rename":
        if not args.get("newName"):
            return {
                "ok": False,
                "errorCode": "INVALID_PARAMS",
                "errorMessage": "rename requires newName.",
            }
        old_name = resolved[0].name
        resolved[0].name = str(args["newName"])
        return {
            "ok": True,
            "data": {"oldName": old_name, "newName": resolved[0].name},
            "undoLabel": undo_label,
        }

    if action == "reparent":
        parent_name = args.get("parent")
        parent_obj = bpy.data.objects.get(parent_name) if parent_name else None
        for obj in resolved:
            obj.parent = parent_obj
        return {
            "ok": True,
            "data": {"updated": [o.name for o in resolved], "parent": parent_name},
            "undoLabel": undo_label,
        }

    if action == "duplicate":
        created = []
        for obj in resolved:
            dup = obj.copy()
            if obj.data:
                dup.data = obj.data.copy()
            bpy.context.collection.objects.link(dup)
            created.append(dup.name)
        return {"ok": True, "data": {"duplicated": created}, "undoLabel": undo_label}

    if action == "apply_transforms":
        bpy.ops.object.select_all(action="DESELECT")
        for obj in resolved:
            obj.select_set(True)
        bpy.context.view_layer.objects.active = resolved[0]
        bpy.ops.object.transform_apply(location=False, rotation=True, scale=True)
        return {
            "ok": True,
            "data": {"applied": [o.name for o in resolved]},
            "undoLabel": undo_label,
        }

    if action == "move_to_collection":
        col_name = args.get("collection")
        if not col_name:
            return {
                "ok": False,
                "errorCode": "INVALID_PARAMS",
                "errorMessage": "collection is required.",
            }
        col = bpy.data.collections.get(col_name)
        if col is None:
            col = bpy.data.collections.new(col_name)
            bpy.context.scene.collection.children.link(col)
        for obj in resolved:
            for existing_col in list(obj.users_collection):
                existing_col.objects.unlink(obj)
            col.objects.link(obj)
        return {
            "ok": True,
            "data": {"moved": [o.name for o in resolved], "collection": col.name},
            "undoLabel": undo_label,
        }

    if action == "delete":
        deleted = [o.name for o in resolved]
        for obj in resolved:
            bpy.data.objects.remove(obj, do_unlink=True)
        return {"ok": True, "data": {"deleted": deleted}, "undoLabel": undo_label}

    return {
        "ok": False,
        "errorCode": "INVALID_PARAMS",
        "errorMessage": f"Unsupported action: {action}",
    }


def handle_apply_modifiers(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    obj = bpy.data.objects.get(args.get("objectName"))
    if obj is None:
        return {
            "ok": False,
            "errorCode": "INVALID_PARAMS",
            "errorMessage": f"Object not found: {args.get('objectName')}",
        }

    action = args.get("action")
    undo_label = ctx.get("undoLabel") or f"Switch: modifier {action} on {obj.name}"

    if action == "add":
        mod_type = args.get("modifierType")
        mod_name = args.get("modifierName") or mod_type
        mod = obj.modifiers.new(name=str(mod_name), type=str(mod_type))
        for k, v in (args.get("settings") or {}).items():
            if hasattr(mod, k):
                setattr(mod, k, v)
        return {
            "ok": True,
            "data": {"object": obj.name, "modifier": mod.name, "type": mod.type},
            "undoLabel": undo_label,
        }

    mod_name = args.get("modifierName")
    mod = obj.modifiers.get(mod_name) if mod_name else None
    if mod is None:
        return {
            "ok": False,
            "errorCode": "INVALID_PARAMS",
            "errorMessage": f"Modifier not found: {mod_name}",
        }

    if action == "configure":
        for k, v in (args.get("settings") or {}).items():
            if hasattr(mod, k):
                setattr(mod, k, v)
        return {
            "ok": True,
            "data": {"object": obj.name, "modifier": mod.name},
            "undoLabel": undo_label,
        }

    if action == "apply":
        bpy.ops.object.select_all(action="DESELECT")
        obj.select_set(True)
        bpy.context.view_layer.objects.active = obj
        bpy.ops.object.modifier_apply(modifier=mod.name)
        return {
            "ok": True,
            "data": {"object": obj.name, "applied": mod_name},
            "undoLabel": undo_label,
        }

    if action == "remove":
        obj.modifiers.remove(mod)
        return {
            "ok": True,
            "data": {"object": obj.name, "removed": mod_name},
            "undoLabel": undo_label,
        }

    return {
        "ok": False,
        "errorCode": "INVALID_PARAMS",
        "errorMessage": f"Unsupported modifier action: {action}",
    }


def handle_manage_materials(
    args: dict[str, Any], ctx: dict[str, Any]
) -> dict[str, Any]:
    action = args.get("action")
    mat_name = str(args.get("materialName"))
    undo_label = ctx.get("undoLabel") or f"Switch: material {action} ({mat_name})"

    mat = bpy.data.materials.get(mat_name)
    if mat is None:
        mat = bpy.data.materials.new(name=mat_name)
        mat.use_nodes = True

    bsdf = (
        next((n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None)
        if mat.use_nodes
        else None
    )

    if action == "create_or_update":
        if bsdf:
            if args.get("baseColor"):
                bsdf.inputs["Base Color"].default_value = tuple(args["baseColor"])
            if args.get("metallic") is not None:
                bsdf.inputs["Metallic"].default_value = float(args["metallic"])
            if args.get("roughness") is not None:
                bsdf.inputs["Roughness"].default_value = float(args["roughness"])
        return {"ok": True, "data": {"material": mat.name}, "undoLabel": undo_label}

    if action == "assign":
        obj = bpy.data.objects.get(args.get("objectName"))
        if obj is None:
            return {
                "ok": False,
                "errorCode": "INVALID_PARAMS",
                "errorMessage": f"Object not found: {args.get('objectName')}",
            }
        slot_index = int(args.get("slotIndex", 0))
        while len(obj.data.materials) <= slot_index:
            obj.data.materials.append(None)
        obj.data.materials[slot_index] = mat
        return {
            "ok": True,
            "data": {"object": obj.name, "material": mat.name, "slotIndex": slot_index},
            "undoLabel": undo_label,
        }

    if action == "set_textures":
        if not bsdf:
            return {
                "ok": False,
                "errorCode": "EXECUTION_ERROR",
                "errorMessage": "Material has no Principled BSDF node.",
            }
        textures = args.get("textures") or {}
        links = mat.node_tree.links
        nodes = mat.node_tree.nodes

        def _attach_tex(
            path_str: str, input_name: str, non_color: bool = False
        ) -> None:
            img = bpy.data.images.load(path_str, check_existing=True)
            if non_color:
                img.colorspace_settings.name = "Non-Color"
            tex_node = nodes.new("ShaderNodeTexImage")
            tex_node.image = img
            links.new(tex_node.outputs["Color"], bsdf.inputs[input_name])

        if textures.get("baseColorPath"):
            _attach_tex(textures["baseColorPath"], "Base Color", non_color=False)
        if textures.get("roughnessPath"):
            _attach_tex(textures["roughnessPath"], "Roughness", non_color=True)
        if textures.get("metallicPath"):
            _attach_tex(textures["metallicPath"], "Metallic", non_color=True)
        if textures.get("normalPath"):
            img = bpy.data.images.load(textures["normalPath"], check_existing=True)
            img.colorspace_settings.name = "Non-Color"
            tex_node = nodes.new("ShaderNodeTexImage")
            tex_node.image = img
            normal_map = nodes.new("ShaderNodeNormalMap")
            links.new(tex_node.outputs["Color"], normal_map.inputs["Color"])
            links.new(normal_map.outputs["Normal"], bsdf.inputs["Normal"])

        return {
            "ok": True,
            "data": {"material": mat.name, "texturesBound": list(textures.keys())},
            "undoLabel": undo_label,
        }

    return {
        "ok": False,
        "errorCode": "INVALID_PARAMS",
        "errorMessage": f"Unsupported material action: {action}",
    }


def handle_validate_asset(args: dict[str, Any], _ctx: dict[str, Any]) -> dict[str, Any]:
    target_names = args.get("targets")
    if target_names:
        objects = [bpy.data.objects.get(n) for n in target_names]
        objects = [o for o in objects if o is not None and o.type == "MESH"]
    else:
        objects = [o for o in bpy.context.scene.objects if o.type == "MESH"]

    max_tris = int(args.get("maxTriangles", 50_000))
    total_tris = 0
    issues: list[dict[str, Any]] = []

    for obj in objects:
        tris = _mesh_tri_count(obj) or 0
        total_tris += tris

        if any(abs(s - 1.0) > 1e-4 for s in obj.scale):
            issues.append(
                {
                    "object": obj.name,
                    "severity": "warning",
                    "code": "UNAPPLIED_SCALE",
                    "scale": _vec3(obj.scale),
                }
            )
        if len(obj.data.uv_layers) == 0:
            issues.append(
                {"object": obj.name, "severity": "error", "code": "MISSING_UV_MAP"}
            )

        bm = bmesh.new()
        try:
            bm.from_mesh(obj.data)
            non_manifold = sum(1 for e in bm.edges if not e.is_manifold)
            if non_manifold > 0:
                issues.append(
                    {
                        "object": obj.name,
                        "severity": "warning",
                        "code": "NON_MANIFOLD_EDGES",
                        "count": non_manifold,
                    }
                )
        finally:
            bm.free()

    if total_tris > max_tris:
        issues.append(
            {
                "severity": "warning",
                "code": "TRI_BUDGET_EXCEEDED",
                "totalTriangles": total_tris,
                "maxTriangles": max_tris,
            }
        )

    return {
        "ok": True,
        "data": {
            "checkedObjects": [o.name for o in objects],
            "totalTriangles": total_tris,
            "maxTriangles": max_tris,
            "passed": not any(i["severity"] == "error" for i in issues),
            "issues": issues,
        },
    }


def _resolve_user_path(raw_path: str, ctx: dict[str, Any]) -> Path:
    """Resolve user-supplied paths against the agent's workingDir (or open .blend dir)."""
    p = Path(raw_path).expanduser()
    if p.is_absolute():
        return p.resolve()
    working_dir = ctx.get("workingDir")
    if isinstance(working_dir, str) and working_dir.strip():
        return (Path(working_dir).expanduser() / p).resolve()
    blend_path = _blend_filepath()
    if blend_path:
        return (Path(blend_path).parent / p).resolve()
    raise ValueError(
        f"Relative path '{raw_path}' cannot be resolved because no workingDir or saved .blend file is set; pass an absolute path."
    )


def handle_export_asset(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    out_path = _resolve_user_path(str(args["outputPath"]), ctx)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fmt = str(args["format"]).lower()
    preset = str(args.get("preset", "unreal_static_mesh"))
    target_names = args.get("targets") or []

    use_selection = bool(target_names)
    if use_selection:
        bpy.ops.object.select_all(action="DESELECT")
        for n in target_names:
            obj = bpy.data.objects.get(n)
            if obj:
                obj.select_set(True)

    if fmt in ("glb", "gltf"):
        export_format = "GLB" if fmt == "glb" else "GLTF_SEPARATE"
        bpy.ops.export_scene.gltf(
            filepath=str(out_path),
            export_format=export_format,
            use_selection=use_selection,
            export_yup=True,
        )
    elif fmt == "fbx":
        mesh_smooth = "FACE" if preset.startswith("unreal_") else "OFF"
        bpy.ops.export_scene.fbx(
            filepath=str(out_path),
            use_selection=use_selection,
            mesh_smooth_type=mesh_smooth,
            add_leaf_bones=False,
        )
    elif fmt == "usd":
        bpy.ops.wm.usd_export(
            filepath=str(out_path), selected_objects_only=use_selection
        )
    else:
        return {
            "ok": False,
            "errorCode": "INVALID_PARAMS",
            "errorMessage": f"Unsupported format: {fmt}",
        }

    manifest_path = None
    if args.get("writeManifest", True):
        manifest_file = out_path.with_name(f"{out_path.stem}.asset.json")
        manifest = {
            "asset_id": out_path.stem,
            "source_file": _blend_filepath(),
            "export_file": out_path.name,
            "format": fmt,
            "export_preset": preset,
            "target_unreal_path": args.get("targetUnrealPath"),
            "collision": args.get("collision", "convex"),
            "generate_lods": bool(args.get("generateLods", True)),
            "exported_at": datetime.now(timezone.utc).isoformat(),  # noqa: UP017
        }
        manifest_file.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        manifest_path = str(manifest_file)

    return {
        "ok": True,
        "data": {
            "outputPath": str(out_path),
            "format": fmt,
            "preset": preset,
            "manifestPath": manifest_path,
        },
    }


def handle_save_or_checkpoint(
    args: dict[str, Any], ctx: dict[str, Any]
) -> dict[str, Any]:
    mode = args.get("mode")
    if mode == "save":
        if not _blend_filepath():
            return {
                "ok": False,
                "errorCode": "INVALID_PARAMS",
                "errorMessage": "Active .blend file has never been saved; use checkpointPath first.",
            }
        bpy.ops.wm.save_mainfile()
        return {"ok": True, "data": {"savedPath": _blend_filepath()}}

    if mode == "checkpoint":
        custom = args.get("checkpointPath")
        if custom:
            cp_path = _resolve_user_path(str(custom), ctx)
        elif _blend_filepath():
            src = Path(str(_blend_filepath()))
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")  # noqa: UP017
            cp_path = src.with_name(f"{src.stem}.checkpoint-{stamp}.blend")
        else:
            cp_path = Path(bpy.app.tempdir) / "switch_checkpoint.blend"
        cp_path.parent.mkdir(parents=True, exist_ok=True)
        bpy.ops.wm.save_as_mainfile(filepath=str(cp_path), copy=True)
        return {"ok": True, "data": {"checkpointPath": str(cp_path)}}

    return {
        "ok": False,
        "errorCode": "INVALID_PARAMS",
        "errorMessage": f"Unsupported mode: {mode}",
    }


def handle_exec_python(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    code = str(args.get("code", ""))
    undo_label = str(
        args.get("undoLabel") or ctx.get("undoLabel") or "Switch: blender_exec_python"
    )

    namespace: dict[str, Any] = {"bpy": bpy, "bmesh": bmesh, "result": None}
    exec(compile(code, "<switch_blender_exec_python>", "exec"), namespace, namespace)  # noqa: S102
    return {
        "ok": True,
        "data": {"result": namespace.get("result")},
        "undoLabel": undo_label,
    }


TOOL_HANDLERS = {
    "blender_get_state": handle_get_state,
    "blender_get_scene_tree": handle_get_scene_tree,
    "blender_get_selection": handle_get_selection,
    "blender_inspect_object": handle_inspect_object,
    "blender_capture_viewport": handle_capture_viewport,
    "blender_render_preview": handle_render_preview,
    "blender_manage_objects": handle_manage_objects,
    "blender_apply_modifiers": handle_apply_modifiers,
    "blender_manage_materials": handle_manage_materials,
    "blender_validate_asset": handle_validate_asset,
    "blender_export_asset": handle_export_asset,
    "blender_save_or_checkpoint": handle_save_or_checkpoint,
    "blender_exec_python": handle_exec_python,
}


def dispatch_tool_call(
    name: str, args: dict[str, Any], ctx: dict[str, Any]
) -> dict[str, Any]:
    handler = TOOL_HANDLERS.get(name)
    if handler is None:
        return {
            "ok": False,
            "errorCode": "INVALID_PARAMS",
            "errorMessage": f"Unknown Blender tool: {name}",
        }

    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    try:
        with (
            contextlib.redirect_stdout(stdout_buf),
            contextlib.redirect_stderr(stderr_buf),
        ):
            res = handler(args, ctx)
            if res.get("ok") and res.get("undoLabel"):
                _push_undo(str(res["undoLabel"]))
    except Exception as exc:
        failed_label = ctx.get("undoLabel")
        if isinstance(failed_label, str) and failed_label:
            _push_undo(f"{failed_label} (failed)")
        logs = (
            stdout_buf.getvalue()
            + "\n"
            + stderr_buf.getvalue()
            + "\n"
            + traceback.format_exc()
        ).strip()
        return {
            "ok": False,
            "errorCode": "EXECUTION_ERROR",
            "errorMessage": str(exc),
            "logs": logs,
        }

    logs = (stdout_buf.getvalue() + "\n" + stderr_buf.getvalue()).strip()
    if logs:
        res["logs"] = logs
    return res
