import type {
  ChatActivityItem,
  ChatApproval,
} from '@switch-console/switch-client/contracts/activity';
import {
  DEVICE_UPDATE_REASON,
  DEVICE_UPDATE_STOP_TEXT,
  interruptedLabel,
} from '@switch-console/switch-client/contracts/chats';
import { reasoningLabel } from '@switch-console/switch-client/contracts/reasoning';
import {
  isThinking,
  subagentStatus,
  thinkingSince,
  toolState,
  type TurnActivity,
  turnSubagents,
  turnTools,
} from '@switch-console/switch-client/model/activity-join';
import type { AgentActivity } from '@switch-console/switch-client/stores/chat-activity-store';
import { useQuery } from '@tanstack/react-query';
import { observer } from 'mobx-react-lite';
import { type ComponentProps, type ReactNode, useEffect, useState } from 'react';
import { AgentAvatar } from '../host';
import { cn } from '../model/cn';
import { Button } from '../primitives/button';
import { Reasoning } from '../ui/reasoning';
import {
  DoneMark,
  FailedIcon,
  LiveElapsed,
  RunningIcon,
  ThinkingIcon,
  ToolKindIcon,
  WorkLogDetails,
  WorkLogPre,
  WorkLogRow,
} from '../ui/work-log';
import { ChatApprovalCard, type RequestAsker } from './chat-approval-card';
import { ToolRow } from './tool-row';

function ToolRows({
  items,
  turn,
  activity,
  serverId,
}: {
  items: ChatActivityItem[];
  turn: TurnActivity;
  activity: AgentActivity;
  serverId: string;
}) {
  return (
    <>
      {items.map((item) => (
        <ToolRow
          key={item.itemId}
          item={item}
          state={toolState(item, turn.status)}
          detail={activity.toolDetails.get(item.itemId) ?? null}
          serverId={serverId}
          turnRoomId={turn.roomId}
        />
      ))}
    </>
  );
}

/**
 * The turn's earlier tool calls as one line ("12 tool calls"), opening to the
 * calls themselves. It never spins: the latest call, on its own line below,
 * is the one that does. While any of its own calls still runs (calls run side
 * by side) it says how many, quietly; once all are done it carries a check. A
 * failed call shows only once the group is opened, and keeps the check off.
 */
function ToolGroup({
  items,
  turn,
  activity,
  serverId,
}: {
  items: ChatActivityItem[];
  turn: TurnActivity;
  activity: AgentActivity;
  serverId: string;
}) {
  const [open, setOpen] = useState(false);
  const states = items.map((item) => toolState(item, turn.status));
  const running = states.filter((state) => state === 'running').length;
  return (
    <WorkLogRow
      icon={<ToolKindIcon kind="other" />}
      label={`${items.length} ${items.length === 1 ? 'tool call' : 'tool calls'}`}
      trailing={
        running > 0 ? (
          <span className="shrink-0 text-xs text-foreground-passive">{running} running</span>
        ) : states.every((state) => state === 'done') ? (
          <DoneMark duration={null} />
        ) : null
      }
      open={open}
      onToggle={() => setOpen(!open)}
    >
      {open && (
        <div className="ms-3 border-l border-border ps-2">
          <ToolRows items={items} turn={turn} activity={activity} serverId={serverId} />
        </div>
      )}
    </WorkLogRow>
  );
}

/** What a turn withdrawn from the queue says; it never ran, so it is not a failure. */
export const CANCELLED_LABEL = 'Cancelled before the agent started';

/**
 * A reply stopped by an update to its cloud device: a tinted row with a
 * warning bar at its left, as the reply's last row.
 */
export function InterruptedBar() {
  return (
    <div
      role="status"
      data-testid="interrupted-bar"
      className="mt-1 rounded-r-md border-l-4 border-l-foreground-warning bg-background-warning px-3 py-1.5 text-[13px] text-foreground"
    >
      {DEVICE_UPDATE_STOP_TEXT}
    </div>
  );
}

