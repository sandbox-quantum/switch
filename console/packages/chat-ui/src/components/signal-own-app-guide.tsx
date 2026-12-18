import { ExternalLink, TriangleAlert } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import type {
  BridgeConfigField,
  LinkedAccount,
  OwnDaemon,
  SignalDaemonChecked,
} from '../contracts/switch-servers';
import { linkedAccountName } from '../model/device-link';
import { Button } from '../primitives/button';
import { Field, FieldLabel } from '../primitives/field';
import { Input } from '../primitives/input';
import { RadioChoice, RadioGroup } from '../primitives/radio-group';
import { Spinner } from '../primitives/spinner';
import { cancelledText, type DeviceLinkHost, LinkDevicePanel } from './link-device-panel';
import { GuideStatus, GuideStep } from './own-app-guide-parts';

/** The choice that links a phone instead of picking one of the daemon's accounts. */
const LINK_NEW = 'link-new';

/** What the app showing the guide provides: how it reaches the server, and links. */
export type SignalGuideHost = DeviceLinkHost & {
  /**
   * `POST /collaborations/setup/signal/check`. A refusal throws with the
   * server's sentence; null from a server that predates the check.
   */
  checkDaemon: (daemon: OwnDaemon) => Promise<SignalDaemonChecked | null>;
  docsUrl: string;
  openExternal: (url: string, failureTitle: string) => Promise<boolean>;
};

export type SignalOwnAppGuideProps = {
  config: Record<string, string | boolean>;
  /** The platform's own description of the fields the guide asks for. */
  fields: readonly BridgeConfigField[];
  /** Fill in, or clear with null, a field the guide works out itself. */
  setField: (key: string, value: string | null) => void;
  /** Set, or clear with null, a field the person types into the guide. */
  setInput: (key: string, value: string | null) => void;
  /** The server predates this guide, so the form should ask for the platform's own fields instead. */
  unavailable: () => void;
};

type Check =
  | { kind: 'idle' }
  | { kind: 'checking' }
  | { kind: 'checked'; daemon: OwnDaemon; found: SignalDaemonChecked }
  | { kind: 'failed'; message: string };

function text(config: SignalOwnAppGuideProps['config'], key: string): string {
  const value = config[key];
  return typeof value === 'string' ? value.trim() : '';
}

/**
 * Connecting a signal-cli daemon of the workspace's own: its address and
 * secret, checked against the daemon itself, then which of its accounts to
 * use, or a phone linked to it there and then with the same code the
 * server's own app shows. The account is filled in for the form rather than
 * typed, so it is always one the daemon holds.
 */
