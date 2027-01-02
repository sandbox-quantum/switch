import type {
  ApprovalDecision,
  ApprovalOption,
  ItemStatus,
  ItemType,
  ProviderItem,
  RequestType,
} from '../events';
import type { ProviderLogger } from '../transport/stdio-json-rpc';
import type { MuseApprovalChoice, MuseApprovalRequestParams, MuseItem } from './protocol';

const IGNORED_ITEM_KINDS = new Set([
  'userMessage',
  'reminderChild',
  'hookRun',
  'systemNotice',
  'earlierHistory',
  'damagedRange',
  'bodyCompletion',
  'backgroundTerminalCompletion',
  'overdueNotice',
  'monitorFeed',
  'scheduledFire',
  'peerMessage',
  'subagentInput',
  'subagentResult',
  'userShell',
  'sideChat',
  'workflow',
]);

const SHELL_TOOL_NAMES = new Set([
  'bash',
  'shell',
  'managed_shell',
  'platform_shell',
  'run_shell',
  'run_shell_command',
  'shell_command',
  'run_command',
  'execute_command',
  'exec_command',
  'terminal',
]);

const FILE_EDIT_TOOL_NAMES = new Set([
  'write',
  'write_file',
  'write_to_file',
  'file_write',
  'writefile',
  'edit',
  'edit_file',
  'file_edit',
  'editfile',
  'multi_edit',
  'apply_patch',
  'patch',
  'str_replace',
  'replace_file_content',
  'create_file',
  'create_or_update_file',
  'delete_file',
]);

const WEB_SEARCH_TOOL_NAMES = new Set(['web_search', 'websearch', 'search_web']);

export function mapMuseItemStatus(status: string, logger?: ProviderLogger): ItemStatus {
  switch (status) {
    case 'inProgress':
    case 'running':
    case 'pending':
      return 'in_progress';
    case 'completed':
    case 'succeeded':
      return 'completed';
    case 'rejected':
    case 'declined':
    case 'denied':
      return 'declined';
    case 'failed':
    case 'cancelled':
    case 'canceled':
    case 'interrupted':
    case 'timedOut':
      return 'failed';
    default:
      logger?.warn('Unknown Muse item status; treating as in_progress', { status });
      return 'in_progress';
  }
}

function parseArgsRecord(rawArgs: string | undefined): Record<string, unknown> | null {
  if (!rawArgs) return null;
  try {
    const parsed: unknown = JSON.parse(rawArgs);
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : null;
  } catch {
    return null;
  }
}

function stringArg(args: Record<string, unknown> | null, keys: readonly string[]): string | null {
  if (!args) return null;
  for (const key of keys) {
    const value = args[key];
    if (typeof value === 'string' && value.trim()) return value.trim();
  }
  return null;
}

/**
 * Resolves the registered MCP server name from a Muse tool name, if the tool
 * belongs to one of `mcpServerNames`. Muse prefixes MCP tools with the server
 * name (`mcp__<server>__<tool>`, `<server>__<tool>`, `<server>:<tool>`, or
 * `<server>/<tool>`).
 */
export function matchMcpServerName(
  toolName: string | undefined,
  mcpServerNames: ReadonlySet<string>
): string | undefined {
  if (!toolName || mcpServerNames.size === 0) return undefined;
  const stripped = toolName.startsWith('mcp__') ? toolName.slice(5) : toolName;
  for (const server of mcpServerNames) {
    if (
      stripped.startsWith(`${server}__`) ||
      stripped.startsWith(`${server}:`) ||
      stripped.startsWith(`${server}/`) ||
      toolName.startsWith(`mcp_${server}_`)
    ) {
      return server;
    }
  }
  return undefined;
}

function displayLabelText(label: MuseItem['displayLabel']): string | null {
  if (!label) return null;
  if (typeof label === 'string') return label.trim() || null;
  const parts = [label.title, label.subtitle].filter(
    (part): part is string => typeof part === 'string' && part.trim().length > 0
  );
  return parts.length > 0 ? parts.join(' — ') : null;
}

function classifyToolType(
  item: MuseItem,
  toolName: string | undefined,
  mcpServerNames: ReadonlySet<string>
): ItemType {
  if (matchMcpServerName(toolName, mcpServerNames)) return 'mcp_tool_call';
  const normalized = (toolName ?? '').toLowerCase();
  if (normalized.startsWith('mcp__')) return 'mcp_tool_call';
  if (item.bashTitle || SHELL_TOOL_NAMES.has(normalized)) return 'command_execution';
  if (item.patchSummary || item.patchRef || FILE_EDIT_TOOL_NAMES.has(normalized))
    return 'file_change';
  if (WEB_SEARCH_TOOL_NAMES.has(normalized)) return 'web_search';
  return 'tool_call';
}

