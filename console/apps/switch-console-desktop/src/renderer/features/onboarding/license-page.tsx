import { reflowLicense } from '@switch-console/chat-ui/model/license';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { useState } from 'react';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { ConfirmButton } from '@renderer/lib/ui/confirm-button';
import { WizardFrame } from '@renderer/lib/ui/wizard-frame';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';
import { RpcError } from '@shared/lib/ipc/rpc-error';

/**
 * The license a server asks the account to accept before it creates an
 * organization, as the server ships it, and the press that accepts it.
 *
 * Accepting is consent, so it is sent on that press and never on the person's
 * behalf: a failed accept says so and waits for another press.
 */
export function LicensePage({
  server,
  license,
  onBack,
  recheck,
}: {
  server: SwitchServer;
  license: { version: string; text: string };
  onBack: (() => void) | null;
  /**
   * Ask the server again which license is still to accept: after it recorded
   * this one, and after it refused this one for no longer being current.
   */
  recheck: () => Promise<unknown>;
}) {
  const [accepting, setAccepting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const accept = async () => {
    if (accepting) return;
    setAccepting(true);
    setError(null);
    try {
      await rpc.switchServers.acceptLicense({ serverId: server.id, version: license.version });
    } catch (cause) {
      setError(
        failureText(cause, `${server.name} could not record that you accepted the license.`)
      );
      setAccepting(false);
      // The license changed since it was read: the new text is what to show.
      if (isConflict(cause)) await recheck();
      return;
    }
    await recheck();
    setAccepting(false);
  };

  return (
    <WizardFrame
      title="Review the license"
      subtitle={`${server.name} sets up nothing for your organization until you’ve accepted the license Switch is offered under.`}
      pager={{
        pageName: 'Review the license',
        onBack: onBack && !accepting ? onBack : null,
        onNext: null,
      }}
      footer={
        <>
          {onBack && (
            <Button variant="outline" onClick={onBack} disabled={accepting}>
              Back
            </Button>
          )}
          <ConfirmButton onClick={() => void accept()} disabled={accepting}>
            {accepting ? 'Accepting…' : 'I have reviewed and accept the license'}
          </ConfirmButton>
        </>
      }
    >
      <div className="flex w-full flex-col gap-2">
        <pre
          tabIndex={0}
          aria-label="License text"
          className="max-h-[45vh] overflow-y-auto rounded-[10px] border border-border bg-[var(--surface-2)] p-4 text-left font-mono text-xs leading-relaxed whitespace-pre-wrap text-foreground"
        >
          {reflowLicense(license.text)}
        </pre>
        {error && <p className="text-xs text-destructive">{error}</p>}
      </div>
    </WizardFrame>
  );
}

function isConflict(cause: unknown): boolean {
  return (
    cause instanceof RpcError &&
    cause.code === 'GatewayError' &&
    cause.numberField('status') === 409
  );
}
