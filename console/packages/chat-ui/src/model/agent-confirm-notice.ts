import type { ChatMessage } from '../contracts/chats';

export type AgentConfirmNotice = {
  kind: 'change' | 'delete';
  agentName: string;
  confirmCommand: string;
  dropCommand: string | null;
};

const AGENT_CHANGE_CONFIRM_RE = /`(!agent-change\s+([^\s`]+)\s+confirm)`/i;
const AGENT_CHANGE_DROP_RE = /`(!agent-change\s+([^\s`]+)\s+drop)`/i;
const DELETE_AGENT_CONFIRM_RE = /`(!delete-agent\s+([^\s`]+)\s+confirm)`/i;

/**
 * Extracts a confirmable `!agent-change` or `!delete-agent` command from a
 * Switch system notice so Console and Web can offer one-click Confirm / Drop
 * buttons alongside the typed command.
 */
export function parseAgentConfirmNotice(body: string): AgentConfirmNotice | null {
  const changeMatch = AGENT_CHANGE_CONFIRM_RE.exec(body);
  if (changeMatch) {
    const confirmCommand = changeMatch[1]!;
    const agentName = changeMatch[2]!;
    const dropMatch = AGENT_CHANGE_DROP_RE.exec(body);
    const dropCommand =
      dropMatch && dropMatch[2]?.toLowerCase() === agentName.toLowerCase() ? dropMatch[1]! : null;
    return { kind: 'change', agentName, confirmCommand, dropCommand };
  }
  const deleteMatch = DELETE_AGENT_CONFIRM_RE.exec(body);
  if (deleteMatch) {
    return {
      kind: 'delete',
      agentName: deleteMatch[2]!,
      confirmCommand: deleteMatch[1]!,
      dropCommand: null,
    };
  }
  return null;
}

/** Confirmation window matching switch-core's `CONFIRM_SECONDS` (2 minutes). */
export const AGENT_CONFIRM_WINDOW_MS = 120_000;

/** Whether a confirmation notice posted at `sentAt` has lapsed. */
export function isAgentConfirmNoticeExpired(sentAt: string, nowMs = Date.now()): boolean {
  const sentMs = Date.parse(sentAt);
  if (Number.isNaN(sentMs)) return false;
  return nowMs - sentMs >= AGENT_CONFIRM_WINDOW_MS;
}

/**
 * Whether a later message in the same timeline already settled (confirmed,
 * dropped, or expired) `notice`.
 */
export function isAgentConfirmNoticeResolved(
  notice: AgentConfirmNotice,
  laterMessages: readonly ChatMessage[]
): boolean {
  const confirmLower = notice.confirmCommand.toLowerCase();
  const dropLower = notice.dropCommand?.toLowerCase() ?? null;
  for (const message of laterMessages) {
    const trimmed = message.body.trim().toLowerCase();
    if (message.sender.kind === 'human') {
      if (trimmed === confirmLower || (dropLower !== null && trimmed === dropLower)) return true;
    }
    if (message.sender.kind === 'system') {
      if (
        trimmed.includes('dropped the change') ||
        trimmed.includes('was already dealt with') ||
        trimmed.includes(`no change to \`${notice.agentName.toLowerCase()}\` is waiting`) ||
        trimmed.includes(`deleted **`)
      ) {
        return true;
      }
    }
  }
  return false;
}
