import type { ToolDefinition } from '@sandboxaq/switch-agent-runtime/hosted';

export const LOCAL_BROKER_PROTOCOL_VERSION = 1;
export const BLENDER_BRIDGE_PLUGIN_VERSION = '0.1.0';
export const UNREAL_BRIDGE_PLUGIN_VERSION = '0.1.0';

export type LocalAppKind = 'blender' | 'unreal';

export type LocalAppMode = 'gui' | 'headless';

/**
 * Capability categories that govern whether a tool runs in auto-mode or asks
 * the user for approval. Users can toggle each category globally or per agent.
 */
export type SafetyClass =
  | 'read'
  | 'visual'
  | 'scene_edit'
  | 'file_io'
  | 'destructive'
  | 'exec_code';

export const ALL_SAFETY_CLASSES: readonly SafetyClass[] = [
  'read',
  'visual',
  'scene_edit',
  'file_io',
  'destructive',
  'exec_code',
] as const;

export type LocalAppErrorCode =
  | 'NO_ACTIVE_INSTANCE'
  | 'PROJECT_MISMATCH'
  | 'EDITOR_BUSY'
  | 'ASSET_LOCKED'
  | 'MAIN_THREAD_TIMEOUT'
  | 'USER_DENIED'
  | 'EXECUTION_ERROR'
  | 'INVALID_PARAMS';

export interface BridgeRegistration {
  instanceId: string;
  app: LocalAppKind;
  appVersion: string;
  pluginVersion: string;
  protocolVersion: number;
  pid: number;
  mode: LocalAppMode;
  projectPath: string | null;
  projectName: string | null;
  capabilities: string[];
}

export interface BridgeStateChanged {
  instanceId: string;
  projectPath?: string | null;
  projectName?: string | null;
  busy?: boolean;
  dirty?: boolean;
}

export interface ConnectedLocalAppInstance extends BridgeRegistration {
  connectedAt: string;
  busy: boolean;
  dirty: boolean;
  pluginOutdated: boolean;
}

export interface ToolArtifact {
  kind: string;
  path: string;
  label?: string;
}

export interface BridgeToolCallParams {
  name: string;
  args: Record<string, unknown>;
  undoLabel?: string;
  artifactDir?: string;
  timeoutMs: number;
}

export interface BridgeToolProgress {
  requestId: string;
  percent?: number;
  message: string;
}

export interface BridgeToolResult {
  ok: boolean;
  data?: unknown;
  errorCode?: LocalAppErrorCode;
  errorMessage?: string;
  warnings?: string[];
  undoLabel?: string;
  logs?: string;
  artifacts?: ToolArtifact[];
}

export interface LocalBrokerDiscoveryFile {
  protocolVersion: number;
  port: number;
  token: string;
  pid: number;
  startedAt: string;
}

export interface LocalToolSpec extends ToolDefinition {
  app: LocalAppKind;
  safetyClass: SafetyClass;
  /** Optional dynamic override when a single tool supports destructive actions (e.g. action === 'delete'). */
  resolveSafetyClass?: (args: Record<string, unknown>) => SafetyClass;
  defaultTimeoutMs?: number;
}

export function effectiveSafetyClass(
  tool: LocalToolSpec,
  args: Record<string, unknown>
): SafetyClass {
  return tool.resolveSafetyClass ? tool.resolveSafetyClass(args) : tool.safetyClass;
}

/**
 * Blender v1 tool surface (13 tools across inspect, visual, core workflows, and Python escape hatch).
 */
