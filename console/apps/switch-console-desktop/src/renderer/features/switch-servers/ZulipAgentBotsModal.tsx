import {
  type AgentBotsSaved,
  ZulipAgentBotsDialog,
} from '@switch-console/chat-ui/components/zulip-agent-bots-dialog';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { toast } from '@renderer/lib/hooks/use-toast';
import { rpc } from '@renderer/lib/ipc';
import { type BaseModalProps, useModalContext } from '@renderer/lib/modal/modal-provider';
import { openExternalUrl } from '@renderer/lib/open-external';
import { ConfirmButton } from '@renderer/lib/ui/confirm-button';
import type { UpdateBridgeResult } from '@shared/core/switch-servers/switch-servers';

type ZulipAgentBotsModalArgs = {
  workspaceId: string;
  bridgeId: string;
  bridgeDisplayName: string;
  /** The Zulip organization's address, the connection's `homeUrl`; null while it is not running. */
  orgUrl: string | null;
  /** The connection's `agentBotsOwner`. */
  owner: string | null;
};

type Props = BaseModalProps<void> & ZulipAgentBotsModalArgs;

/** The shared agent bots dialog of a Zulip connection, saving through Console's IPC. */
export function ZulipAgentBotsModal({
  workspaceId,
  bridgeId,
  bridgeDisplayName,
  orgUrl,
  owner,
  onSuccess,
  onClose,
}: Props) {
  const { setCloseGuard } = useModalContext();
  return (
    <ZulipAgentBotsDialog
      host={{
        setOwner: async (owner) =>
          savedFrom(await rpc.workspaces.setZulipAgentBotsOwner({ workspaceId, bridgeId, owner })),
        openExternal: openExternalUrl,
        describeError: failureText,
        setCloseGuard,
        ConfirmButton,
      }}
      displayName={bridgeDisplayName}
      orgUrl={orgUrl}
      owner={owner}
      onSaved={(said) => {
        toast({ title: said });
        onSuccess();
      }}
      onClose={onClose}
    />
  );
}

/** The server writes its refusals of the account for the person who gave it, so they are shown as they are. */
function savedFrom(result: UpdateBridgeResult): AgentBotsSaved {
  switch (result.kind) {
    case 'updated':
      return { kind: 'saved' };
    case 'unauthenticated':
      return {
        kind: 'refused',
        message: 'Your session for this server expired. Sign in again, then retry.',
      };
    case 'forbidden':
      return {
        kind: 'refused',
        message: 'Changing agent bots requires an admin of this workspace.',
      };
    case 'invalid':
    case 'error':
      return { kind: 'refused', message: result.message };
  }
}