/** How a turn ended, with the host's reason for it muted after it. */
export function turnEndLabel(label: string, reason: string | null): ReactNode {
  if (!reason) return label;
  return (
    <>
      {label}
      <span className="text-foreground-passive"> — {withInlineCode(reason)}</span>
    </>
  );
}

/** Text with its `code` spans (a command, say) set as code rather than shown with backticks. */
export function withInlineCode(text: string): ReactNode {
  const parts = text.split(/`([^`\n]+)`/);
  if (parts.length === 1) return text;
  return parts.map((part, index) =>
    index % 2 === 1 ? (
      <code key={index} className="bg-muted rounded px-1 font-mono text-[0.9em]">
        {part}
      </code>
    ) : (
      part
    )
  );
}

/**
 * The host's reason for a failed turn, split where it puts the details
 * (the provider's own words, the raw error) under its first paragraph. A
 * reason that is only the error as it came (a quote or a code block) is all
 * details, headed by its own text.
 */
export function splitEndReason(reason: string): { headline: string; details: string | null } {
  if (/^(>|```)/.test(reason)) {
    const first = detailParts(reason)[0];
    return { headline: first?.text ?? reason, details: reason };
  }
  const at = reason.indexOf('\n\n');
  if (at < 0) return { headline: reason, details: null };
  const details = reason.slice(at + 2).trim();
  return { headline: reason.slice(0, at).trim(), details: details || null };
}

export type DetailPart = { kind: 'text' | 'quote' | 'code'; text: string };

/**
 * The details' paragraphs, quotes (`> ` lines) and fenced code blocks, in
 * order, their markers removed.
 */
