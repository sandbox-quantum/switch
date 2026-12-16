import { USAGE_LIMIT_ERROR_PREFIXES } from '@anthropic-ai/claude-agent-sdk';
import type {
  McpServerConfig,
  PermissionMode,
  SDKAssistantMessage,
  SDKAssistantMessageError,
  SDKRateLimitInfo,
  SDKResultMessage,
} from '@anthropic-ai/claude-agent-sdk';
import type { McpServerSpec, RuntimeMode } from '../adapter';
import type {
  ItemType,
  PlanEntry,
  RequestType,
  TurnErrorKind,
  TurnOutcome,
  UsageLimit,
  UserInputQuestion,
} from '../events';
import { mcpApprovalContent } from '../mcp-approval';

const COMMAND_TOOLS = new Set(['Bash', 'BashOutput', 'KillShell', 'KillBash']);
const FILE_CHANGE_TOOLS = new Set(['Edit', 'Write', 'MultiEdit', 'NotebookEdit']);
const WEB_TOOLS = new Set(['WebSearch', 'WebFetch']);
const SUBAGENT_TOOLS = new Set(['Agent', 'Task']);

const MCP_PREFIX = 'mcp__';

/**
 * The model name the Claude Code CLI gives assistant messages it writes
 * itself. The SDK does not export it.
 */
const SYNTHETIC_MODEL = '<synthetic>';

/**
 * Every mode names its permission mode, so the CLI never falls back to the
 * `defaultMode` in the person's own Claude Code settings: with `auto` there,
 * the CLI settles tool calls before `canUseTool` is asked, and connector tools
 * would run without the approval this mode promises. Switch's own `auto` asks
 * for exactly that: the classifier settles what it judges safe, connector
 * calls included, and only what it would ask about reaches `canUseTool`.
 */
export const PERMISSION_MODE_BY_RUNTIME_MODE = {
  'approval-required': 'default',
  'auto-accept-edits': 'acceptEdits',
  auto: 'auto',
  'full-access': 'bypassPermissions',
} as const satisfies Record<RuntimeMode, PermissionMode>;

export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function stringField(input: Record<string, unknown>, key: string): string | undefined {
  const value = input[key];
  return typeof value === 'string' && value.length > 0 ? value : undefined;
}

export function truncate(value: string, max = 160): string {
  const single = value.replace(/\s+/g, ' ').trim();
  return single.length <= max ? single : `${single.slice(0, max - 1)}…`;
}

export function isMcpTool(toolName: string): boolean {
  return toolName.startsWith(MCP_PREFIX);
}

/** The server and tool in Claude's `mcp__<server>__<tool>` name. */
export function mcpToolParts(toolName: string): { server: string; tool: string } | undefined {
  if (!isMcpTool(toolName)) return undefined;
  const rest = toolName.slice(MCP_PREFIX.length);
  const split = rest.indexOf('__');
  if (split <= 0 || split + 2 >= rest.length) return undefined;
  return { server: rest.slice(0, split), tool: rest.slice(split + 2) };
}

export function itemTypeForTool(toolName: string): ItemType {
  if (COMMAND_TOOLS.has(toolName)) return 'command_execution';
  if (FILE_CHANGE_TOOLS.has(toolName)) return 'file_change';
  if (SUBAGENT_TOOLS.has(toolName)) return 'subagent';
  if (WEB_TOOLS.has(toolName)) return 'web_search';
  if (isMcpTool(toolName)) return 'mcp_tool_call';
  return 'tool_call';
}

export function requestTypeForTool(toolName: string): RequestType {
  if (COMMAND_TOOLS.has(toolName)) return 'command_execution_approval';
  if (FILE_CHANGE_TOOLS.has(toolName)) return 'file_change_approval';
  if (isMcpTool(toolName)) return 'mcp_tool_approval';
  return 'tool_approval';
}

/** For a `subagent` item the vocabulary wants the agent name, not the tool name. */
export function toolNameForItem(toolName: string, input: Record<string, unknown>): string {
  if (SUBAGENT_TOOLS.has(toolName)) return stringField(input, 'subagent_type') ?? toolName;
  return toolName;
}

/**
 * What a call is for, in the agent's own words: the `description` Claude gives
 * a shell command or a subagent. Other tools' `description` inputs are content
 * (an issue's body, a commit message), not a description of the call.
 */
export function toolDescription(
  toolName: string,
  input: Record<string, unknown>
): string | undefined {
  if (!COMMAND_TOOLS.has(toolName) && !SUBAGENT_TOOLS.has(toolName)) return undefined;
  const description = stringField(input, 'description')?.trim();
  return description ? truncate(description) : undefined;
}

