/**
 * A template's params as a form asks for them: the types and how each is
 * presented, reading `params:` from a document, each param's starting value,
 * whether a version 2 param's `if:` holds, and what a chain of candidates
 * resolves to. Pure, so Switch Console and the web dashboard draw the same
 * form from the same template. Mirrors `ParamSpec` and its neighbours in
 * core's `rooms_yaml`.
 */
import { load } from 'js-yaml';

/** Param types whose value names something that exists on the server. The
 * form offers a picker over the matching list, and the server checks the
 * value before provisioning. Mirrors `ENTITY_PARAM_TYPES` in core. */
export const ENTITY_PARAM_TYPES = ['agent', 'bridge', 'room', 'user', 'person'] as const;

/** Param types that may take a list of values (`multiple: true`), spliced
 * into the list they are written in. A `person` is a workspace member, by
 * user id. Mirrors `MULTIPLE_PARAM_TYPES` in core. */
export const MULTIPLE_PARAM_TYPES: readonly ParamType[] = ['agent', 'person'];

/** The `bridge` value that puts a template's room in Switch Console rather
 * than on a messaging app, with the person running it as a member. Offered
 * only on a server with `group_chats`; `$first` never picks it. Mirrors
 * `CONSOLE_ROOM` in core's `rooms_yaml`. */
export const CONSOLE_ROOM = 'Switch Console';
export type EntityParamType = (typeof ENTITY_PARAM_TYPES)[number];

/** Param types that say how an agent the template creates runs, left out of
 * the room document the server provisions. `provider` is the coding agent
 * that runs it; `location` where it runs as this Console knows it (this
 * computer or an SSH host), `machine` one of the owner's machines on the
 * server; `directory` its working directory. Mirrors `CONSOLE_PARAM_TYPES`
 * in core. */
export const CONSOLE_PARAM_TYPES = ['provider', 'location', 'machine', 'directory'] as const;
export type ConsoleParamType = (typeof CONSOLE_PARAM_TYPES)[number];

export type ParamType =
  | 'string'
  | 'number'
  | 'boolean'
  | 'enum'
  | EntityParamType
  | ConsoleParamType;

export const PARAM_TYPES: readonly ParamType[] = [
  'string',
  'number',
  'boolean',
  'enum',
  ...ENTITY_PARAM_TYPES,
  ...CONSOLE_PARAM_TYPES,
];

export function isConsoleParamType(type: ParamType): type is ConsoleParamType {
  return (CONSOLE_PARAM_TYPES as readonly string[]).includes(type);
}

export function isEntityParamType(type: ParamType): type is EntityParamType {
  return (ENTITY_PARAM_TYPES as readonly string[]).includes(type);
}

/** Param types whose `default` may be a list of candidates tried in order.
 * Mirrors `CHAIN_PARAM_TYPES` in core. A `user` param has no first:
 * `{$creator}` already names the deployer. */
export const CHAIN_PARAM_TYPES: readonly ParamType[] = [
  'agent',
  'bridge',
  'room',
  'provider',
  'location',
  'machine',
];

/** In a chain: the first thing of the param's type the server or the Console has. */
export const FIRST = '$first';
/** In a `room` param's chain: the room the template's own `room:` block describes. */
export const NEW = '$new';

/** How a form presents a param. `ask` is a visible input; `advanced` is
 * prefilled and folded away; `fixed` is shown but not editable. Mirrors
 * `ParamInput` in core. */
export type ParamInput = 'ask' | 'advanced' | 'fixed';
export const PARAM_INPUTS: readonly ParamInput[] = ['ask', 'advanced', 'fixed'];