export function detailParts(details: string): DetailPart[] {
  const parts: DetailPart[] = [];
  details.split(/^```[^\n]*$/m).forEach((chunk, index) => {
    if (index % 2 === 1) {
      const text = chunk.replace(/^\n|\n$/g, '');
      if (text.trim()) parts.push({ kind: 'code', text });
      return;
    }
    let lines: string[] = [];
    let quoted = false;
    const flush = () => {
      const text = lines.join('\n').trim();
      if (text) parts.push({ kind: quoted ? 'quote' : 'text', text });
      lines = [];
    };
    for (const line of chunk.split('\n')) {
      const isQuote = /^>( |$)/.test(line);
      if (line.trim() === '' && !quoted) {
        flush();
        continue;
      }
      if (isQuote !== quoted) {
        flush();
        quoted = isQuote;
      }
      lines.push(isQuote ? line.replace(/^> ?/, '') : line);
    }
    flush();
  });
  return parts;
}

/**
 * How a turn ended, one line, opening to the host's whole reason: the
 * headline in full, then the provider's words and the raw error as they came,
 * with a button to copy it all.
 */
export function TurnEndRow({
  label,
  reason,
  tone,
}: {
  label: string;
  reason: string | null;
  tone: 'failed' | 'passive';
}) {
  const [open, setOpen] = useState(false);
  const [copied, setCopied] = useState(false);
  const split = reason ? splitEndReason(reason) : null;
  return (
    <WorkLogRow
      icon={<FailedIcon />}
      label={turnEndLabel(label, split?.headline ?? null)}
      title={split?.headline ?? undefined}
      tone={tone}
      {...(reason ? { open, onToggle: () => setOpen((was) => !was) } : {})}
    >
      {open && split && reason && (
        <WorkLogDetails>
          {split.details !== reason && (
            <p className="text-sm break-words whitespace-pre-wrap text-foreground-muted select-text">
              {withInlineCode(split.headline)}
            </p>
          )}
          {split.details &&
            detailParts(split.details).map((part, index) =>
              part.kind === 'code' ? (
                <WorkLogPre key={index}>{part.text}</WorkLogPre>
              ) : part.kind === 'quote' ? (
                <blockquote
                  key={index}
                  className="border-l-2 border-border pl-2 text-xs break-words whitespace-pre-wrap text-foreground-muted select-text"
                >
                  {withInlineCode(part.text)}
                </blockquote>
              ) : (
                <p
                  key={index}
                  className="text-xs break-words whitespace-pre-wrap text-foreground-muted select-text"
                >
                  {withInlineCode(part.text)}
                </p>
              )
            )}
          <Button
            className="self-start"
            size="sm"
            variant="ghost"
            onClick={() =>
              void navigator.clipboard
                ?.writeText(reason)
                .then(() => setCopied(true))
                .catch(() => setCopied(false))
            }
          >
            {copied ? 'Copied' : 'Copy error'}
          </Button>
        </WorkLogDetails>
      )}
    </WorkLogRow>
  );
}

/**
 * An agent as its rows name it: `name` as shown, and its unique name beside
 * it when that differs (`chatAgentNaming`). `id` is null for an agent the
 * chat does not list.
 */
export type RowAgent = {
  id: string | null;
  name: string;
  uniqueName: string | null;
  iconUrl: string | null;
};

/**
 * One row of an agent's block in the timeline. The first row of the block
 * carries the avatar and the agent's name, its unique name muted after a
 * display name; the rows after it keep the indent.
 */
export function AgentRow({
  agent,
  serverId,
  head,
  trailing,
  className,
  children,
  ...props
}: ComponentProps<'div'> & {
  agent: RowAgent;
  serverId: string;
  head: boolean;
  trailing?: ReactNode;
}) {
  return (
    <div className={cn('flex gap-3', className)} {...props}>
      {head ? (
        <AgentAvatar
          agentId={agent.id}
          name={agent.name}
          iconUrl={agent.iconUrl}
          serverId={serverId}
          size={28}
        />
      ) : (
        <span className="w-7 shrink-0" aria-hidden />
      )}
      <div className="flex min-w-0 flex-1 flex-col">
        {head && (
          <span className="mb-1 text-xs leading-4 font-semibold text-foreground-muted">
            {agent.name}
            {agent.uniqueName !== null && (
              <span className="ml-1 font-normal text-foreground-passive">@{agent.uniqueName}</span>
            )}
          </span>
        )}
        {children}
      </div>
      {trailing}
    </div>
  );
}

/** The host's warnings during a turn (a model it could not use, say), which the work log shows. */
export function turnWarnings(turn: TurnActivity): ChatActivityItem[] {
  return turn.items.filter((item) => item.kind === 'notice' && item.status === 'warning');
}

/** Messages a person sent into this turn while it ran (steered), in the order they arrived. */
export function turnDeliveries(turn: TurnActivity): ChatActivityItem[] {
  return turn.items.filter((item) => item.kind === 'user-message' && item.delivery === 'steered');
}

/** What a turn says while it has not started: behind another turn, or about to start. */
export function queuedLabel(turn: TurnActivity): string {
  return turn.items.some((item) => item.kind === 'user-message' && item.delivery === 'queued')
    ? 'Queued behind the running turn…'
    : 'Queued…';
}

/** Whether a turn has anything to show in its work log; `withReasoning`: its reasoning shows there. */
export function turnShown(
  activity: AgentActivity,
  turn: TurnActivity,
  withReasoning: boolean
): boolean {
  const running = turn.status === 'queued' || turn.status === 'running';
  const reasoning = withReasoning ? (activity.reasoning.get(turn.turnId) ?? null) : null;
  const work = turnTools(turn);
  return (
    reasoningLabel(reasoning, running && reasoning !== null) !== null ||
    work.length > 0 ||
    turnSubagents(turn).length > 0 ||
    isThinking(turn) ||
    turn.status === 'interrupted' ||
    turn.status === 'error' ||
    turn.status === 'cancelled' ||
    turn.requests.length > 0 ||
    turnWarnings(turn).length > 0 ||
    turnDeliveries(turn).length > 0
  );
}

/**
 * What the agent did for one room message, from Switch's activity feed: its
 * reasoning (local and SSH hosts only, read from the host), each tool it ran,
 * and the requests it put to people, as a compact work log under the message that started the turn,
 * split around the agent's own messages so it reads in the order it worked (`splitTurn`). The
 * text the agent wrote is not shown: its reply arrives as a room message of
 * its own, and that is the copy shown.
 */
export const ChatActivityBlock = observer(function ChatActivityBlock({
  activity,
  turn,
  withReasoning,
  agent,
  asker,
  head,
  endReason,
  serverId,
  className,
}: {
  activity: AgentActivity;
  /** The turn, or the part of it shown here (`splitTurn`). */
  turn: TurnActivity;
  /** Whether the turn's reasoning shows here. */
  withReasoning: boolean;
  agent: RowAgent;
  /** Who the turn's requests come from, as their cards name them. */
  asker: RequestAsker;
  /** Whether this turn starts the agent's block, so shows its avatar and name. */
  head: boolean;
  /** Why the turn ended, from the host's notice in the room; null when it posted none. */
  endReason: string | null;
  serverId: string;
  className?: string;
}) {
  const running = turn.status === 'queued' || turn.status === 'running';
  const reasoning = withReasoning ? (activity.reasoning.get(turn.turnId) ?? null) : null;
  const label = reasoningLabel(reasoning, running && reasoning !== null);
  const work = turnTools(turn);
  const thinking = isThinking(turn) && !(label && !reasoning?.completedAt);
  const children = turnSubagents(turn);
  const ended = turn.status === 'interrupted' || turn.status === 'error';
  const requests = turn.requests;
  if (!turnShown(activity, turn, withReasoning)) return null;
  return (
    <AgentRow
      agent={agent}
      serverId={serverId}
      head={head}
      data-turn-id={turn.turnId}
      className={className}
    >
      {label && (
        <Reasoning
          label={label.label}
          shimmer={running && !reasoning?.completedAt}
          since={turn.status === 'running' ? thinkingSince(turn) : null}
          text={reasoning?.text ?? ''}
        />
      )}
      {/* Only the latest call gets a full line; the ones before it fold into one. */}
      {work.length > 1 && (
        <ToolGroup items={work.slice(0, -1)} turn={turn} activity={activity} serverId={serverId} />
      )}
      <ToolRows items={work.slice(-1)} turn={turn} activity={activity} serverId={serverId} />
      {children.slice(0, 5).map((child) => (
        <WorkLogRow
          key={child.itemId}
          icon={
            subagentStatus(child) === 'running' ? <RunningIcon /> : <ToolKindIcon kind="agent" />
          }
          label={`Subagent: ${child.title}`}
          trailing={<span className="shrink-0 text-xs">{subagentStatus(child)}</span>}
          active={subagentStatus(child) === 'running'}
          tone={child.status === 'failed' ? 'failed' : 'default'}
        />
      ))}
      {children.length > 5 && (
        <div className="text-xs text-foreground-muted">
          …{children.length - 5} more subagents not shown.
        </div>
      )}
      {turnDeliveries(turn).map((item) => (
        <WorkLogRow
          key={item.itemId}
          icon={<ToolKindIcon kind="switch" />}
          label={`Steered into this turn${item.text ? `: ${item.text}` : ''}`}
          title={item.text}
          tone="passive"
        />
      ))}
      {turnWarnings(turn).map((notice) => (
        <WorkLogRow
          key={notice.itemId}
          icon={<FailedIcon />}
          label={notice.title}
          title={notice.text}
          tone="passive"
        />
      ))}
      {thinking && (
        <WorkLogRow
          icon={<ThinkingIcon active={turn.status === 'running'} />}
          label={turn.status === 'queued' ? queuedLabel(turn) : 'Thinking…'}
          trailing={turn.status === 'running' ? <LiveElapsed since={thinkingSince(turn)} /> : null}
          active
        />
      )}
      {/* A device update's notice in the room draws the bar after the reply; drawn here only without one. */}
      {ended &&
        turn.status === 'interrupted' &&
        turn.stopReason === DEVICE_UPDATE_REASON &&
        endReason === null && <InterruptedBar />}
      {ended &&
        (turn.status !== 'interrupted' ||
          (turn.stopReason ?? endReason) !== DEVICE_UPDATE_REASON) && (
          <div role="status">
            <TurnEndRow
              label={
                turn.status === 'interrupted'
                  ? interruptedLabel(turn.stopReason ?? endReason)
                  : 'The turn ended with an error'
              }
              reason={turn.status === 'interrupted' ? null : endReason}
              tone="failed"
            />
            {turn.status === 'error' && turn.messageId && (
              <RetryTurn activity={activity} turn={turn} />
            )}
          </div>
        )}
      {turn.status === 'cancelled' && (
        <div role="status">
          <WorkLogRow icon={<FailedIcon />} label={CANCELLED_LABEL} tone="passive" />
        </div>
      )}
      {requests.length > 0 && (
        <ChatRequests activity={activity} requests={requests} asker={asker} />
      )}
    </AgentRow>
  );
});

/** Requests answered through Switch as the signed-in person. */
export const ChatRequests = observer(function ChatRequests({
  activity,
  requests,
  asker,
}: {
  activity: AgentActivity;
  requests: ChatApproval[];
  asker: RequestAsker;
}) {
  return (
    <WorkLogDetails>
      {requests.map((request) => (
        <ChatApprovalCard
          key={request.requestId}
          request={request}
          asker={asker}
          onAnswer={(answer) => activity.answer(request, answer)}
        />
      ))}
    </WorkLogDetails>
  );
});

/** How long a posted retry waits for its new turn before it is said to have gone unanswered. */
export const RETRY_UNANSWERED_MS = 20_000;

/** The text shown in place of Retry when the agent's session cannot run a turn again. */
export const RETRY_UNSUPPORTED_TEXT =
  "This agent's Switch Console is too old to retry; ask its owner to update.";

/**
 * Run again the turn a message started, which failed: the same message goes to
 * the agent again, and nothing is posted in its name. Offered only when the
 * session here says it can; for one this Console does not host it is offered,
 * and a retry no new turn follows says so.
 */
const RetryTurn = observer(function RetryTurn({
  activity,
  turn,
}: {
  activity: AgentActivity;
  turn: TurnActivity;
}) {
  const target = activity.target;
  const support = useQuery({
    queryKey: [
      'chat-retry-support',
      target?.kind === 'session' ? target.hostAgentKey : null,
      target?.kind === 'session' ? target.sessionId : null,
    ],
    queryFn: () => activity.retrySupport(),
    // A lookup that failed leaves no session to ask: offered, and the fallback says if it went unheard.
    enabled: target !== null || activity.resolveError !== null,
  });
  const request = activity.retries.get(turn.turnId) ?? null;
  const [now, setNow] = useState(() => Date.now());
  const waitingSince = request?.state === 'requested' ? request.requestedAt : null;
  useEffect(() => {
    if (waitingSince === null) return;
    const left = waitingSince + RETRY_UNANSWERED_MS - Date.now();
    const timer = setTimeout(() => setNow(Date.now()), Math.max(left, 0));
    return () => clearTimeout(timer);
  }, [waitingSince]);

  if (support.data === 'no')
    return <p className="mt-1 text-xs text-foreground-muted">{RETRY_UNSUPPORTED_TEXT}</p>;
  const unanswered = waitingSince !== null && now - waitingSince >= RETRY_UNANSWERED_MS;
  return (
    <div className="mt-1 flex flex-wrap items-center gap-2">
      <Button
        size="xs"
        variant="outline"
        disabled={
          !support.isSuccess ||
          request?.state === 'sending' ||
          (waitingSince !== null && !unanswered)
        }
        onClick={() => void activity.retry(turn)}
      >
        {request?.state === 'sending'
          ? 'Retrying…'
          : waitingSince !== null && !unanswered
            ? 'Retry asked'
            : 'Retry'}
      </Button>
      {(request?.state === 'failed' || request?.state === 'unknown') && request.error && (
        <span role="alert" className="text-xs text-destructive">
          {request.error}
        </span>
      )}
      {unanswered && (
        <span role="status" className="text-xs text-foreground-muted">
          The agent did not pick up the retry. Its machine may need a newer Switch Console.
        </span>
      )}
    </div>
  );
});