const TODO_STATUS: Record<string, PlanEntry['status']> = {
  pending: 'pending',
  in_progress: 'in-progress',
  completed: 'completed',
};

/** The agent's to-do list, from a TodoWrite call: the plan the turn is following. */
export function todoPlan(
  toolName: string,
  input: Record<string, unknown>
): PlanEntry[] | undefined {
  if (toolName !== 'TodoWrite' || !Array.isArray(input.todos)) return undefined;
  return input.todos.flatMap((todo): PlanEntry[] => {
    if (!isRecord(todo)) return [];
    const content = stringField(todo, 'content')?.trim();
    const status = TODO_STATUS[stringField(todo, 'status') ?? ''];
    if (!content || !status) return [];
    const activeForm = stringField(todo, 'activeForm')?.trim();
    return [{ content, status, ...(activeForm ? { activeForm } : {}) }];
  });
}

/** A task the agent is adding to its task list, from a TaskCreate call. */
export function taskCreated(input: Record<string, unknown>): PlanEntry | undefined {
  const content = stringField(input, 'subject')?.trim();
  if (!content) return undefined;
  const activeForm = stringField(input, 'activeForm')?.trim();
  return { content, status: 'pending', ...(activeForm ? { activeForm } : {}) };
}

/** A task on the list as a TaskUpdate call leaves it. */
export function taskUpdated(task: PlanEntry, input: Record<string, unknown>): PlanEntry {
  const content = stringField(input, 'subject')?.trim() || task.content;
  const activeForm = stringField(input, 'activeForm')?.trim() || task.activeForm;
  const status = TODO_STATUS[stringField(input, 'status') ?? ''] ?? task.status;
  return { content, status, ...(activeForm ? { activeForm } : {}) };
}

export function toolTitle(toolName: string, input: Record<string, unknown>): string {
  if (COMMAND_TOOLS.has(toolName)) {
    const command = stringField(input, 'command') ?? stringField(input, 'description');
    return command ? truncate(command) : toolName;
  }
  if (FILE_CHANGE_TOOLS.has(toolName)) {
    const path = stringField(input, 'file_path') ?? stringField(input, 'notebook_path');
    return path ? `${toolName} ${path}` : toolName;
  }
  if (SUBAGENT_TOOLS.has(toolName)) {
    const description = stringField(input, 'description') ?? stringField(input, 'prompt');
    return description ? truncate(description) : toolName;
  }
  if (WEB_TOOLS.has(toolName)) {
    const target = stringField(input, 'query') ?? stringField(input, 'url');
    return target ? truncate(target) : toolName;
  }
  if (toolName === 'Skill') {
    const raw = stringField(input, 'skill');
    const skill = raw?.startsWith('switch-skills:') ? raw.slice('switch-skills:'.length) : raw;
    return skill ? `Skill: ${truncate(skill)}` : toolName;
  }
  if (mcpToolParts(toolName)?.tool === 'read_skill') {
    const name = stringField(input, 'name');
    const path = stringField(input, 'path');
    if (name) {
      return path ? `read_skill: ${truncate(`${name}/${path}`)}` : `read_skill: ${truncate(name)}`;
    }
  }
  return toolName;
}

/**
 * Which part of a permission request is the command and which is the prose.
 *
 * A reader sees `detail` set apart — a code span where the surface has one — so
 * it has to be the literal thing being approved, not a second sentence about
 * it. For a command tool the command is in the input and the summary is the
 * prose, which is the opposite of how they read on an activity item.
 *
 * Both halves of the prose are kept when the host sends both: a title says what
 * the command is for and a description often says what it will cost, and
 * someone deciding needs the second one most. Prose is not cut here — a
 * consumer that cuts also records that it did, and answers for whether what
 * survived is still enough to decide on. Cutting first hides that judgement
 * from it.
 *
 * An MCP tool is titled by its server and tool, and its input is the detail:
 * the input is what will run, the text of a comment included, and the SDK
 * rarely describes the call. Input can be any size, so it is the one thing cut
 * here, and the cut says so (`mcpApprovalContent`).
 */
export function approvalContent(
  toolName: string,
  input: Record<string, unknown>,
  title: string | undefined,
  description: string | undefined
): { title: string; detail?: string } {
  if (COMMAND_TOOLS.has(toolName)) {
    const command = stringField(input, 'command');
    if (command) {
      const summary = description ?? stringField(input, 'description');
      const prose = [...new Set([title, summary].filter((part) => part !== undefined))];
      return {
        title: prose.length > 0 ? prose.join(' — ') : `Run a ${toolName} command`,
        detail: command,
      };
    }
  }
  const mcp = mcpToolParts(toolName);
  if (mcp) {
    const content = mcpApprovalContent(mcp.server, mcp.tool, input);
    return description ? { ...content, title: `${content.title} — ${description}` } : content;
  }
  return {
    title: title ?? toolTitle(toolName, input),
    ...(description ? { detail: description } : {}),
  };
}

