import { useManagedAgents } from '@renderer/features/managed-agents/use-managed-agents';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { toast } from '@renderer/lib/hooks/use-toast';
import { findBuddy } from './buddy-identity';
import { askBuddy } from './open-buddy';

/**
 * Asks the person's switch-buddy on `serverId` something in a new chat, which
 * opens; a toast says why when the chat cannot be made. Null while they have
 * no switch-buddy there, or it is not known yet.
 */
export function useAskBuddy(serverId: string): ((text: string) => void) | null {
  const buddy = findBuddy(useManagedAgents(serverId || null).data);
  if (!buddy) return null;
  return (text) => {
    askBuddy(serverId, buddy, text).catch((cause: unknown) =>
      toast({
        title: 'Could not open the chat with switch-buddy',
        description: failureText(cause, 'Switch did not answer.'),
        variant: 'destructive',
      })
    );
  };
}