/** One entry of a template's `params:`, as core's `ParamSpec` reads it. */
export type ParamSpec = {
  name: string;
  type: ParamType;
  description: string | null;
  /** The human name of the input, when the key is not one. */
  label: string | null;
  /** A value, or for a chain type (`CHAIN_PARAM_TYPES`) the candidates tried in order. */
  default: string | number | boolean | string[] | null;
  /** Whether the value may be empty when the template is used. Without a
   * default, or with a chain, a param is required unless the template says
   * `required: false`. */
  required: boolean;
  input: ParamInput;
  enum: string[] | null;
  /** String params carrying long text render as a textarea (a one-line input
   * would strip pasted newlines). Declared in the template: `multiline: true`. */
  multiline: boolean;
  /** A regular expression the whole value of a string param must match. */
  pattern: string | null;
  /** Bounds of a number param, inclusive. */
  min: number | null;
  max: number | null;
  /** A version 2 param's `if:`: asked only while it holds. Null when it has none. */
  condition: string | null;
  /** An `agent` or `person` param whose value is a list of them. Its default,
   * when it has one, is that list, not candidates. */
  multiple: boolean;
};

export function extractParams(raw: unknown): ParamSpec[] {
  if (raw === null || raw === undefined || typeof raw !== 'object') return [];
  const params = raw as Record<string, unknown>;
  return Object.entries(params).map(([name, spec]) => {
    if (spec === null || typeof spec !== 'object') {
      return {
        name,
        type: 'string' as const,
        description: null,
        label: null,
        default: null,
        required: true,
        input: 'ask' as const,
        enum: null,
        multiline: false,
        pattern: null,
        min: null,
        max: null,
        condition: null,
        multiple: false,
      };
    }
    const s = spec as Record<string, unknown>;
    const type = typeof s.type === 'string' ? s.type : 'string';
    // An unknown type is read as a string so the form still renders; the
    // server's schema is what rejects it, with a message naming the type.
    const validType = PARAM_TYPES.includes(type as ParamType) ? (type as ParamType) : 'string';
    const multiple = s.multiple === true && MULTIPLE_PARAM_TYPES.includes(validType);
    const list =
      multiple && Array.isArray(s.default)
        ? s.default.filter((v): v is string => typeof v === 'string')
        : null;
    const chain =
      !multiple && Array.isArray(s.default) && CHAIN_PARAM_TYPES.includes(validType)
        ? s.default.filter((c): c is string => typeof c === 'string')
        : null;
    const def: ParamSpec['default'] =
      list !== null
        ? list
        : chain !== null
          ? chain
          : s.default !== undefined && !Array.isArray(s.default)
            ? (s.default as string | number | boolean | null)
            : null;
    return {
      name,
      type: validType,
      description: typeof s.description === 'string' ? s.description : null,
      label: typeof s.label === 'string' && s.label.trim() ? s.label.trim() : null,
      default: def,
      required: typeof s.required === 'boolean' ? s.required : def === null || chain !== null,
      input: PARAM_INPUTS.includes(s.input as ParamInput) ? (s.input as ParamInput) : 'ask',
      enum: Array.isArray(s.enum) ? (s.enum as string[]) : null,
      multiline: validType === 'string' && s.multiline === true,
      pattern: validType === 'string' && typeof s.pattern === 'string' ? s.pattern : null,
      min: validType === 'number' && typeof s.min === 'number' ? s.min : null,
      max: validType === 'number' && typeof s.max === 'number' ? s.max : null,
      condition: typeof s.if === 'string' ? s.if : null,
      multiple,
    };
  });
}

/** A template document read as YAML. Throws, saying why, for text that is not
 * YAML or not a mapping. */
