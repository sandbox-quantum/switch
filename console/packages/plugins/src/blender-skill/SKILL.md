---
name: switch-blender-workflow
description: >-
  Workflow discipline for agents connected to a local Blender instance through
  Switch Console's Local Tool Broker (`blender_*` tools). Covers scene
  inspection, Undo-safe editing, visual verification via viewport/render
  captures, game-readiness validation, and engine asset handoff (`asset.json`).
---

# Switch Blender Workflow

You have access to the user's local Blender instance through Switch Console's
Local Tool Broker (`blender_*` MCP tools).

## 1. Always inspect before mutating
- Start every new task with `blender_get_state` and `blender_get_selection` (and
  `blender_get_scene_tree` or `blender_inspect_object` as needed).
- When the user says "this" or "the selected mesh", check `blender_get_selection`
  rather than guessing object names.

## 2. Prefer structured tools over raw Python
- Use `blender_manage_objects`, `blender_apply_modifiers`, and
  `blender_manage_materials` first — they are faster, harder to misuse, and
  respect the user's `safety_class` auto-mode settings.
- Use `blender_exec_python` only for operations not covered by structured tools
  (e.g. procedural geometry, custom UV unwrapping, rig constraints). Keep
  scripts small, deterministic, and always set a clear `undoLabel`.
- Before major destructive or multi-step edits, offer or run
  `blender_save_or_checkpoint(mode="checkpoint")`.

## 3. Close the loop visually
- Never assume a mesh, modifier, or material looks right from numbers alone.
- After geometry or material changes, call `blender_capture_viewport` (framed on
  `targetObjects` with `MATERIAL` or `WIREFRAME` shading) or
  `blender_render_preview` for lighting/PBR verification.
- Attach key preview screenshots to the Switch room so the user can review
  iterations asynchronously.

## 4. Game-readiness validation & export handoff
Before handing an asset off to Unreal Engine or another game engine:
1. Run `blender_validate_asset` against the target meshes and report any
   unapplied scale, missing UV maps, non-manifold edges, or triangle-budget
   warnings.
2. Export to `pipeline/exports/<asset_id>/<asset_id>.glb` (or `.fbx`) with
   `blender_export_asset` (`preset="unreal_static_mesh"` or
   `"unreal_skeletal_mesh"`, `writeManifest=true`).
3. Include the exported path and `asset.json` manifest path in your room update
   so an Unreal agent or human can import it with zero guesswork.

## 5. Handling connection errors cleanly
- `NO_ACTIVE_INSTANCE`: Blender is not connected to the broker. The bridge
  addon must be installed (**Switch Console → Settings → Local apps**),
  enabled in Blender → Edit → Preferences → Add-ons with preferences saved,
  and Blender restarted — a Blender instance already running before the addon
  was enabled will never register. Tools are provisioned at session start, so
  verify from a fresh session; if Blender still does not appear, tell the
  user rather than retrying in a loop.
- `PROJECT_MISMATCH`: List the connected Blender windows and ask the user to pin
  the intended instance in Switch Console.
- `USER_DENIED`: Respect the denial and ask how the user would like to proceed
  (or remind them they can toggle that category to Auto in **Settings → Local apps**).
