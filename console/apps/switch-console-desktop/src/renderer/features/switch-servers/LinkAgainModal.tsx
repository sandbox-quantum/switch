import { LinkAgainPanel } from '@switch-console/chat-ui/components/link-again-panel';
import type { DeviceLinkHost } from '@switch-console/chat-ui/components/link-device-panel';
import { Button } from '@switch-console/chat-ui/primitives/button';
import {
  DialogContentArea,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@switch-console/chat-ui/primitives/dialog';
import { Link2 } from 'lucide-react';
import { bridgePlatformLabel } from '@renderer/lib/components/bridge-platform';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { type BaseModalProps } from '@renderer/lib/modal/modal-provider';
import { linkCalls } from './device-link-calls';

type LinkAgainModalArgs = {
  workspaceId: string;
  bridgeId: string;
  bridgeDisplayName: string;
  bridgeType: string;
};

type Props = BaseModalProps<void> & LinkAgainModalArgs;

/**
 * Link a connection's account again on the workspace's own daemon, after the
 * daemon lost it. The server reads the daemon from the connection and puts
 * the same connection back on the account, so its rooms stay as they are;
 * connecting it afresh would make a second connection to the same daemon.
 */
export function LinkAgainModal({
  workspaceId,
  bridgeId,
  bridgeDisplayName,
  bridgeType,
  onSuccess,
  onClose,
}: Props) {
  const host: DeviceLinkHost = {
    scope: workspaceId,
    platformLabel: bridgePlatformLabel,
    describeError: failureText,
    ...linkCalls(workspaceId),
  };
  return (
    <>
      <DialogHeader showCloseButton={false}>
        <div className="flex items-center gap-2">
          <Link2 className="size-4 text-foreground-muted" />
          <DialogTitle>Link {bridgeDisplayName} again</DialogTitle>
        </div>
      </DialogHeader>
      <DialogContentArea className="pt-0">
        <LinkAgainPanel
          host={host}
          platform={bridgeType}
          bridgeId={bridgeId}
          connectionName={bridgeDisplayName}
          onDone={() => onSuccess()}
        />
      </DialogContentArea>
      <DialogFooter>
        <Button variant="outline" onClick={onClose}>
          Close
        </Button>
      </DialogFooter>
    </>
  );
}
