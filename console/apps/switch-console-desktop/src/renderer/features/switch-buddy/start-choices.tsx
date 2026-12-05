import { BuddyStartCard } from '@switch-console/chat-ui/components/buddy-start-card';
import { TermInfo } from '@switch-console/chat-ui/primitives/term-info';
import { AgentIcon } from '@renderer/lib/components/agent-icon';

/**
 * How to start the buddy, as the chat's last turn (`BuddyStartCard`), with
 * the sign-ins of the machine it will run on; `readyTag` says which that is.
 */
export function StartChoices(props: {
  checking: boolean;
  ready: { id: string; name: string }[];
  /** Where a ready provider is signed in: "Signed in locally", or on Switch Cloud. */
  readyTag: string;
  starting: string | null;
  onStart: (providerId: string) => void;
  onSetUp: () => void;
  onSkip: () => void;
}) {
  return (
    <BuddyStartCard
      {...props}
      heading="Pick an AI provider to get started"
      icon={(id, size) => <AgentIcon id={id} size={size} />}
      info={<TermInfo term="provider" />}
    />
  );
}
