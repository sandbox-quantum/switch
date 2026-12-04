import { Entrance } from '@switch-console/chat-ui/components/chat-entrance';
import { buddyWelcomeMessage } from '@switch-console/chat-ui/model/buddy-welcome-message';
import { ChatMarkdown } from '@switch-console/chat-ui/ui/chat-markdown';
import { useReducedMotion } from 'motion/react';
import { BuddyAvatar } from './buddy-avatar';

/**
 * switch-buddy's welcome while it does not exist yet: the very message it
 * posts once created, drawn the way the chat draws an agent's message, so
 * nothing changes but the box below when the real one arrives. It slides in
 * as the page opens, as the chat brings in an agent's first message.
 */
export function BuddyWelcome({
  firstName,
  agentName,
  administers,
}: {
  firstName: string | null;
  agentName: string;
  administers: boolean;
}) {
  const reduced = useReducedMotion() ?? false;
  return (
    <Entrance play={!reduced} order={0}>
      <div className="flex gap-3" data-testid="buddy-welcome">
        <BuddyAvatar size={28} shape="round" className="self-start" />
        <div className="flex min-w-0 flex-1 flex-col">
          <span className="mb-1 text-xs leading-4 font-semibold text-foreground-muted">
            {agentName}
          </span>
          <div className="text-sm leading-relaxed">
            <ChatMarkdown>
              {buddyWelcomeMessage({ firstName, agentName, administers })}
            </ChatMarkdown>
          </div>
        </div>
      </div>
    </Entrance>
  );
}
