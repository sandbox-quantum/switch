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
- `NO_ACTIVE_INSTANCE`: Unreal is not connected to the broker. Installing the
  bridge is only step 2 of 5 — do not stop there:
  1. Identify the project `.uproject` and the engine install
     (`SWITCH_UNREAL_PATH` points at the engine directory itself, e.g.
     `...\UE_5.9`; the running editor's command line shows both).
  2. Install `SwitchUnrealBridge` into `<Project>/Plugins/` and enable it
     (plus `PythonScriptPlugin` and `EditorScriptingUtilities`) in the
     `.uproject` — via **Switch Console → Settings → Local apps**, or by
     copying the plugin source from the Switch repo and editing the
     `.uproject` yourself (back it up first).
  3. Close the editor gracefully (main window; never kill the process) and
     build: `<Engine>/Engine/Build/BatchFiles/Build.bat <Project>Editor Win64
     Development -Project=<path-to-uproject> -WaitMutex -NoHotReload`
     (on macOS/Linux use `Engine/Build/BatchFiles/Mac/Build.sh` with `Mac` or
     `Linux/Build.sh` with `Linux`).
  4. Relaunch the editor on the project; `Saved/Logs/<Project>.log` should
     show `Connected to Switch Console Local Tool Broker`.
  5. Verify read-only with `unreal_get_state` (intended `uprojectPath` and
     engine version) from a fresh session — tools are provisioned at session
     start, so a session that began before the connection will not gain them.
  Tell the user before closing or relaunching their editor.
- `PROJECT_MISMATCH`: List connected Unreal instances and ask the user to pin
  the intended project window in Switch Console.
- `USER_DENIED`: Respect the denial and ask how to proceed (or note that the
  category can be toggled to Auto in **Settings → Local apps**).

## 6. Finding and installing content from Fab
The editor's Fab toolset is exposed as `unreal_search_fab_listings`,
`unreal_search_fab_sellers`, `unreal_get_fab_listing_details`,
`unreal_search_fab_my_library`, `unreal_install_fab_listing`, and
`unreal_fab_sign_in`. It runs on the user's own signed-in Fab session.
- Search works signed out. Details, library, and install need sign-in: if a
  tool says nobody is signed in, warn the user and call `unreal_fab_sign_in`
  (it opens a browser), then retry.
- Flow: search → `unreal_get_fab_listing_details` when the user asks what
  something contains or costs (search results carry no prices and no
  description; never describe contents from a title) → install.
- Install only what the user owns (from `unreal_search_fab_my_library`
  results) or what is free (`free: true` in search results), passing one
  result's `listingId`, `title`, and an `installOptions` entry's fields
  (`assetFormat`, plus `engineVersion`/`distributionMethod` when present)
  exactly as returned. Never install anything the user did not ask for.
- Install is fire-and-forget: `handed-to-editor` means the download started,
  never that the asset is installed or usable. Say so, and point at the
  editor's download progress. A `code_plugin` install needs an editor
  restart afterwards.
- Name every listing with its `fabUrl` copied exactly from a result; never
  build or shorten a Fab URL. There is no total result count: `nextCursor`
  present means more pages exist.
- `mature: true` listings are 18+ content: tell the user and ask before
  reading their details, as the Fab website does.