function toolTitle(item: MuseItem, toolName: string | undefined, type: ItemType): string {
  if (item.bashTitle?.trim()) return item.bashTitle.trim();
  const label = displayLabelText(item.displayLabel);
  if (label) return label;
  const args = parseArgsRecord(item.args);
  if (type === 'command_execution') {
    const cmd = stringArg(args, ['command', 'cmd', 'script']);
    if (cmd) return cmd;
  }
  if (type === 'file_change') {
    const path = stringArg(args, ['path', 'file_path', 'filePath', 'target_file']);
    if (path) return `${toolName ?? 'edit'} ${path}`;
  }
  if (type === 'web_search') {
    const query = stringArg(args, ['query', 'q']);
    if (query) return query;
  }
  return toolName?.trim() || item.fallbackText?.trim() || 'Tool call';
}

function subagentResultText(result: MuseItem['result']): string | undefined {
  if (!result) return undefined;
  if (typeof result === 'string') return result;
  return result.summary ?? result.text;
}

/**
 * Maps an MSP `Item` to Switch's normalized `ProviderItem`, or returns `null`
 * for internal bookkeeping items that should not appear in the transcript.
 */
export function mapMuseItem(
  item: MuseItem,
  mcpServerNames: ReadonlySet<string>,
  logger?: ProviderLogger
): ProviderItem | null {
  if (IGNORED_ITEM_KINDS.has(item.kind)) return null;
  const status = mapMuseItemStatus(item.status, logger);

  switch (item.kind) {
    case 'agentMessage':
      return {
        id: item.itemId,
        type: 'assistant_message',
        status,
        title: 'Assistant',
        text: item.text ?? '',
      };
    case 'reasoning': {
      const text =
        item.text ??
        (Array.isArray(item.summary) && item.summary.length > 0
          ? item.summary.join('\n')
          : undefined);
      return {
        id: item.itemId,
        type: 'reasoning',
        status,
        title: 'Reasoning',
        ...(text !== undefined ? { text } : {}),
      };
    }
    case 'toolCall': {
      const name = item.tool ?? item.toolName;
      const type = classifyToolType(item, name, mcpServerNames);
      const text = item.visibleOutput ?? item.output ?? item.failureReason;
      return {
        id: item.itemId,
        type,
        status,
        title: toolTitle(item, name, type),
        ...(name ? { toolName: name } : {}),
        ...(text !== undefined ? { text } : {}),
      };
    }
    case 'subagent': {
      const title = item.role?.trim() || item.objective?.trim() || 'Subagent';
      const text = subagentResultText(item.result) ?? item.failureReason ?? item.objective;
      const nativeChildId = item.childSessionId ?? item.subagentId;
      return {
        id: item.itemId,
        type: 'subagent',
        status,
        title,
        ...(item.role ? { toolName: item.role } : {}),
        ...(nativeChildId ? { nativeChildId } : {}),
        ...(text !== undefined ? { text } : {}),
      };
    }
    case 'webSearch':
      return {
        id: item.itemId,
        type: 'web_search',
        status,
        title: item.fallbackText?.trim() || 'Web search',
        ...(item.text !== undefined ? { text: item.text } : {}),
      };
    case 'compaction':
      return {
        id: item.itemId,
        type: 'context_compaction',
        status,
        title: 'Context compacted',
        ...(item.reason ? { text: item.reason } : {}),
      };
    default:
      return {
        id: item.itemId,
        type: 'tool_call',
        status,
        title: item.fallbackText?.trim() || item.kind,
        ...(item.text !== undefined ? { text: item.text } : {}),
      };
  }
}

export interface MappedApprovalRequest {
  requestType: RequestType;
  title: string;
  detail?: string;
  connector?: string;
  mcpServer?: string;
  isFileEdit: boolean;
  options: ApprovalOption[];
}