/**
 * The CLI stamps a user abort on the result: `aborted_streaming` when the
 * interrupt landed mid-stream, `aborted_tools` when it landed in a tool call.
 * Older CLIs only say so in `errors`.
 */
export function outcomeForResult(result: SDKResultMessage): TurnOutcome {
  const terminal = result.terminal_reason;
  if (terminal === 'aborted_streaming' || terminal === 'aborted_tools') return 'interrupted';
  const errors = resultErrors(result).join(' ').toLowerCase();
  if (errors.includes('interrupt') || errors.includes('request was aborted')) return 'interrupted';
  if (result.subtype === 'success' && !result.is_error) return 'completed';
  return 'error';
}

/** `[ede_diagnostic] …` entries are CLI-internal telemetry and must not be shown. */
export function resultMessageText(result: SDKResultMessage): string | undefined {
  if (result.subtype === 'success' && result.is_error && result.result.trim())
    return result.result.trim();
  return resultErrors(result).find((error) => !error.startsWith('[ede_diagnostic]'));
}

function resultErrors(result: SDKResultMessage): string[] {
  const errors = 'errors' in result ? result.errors : undefined;
  return Array.isArray(errors) ? errors.filter((error) => typeof error === 'string') : [];
}

/** The CLI's own wording for a usage limit it hit, such as "You've hit your 5-hour limit · resets 8:40am". */
export function isUsageLimitText(text: string): boolean {
  const trimmed = text.trim();
  return USAGE_LIMIT_ERROR_PREFIXES.some((prefix) => trimmed.startsWith(prefix));
}

/**
 * The text of an assistant message the CLI wrote in place of a reply because
 * the account's usage limit was reached, or undefined when it is not one. The
 * CLI marks such a message with `error` or writes it as a synthetic message;
 * its text is the notice. A model's own reply is never read as one.
 */
export function usageLimitNotice(message: SDKAssistantMessage): string | undefined {
  if (message.error === undefined && message.message.model !== SYNTHETIC_MODEL) return undefined;
  const text = assistantText(message);
  return isUsageLimitText(text) ? text : undefined;
}

/**
 * The text of an assistant message the CLI flagged `rate_limit`. On its own
 * that is also what a short per-minute throttle looks like; it means the
 * usage limit only beside a rejected `rate_limit_event`.
 */
export function rateLimitErrorText(message: SDKAssistantMessage): string | undefined {
  return message.error === 'rate_limit' ? assistantText(message) : undefined;
}

/**
 * Why a failed turn failed, from the error type the CLI flagged on its last
 * assistant message and the HTTP status of the API error behind the result,
 * or null when neither says (the host then reads the message).
 */
export function claudeErrorKind(
  flagged: SDKAssistantMessageError | null,
  apiStatus: number | null
): TurnErrorKind | null {
  switch (flagged) {
    case 'authentication_failed':
    case 'oauth_org_not_allowed':
    case 'account_on_hold':
    case 'billing_error':
      return 'auth';
    case 'rate_limit':
      return 'rate_limited';
    case 'overloaded':
    case 'server_error':
      return 'overloaded';
    default:
      break;
  }
  if (apiStatus === null) return null;
  if (apiStatus === 429) return 'rate_limited';
  if (apiStatus === 401 || apiStatus === 403) return 'auth';
  if (apiStatus === 413) return 'too_large';
  if (apiStatus >= 500) return 'overloaded';
  return null;
}

/**
 * Whether a result reports a turn the provider refused for the account's
 * usage limit. A 429 counts only when the CLI reported the limit rejected
 * (`limitRejected`): a bare 429 is as likely a throttle that clears in seconds.
 */
export function resultHitUsageLimit(result: SDKResultMessage, limitRejected: boolean): boolean {
  if (result.subtype === 'success')
    return (
      result.is_error &&
      (isUsageLimitText(result.result) || (limitRejected && result.api_error_status === 429))
    );
  return resultErrors(result).some(isUsageLimitText);
}

/**
 * The limit a `rate_limit_event` reports as rejected, with when it lifts in
 * epoch ms if the CLI says; null for a request that is still allowed or draws
 * on overage. The CLI gives `resetsAt` in epoch seconds.
 */
