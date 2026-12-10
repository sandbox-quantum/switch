import { Button } from '@switch-console/chat-ui/primitives/button';
import {
  DialogContentArea,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@switch-console/chat-ui/primitives/dialog';
import type { BaseModalProps } from '@renderer/lib/modal/modal-provider';
import { ProviderSetup } from './provider-setup';
import { useThisComputer } from './use-this-computer';

type Args = {
  serverId: string;
  workspaceId: string;
  /**
   * A provider the person already chose to start with, from "Start
   * switch-buddy with …": started as soon as it is ready on this computer.
   * Null to have them pick one.
   */
  startWith: string | null;
};

/**
 * Connect an AI provider to switch-buddy, from its chat, after skipping it in
 * onboarding; or start it with a provider already signed in here
 * (`startWith`), in which case the person has nothing more to click.
 */
export function BuddySetupModal({
  serverId,
  workspaceId,
  startWith,
  onSuccess,
  onClose,
}: Args & BaseModalProps<{ agentId: string; name: string }>) {
  const thisComputer = useThisComputer(serverId, workspaceId);
  return (
    <>
      <DialogHeader>
        <DialogTitle>
          {startWith === null ? 'Connect an AI provider to switch-buddy' : 'Start switch-buddy'}
        </DialogTitle>
      </DialogHeader>
      <DialogContentArea className="pt-0">
        <ProviderSetup
          serverId={serverId}
          workspaceId={workspaceId}
          onCreated={onSuccess}
          handOff={null}
          thisComputer={thisComputer}
          startWith={startWith}
        />
      </DialogContentArea>
      <DialogFooter>
        <Button variant="outline" onClick={onClose}>
          Not now
        </Button>
      </DialogFooter>
    </>
  );
}