export function parseTemplateYaml(yamlText: string): Record<string, unknown> {
  let doc: unknown;
  try {
    doc = load(yamlText);
  } catch (e) {
    throw new Error(`Invalid YAML: ${e instanceof Error ? e.message : String(e)}`);
  }
  if (doc === null || typeof doc !== 'object' || Array.isArray(doc)) {
    throw new Error('Template must be a YAML mapping');
  }
  return doc as Record<string, unknown>;
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

/** How a form lays out what the template folds away. From the document's `form:` block. */
export type FormOptions = {
  advanced: {
    /** The heading of the fold that holds the `input: advanced` and `input: fixed` params. */
    label: string;
    /** Whether the fold starts open. */
    open: boolean;
  };
};

export function formOptions(yamlText: string): FormOptions {
  const form = asRecord(parseTemplateYaml(yamlText).form);
  const advanced = asRecord(form?.advanced);
  const label = typeof advanced?.label === 'string' ? advanced.label.trim() : '';
  return {
    advanced: {
      label: label || 'Advanced',
      open: advanced?.open === true,
    },
  };
}

export type Values = Record<string, string | number | boolean>;

/** Fill `{param}` and `{$builtin}` placeholders from `values`. A placeholder with no value yet is left as written. */
export function interpolate(template: string, values: Values): string {
  return template.replace(/\{(\$?[\w.]+)\}/g, (match, key: string) => {
    const val = values[key];
    return val !== undefined && val !== '' ? String(val) : match;
  });
}

export function hasPlaceholder(text: string): boolean {
  return /\{\$?[\w.]+\}/.test(text);
}

/**
 * Whether a version 2 condition holds with these values: `"{param}"` (true
 * when the value is), `"{param} == value"` or `"{param} != value"`. Mirrors
 * `holds` in core's template_v2. Something that is not a condition never holds.
 */
export function holds(condition: string | null | undefined, values: Values): boolean {
  if (condition === null || condition === undefined) return true;
  const match = /^\s*\{([A-Za-z_]\w*)\}\s*(?:(==|!=)\s*(.*?))?\s*$/.exec(condition);
  if (!match) return false;
  const [, name, op, literal] = match;
  const value = values[name!];
  if (!op) return value !== undefined && value !== '' && value !== false && value !== 0;
  const equal =
    value !== undefined && String(value) === (literal ?? '').trim().replace(/^['"]|['"]$/g, '');
  return op === '==' ? equal : !equal;
}

/** Every `{name}` placeholder written in `text`, without the braces. */
export function placeholdersIn(text: string): string[] {
  return [...text.matchAll(/\{(\$?\w+)\}/g)].map((m) => m[1]!);
}

export function typeLabel(type: ParamType): string {
  switch (type) {
    case 'string':
      return 'text';
    case 'boolean':
      return 'yes / no';
    case 'enum':
      return 'one of';
    default:
      return type;
  }
}

/** The name of the input on the form: the template's `label`, else a
 * readable name for the common types, else the param key. */
export function paramLabel(param: ParamSpec): string {
  if (param.label) return param.label;
  switch (param.type) {
    case 'bridge':
      return 'Messaging app';
    case 'provider':
      return 'Provider';
    case 'location':
      return 'Runs on';
    case 'machine':
      return 'Machine';
    case 'directory':
      return 'Directory';
    case 'room':
      return 'Room';
    default:
      return param.name;
  }
}

/** Whether the value may not be empty at Create. Read from the template. */
export function isRequired(param: ParamSpec): boolean {
  return param.required;
}

/** Whether the default is a chain of candidates rather than a value. */
export function isChain(param: ParamSpec): param is ParamSpec & { default: string[] } {
  return Array.isArray(param.default) && !param.multiple;
}

/** Each param's starting value: its default, `false` for a boolean without
 * one, empty for the rest. A chain starts empty and `resolveChain` fills it
 * once the candidates are known. */
export function defaultsFor(params: ParamSpec[]): Values {
  const defaults: Values = {};
  for (const param of params) {
    if (param.default !== null && !Array.isArray(param.default))
      defaults[param.name] = param.default;
    else if (param.type === 'boolean') defaults[param.name] = false;
    else defaults[param.name] = '';
  }
  return defaults;
}

export function isEmpty(value: string | number | boolean | undefined): boolean {
  return value === undefined || value === '';
}

export function missingParams(params: ParamSpec[], values: Values): ParamSpec[] {
  return params.filter((p) => isRequired(p) && isEmpty(values[p.name]));
}

// switch-core refuses, when a template is used, a value longer than this before
// matching it against the param's pattern (PARAM_PATTERN_VALUE_MAX_LENGTH in
// rooms_yaml.py), so a form does the same rather than run the template's
// regex unbounded on what the user types. A pattern's own length is held only
// when a template is saved, and one stored before that still loads and is
// still matched, so a form does not refuse a long pattern.
export const PARAM_PATTERN_VALUE_MAX_LENGTH = 10_000;

/** What is wrong with a value, by the template's own rules, or null. */
export function valueProblem(param: ParamSpec, value: string | number | boolean): string | null {
  if (isEmpty(value)) return null;
  if (param.type === 'string' && param.pattern !== null) {
    if (String(value).length > PARAM_PATTERN_VALUE_MAX_LENGTH)
      return `Must be at most ${PARAM_PATTERN_VALUE_MAX_LENGTH} characters to check against its pattern`;
    let re: RegExp;
    try {
      re = new RegExp(`^(?:${param.pattern})$`);
    } catch {
      return null;
    }
    if (!re.test(String(value))) return `Must match ${param.pattern}`;
  }
  if (param.type === 'number' && typeof value === 'number') {
    if (param.min !== null && value < param.min) return `Must be at least ${param.min}`;
    if (param.max !== null && value > param.max) return `Must be at most ${param.max}`;
  }
  return null;
}

/**
 * The inputs sent to the server: every filled param the server document
 * declares, with numbers converted. Params of a Console type are never sent,
 * nor those only an agent entry reads (`serverNames` says which are left).
 */
export function serverInputs(
  params: ParamSpec[],
  values: Values,
  serverNames: Set<string>
): Values {
  const inputs: Values = {};
  for (const param of params) {
    if (isConsoleParamType(param.type) || !serverNames.has(param.name)) continue;
    const val = values[param.name];
    if (isEmpty(val)) continue;
    inputs[param.name] = param.type === 'number' ? Number(val) : (val as string | boolean);
  }
  return inputs;
}

/** A messaging app as a candidate for a room. `connected` is whether its
 * connection is up in the server process that answered; absent from a server
 * predating the field. */
export type BridgeCandidate = {
  displayName: string;
  status: string;
  isDefault: boolean;
  connected?: boolean | null;
};

/** Where a room can be created: the messaging apps, the server's default
 * first, then by name, and Switch Console last when the server offers it.
 * An enabled app whose connection is down is left out, unless none is up:
 * then the bridges run in a process the server that answered cannot see, and
 * every enabled one counts, as the server resolves `$first`. */
export function bridgeCandidates(bridges: BridgeCandidate[], consoleOffered: boolean): string[] {
  const active = bridges.filter((b) => b.status === 'active');
  const connected = active.filter((b) => b.connected === true);
  const apps = (connected.length > 0 ? connected : active)
    .sort(
      (a, b) =>
        Number(b.isDefault) - Number(a.isDefault) || a.displayName.localeCompare(b.displayName)
    )
    .map((b) => b.displayName);
  return consoleOffered ? [...apps, CONSOLE_ROOM] : apps;
}

/**
 * The value a chain resolves to: the first candidate the server or the
 * Console has, `$first` standing for the first of `candidates`, `$new` for
 * the template's own room when `hasNewRoom`. Null when nothing matches.
 */
export function resolveChain(
  param: ParamSpec,
  candidates: string[],
  hasNewRoom = false
): string | null {
  if (!isChain(param)) return null;
  // `$first` is the first messaging app, never Switch Console, which a
  // template only gets by naming it (as the server resolves it).
  const firsts = candidates.filter((c) => !(param.type === 'bridge' && c === CONSOLE_ROOM));
  for (const candidate of param.default) {
    if (candidate === FIRST) {
      if (firsts.length > 0) return firsts[0]!;
    } else if (candidate === NEW) {
      if (param.type === 'room' && hasNewRoom) return NEW;
    } else if (candidates.includes(candidate)) {
      return candidate;
    }
  }
  return null;
}
