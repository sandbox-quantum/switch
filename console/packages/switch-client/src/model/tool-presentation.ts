import type { ToolDetail } from '../contracts/reasoning';

/**
 * How a tool call reads in a chat's work log: what kind of thing it did (for
 * its icon), a short human label ("Ran `ls -la`", "Read src/store.ts") and
 * what opening it shows.
 *
 * The activity row carries only a title and text. What the call was given and gave
 * back comes from the session host's tool details when it has them (a local
 * or SSH host that knows them); without them the row is labelled from the
 * title alone and has nothing to open.
 */

export type ToolKind =
  | 'shell'
  | 'read'
  | 'edit'
  | 'search'
  | 'web'
  | 'agent'
  | 'todo'
  | 'switch'
  | 'mcp'
  | 'other';

export type DiffLine = { sign: '+' | '-' | ' '; text: string };

export type ToolDetailView =
  | { kind: 'command'; command: string; output: string | null; exitCode: number | null }
  | { kind: 'read'; path: string | null; output: string | null }
  | { kind: 'diff'; path: string | null; lines: DiffLine[] }
  | { kind: 'search'; query: string | null; scope: string | null; output: string | null }
  | { kind: 'web'; target: string | null; output: string | null }
  | { kind: 'generic'; input: string | null; output: string | null };

export type ToolPresentation = {
  kind: ToolKind;
  /** The verb ("Ran", "Read") and what it acted on, which is set in code when it is code. */
  verb: string;
  subject: string | null;
  code: boolean;
  /** Null when there is nothing to show beyond the label: the row does not open. */
  details: ToolDetailView | null;
  truncated: boolean;
};

const SHELL = new Set(['Bash', 'bash', 'BashOutput', 'KillShell', 'KillBash', 'shell']);
const READ = new Set(['Read', 'read', 'NotebookRead', 'view']);
const EDIT = new Set([
  'Edit',
  'MultiEdit',
  'Write',
  'NotebookEdit',
  'edit',
  'write',
  'patch',
  'apply_patch',
  'multiedit',
]);
const SEARCH = new Set(['Grep', 'Glob', 'LS', 'grep', 'glob', 'list', 'codesearch']);
const WEB = new Set(['WebSearch', 'WebFetch', 'websearch', 'webfetch', 'web_search']);
const AGENT = new Set(['Task', 'Agent', 'task']);
const TODO = new Set(['TodoWrite', 'TodoRead', 'todowrite', 'todoread']);

/**
 * A Switch tool's name as each provider titles it: Claude Code / DeepSeek /
 * Pi / Qwen Code `mcp__switch__post_message`, Antigravity / Junie
 * `mcp_switch_post_message`, Hermes `mcp__editor_switch_<tag>__post_message`,
 * Codex `switch.post_message`, OpenCode `switch_post_message`.
 */
const SWITCH_TOOL =
  /^(?:Run\s+)?(?:mcp__switch__|mcp_switch_|mcp__editor_switch_[^_\s]+__|switch[._])(\w+)(?:[\s:]|$)/;

/** The Switch tool a name or title calls (`post_message`), or null when it is not one. */
export function switchTool(name: string): string | null {
  return SWITCH_TOOL.exec(name)?.[1] ?? null;
}