export const BLENDER_TOOL_SPECS: readonly LocalToolSpec[] = [
  {
    app: 'blender',
    name: 'blender_get_state',
    safetyClass: 'read',
    description:
      'Get the active Blender file path, dirty status, active scene, interaction mode, render engine, and frame range.',
    inputSchema: {
      type: 'object',
      properties: {},
      additionalProperties: false,
    },
  },
  {
    app: 'blender',
    name: 'blender_get_scene_tree',
    safetyClass: 'read',
    description:
      'Return a bounded hierarchy of collections and objects in the active Blender scene (type, transform, triangle count, materials, modifiers).',
    inputSchema: {
      type: 'object',
      properties: {
        collection: {
          type: 'string',
          description: 'Optional collection name to scope the listing.',
        },
        maxObjects: {
          type: 'integer',
          minimum: 1,
          maximum: 500,
          default: 200,
          description: 'Maximum number of objects to return.',
        },
      },
      additionalProperties: false,
    },
  },
  {
    app: 'blender',
    name: 'blender_get_selection',
    safetyClass: 'read',
    description:
      'Inspect the currently selected objects, active object, and current mode in Blender.',
    inputSchema: {
      type: 'object',
      properties: {},
      additionalProperties: false,
    },
  },
  {
    app: 'blender',
    name: 'blender_inspect_object',
    safetyClass: 'read',
    description:
      'Inspect a single Blender object in detail: dimensions, bounding box, UV maps, material slots, modifiers, and animation actions.',
    inputSchema: {
      type: 'object',
      required: ['name'],
      properties: {
        name: { type: 'string', description: 'Exact object name in bpy.data.objects.' },
      },
      additionalProperties: false,
    },
  },
  {
    app: 'blender',
    name: 'blender_capture_viewport',
    safetyClass: 'visual',
    description:
      'Capture a PNG screenshot of the 3D viewport (optionally framed around target objects with shading/angle presets) for visual inspection.',
    inputSchema: {
      type: 'object',
      properties: {
        targetObjects: {
          type: 'array',
          items: { type: 'string' },
          description: 'Optional object names to frame in the viewport before capturing.',
        },
        shading: {
          type: 'string',
          enum: ['SOLID', 'MATERIAL', 'WIREFRAME', 'RENDERED'],
          default: 'MATERIAL',
        },
        width: { type: 'integer', minimum: 128, maximum: 2048, default: 1024 },
        height: { type: 'integer', minimum: 128, maximum: 2048, default: 768 },
      },
      additionalProperties: false,
    },
  },
  {
    app: 'blender',
    name: 'blender_render_preview',
    safetyClass: 'visual',
    defaultTimeoutMs: 120_000,
    description:
      'Render a fast low-sample Eevee or Cycles preview image to verify lighting, silhouette, and materials.',
    inputSchema: {
      type: 'object',
      properties: {
        engine: {
          type: 'string',
          enum: ['BLENDER_EEVEE_NEXT', 'CYCLES'],
          default: 'BLENDER_EEVEE_NEXT',
        },
        samples: { type: 'integer', minimum: 1, maximum: 128, default: 16 },
        width: { type: 'integer', minimum: 128, maximum: 2048, default: 1024 },
        height: { type: 'integer', minimum: 128, maximum: 2048, default: 768 },
      },
      additionalProperties: false,
    },
  },
  {
    app: 'blender',
    name: 'blender_manage_objects',
    safetyClass: 'scene_edit',
    resolveSafetyClass: (args) => (args.action === 'delete' ? 'destructive' : 'scene_edit'),
    description:
      'Create primitives, duplicate, rename, reparent, transform, apply transforms, move to collections, or delete Blender objects inside an Undo transaction.',
    inputSchema: {
      type: 'object',
      required: ['action'],
      properties: {
        action: {
          type: 'string',
          enum: [
            'create_primitive',
            'duplicate',
            'rename',
            'reparent',
            'transform',
            'apply_transforms',
            'move_to_collection',
            'delete',
          ],
        },
        targets: { type: 'array', items: { type: 'string' } },
        primitive: {
          type: 'string',
          enum: ['cube', 'sphere', 'cylinder', 'plane', 'cone', 'torus', 'empty'],
        },
        name: { type: 'string' },
        newName: { type: 'string' },
        parent: { type: ['string', 'null'] },
        collection: { type: 'string' },
        location: { type: 'array', items: { type: 'number' }, minItems: 3, maxItems: 3 },
        rotationEuler: { type: 'array', items: { type: 'number' }, minItems: 3, maxItems: 3 },
        scale: { type: 'array', items: { type: 'number' }, minItems: 3, maxItems: 3 },
      },
      additionalProperties: false,
    },
  },
  {
    app: 'blender',
    name: 'blender_apply_modifiers',
    safetyClass: 'scene_edit',
    description:
      'Add, configure, apply, or remove modifiers (Bevel, Subsurf, Mirror, Decimate, Solidify, Weighted Normal) on a Blender object.',
    inputSchema: {
      type: 'object',
      required: ['objectName', 'action'],
      properties: {
        objectName: { type: 'string' },
        action: { type: 'string', enum: ['add', 'configure', 'apply', 'remove'] },
        modifierType: {
          type: 'string',
          enum: ['BEVEL', 'SUBSURF', 'MIRROR', 'DECIMATE', 'SOLIDIFY', 'WEIGHTED_NORMAL'],
        },
        modifierName: { type: 'string' },
        settings: { type: 'object', additionalProperties: true },
      },
      additionalProperties: false,
    },
  },
  {
    app: 'blender',
    name: 'blender_manage_materials',
    safetyClass: 'scene_edit',
    description:
      'Create or update PBR Principled BSDF materials, assign materials to object slots, or bind texture image paths.',
    inputSchema: {
      type: 'object',
      required: ['action', 'materialName'],
      properties: {
        action: { type: 'string', enum: ['create_or_update', 'assign', 'set_textures'] },
        materialName: { type: 'string' },
        objectName: { type: 'string' },
        slotIndex: { type: 'integer', minimum: 0, default: 0 },
        baseColor: { type: 'array', items: { type: 'number' }, minItems: 4, maxItems: 4 },
        metallic: { type: 'number', minimum: 0, maximum: 1 },
        roughness: { type: 'number', minimum: 0, maximum: 1 },
        textures: {
          type: 'object',
          properties: {
            baseColorPath: { type: 'string' },
            normalPath: { type: 'string' },
            roughnessPath: { type: 'string' },
            metallicPath: { type: 'string' },
          },
          additionalProperties: false,
        },
      },
      additionalProperties: false,
    },
  },
  {
    app: 'blender',
    name: 'blender_validate_asset',
    safetyClass: 'read',
    description:
      'Run game-readiness checks on target objects: triangle budget, unapplied scale/rotation, missing UV maps, non-manifold geometry, and pivot placement.',
    inputSchema: {
      type: 'object',
      properties: {
        targets: { type: 'array', items: { type: 'string' } },
        maxTriangles: { type: 'integer', minimum: 1, default: 50_000 },
      },
      additionalProperties: false,
    },
  },
  {
    app: 'blender',
    name: 'blender_export_asset',
    safetyClass: 'file_io',
    defaultTimeoutMs: 120_000,
    description:
      'Export selected or specified objects to FBX, glTF/GLB, or USD with game-engine presets (e.g. unreal_static_mesh) and optional asset.json handoff manifest.',
    inputSchema: {
      type: 'object',
      required: ['outputPath', 'format'],
      properties: {
        outputPath: {
          type: 'string',
          description: 'Destination file path (.glb, .gltf, .fbx, .usd).',
        },
        format: { type: 'string', enum: ['glb', 'gltf', 'fbx', 'usd'] },
        preset: {
          type: 'string',
          enum: ['default', 'unreal_static_mesh', 'unreal_skeletal_mesh'],
          default: 'unreal_static_mesh',
        },
        targets: { type: 'array', items: { type: 'string' } },
        writeManifest: { type: 'boolean', default: true },
        targetUnrealPath: {
          type: 'string',
          description: 'Optional target /Game/... asset path written to asset.json.',
        },
      },
      additionalProperties: false,
    },
  },
  {
    app: 'blender',
    name: 'blender_save_or_checkpoint',
    safetyClass: 'file_io',
    description:
      'Save the active .blend file or write a non-destructive checkpoint copy before risky edits.',
    inputSchema: {
      type: 'object',
      required: ['mode'],
      properties: {
        mode: { type: 'string', enum: ['save', 'checkpoint'] },
        checkpointPath: {
          type: 'string',
          description:
            'Optional path for checkpoint copy; defaults next to the active .blend file.',
        },
      },
      additionalProperties: false,
    },
  },
  {
    app: 'blender',
    name: 'blender_exec_python',
    safetyClass: 'exec_code',
    defaultTimeoutMs: 60_000,
    description:
      'Execute arbitrary bpy Python code on Blender main thread wrapped in an Undo transaction, returning stdout/stderr and an optional JSON-serializable `result` variable.',
    inputSchema: {
      type: 'object',
      required: ['code'],
      properties: {
        code: { type: 'string', description: 'Python code to execute with `bpy` imported.' },
        undoLabel: { type: 'string', description: 'Label shown in Blender Undo history.' },
      },
      additionalProperties: false,
    },
  },
] as const;

