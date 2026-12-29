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
  workingDir?: string;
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

function matchesJsonType(value: unknown, expected: string): boolean {
  switch (expected) {
    case 'null':
      return value === null;
    case 'boolean':
      return typeof value === 'boolean';
    case 'string':
      return typeof value === 'string';
    case 'number':
      return typeof value === 'number' && Number.isFinite(value);
    case 'integer':
      return typeof value === 'number' && Number.isInteger(value);
    case 'array':
      return Array.isArray(value);
    case 'object':
      return typeof value === 'object' && value !== null && !Array.isArray(value);
    default:
      return true;
  }
}

function validateJsonValue(
  schema: Record<string, unknown>,
  value: unknown,
  path: string
): string | null {
  if (schema.type !== undefined) {
    const allowed = Array.isArray(schema.type)
      ? schema.type.filter((t): t is string => typeof t === 'string')
      : typeof schema.type === 'string'
        ? [schema.type]
        : [];
    if (allowed.length > 0 && !allowed.some((t) => matchesJsonType(value, t))) {
      return `Invalid type for "${path}": expected ${allowed.join(' | ')}.`;
    }
  }

  if (Array.isArray(schema.enum)) {
    if (!schema.enum.includes(value)) {
      return `Invalid value for "${path}": expected one of ${schema.enum.map((v) => JSON.stringify(v)).join(', ')}.`;
    }
  }

  if (typeof value === 'number') {
    if (typeof schema.minimum === 'number' && value < schema.minimum) {
      return `Invalid value for "${path}": ${value} is less than minimum ${schema.minimum}.`;
    }
    if (typeof schema.maximum === 'number' && value > schema.maximum) {
      return `Invalid value for "${path}": ${value} is greater than maximum ${schema.maximum}.`;
    }
  }

  if (Array.isArray(value)) {
    if (typeof schema.minItems === 'number' && value.length < schema.minItems) {
      return `Invalid value for "${path}": expected at least ${schema.minItems} items.`;
    }
    if (typeof schema.maxItems === 'number' && value.length > schema.maxItems) {
      return `Invalid value for "${path}": expected at most ${schema.maxItems} items.`;
    }
    if (schema.items && typeof schema.items === 'object' && !Array.isArray(schema.items)) {
      const itemSchema = schema.items as Record<string, unknown>;
      for (let i = 0; i < value.length; i += 1) {
        const err = validateJsonValue(itemSchema, value[i], `${path}[${i}]`);
        if (err) return err;
      }
    }
  }

  if (typeof value === 'object' && value !== null && !Array.isArray(value)) {
    const obj = value as Record<string, unknown>;
    const required = Array.isArray(schema.required) ? schema.required : [];
    for (const key of required) {
      if (typeof key === 'string' && obj[key] === undefined) {
        return `Missing required argument "${path ? `${path}.` : ''}${key}".`;
      }
    }

    const properties =
      schema.properties &&
      typeof schema.properties === 'object' &&
      !Array.isArray(schema.properties)
        ? (schema.properties as Record<string, Record<string, unknown>>)
        : {};
    const additional = schema.additionalProperties;

    for (const [key, propValue] of Object.entries(obj)) {
      if (propValue === undefined) continue;
      const propPath = path ? `${path}.${key}` : key;
      if (Object.hasOwn(properties, key)) {
        const err = validateJsonValue(properties[key]!, propValue, propPath);
        if (err) return err;
      } else if (additional === false) {
        return `Unknown argument "${propPath}".`;
      } else if (additional && typeof additional === 'object' && !Array.isArray(additional)) {
        const err = validateJsonValue(additional as Record<string, unknown>, propValue, propPath);
        if (err) return err;
      }
    }
  }

  return null;
}

/**
 * Validate tool call arguments against a tool spec's JSON Schema before routing
 * or safety classification. Returns an error message when invalid, or null.
 */
