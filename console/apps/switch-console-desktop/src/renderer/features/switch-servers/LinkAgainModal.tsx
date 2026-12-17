import { LinkAgainPanel } from '@switch-console/chat-ui/components/link-again-panel';
import type { DeviceLinkHost } from '@switch-console/chat-ui/components/link-device-panel';
import { rereadWhileStarting } from '@switch-console/chat-ui/model/device-link';
import { Button } from '@switch-console/chat-ui/primitives/button';
import {
  DialogContentArea,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@switch-console/chat-ui/primitives/dialog';
import { useQueryClient } from '@tanstack/react-query';
import { Link2 } from 'lucide-react';
import { bridgePlatformLabel } from '@renderer/lib/components/bridge-platform';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { useOnUnmount } from '@renderer/lib/hooks/use-on-unmount';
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
 * The bridge list is read again however the dialog goes away, and for about
 * a minute after where the connection was still restarting, so a phone
 * linked before Close is not left behind its old attention.
 */
export function LinkAgainModal({
  workspaceId,
  bridgeId,
  bridgeDisplayName,
  bridgeType,
  onSuccess,
  onClose,
}: Props) {
  const queryClient = useQueryClient();
  const rereadBridges = () =>
    void queryClient.invalidateQueries({ queryKey: ['remote-bridges', workspaceId] });
  useOnUnmount(rereadBridges);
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
          onLeftStarting={() => void rereadWhileStarting(rereadBridges)}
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