/**
 * Unreal Engine v1 tool surface (14 tools across inspect, visual, core workflows, and Python escape hatch).
 */
export const UNREAL_TOOL_SPECS: readonly LocalToolSpec[] = [
  {
    app: 'unreal',
    name: 'unreal_get_state',
    safetyClass: 'read',
    description:
      'Get the active .uproject path, Unreal Engine version, open level, PIE (Play-in-Editor) status, and shader compile / Asset Registry busy state.',
    inputSchema: {
      type: 'object',
      properties: {},
      additionalProperties: false,
    },
  },
  {
    app: 'unreal',
    name: 'unreal_get_selection',
    safetyClass: 'read',
    description:
      'Inspect currently selected Actors in the World Outliner and selected assets in the Content Browser.',
    inputSchema: {
      type: 'object',
      properties: {},
      additionalProperties: false,
    },
  },
  {
    app: 'unreal',
    name: 'unreal_search_assets',
    safetyClass: 'read',
    description:
      'Query Unreal Asset Registry by package path, class name (StaticMesh, Blueprint, MaterialInstanceConstant, DataAsset), and optional name substring.',
    inputSchema: {
      type: 'object',
      properties: {
        path: {
          type: 'string',
          default: '/Game',
          description: 'Content path prefix (e.g. /Game/Props).',
        },
        className: { type: 'string', description: 'Optional UClass short name filter.' },
        query: { type: 'string', description: 'Optional case-insensitive asset name substring.' },
        maxResults: { type: 'integer', minimum: 1, maximum: 500, default: 100 },
      },
      additionalProperties: false,
    },
  },
  {
    app: 'unreal',
    name: 'unreal_get_level_actors',
    safetyClass: 'read',
    description:
      'List actors in the active editor level with optional class, tag, or folder filters.',
    inputSchema: {
      type: 'object',
      properties: {
        className: { type: 'string' },
        tag: { type: 'string' },
        folderPath: { type: 'string' },
        maxActors: { type: 'integer', minimum: 1, maximum: 500, default: 200 },
      },
      additionalProperties: false,
    },
  },
  {
    app: 'unreal',
    name: 'unreal_read_logs',
    safetyClass: 'read',
    description:
      'Tail and filter recent Unreal Editor Output Log lines (errors, warnings, Blueprint compile, Live Coding).',
    inputSchema: {
      type: 'object',
      properties: {
        maxLines: { type: 'integer', minimum: 1, maximum: 500, default: 100 },
        category: {
          type: 'string',
          description: 'Optional log category filter (e.g. LogBlueprint).',
        },
        minSeverity: { type: 'string', enum: ['all', 'warning', 'error'], default: 'all' },
      },
      additionalProperties: false,
    },
  },
  {
    app: 'unreal',
    name: 'unreal_capture_viewport',
    safetyClass: 'visual',
    description:
      'Capture a PNG screenshot of the active Unreal Editor viewport (optionally framed on target actors or switched to wireframe/collision/unlit view modes).',
    inputSchema: {
      type: 'object',
      properties: {
        targetActors: { type: 'array', items: { type: 'string' } },
        viewMode: {
          type: 'string',
          enum: ['lit', 'unlit', 'wireframe', 'collision', 'lightmap_density'],
          default: 'lit',
        },
        width: { type: 'integer', minimum: 128, maximum: 2048, default: 1280 },
        height: { type: 'integer', minimum: 128, maximum: 2048, default: 720 },
      },
      additionalProperties: false,
    },
  },
  {
    app: 'unreal',
    name: 'unreal_import_asset',
    safetyClass: 'file_io',
    defaultTimeoutMs: 120_000,
    description:
      'Import or reimport an FBX, glTF/GLB, texture, or audio file (or read an asset.json handoff manifest) into a target /Game/... content path.',
    inputSchema: {
      type: 'object',
      required: ['sourcePath', 'destinationPath'],
      properties: {
        sourcePath: {
          type: 'string',
          description: 'Absolute path to source file or asset.json manifest.',
        },
        destinationPath: {
          type: 'string',
          description: 'Target Unreal package folder (e.g. /Game/Props).',
        },
        assetName: { type: 'string' },
        replaceExisting: { type: 'boolean', default: true },
        generateLods: { type: 'boolean', default: true },
        collisionPreset: {
          type: 'string',
          enum: ['default', 'convex', 'box', 'complex_as_simple'],
          default: 'default',
        },
      },
      additionalProperties: false,
    },
  },
  {
    app: 'unreal',
    name: 'unreal_manage_actors',
    safetyClass: 'scene_edit',
    resolveSafetyClass: (args) => (args.action === 'delete' ? 'destructive' : 'scene_edit'),
    description:
      'Spawn, transform, rename, tag, set properties, or delete actors in the active level inside an FScopedTransaction.',
    inputSchema: {
      type: 'object',
      required: ['action'],
      properties: {
        action: {
          type: 'string',
          enum: ['spawn', 'transform', 'rename', 'set_tags', 'set_property', 'delete'],
        },
        actorClass: {
          type: 'string',
          description: 'Class or asset path to spawn (e.g. StaticMeshActor or /Game/...).',
        },
        targets: {
          type: 'array',
          items: { type: 'string' },
          description: 'Actor labels or names.',
        },
        label: { type: 'string' },
        location: { type: 'array', items: { type: 'number' }, minItems: 3, maxItems: 3 },
        rotation: { type: 'array', items: { type: 'number' }, minItems: 3, maxItems: 3 },
        scale: { type: 'array', items: { type: 'number' }, minItems: 3, maxItems: 3 },
        tags: { type: 'array', items: { type: 'string' } },
        propertyName: { type: 'string' },
        propertyValue: {},
      },
      additionalProperties: false,
    },
  },
  {
    app: 'unreal',
    name: 'unreal_manage_materials',
    safetyClass: 'scene_edit',
    description:
      'Create or update MaterialInstanceConstant parameters (scalar, vector, texture) and assign materials to mesh assets or level actors.',
    inputSchema: {
      type: 'object',
      required: ['action', 'materialPath'],
      properties: {
        action: { type: 'string', enum: ['create_instance', 'set_parameters', 'assign_to_actor'] },
        materialPath: { type: 'string' },
        parentMaterialPath: { type: 'string' },
        actorLabel: { type: 'string' },
        slotIndex: { type: 'integer', minimum: 0, default: 0 },
        scalarParams: { type: 'object', additionalProperties: { type: 'number' } },
        vectorParams: {
          type: 'object',
          additionalProperties: {
            type: 'array',
            items: { type: 'number' },
            minItems: 4,
            maxItems: 4,
          },
        },
        textureParams: { type: 'object', additionalProperties: { type: 'string' } },
      },
      additionalProperties: false,
    },
  },
  {
    app: 'unreal',
    name: 'unreal_manage_data_assets',
    safetyClass: 'scene_edit',
    description:
      'Read or update DataTable rows and DataAsset properties for game balance, items, enemies, or dialogue.',
    inputSchema: {
      type: 'object',
      required: ['action', 'assetPath'],
      properties: {
        action: { type: 'string', enum: ['read', 'upsert_row', 'set_properties'] },
        assetPath: { type: 'string' },
        rowName: { type: 'string' },
        values: { type: 'object', additionalProperties: true },
      },
      additionalProperties: false,
    },
  },
  {
    app: 'unreal',
    name: 'unreal_blueprint_inspect',
    safetyClass: 'read',
    description:
      'Inspect a Blueprint asset: parent class, components, variables, functions, and compile status/errors.',
    inputSchema: {
      type: 'object',
      required: ['assetPath'],
      properties: {
        assetPath: {
          type: 'string',
          description: 'Blueprint package path (e.g. /Game/Blueprints/BP_Player).',
        },
      },
      additionalProperties: false,
    },
  },
  {
    app: 'unreal',
    name: 'unreal_run_build_or_compile',
    safetyClass: 'destructive',
    defaultTimeoutMs: 180_000,
    description:
      'Trigger Blueprint compilation, Live Coding C++ compile, or level lighting/navigation build with streamed log output.',
    inputSchema: {
      type: 'object',
      required: ['target'],
      properties: {
        target: {
          type: 'string',
          enum: ['blueprint', 'live_coding', 'save_all', 'validate_assets'],
        },
        assetPath: {
          type: 'string',
          description: 'Optional Blueprint or folder path to scope compilation/validation.',
        },
      },
      additionalProperties: false,
    },
  },
  {
    app: 'unreal',
    name: 'unreal_control_pie',
    safetyClass: 'scene_edit',
    description:
      'Start or stop Play-in-Editor (PIE) or run an automation test to verify runtime gameplay behavior.',
    inputSchema: {
      type: 'object',
      required: ['action'],
      properties: {
        action: { type: 'string', enum: ['start', 'stop', 'status'] },
      },
      additionalProperties: false,
    },
  },
  {
    app: 'unreal',
    name: 'unreal_exec_python',
    safetyClass: 'exec_code',
    defaultTimeoutMs: 60_000,
    description:
      'Execute arbitrary unreal Python code on Unreal Editor GameThread inside an FScopedTransaction, returning Output Log and an optional JSON-serializable `result` variable.',
    inputSchema: {
      type: 'object',
      required: ['code'],
      properties: {
        code: {
          type: 'string',
          description: 'Python code executed via PythonScriptPlugin with `unreal` imported.',
        },
        undoLabel: { type: 'string' },
      },
      additionalProperties: false,
    },
  },
] as const;

export const LOCAL_TOOL_CATALOG: ReadonlyMap<string, LocalToolSpec> = new Map(
  [...BLENDER_TOOL_SPECS, ...UNREAL_TOOL_SPECS].map((spec) => [spec.name, spec])
);
