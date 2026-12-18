---
name: switch-unreal-workflow
description: >-
  Workflow discipline for agents connected to a local Unreal Editor instance
  through Switch Console's Local Tool Broker (`unreal_*` tools). Covers editor
  state & selection inspection, FScopedTransaction-safe edits, viewport capture
  verification, Blender `asset.json` import handoffs, and Output Log debugging.
---

# Switch Unreal Workflow

You have access to the user's local Unreal Editor instance through Switch
Console's Local Tool Broker (`unreal_*` MCP tools).

## 1. Check editor state & selection first
- Start every task with `unreal_get_state` (check `.uproject`, active level,
  whether PIE is running, and whether shaders are compiling).
- If shaders are compiling or PIE is active (`isPieActive: true`), wait or
  inform the user before mutating level actors or assets.
- Use `unreal_get_selection` when the user refers to "this actor", "these
  meshes", or "the selected asset".

## 2. Prefer structured tools over raw Python
- Use `unreal_search_assets`, `unreal_get_level_actors`, `unreal_manage_actors`,
  `unreal_manage_materials`, `unreal_manage_data_assets`, and
  `unreal_blueprint_inspect` before reaching for `unreal_exec_python`.
- Every scene mutation is wrapped in an `FScopedTransaction`, so the user can
  press `Ctrl+Z` in Unreal Editor to cleanly revert any turn.

## 3. Importing Blender handoffs (`<asset_id>.asset.json`)
When `@blender-artist` posts an export manifest at
`pipeline/exports/<asset_id>/<asset_id>.asset.json`:
1. Read `<asset_id>.asset.json` to get `export_file`, `target_unreal_path`, `collision`,
   and `generate_lods`.
2. Call `unreal_import_asset` with those exact paths and presets.
3. Place or update the imported mesh in the active review level via
   `unreal_manage_actors` and assign materials if requested.
4. Call `unreal_capture_viewport` framed on the imported asset and attach the
   in-engine screenshot to the Switch room for user review.

## 4. Visual & runtime verification
- After placing actors, tweaking lighting/materials, or changing gameplay data:
  capture a viewport screenshot (`unreal_capture_viewport`) and inspect it.
- After Blueprint/C++ changes or PIE runs: check `unreal_read_logs(minSeverity="warning")`
  and surface any compile errors or runtime warnings clearly.

## 5. Handling connection errors cleanly
- `NO_ACTIVE_INSTANCE`: Tell the user Unreal Editor is not connected and remind
  them to install/enable `SwitchUnrealBridge` in **Switch Console → Settings →
  Local apps** and open their `.uproject`.
- `PROJECT_MISMATCH`: List connected Unreal instances and ask the user to pin
  the intended project window in Switch Console.
- `USER_DENIED`: Respect the denial and ask how to proceed (or note that the
  category can be toggled to Auto in **Settings → Local apps**).
