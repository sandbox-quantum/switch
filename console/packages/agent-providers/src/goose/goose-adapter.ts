import { createAcpAdapter, type AcpAdapter } from '../acp/acp-adapter';
import type { AcpAdapterOptions, AcpProviderHooks } from '../acp/hooks';
import type { AcpPermissionRequest, AcpToolCall } from '../acp/protocol';
import type { RuntimeMode } from '../adapter';
import type { ItemType } from '../events';
import { checkGooseSignIn, GOOSE_LOGIN, verifyGooseSignIn } from './sign-in';

// Goose's bundled extensions, as `goose info -v` lists them. A tool call from
// any other extension is from an MCP server the session registered.
const GOOSE_EXTENSIONS = new Set([
  'analyze',
  'apps',
  'chatrecall',
  'code_execution',
  'developer',
  'Extension Manager',
  'scheduler',
  'skills',
  'summarize',
  'summon',
  'todo',
  'tom',
]);

// A new Goose session starts in the machine's GOOSE_MODE, `auto` unless set,
// which approves every tool call; so every session gets a mode. Goose keeps it
// on the session and never writes it to its config. In `smart_approve` its
// model judge reviews only tools with no read-only annotation: Goose 1.62
// marks its own `shell`, `write` and `edit` not read-only, so every command
// asks (`cat` included) and only its read-only `tree` runs unasked.
const GOOSE_MODES: Record<RuntimeMode, string> = {
  'approval-required': 'approve',
  'auto-accept-edits': 'approve',
  auto: 'smart_approve',
  'full-access': 'auto',
};

const ITEM_TYPES: Record<string, ItemType> = {
  'developer/shell': 'command_execution',
  'developer/write': 'file_change',
  'developer/edit': 'file_change',
  'summon/delegate': 'subagent',
};

function gooseTool(toolCall: AcpToolCall): { extension: string; tool: string } | undefined {
  const call = (toolCall._meta?.goose as { toolCall?: unknown } | undefined)?.toolCall as
    | { extensionName?: unknown; toolName?: unknown }
    | undefined;
  return typeof call?.extensionName === 'string' && typeof call.toolName === 'string'
    ? { extension: call.extensionName, tool: call.toolName }
    : undefined;
}

/**
 * Goose's permission request carries no `_meta` and always the kind `other`,
 * only a title naming the tool (`shell · ls`, `write · notes.txt`), so the
 * kind is read from the title and the tool's arguments. It offers
 * `allow_always`, which Goose writes to its machine-wide `permission.yaml`,
 * outliving the session and covering every Goose session on the machine:
 * only the once options are kept, with readable labels.
 */
export function gooseRequest(request: AcpPermissionRequest): void {
  const { toolCall } = request;
  const tool = toolCall.title?.match(/^(\w+) · /)?.[1];
  const input = toolCall.rawInput ?? {};
  if (tool === 'shell' && typeof input.command === 'string') toolCall.kind = 'execute';
  else if ((tool === 'write' || tool === 'edit') && typeof input.path === 'string')
    toolCall.kind = 'edit';
  request.options = request.options.flatMap((option) =>
    option.kind === 'allow_once'
      ? [{ ...option, name: 'Allow once' }]
      : option.kind === 'reject_once'
        ? [{ ...option, name: 'Reject' }]
        : []
  );
}

/** Goose's `goose acp`, with its session modes and its tool and permission metadata. */
export const gooseAcp: AcpProviderHooks = {
  provider: 'goose',
  label: 'Goose',
  defaultBinary: 'goose',
  capabilities: {
    modelSwitchInSession: true,
    steering: false,
    resume: true,
    approvals: true,
    userInput: false,
  },
  launch: ({ binaryPath, env }) => ({ command: binaryPath, args: ['acp'], env }),
  loginCommand: GOOSE_LOGIN,
  terminalLogin: true,
  inheritEnv: ['GOOSE_PROVIDER', 'GOOSE_MODEL', 'GOOSE_DISABLE_KEYRING'],
  // `goose info -v` and the provider's key, where this check can read it
  // (`checkGooseSignIn`); a key is tried when a login is given or rechecked.
  checkSignIn: checkGooseSignIn,
  verifySignIn: verifyGooseSignIn,
  sessionMode: (mode) => GOOSE_MODES[mode],
  mcpServerOf: (toolCall) => {
    const extension = gooseTool(toolCall)?.extension;
    return extension !== undefined && !GOOSE_EXTENSIONS.has(extension) ? extension : undefined;
  },
  itemType: (toolCall) => {
    const call = gooseTool(toolCall);
    return call ? ITEM_TYPES[`${call.extension}/${call.tool}`] : undefined;
  },
  permission: (_context, request) => {
    gooseRequest(request);
    return undefined;
  },
};

export function createGooseAdapter(options: AcpAdapterOptions = {}): AcpAdapter {
  return createAcpAdapter(gooseAcp, options);
}