export function SignalOwnAppGuide({
  host,
  config,
  fields,
  setField,
  setInput,
  unavailable,
}: SignalOwnAppGuideProps & { host: SignalGuideHost }) {
  const daemonUrl = text(config, 'daemon_url');
  const daemonSecret = text(config, 'daemon_secret');
  const [check, setCheck] = useState<Check>({ kind: 'idle' });
  const [choice, setChoice] = useState<string | null>(null);
  const [linked, setLinked] = useState<LinkedAccount[]>([]);
  // A code cancelled from here: a phone mid-scan can still finish it, and
  // Switch removes nothing from the workspace's own daemon.
  const [cancelledLink, setCancelledLink] = useState(false);

  // What was checked no longer describes the daemon once its address or secret
  // changes, and neither does the account picked from it.
  const checkedFor = check.kind === 'checked' ? check.daemon : null;
  const stale =
    checkedFor !== null &&
    (checkedFor.daemonUrl !== daemonUrl || (checkedFor.daemonSecret ?? '') !== daemonSecret);
  const latestSetField = useRef(setField);
  useEffect(() => {
    latestSetField.current = setField;
  });
  useEffect(() => {
    if (!stale) return;
    setCheck({ kind: 'idle' });
    setChoice(null);
    setLinked([]);
    setCancelledLink(false);
    latestSetField.current('account', null);
  }, [stale]);

  const runCheck = async () => {
    const daemon: OwnDaemon = {
      daemonUrl,
      daemonSecret: daemonSecret === '' ? null : daemonSecret,
    };
    setCheck({ kind: 'checking' });
    setChoice(null);
    setCancelledLink(false);
    setField('account', null);
    try {
      const found = await host.checkDaemon(daemon);
      if (found === null) {
        setCheck({ kind: 'idle' });
        unavailable();
        return;
      }
      setCheck({ kind: 'checked', daemon, found });
    } catch (cause) {
      setCheck({
        kind: 'failed',
        message: host.describeError(cause, 'Could not check the daemon.'),
      });
    }
  };

  const choose = (next: string) => {
    setChoice(next);
    if (next === LINK_NEW) setCancelledLink(false);
    setField('account', next === LINK_NEW ? null : next);
  };

  const field = (key: string) => fields.find((f) => f.key === key);
  const checked = check.kind === 'checked' && !stale ? check : null;
  // A phone linked here is on the daemon's own list once it is checked again.
  const accounts =
    checked === null
      ? []
      : [
          ...checked.found.accounts,
          ...linked.filter((each) => !checked.found.accounts.some((a) => a.aci === each.aci)),
        ];
  const account = text(config, 'account');

  return (
    <section className="space-y-2">
      <div className="flex items-center justify-between gap-2">
        <h3 className="text-sm text-foreground-muted">Signal daemon setup</h3>
        <button
          type="button"
          className="flex items-center gap-1 text-xs text-foreground-muted underline underline-offset-2 hover:text-foreground"
          onClick={() => void host.openExternal(host.docsUrl, 'Could not open the setup guide')}
        >
          How to set up Signal
          <ExternalLink className="size-3" />
        </button>
      </div>
      <ol className="rounded-xl border border-border bg-background-1 p-4">
        <GuideStep n={1} title="Point Switch at your signal-cli daemon" done={checked !== null}>
          <p>
            Switch talks to a signal-cli daemon you run: version 0.14.11 or later, started for every
            account (without <code>-a</code>), behind a proxy that checks a secret.
          </p>
          <Field>
            <FieldLabel htmlFor="own-app-daemon_url">
              {field('daemon_url')?.label ?? 'Daemon address'}
            </FieldLabel>
            <Input
              id="own-app-daemon_url"
              placeholder="https://signal.example.com"
              autoComplete="off"
              spellCheck={false}
              value={typeof config.daemon_url === 'string' ? config.daemon_url : ''}
              onChange={(e) =>
                setInput('daemon_url', e.target.value === '' ? null : e.target.value)
              }
            />
          </Field>
          <Field>
            <FieldLabel htmlFor="own-app-daemon_secret">
              {field('daemon_secret')?.label ?? 'Daemon secret'}
            </FieldLabel>
            <Input
              id="own-app-daemon_secret"
              // Masked, so the secret is not left readable on screen.
              type="password"
              autoComplete="new-password"
              spellCheck={false}
              value={typeof config.daemon_secret === 'string' ? config.daemon_secret : ''}
              onChange={(e) =>
                setInput('daemon_secret', e.target.value === '' ? null : e.target.value)
              }
            />
            <p className="mt-1 text-xs text-foreground-muted">
              The token its proxy checks. Only a daemon on a private host this server allows can do
              without one.
            </p>
          </Field>
          <Button
            size="sm"
            variant="outline"
            disabled={daemonUrl === '' || check.kind === 'checking'}
            onClick={() => void runCheck()}
          >
            {check.kind === 'checking' && <Spinner className="size-3.5" />}
            Check
          </Button>
          {checked !== null && (
            <GuideStatus ok>
              signal-cli {checked.found.version} answered, with{' '}
              {checked.found.accounts.length === 1
                ? 'one account'
                : `${checked.found.accounts.length} accounts`}
              .
            </GuideStatus>
          )}
          {check.kind === 'failed' && <GuideStatus ok={false}>{check.message}</GuideStatus>}
        </GuideStep>
        <GuideStep n={2} title="Which account?" done={checked !== null && account !== ''}>
          {checked === null ? (
            <p className="text-foreground-muted">Check the daemon first.</p>
          ) : (
            <>
              <RadioGroup
                aria-label="Which account?"
                value={choice ?? ''}
                onValueChange={(next) => choose(String(next))}
              >
                {accounts.map((each) => (
                  <RadioChoice
                    key={each.aci}
                    value={each.aci}
                    label={linkedAccountName(each, host.platformLabel('signal'))}
                    hint={each.number === null ? 'An account with no number' : 'On the daemon'}
                  />
                ))}
                <RadioChoice
                  value={LINK_NEW}
                  label="Link a new phone"
                  hint="Scan a code with the phone that holds your team’s Switch account."
                />
              </RadioGroup>
              {choice === LINK_NEW && checked !== null && (
                <LinkDevicePanel
                  host={host}
                  platform="signal"
                  target={{ kind: 'own-daemon', daemon: checked.daemon }}
                  onShown={() => {}}
                  onBridge={null}
                  onLinked={(link) => {
                    const added = link.account;
                    if (added === null) return;
                    setLinked((prior) =>
                      prior.some((a) => a.aci === added.aci) ? prior : [...prior, added]
                    );
                    choose(added.aci);
                  }}
                  onLeftStarting={null}
                  onDone={null}
                  onCancel={(ended) => {
                    setChoice(null);
                    setCancelledLink(ended?.status === 'cancelled');
                  }}
                  renderStart={({ begin, starting, problem }) => (
                    <div className="space-y-2">
                      <Button
                        size="sm"
                        variant="outline"
                        disabled={begin === null || starting}
                        onClick={() => begin?.()}
                      >
                        {starting && <Spinner className="size-3.5" />}
                        Show the code
                      </Button>
                      {problem}
                    </div>
                  )}
                />
              )}
              {cancelledLink && (
                <p
                  role="note"
                  className="flex items-start gap-2 rounded-md border border-border bg-background-1 px-3 py-2 text-xs text-foreground"
                >
                  <TriangleAlert className="mt-px size-3.5 shrink-0 text-amber-500" />
                  <span>{cancelledText({ kind: 'own-daemon', daemon: checked.daemon })}</span>
                </p>
              )}
              {account === '' && choice !== LINK_NEW && (
                <p className="text-xs text-foreground-muted">
                  Pick an account to connect, or link a new phone.
                </p>
              )}
              <p className="text-xs text-foreground-muted">
                Once connected, Switch waits for that phone to confirm the account: the connection
                shows a code to send to Note to Self in Signal, and drops messages until it arrives.
              </p>
            </>
          )}
        </GuideStep>
      </ol>
    </section>
  );
}
