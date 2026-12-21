import type { DeviceLink } from '../contracts/switch-servers';
import { Button } from '../primitives/button';
import { Spinner } from '../primitives/spinner';
import { type DeviceLinkHost, LinkDevicePanel } from './link-device-panel';

/**
 * Links a connection's account again on the workspace's own daemon it already
 * uses, after the daemon lost it: a code for the phone that holds the account,
 * then the connection back on it. Only the connection is named: the server
 * reads the daemon's address and secret from it, so nothing here asks for
 * them. The server refuses a different account, and says it was left on the
 * daemon.
 */
export function LinkAgainPanel({
  host,
  platform,
  bridgeId,
  connectionName,
  onLeftStarting,
  onDone,
}: {
  host: DeviceLinkHost;
  platform: string;
  bridgeId: string;
  connectionName: string;
  /** Called when the panel goes away once the phone linked but before the connection is back on its account. */
  onLeftStarting: () => void;
  /** From the Done button, once the connection is back on its account. */
  onDone: (link: DeviceLink) => void;
}) {
  const label = host.platformLabel(platform);
  return (
    <LinkDevicePanel
      host={host}
      platform={platform}
      target={{ kind: 'own-connection', bridgeId }}
      onShown={() => {}}
      onBridge={null}
      onLinked={() => {}}
      onLeftStarting={onLeftStarting}
      onDone={onDone}
      onCancel={null}
      renderStart={({ begin, starting, problem }) => (
        <div className="flex flex-col gap-3">
          <p className="text-sm">
            Your daemon no longer has the {label} account {connectionName} uses. Scan a code with
            the phone that holds that account to link it to the daemon again.
          </p>
          <Button
            className="w-fit"
            size="sm"
            disabled={begin === null || starting}
            onClick={() => begin?.()}
          >
            {starting && <Spinner className="size-3.5" />}
            Show a code
          </Button>
          {problem}
        </div>
      )}
    />
  );
}