const SWITCH_LABELS: Record<string, string> = {
  connect_to_room: 'Connected to the room',
  read_context: 'Read the room',
  post_message: 'Posted to the room',
  send_targeted_message: 'Sent a message in the room',
  send_attachment: 'Sent an attachment',
  download_attachment: 'Downloaded an attachment',
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function field(input: Record<string, unknown>, ...keys: string[]): string | null {
  for (const key of keys) {
    const value = input[key];
    if (typeof value === 'string' && value.trim().length > 0) return value;
  }
  return null;
}

function kindOf(name: string, type: string | null): ToolKind {
  if (SHELL.has(name) || type === 'command_execution') return 'shell';
  if (READ.has(name)) return 'read';
  if (EDIT.has(name) || type === 'file_change') return 'edit';
  if (SEARCH.has(name)) return 'search';
  if (WEB.has(name) || type === 'web_search') return 'web';
  if (AGENT.has(name) || type === 'subagent') return 'agent';
  if (TODO.has(name)) return 'todo';
  if (name.startsWith('mcp__') || type === 'mcp_tool_call') return 'mcp';
  return 'other';
}

/** A tool name as Claude reports an MCP one (`mcp__server__tool`), split for reading. */
function mcpParts(name: string): { server: string; tool: string } | null {
  const match = /^mcp__(.+?)__(.+)$/.exec(name);
  return match ? { server: match[1]!, tool: match[2]! } : null;
}

const CUSTOM_SERVER = /^custom-[0-9a-f]{8}$/;

const humanize = (name: string) => name.replace(/[_-]+/g, ' ').trim();

function lines(text: string): string[] {
  return text.replace(/\n$/, '').split('\n');
}

function editDiff(name: string, input: Record<string, unknown>): DiffLine[] {
  const pairs: { before: string; after: string }[] = [];
  const edits = Array.isArray(input.edits) ? input.edits : null;
  if (edits) {
    for (const edit of edits)
      if (isRecord(edit))
        pairs.push({
          before: field(edit, 'old_string', 'oldString') ?? '',
          after: field(edit, 'new_string', 'newString') ?? '',
        });
  } else if (
    field(input, 'old_string', 'oldString') !== null ||
    field(input, 'new_string', 'newString') !== null
  ) {
    pairs.push({
      before: field(input, 'old_string', 'oldString') ?? '',
      after: field(input, 'new_string', 'newString') ?? '',
    });
  } else if (name === 'Write' || name === 'write' || field(input, 'content') !== null) {
    const content = field(input, 'content', 'new_source');
    if (content) pairs.push({ before: '', after: content });
  }
  return pairs.flatMap(({ before, after }, index) => [
    ...(index > 0 ? [{ sign: ' ' as const, text: '…' }] : []),
    ...(before ? lines(before).map((text) => ({ sign: '-' as const, text })) : []),
    ...(after ? lines(after).map((text) => ({ sign: '+' as const, text })) : []),
  ]);
}

/** A unified diff's lines, coloured by their first character; headers read as context. */
function unifiedDiff(text: string): DiffLine[] {
  return lines(text).map((line) => {
    if (line.startsWith('+') && !line.startsWith('+++')) return { sign: '+', text: line.slice(1) };
    if (line.startsWith('-') && !line.startsWith('---')) return { sign: '-', text: line.slice(1) };
    return { sign: ' ', text: line };
  });
}

function pretty(input: unknown): string | null {
  if (input === null || input === undefined) return null;
  if (typeof input === 'string') return input.trim() ? input : null;
  if (isRecord(input) && Object.keys(input).length === 0) return null;
  return JSON.stringify(input, null, 2);
}

function nonEmpty(text: string | null | undefined): string | null {
  return text && text.trim().length > 0 ? text : null;
}

/** The title's tool name and subject, for a row with no details (`Edit /a.ts`, `Read`). */
function fromTitle(title: string): { name: string; subject: string | null } {
  const match = /^([A-Za-z]+) (\S.*)$/.exec(title);
  if (
    match &&
    (EDIT.has(match[1]!) || READ.has(match[1]!) || SHELL.has(match[1]!) || SEARCH.has(match[1]!))
  )
    return { name: match[1]!, subject: match[2]! };
  return { name: title, subject: null };
}

/** The verb while running and once done, and the whole label when there is no subject. */
type Verbs = { running: string; done: string; bareRunning: string; bareDone: string };
const VERBS: Record<Exclude<ToolKind, 'switch' | 'mcp' | 'other'>, Verbs> = {
  shell: {
    running: 'Running',
    done: 'Ran',
    bareRunning: 'Running a command',
    bareDone: 'Ran a command',
  },
  read: {
    running: 'Reading',
    done: 'Read',
    bareRunning: 'Reading a file',
    bareDone: 'Read a file',
  },
  edit: {
    running: 'Editing',
    done: 'Edited',
    bareRunning: 'Editing a file',
    bareDone: 'Edited a file',
  },
  search: {
    running: 'Searching for',
    done: 'Searched for',
    bareRunning: 'Searching',
    bareDone: 'Searched',
  },
  web: {
    running: 'Searching the web for',
    done: 'Searched the web for',
    bareRunning: 'Searching the web',
    bareDone: 'Searched the web',
  },
  agent: {
    running: 'Running agent:',
    done: 'Ran agent:',
    bareRunning: 'Running an agent',
    bareDone: 'Ran an agent',
  },
  todo: {
    running: 'Updating the to-do list',
    done: 'Updated the to-do list',
    bareRunning: 'Updating the to-do list',
    bareDone: 'Updated the to-do list',
  },
};

const WRITE_VERBS: Verbs = {
  running: 'Writing',
  done: 'Wrote',
  bareRunning: 'Writing a file',
  bareDone: 'Wrote a file',
};

/**
 * A title as the subject of its row, or null when it says nothing yet: empty,
 * or only the tool's name, which is all a call has before its input is known.
 */
function unnamed(title: string, tools: Set<string>): string | null {
  return title && !tools.has(title) ? title : null;
}

/** What a tool row is drawn from: an activity row's status, title and text. */
export type ToolItem = {
  status: string;
  title: string;
  text: string;
  roomId?: string | null;
  targetRoomId?: string | null;
  /** Shown only as a step that happened (`ChatActivityItem.blanked`). */
  blanked?: boolean;
};

/** What a blanked step reads as, when the server gave it no title. */
export const BLANKED_TOOL_LABEL = 'Working…';

const CROSS_ROOM_POST_TOOLS = new Set(['post_message', 'send_targeted_message', 'send_attachment']);

/**
 * The target room id when a Switch posting tool (`post_message`,
 * `send_targeted_message`, `send_attachment`) targeted a room other than the
 * turn's own room; null for in-room posts, non-posting tools, or when the
 * turn's own room is not known.
 */
export function crossRoomPostTarget(
  item: Pick<ToolItem, 'title' | 'roomId' | 'targetRoomId' | 'blanked'> & { status?: string },
  turnRoomId?: string | null
): string | null {
  if (item.blanked) return null;
  const tool = switchTool(item.title);
  if (!tool || !CROSS_ROOM_POST_TOOLS.has(tool)) return null;
  const origin = turnRoomId ?? item.roomId ?? null;
  if (!origin) return null;
  if (item.targetRoomId === '') return item.status === 'failed' ? '' : null;
  const target = typeof item.targetRoomId === 'string' ? item.targetRoomId.trim() : '';
  return target && target !== origin ? target : null;
}

/** The slug of the custom connector a tool row's call went to, else null. */
export function customConnectorSlug(item: ToolItem, detail: ToolDetail | null): string | null {
  const server = mcpParts(detail?.toolName ?? fromTitle(item.title).name)?.server;
  return server && CUSTOM_SERVER.test(server) ? server : null;
}

export function presentTool(
  item: ToolItem,
  detail: ToolDetail | null,
  connectorName?: string | null,
  targetRoomName?: string | null,
  turnRoomId?: string | null
): ToolPresentation {
  // Nothing about the call is the viewer's to see, whatever the host knows of it.
  if (item.blanked)
    return {
      kind: 'other',
      verb: item.title || BLANKED_TOOL_LABEL,
      subject: null,
      code: false,
      details: null,
      truncated: false,
    };
  const running = item.status === 'in-progress';
  const titled = fromTitle(item.title);
  const name = detail?.toolName ?? titled.name;
  const tool =
    switchTool(name) ??
    switchTool(item.title) ??
    (name === 'read_skill' || item.title.startsWith('read_skill:') ? 'read_skill' : null);
  const kind = tool ? 'switch' : kindOf(name, detail?.type ?? null);
  const input = isRecord(detail?.input) ? detail.input : {};
  const output = nonEmpty(detail?.output) ?? nonEmpty(item.text);
  const truncated = detail?.truncated ?? false;
  const base = { kind, truncated };
  const labelled = (verbs: Verbs, subject: string | null, code: boolean) =>
    subject
      ? { verb: running ? verbs.running : verbs.done, subject, code }
      : { verb: running ? verbs.bareRunning : verbs.bareDone, subject: null, code: false };

  switch (kind) {
    case 'shell': {
      const command = field(input, 'command') ?? titled.subject ?? unnamed(item.title, SHELL);
      return {
        ...base,
        ...labelled(VERBS.shell, command, true),
        details: command
          ? detail
            ? { kind: 'command', command, output, exitCode: detail.exitCode }
            : output
              ? { kind: 'command', command, output, exitCode: null }
              : null
          : output
            ? { kind: 'generic', input: null, output }
            : null,
      };
    }
    case 'read': {
      const path = field(input, 'file_path', 'filePath', 'path', 'notebook_path') ?? titled.subject;
      return {
        ...base,
        ...labelled(VERBS.read, path, false),
        details: output ? { kind: 'read', path, output } : null,
      };
    }
    case 'edit': {
      const path =
        field(input, 'file_path', 'filePath', 'path', 'notebook_path') ??
        titled.subject ??
        (detail?.type === 'file_change' ? unnamed(item.title, EDIT) : null);
      const diff = editDiff(name, input);
      const lines = diff.length > 0 ? diff : output ? unifiedDiff(output) : [];
      const created = name === 'Write' || name === 'write';
      return {
        ...base,
        ...labelled(created ? WRITE_VERBS : VERBS.edit, path, false),
        details: lines.length > 0 ? { kind: 'diff', path, lines } : null,
      };
    }
    case 'search': {
      const query = field(input, 'pattern', 'query', 'path') ?? titled.subject;
      const scope = field(input, 'path', 'glob', 'include');
      return {
        ...base,
        ...labelled(VERBS.search, query, true),
        details:
          query || output
            ? { kind: 'search', query, scope: scope === query ? null : scope, output }
            : null,
      };
    }
    case 'web': {
      const url = field(input, 'url');
      const target = field(input, 'query') ?? url ?? (item.title !== name ? item.title : null);
      return {
        ...base,
        ...labelled(
          url ? { ...VERBS.web, running: 'Fetching', done: 'Fetched' } : VERBS.web,
          target,
          false
        ),
        details: detail && (target || output) ? { kind: 'web', target, output } : null,
      };
    }
    case 'agent':
    case 'todo': {
      const subject =
        kind === 'agent' ? (field(input, 'description') ?? unnamed(item.title, AGENT)) : null;
      const shown = pretty(detail?.input);
      return {
        ...base,
        ...labelled(VERBS[kind], subject, false),
        details: shown || output ? { kind: 'generic', input: shown, output } : null,
      };
    }
    case 'switch':
    case 'mcp':
    case 'other': {
      const mcp = mcpParts(name);
      const shown = pretty(detail?.input);
      if (tool === 'read_skill') {
        const fromTitle = item.title.startsWith('read_skill:')
          ? item.title.slice('read_skill:'.length).trim()
          : '';
        const inputName = field(input, 'name');
        const inputPath = field(input, 'path');
        const skillSubject =
          fromTitle || (inputName ? (inputPath ? `${inputName}/${inputPath}` : inputName) : null);
        if (skillSubject) {
          return {
            ...base,
            verb: running ? 'Reading skill' : 'Read skill',
            subject: skillSubject,
            code: false,
            details: shown || output ? { kind: 'generic', input: shown, output } : null,
          };
        }
      }
      if (tool && CROSS_ROOM_POST_TOOLS.has(tool)) {
        const crossTarget = crossRoomPostTarget(item, turnRoomId ?? item.roomId);
        if (crossTarget !== null) {
          const where = targetRoomName?.trim() || 'another room';
          const failed = item.status === 'failed';
          const crossLabel =
            tool === 'send_attachment'
              ? running
                ? `Switch: sending an attachment to ${where}`
                : failed
                  ? `Switch: couldn't send an attachment to ${where}`
                  : `Switch: sent an attachment to ${where}`
              : running
                ? `Switch: posting in ${where}`
                : failed
                  ? `Switch: couldn't post in ${where}`
                  : `Switch: posted in ${where}`;
          return {
            ...base,
            verb: crossLabel,
            subject: null,
            code: false,
            details: shown || output ? { kind: 'generic', input: shown, output } : null,
          };
        }
      }
      const label = tool
        ? (SWITCH_LABELS[tool] ?? `Switch: ${humanize(tool)}`)
        : mcp
          ? `${CUSTOM_SERVER.test(mcp.server) ? (connectorName ?? 'Custom connector') : humanize(mcp.server)}: ${humanize(mcp.tool)}`
          : item.title || name;
      return {
        ...base,
        verb: label,
        subject: null,
        code: false,
        details: shown || output ? { kind: 'generic', input: shown, output } : null,
      };
    }
  }
}

/** A path's last few segments, which are the part a reader looks for. */
export function shortPath(path: string): string {
  const parts = path.split('/').filter(Boolean);
  return parts.length > 3 ? `…/${parts.slice(-3).join('/')}` : path;
}