export function rejectedLimit(info: SDKRateLimitInfo): UsageLimit | null {
  if (info.status !== 'rejected' || info.isUsingOverage === true) return null;
  return {
    resetsAt:
      typeof info.resetsAt === 'number' && Number.isFinite(info.resetsAt)
        ? info.resetsAt * 1000
        : null,
  };
}

function assistantText(message: SDKAssistantMessage): string {
  const content: unknown = message.message.content;
  if (!Array.isArray(content)) return '';
  return content
    .flatMap((block: unknown) =>
      isRecord(block) && block.type === 'text' && typeof block.text === 'string' ? [block.text] : []
    )
    .join('\n')
    .trim();
}

export interface ParsedAskUserQuestion {
  questions: UserInputQuestion[];
  /** Question id to the SDK's own question text, which keys the answers map. */
  questionTextById: Map<string, string>;
}

/**
 * `AskUserQuestionOutput.answers` is keyed by question text with option labels
 * as values, so the labels are also the option values here.
 */
export function parseAskUserQuestionInput(input: Record<string, unknown>): ParsedAskUserQuestion {
  const rawQuestions = Array.isArray(input.questions) ? input.questions : [];
  const questions: UserInputQuestion[] = [];
  const questionTextById = new Map<string, string>();

  rawQuestions.forEach((raw, index) => {
    if (!isRecord(raw)) return;
    const text = stringField(raw, 'question');
    if (!text) return;
    const id = `q${index}`;
    const rawOptions = Array.isArray(raw.options) ? raw.options : [];
    const options = rawOptions.flatMap((option) => {
      if (!isRecord(option)) return [];
      const label = stringField(option, 'label');
      if (!label) return [];
      const description = stringField(option, 'description');
      return [{ label, value: label, ...(description ? { description } : {}) }];
    });
    const header = stringField(raw, 'header');
    questions.push({
      id,
      ...(header ? { header } : {}),
      question: text,
      options,
      multiSelect: raw.multiSelect === true,
      allowCustomAnswer: true,
    });
    questionTextById.set(id, text);
  });

  return { questions, questionTextById };
}

/**
 * The session's MCP servers as Claude Code takes them, and the environment to
 * start it with.
 *
 * The Agent SDK serializes this configuration into `--mcp-config`, on the
 * CLI's command line, which other users on the machine can read (`ps`,
 * `/proc/<pid>/cmdline`). So no header or environment value of a server is
 * written there: each goes into the CLI's environment under a variable of its
 * own, and the configuration names it as `${NAME}`, which Claude Code expands
 * from that environment when it starts a stdio server and when it sends an
 * HTTP request. A stdio server's `envVars` are in the environment already and
 * are named as they are.
 */
export function claudeMcpLaunch(
  specs: Record<string, McpServerSpec>,
  env: Record<string, string>
): { mcpServers: Record<string, McpServerConfig>; env: Record<string, string> } {
  const launchEnv = { ...env };
  const reference = (server: string, key: string, value: string): string => {
    const base = `SWITCH_MCP_${envSegment(server)}_${envSegment(key)}`;
    let name = base;
    for (let n = 2; name in launchEnv; n++) name = `${base}_${n}`;
    launchEnv[name] = value;
    return `\${${name}}`;
  };
  const mcpServers: Record<string, McpServerConfig> = {};
  for (const [server, spec] of Object.entries(specs)) {
    if (spec.transport === 'stdio') {
      const named: Record<string, string> = {};
      for (const name of spec.envVars ?? []) {
        if (env[name] !== undefined) named[name] = `\${${name}}`;
      }
      for (const [name, value] of Object.entries(spec.env ?? {}))
        named[name] = reference(server, name, value);
      mcpServers[server] = {
        type: 'stdio',
        command: spec.command,
        args: spec.args,
        ...(Object.keys(named).length > 0 ? { env: named } : {}),
      };
      continue;
    }
    mcpServers[server] = {
      type: 'http',
      url: spec.url,
      ...(spec.headers
        ? {
            headers: Object.fromEntries(
              Object.entries(spec.headers).map(([name, value]) => [
                name,
                reference(server, name, value),
              ])
            ),
          }
        : {}),
    };
  }
  return { mcpServers, env: launchEnv };
}

function envSegment(value: string): string {
  return value.toUpperCase().replace(/[^A-Z0-9]+/g, '_');
}

export function textFromToolResultContent(content: unknown): string | undefined {
  if (typeof content === 'string') return content;
  if (!Array.isArray(content)) return undefined;
  const parts = content.flatMap((block) => {
    if (!isRecord(block)) return [];
    return block.type === 'text' && typeof block.text === 'string' ? [block.text] : [];
  });
  return parts.length > 0 ? parts.join('\n') : undefined;
}
