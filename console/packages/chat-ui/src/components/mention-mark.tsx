import type { ChatAgent } from '@switch-console/switch-client/contracts/chats';
import type { ReactNode } from 'react';
import { useChatHost } from '../host';
import { cn } from '../model/cn';

/** A mention's badge; a ring rather than padding, so it never moves the text it sits behind. */
export const MENTION_BADGE =
  'rounded-sm bg-background-tertiary-1 ring-2 ring-background-tertiary-1';

/**
 * A mention badge tinted with its agent's avatar colour, neutral until that is
 * known or when there is none. Background and an outer ring only: it sits
 * behind the composer's text, so it must not change the text's width.
 */
export function MentionMark({
  kind,
  agent,
  serverId,
  className,
  children,
}: {
  kind: 'agent' | 'person';
  /** The agent mentioned; null for a person, whose badge is never tinted. */
  agent: ChatAgent | null;
  serverId: string;
  className: string;
  children: ReactNode;
}) {
  const accent = useChatHost().useAgentAccent(agent, serverId);
  const tint = accent ? `color-mix(in srgb, ${accent} 18%, transparent)` : null;
  return (
    <mark
      data-mention={kind}
      className={cn(tint ? 'rounded-sm' : MENTION_BADGE, className)}
      style={tint ? { backgroundColor: tint, boxShadow: `0 0 0 2px ${tint}` } : undefined}
    >
      {children}
    </mark>
  );
}