export function mapMuseApprovalRequest(
  params: MuseApprovalRequestParams,
  mcpServerNames: ReadonlySet<string>,
  connectorMcpServers: ReadonlySet<string>
): MappedApprovalRequest {
  const { subject, toolName } = params;
  const resolvedToolName = toolName ?? subject.toolName ?? '';
  const mcpServer = matchMcpServerName(resolvedToolName, mcpServerNames);
  const connector = mcpServer && connectorMcpServers.has(mcpServer) ? mcpServer : undefined;
  const isFileEdit =
    subject.kind === 'fileAccess'
      ? subject.access === 'write'
      : subject.kind !== 'shell' &&
        subject.kind !== 'network' &&
        !mcpServer &&
        !subject.command?.trim() &&
        !subject.host?.trim() &&
        FILE_EDIT_TOOL_NAMES.has(resolvedToolName.toLowerCase());

  let requestType: RequestType;
  let title: string;
  let detail: string | undefined;

  if (subject.kind === 'shell') {
    requestType = 'command_execution_approval';
    title = 'Run shell command';
    detail = subject.command?.trim() || undefined;
  } else if (subject.kind === 'fileAccess') {
    requestType = subject.access === 'write' ? 'file_change_approval' : 'directory_access_approval';
    title = subject.access === 'write' ? 'Edit file' : 'Access file';
    detail = subject.path?.trim() || undefined;
  } else if (mcpServer) {
    requestType = 'mcp_tool_approval';
    title = `Run MCP tool ${resolvedToolName}`;
    detail = params.rawArgs?.trim() || undefined;
  } else {
    requestType = isFileEdit ? 'file_change_approval' : 'tool_approval';
    title = `Run ${resolvedToolName || 'tool'}`;
    detail =
      subject.command?.trim() ||
      subject.path?.trim() ||
      subject.host?.trim() ||
      subject.target?.trim() ||
      undefined;
  }

  const options = mapApprovalOptions(params.availableChoices);

  return {
    requestType,
    title,
    ...(detail ? { detail } : {}),
    ...(connector ? { connector } : {}),
    ...(mcpServer ? { mcpServer } : {}),
    isFileEdit,
    options,
  };
}

function mapApprovalOptions(choices: readonly MuseApprovalChoice[]): ApprovalOption[] {
  const options: ApprovalOption[] = [];
  const seen = new Set<ApprovalDecision>();
  const add = (decision: ApprovalDecision, label: string) => {
    if (seen.has(decision)) return;
    seen.add(decision);
    options.push({ decision, label });
  };

  for (const choice of choices) {
    // Never offer permanent policies that persist across sessions.
    if (
      choice.scope === 'localPersistent' ||
      choice.decision === 'approvedPolicyAmendment' ||
      choice.decision === 'deniedPolicyAmendment'
    ) {
      continue;
    }
    if (choice.decision === 'approved' && choice.scope === 'once') {
      add('accept', choice.label || 'Allow once');
    } else if (
      (choice.decision === 'approvedForSession' &&
        (choice.scope === 'session' || choice.scope === 'once')) ||
      (choice.scope === 'session' && choice.decision === 'approved')
    ) {
      add('acceptForSession', choice.label || 'Allow for session');
    } else if (choice.decision === 'denied') {
      add('decline', choice.label || 'Decline');
    } else if (choice.decision === 'abort') {
      add('cancel', choice.label || 'Cancel');
    }
  }

  if (!seen.has('decline') && pickMuseApprovalChoice(choices, 'decline')) {
    add('decline', 'Decline');
  }
  return options;
}

/**
 * Picks the MSP `choiceId` from `availableChoices` matching Switch's
 * `ApprovalDecision`, never selecting a `localPersistent` or policy-amendment
 * choice. Returns `undefined` when no safe choice is offered.
 */
export function pickMuseApprovalChoice(
  choices: readonly MuseApprovalChoice[],
  decision: ApprovalDecision
): MuseApprovalChoice | undefined {
  const safe = choices.filter(
    (c) =>
      c.scope !== 'localPersistent' &&
      c.decision !== 'approvedPolicyAmendment' &&
      c.decision !== 'deniedPolicyAmendment'
  );
  if (safe.length === 0) return undefined;

  if (decision === 'accept') {
    return safe.find((c) => c.decision === 'approved' && c.scope === 'once');
  }
  if (decision === 'acceptForSession') {
    return (
      safe.find(
        (c) => c.decision === 'approvedForSession' && (c.scope === 'session' || c.scope === 'once')
      ) ??
      safe.find((c) => c.scope === 'session' && c.decision === 'approved') ??
      safe.find((c) => c.scope === 'once' && c.decision === 'approved')
    );
  }
  if (decision === 'cancel') {
    return safe.find((c) => c.decision === 'abort') ?? safe.find((c) => c.decision === 'denied');
  }
  // 'decline'
  return (
    safe.find((c) => c.decision === 'denied' && c.scope === 'once') ??
    safe.find((c) => c.decision === 'denied') ??
    safe.find((c) => c.decision === 'abort')
  );
}
