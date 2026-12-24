import {
  ReplaceTokenDialog,
  type TokensReplaced,
} from '@switch-console/chat-ui/components/replace-token-dialog';
import type { BridgeConfigField } from '@switch-console/chat-ui/contracts/switch-servers';
import { bridgePlatformLabel } from '@renderer/lib/components/bridge-platform';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { toast } from '@renderer/lib/hooks/use-toast';
import { rpc } from '@renderer/lib/ipc';
import { type BaseModalProps, useModalContext } from '@renderer/lib/modal/modal-provider';
import { ConfirmButton } from '@renderer/lib/ui/confirm-button';
import type { UpdateBridgeResult } from '@shared/core/switch-servers/switch-servers';

type ReplaceTokenModalArgs = {
  workspaceId: string;
  bridgeId: string;
  bridgeDisplayName: string;
  bridgeType: string;
  /** The platform's token fields, from `tokenFields`. */
  fields: BridgeConfigField[];
};

type Props = BaseModalProps<void> & ReplaceTokenModalArgs;

/** The shared Replace token dialog, saving through Console's IPC. */
export function ReplaceTokenModal({
  workspaceId,
  bridgeId,
  bridgeDisplayName,
  bridgeType,
  fields,
  onSuccess,
  onClose,
}: Props) {
  const { setCloseGuard } = useModalContext();
  return (
    <ReplaceTokenDialog
      host={{
        replace: async (tokens) =>
          replacedFrom(await rpc.workspaces.replaceBridgeTokens({ workspaceId, bridgeId, tokens })),
        checkSlackTokens: async (botToken, appToken) => {
          await rpc.workspaces.checkSlackTokens({ workspaceId, botToken, appToken });
        },
        describeError: failureText,
        setCloseGuard,
        ConfirmButton,
      }}
      displayName={bridgeDisplayName}
      platform={bridgeType}
      platformLabel={bridgePlatformLabel(bridgeType)}
      fields={fields}
      onReplaced={(said) => {
        toast({ title: said });
        onSuccess();
      }}
      onClose={onClose}
    />
  );
}

/** The server writes its refusals for the person who typed the token, so they are shown as they are. */
function replacedFrom(result: UpdateBridgeResult): TokensReplaced {
  switch (result.kind) {
    case 'updated':
      return { kind: 'replaced' };
    case 'unauthenticated':
      return {
        kind: 'refused',
        message: 'Your session for this server expired. Sign in again, then retry.',
      };
    case 'forbidden':
      return { kind: 'refused', message: 'Replacing a token requires an admin of this workspace.' };
    case 'invalid':
    case 'error':
      return { kind: 'refused', message: result.message };
  }
}