export function validateToolArgs(
  schema: Record<string, unknown>,
  args: Record<string, unknown>
): string | null {
  return validateJsonValue(schema, args, '');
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
    defaultTimeoutMs: 120_000,
    description:
      'Capture a visual review artifact from the 3D viewport: a single PNG, a 2x2 contact_sheet PNG (3/4, front, side, wireframe), a side-by-side before_after PNG, or an orbit turntable (MP4/GIF via ffmpeg).',
    inputSchema: {
      type: 'object',
      properties: {
        mode: {
          type: 'string',
          enum: ['single', 'contact_sheet', 'before_after', 'turntable'],
          default: 'single',
          description: 'Capture layout mode.',
        },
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
        beforeImagePath: {
          type: 'string',
          description: 'Pre-turn PNG path required when mode is "before_after".',
        },
        frames: {
          type: 'integer',
          minimum: 8,
          maximum: 48,
          default: 20,
          description: 'Orbit frame count when mode is "turntable".',
        },
        format: {
          type: 'string',
          enum: ['png', 'gif', 'mp4'],
          description:
            'Output format (png for single/contact_sheet/before_after; mp4 or gif for turntable).',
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
    resolveSafetyClass: (args) =>
      typeof args.action === 'string' && args.action.toLowerCase() === 'delete'
        ? 'destructive'
        : 'scene_edit',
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
    resolveSafetyClass: (args) =>
      typeof args.action === 'string' && args.action.toLowerCase() === 'set_textures'
        ? 'file_io'
        : 'scene_edit',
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
          description: 'Optional target /Game/... asset path written to <stem>.asset.json.',
        },
        collision: {
          type: 'string',
          enum: ['default', 'convex', 'box', 'complex_as_simple'],
          default: 'convex',
        },
        generateLods: { type: 'boolean', default: true },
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
 * Unreal Engine v1 tool surface (20 tools: inspect, visual, core workflows, Fab, and the Python escape hatch).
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
    defaultTimeoutMs: 120_000,
    description:
      'Capture a visual review artifact from the Unreal Editor viewport: a single PNG, a 2x2 contact_sheet PNG (lit, unlit, wireframe, collision), a side-by-side before_after PNG, or an orbit turntable (MP4/GIF via ffmpeg).',
    inputSchema: {
      type: 'object',
      properties: {
        mode: {
          type: 'string',
          enum: ['single', 'contact_sheet', 'before_after', 'turntable'],
          default: 'single',
        },
        targetActors: { type: 'array', items: { type: 'string' } },
        viewMode: {
          type: 'string',
          enum: ['lit', 'unlit', 'wireframe', 'collision', 'lightmap_density'],
          default: 'lit',
        },
        beforeImagePath: {
          type: 'string',
          description: 'Pre-turn PNG path required when mode is "before_after".',
        },
        frames: {
          type: 'integer',
          minimum: 8,
          maximum: 48,
          default: 20,
        },
        format: {
          type: 'string',
          enum: ['png', 'gif', 'mp4'],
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
    resolveSafetyClass: (args) => (args.replaceExisting === true ? 'destructive' : 'file_io'),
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
        replaceExisting: { type: 'boolean', default: false },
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
    resolveSafetyClass: (args) =>
      typeof args.action === 'string' && args.action.toLowerCase() === 'delete'
        ? 'destructive'
        : 'scene_edit',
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
      'Update MaterialInstanceConstant parameters (scalar, vector, texture) and assign materials to level actors.',
    inputSchema: {
      type: 'object',
      required: ['action', 'materialPath'],
      properties: {
        action: { type: 'string', enum: ['set_parameters', 'assign_to_actor'] },
        materialPath: { type: 'string' },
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
      'Update DataAsset editor properties for game balance, items, enemies, or dialogue.',
    inputSchema: {
      type: 'object',
      required: ['action', 'assetPath', 'values'],
      properties: {
        action: { type: 'string', enum: ['set_properties'] },
        assetPath: { type: 'string' },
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
      'Trigger Blueprint compilation or save all dirty packages with streamed log output.',
    inputSchema: {
      type: 'object',
      required: ['target'],
      properties: {
        target: {
          type: 'string',
          enum: ['blueprint', 'save_all'],
        },
        assetPath: {
          type: 'string',
          description: 'Blueprint asset path when target is blueprint.',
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
  {
    app: 'unreal',
    name: 'unreal_search_fab_listings',
    safetyClass: 'read',
    defaultTimeoutMs: 60_000,
    description:
      "Search the whole Fab marketplace through the editor's Fab session (works signed out too). Returns JSON {query, results[], nextCursor}; each result has listingId, title, seller, fabUrl, free, licenses, assetFormats and installOptions, but no prices and no total count. Name listings only with their fabUrl copied exactly from a result, never built from the listingId. Empty installOptions means this editor cannot install that listing.",
    inputSchema: {
      type: 'object',
      properties: {
        keywords: {
          type: 'string',
          description:
            'Nouns/adjectives to search for, e.g. "medieval village". Omit to browse by sort alone.',
        },
        sortBy: {
          type: 'string',
          enum: ['relevance', 'newest', 'oldest', 'rating', 'title', 'title-desc', 'last-updated'],
          description: 'Result order. Omit for relevance.',
        },
        freeOnly: {
          type: 'boolean',
          description: 'Only listings with a license that costs nothing.',
        },
        assetFormats: {
          type: 'string',
          description:
            'Comma-separated formats: unreal-engine, glb, gltf, fbx, converted-files, metahuman (the installable set, default).',
        },
        count: { type: 'integer', minimum: 1, maximum: 24, default: 12 },
        cursor: {
          type: 'string',
          description: 'nextCursor from a previous search, passed through unchanged.',
        },
        listingTypes: {
          type: 'string',
          description:
            'Comma-separated types: 3d-model, material, animation, vfx, hdri, game-system, tool-and-plugin, ...',
        },
        categories: {
          type: 'string',
          description: 'Comma-separated Fab category slugs, e.g. "environments".',
        },
        sellers: {
          type: 'string',
          description: 'Comma-separated sellerIds (from unreal_search_fab_sellers), never names.',
        },
        excludedSellers: { type: 'string', description: 'Comma-separated sellerIds to leave out.' },
        licenses: {
          type: 'string',
          description: 'Comma-separated: personal, professional, cc-0, cc-by, legacy-uem.',
        },
        minAverageRating: {
          type: 'integer',
          minimum: 0,
          maximum: 5,
          description: 'Whole stars only.',
        },
        tags: {
          type: 'string',
          description: 'Comma-separated lowercase Fab tags; every listing must carry all of them.',
        },
      },
      additionalProperties: false,
    },
  },
  {
    app: 'unreal',
    name: 'unreal_search_fab_sellers',
    safetyClass: 'read',
    defaultTimeoutMs: 60_000,
    description:
      'Find Fab sellers by (partial) name; returns sellerId, sellerName, traderStatus and profileUrl. Use it to turn a seller name into the sellerIds the search filters take. Give profileUrl exactly as returned whenever a seller is named.',
    inputSchema: {
      type: 'object',
      required: ['sellerName'],
      properties: {
        sellerName: { type: 'string', description: "The seller's name or part of it." },
        count: { type: 'integer', minimum: 1, maximum: 24, default: 12 },
        cursor: { type: 'string', description: 'nextCursor from a previous search, unchanged.' },
      },
      additionalProperties: false,
    },
  },
  {
    app: 'unreal',
    name: 'unreal_get_fab_listing_details',
    safetyClass: 'read',
    defaultTimeoutMs: 60_000,
    description:
      'Read one Fab listing in full: description, tags, licenses with prices, rating, engine versions. Describe contents only from this description and tags, never from the title. Needs the editor signed in to Fab (unreal_fab_sign_in). Give fabUrl exactly as returned.',
    inputSchema: {
      type: 'object',
      required: ['listingId'],
      properties: {
        listingId: {
          type: 'string',
          description:
            'From an unreal_search_fab_listings or unreal_search_fab_my_library result, unchanged.',
        },
      },
      additionalProperties: false,
    },
  },
  {
    app: 'unreal',
    name: 'unreal_search_fab_my_library',
    safetyClass: 'read',
    defaultTimeoutMs: 60_000,
    description:
      'List or search everything the user owns on Fab (owned is always true; never quote prices). Needs the editor signed in to Fab. Installable results carry installOptions to pass to unreal_install_fab_listing; results from here are the ones to install for anything not free.',
    inputSchema: {
      type: 'object',
      properties: {
        keywords: {
          type: 'string',
          description: 'Terms to search the library for. Omit to list everything.',
        },
        assetFormats: {
          type: 'string',
          description:
            'Comma-separated formats to restrict to, including ones this editor cannot install.',
        },
        sortBy: {
          type: 'string',
          enum: ['relevance', 'newest', 'oldest', 'title', 'title-desc', 'last-updated'],
          description: 'Result order; pass "newest" when paging.',
        },
        count: { type: 'integer', minimum: 1, maximum: 24, default: 12 },
        cursor: { type: 'string', description: 'nextCursor from a previous search, unchanged.' },
        listingTypes: { type: 'string', description: 'Comma-separated listing types.' },
        categories: { type: 'string', description: 'Comma-separated category slugs.' },
        sellers: { type: 'string', description: 'Comma-separated sellerIds, never names.' },
        excludedSellers: { type: 'string', description: 'Comma-separated sellerIds to leave out.' },
        licenses: { type: 'string', description: 'Comma-separated licenses owned under.' },
        tags: { type: 'string', description: 'Comma-separated lowercase Fab tags, all required.' },
        addedSince: {
          type: 'string',
          description: 'Only items added on/after this YYYY-MM-DD date.',
        },
        minAverageRating: {
          type: 'integer',
          minimum: 0,
          maximum: 5,
          description: 'Whole stars only; results carry no rating.',
        },
      },
      additionalProperties: false,
    },
  },
  {
    app: 'unreal',
    name: 'unreal_install_fab_listing',
    safetyClass: 'file_io',
    resolveSafetyClass: (args) =>
      typeof args.distributionMethod === 'string' &&
      args.distributionMethod.toLowerCase() === 'code_plugin'
        ? 'exec_code'
        : 'file_io',
    defaultTimeoutMs: 120_000,
    description:
      'Install a Fab listing into this project: one the user owns (from unreal_search_fab_my_library) or a free one (free=true in search results). Pass listingId, title and one installOptions entry fields (assetFormat, plus engineVersion/distributionMethod when the option has them) exactly as returned. Fire-and-forget: status "handed-to-editor" means the download started, never that it is installed; progress shows in the editor. A code_plugin install needs an editor restart.',
    inputSchema: {
      type: 'object',
      required: ['listingId', 'assetFormat'],
      properties: {
        listingId: { type: 'string', description: 'From a search/library result, unchanged.' },
        assetFormat: {
          type: 'string',
          description:
            'One installOptions.assetFormat: unreal-engine, glb, gltf, fbx, converted-files, metahuman.',
        },
        engineVersion: {
          type: 'string',
          description: 'The same option\u2019s engineVersion, e.g. "UE_5.6", when it has one.',
        },
        distributionMethod: {
          type: 'string',
          description:
            'The same option\u2019s distributionMethod: asset_pack or code_plugin, when it has one.',
        },
        title: {
          type: 'string',
          description:
            'The result\u2019s title; shown in the editor download notification and names the import folder.',
        },
      },
      additionalProperties: false,
    },
  },
  {
    app: 'unreal',
    name: 'unreal_fab_sign_in',
    safetyClass: 'file_io',
    defaultTimeoutMs: 180_000,
    description:
      'Open a browser so the user can sign in to Fab in this editor (needed for unreal_search_fab_my_library, unreal_get_fab_listing_details and unreal_install_fab_listing). Tell the user first; after they finish, retry the tool that asked for sign-in.',
    inputSchema: {
      type: 'object',
      properties: {},
      additionalProperties: false,
    },
  },
] as const;

export const LOCAL_TOOL_CATALOG: ReadonlyMap<string, LocalToolSpec> = new Map(
  [...BLENDER_TOOL_SPECS, ...UNREAL_TOOL_SPECS].map((spec) => [spec.name, spec])
);
