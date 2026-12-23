import { Button } from '@switch-console/chat-ui/primitives/button';
import {
  DialogContentArea,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@switch-console/chat-ui/primitives/dialog';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import {
  Check,
  CircleCheck,
  ExternalLink,
  GitBranch,
  GitPullRequest,
  ShieldCheck,
} from 'lucide-react';
import { type ReactNode, useCallback, useEffect, useState } from 'react';
import {
  type ConnectWay,
  type ConnectWayName,
  firstWay,
  SIGN_IN_HINT_AFTER_MS,
} from '@renderer/features/connectors/connect-flow';
import { ConnectWayList } from '@renderer/features/connectors/connect-way-list';
import { LinkedText } from '@renderer/features/connectors/linked-text';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { useCloseGuard } from '@renderer/lib/modal/use-close-guard';
import { openExternalUrl } from '@renderer/lib/open-external';
import { cn } from '@renderer/utils/utils';
import type { GitHubConnection } from '@shared/core/switch-servers/github-connection';

/** Where a person's fine-grained tokens are listed, and one is deleted. */
const GITHUB_TOKENS_PAGE = 'https://github.com/settings/personal-access-tokens';

const SSO_HIDDEN =
  'An organization’s single sign-on hides its installation of the app from this GitHub connection. Disconnect and connect GitHub again, and authorize the organization when GitHub asks.';
const NO_NEW_ACCESS =
  'No new repository access appeared. If you installed the app on an organization, an owner may still need to approve it, or its single sign-on may hide it from this connection: disconnect and connect GitHub again, authorizing the organization when GitHub asks.';

const SIGN_IN_HINT =
  'If GitHub showed an error, cancel, and ask the person who set up the GitHub App for Switch to check its Callback URL.';

/**
 * GitHub's two ways in, where the server takes a token in place of the App:
 * the App shown but not offered where `appUnavailable` says why it can't be
 * used here, and the token then the way in.
 */
function githubWays(appUnavailable: string | null): ConnectWay[] {
  return [
    {
      way: 'sign_in',
      title: 'Switch GitHub App',
      line: 'Agents act as the Switch app, on repos you pick. Switch can revoke access.',
      lasts: null,
      bestFor: null,
      recommended: appUnavailable === null,
      unavailable: appUnavailable,
    },
    {
      way: 'token',
      title: 'Personal access token',
      line: 'Agents act as you, on every repo the token reaches. Only GitHub can revoke it. Nothing to install.',
      lasts: null,
      bestFor: null,
      recommended: false,
      unavailable: null,
    },
  ];
}

/** Whether an organization's single sign-on hides installations from this connection. */
function ssoHidden(connection: GitHubConnection | null): boolean {
  return (
    connection?.status === 'connected' && (connection.sso_hidden_organizations?.length ?? 0) > 0
  );
}

export function ManagedGitHubStep({
  serverId,
  onBack,
  onSkip,
  onContinue,
  onConnected,
  onDone,
  onUseToken,
  appUnavailable,
}: {
  serverId: string;
  onBack: () => void;
  /** Offers Set up later. */
  onSkip?: () => void;
  /** Offers Continue to agent once repositories are accessible. */
  onContinue?: () => void;
  /** Runs as the sign-in connects, with the warning Switch gave. */
  onConnected?: (warning: string | null) => void;
  /**
   * Offers Done once connected, in place of Back and Disconnect, and Cancel
   * before: for a page that has those of its own, as a connector's does.
   */
  onDone?: () => void;
  /** Offers connecting with a personal access token in place of the App, where the server takes one. */
  onUseToken?: () => void;
  /** Why the App can't be used on this server, where a token connects GitHub instead; else null. */
  appUnavailable: string | null;
}) {
  const [connection, setConnection] = useState<GitHubConnection | null>(null);
  const [flowId, setFlowId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [warning, setWarning] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [watching, setWatching] = useState<{ baseline: string; expiresAt: number } | null>(null);
  // The sign-in's last status, and the sign-in whose browser has been away
  // long enough for the hint.
  const [flowStatus, setFlowStatus] = useState<string | null>(null);
  const [slowFlowId, setSlowFlowId] = useState<string | null>(null);
  const ways = githubWays(appUnavailable);
  const [way, setWay] = useState<ConnectWayName>(firstWay(ways, 'sign_in'));
  useCloseGuard(busy || flowId !== null);
  const load = useCallback(async () => {
    setBusy(true);
    setError(null);
    try {
      setConnection(await rpc.switchServers.getGitHubConnection(serverId));
    } catch (cause) {
      setError(failureText(cause, 'Could not load GitHub access.'));
    } finally {
      setBusy(false);
    }
  }, [serverId]);
  useEffect(() => {
    void load();
  }, [load]);
  // Its own effect, so that a new render of the page does not restart it.
  useEffect(() => {
    if (!flowId) return;
    setFlowStatus(null);
    const slow = setTimeout(() => setSlowFlowId(flowId), SIGN_IN_HINT_AFTER_MS);
    return () => clearTimeout(slow);
  }, [flowId]);
  // The sign-in is over once the server has kept the connection, or failed it.
  useEffect(() => {
    if (!flowId) return;
    let alive = true;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const result = await rpc.switchServers.getGitHubFlow(serverId, flowId);
        if (!alive) return;
        setFlowStatus(result.status);
        if (result.status === 'failed')
          setError(result.error ?? 'GitHub authorization failed. Cancel and try again.');
        else if (result.status === 'connected') {
          setFlowId(null);
          setWarning(result.warning);
          await load();
          onConnected?.(result.warning);
        } else timer = setTimeout(() => void poll(), 2000);
      } catch (cause) {
        if (alive) {
          setFlowId(null);
          setError(failureText(cause, 'Could not check GitHub authorization.'));
        }
      }
    };
    void poll();
    return () => {
      alive = false;
      clearTimeout(timer);
    };
  }, [serverId, flowId, load, onConnected]);
  useEffect(() => {
    if (!watching) return;
    let alive = true;
    let checking = false;
    let timer: ReturnType<typeof setTimeout>;
    const check = async () => {
      if (checking || !alive) return;
      clearTimeout(timer);
      if (Date.now() >= watching.expiresAt) {
        setWatching(null);
        setError(NO_NEW_ACCESS);
        return;
      }
      checking = true;
      try {
        const result = await rpc.switchServers.getGitHubConnection(serverId);
        if (!alive) return;
        setConnection(result);
        if (JSON.stringify(result) !== watching.baseline || ssoHidden(result)) setWatching(null);
        else timer = setTimeout(() => void check(), 5000);
      } catch (cause) {
        if (alive) {
          setWatching(null);
          setError(
            failureText(
              cause,
              'Could not check repository access. Choose repositories to try again.'
            )
          );
        }
      } finally {
        checking = false;
      }
    };
    const onFocus = () => void check();
    window.addEventListener('focus', onFocus);
    void check();
    return () => {
      alive = false;
      clearTimeout(timer);
      window.removeEventListener('focus', onFocus);
    };
  }, [serverId, watching]);
  const act = async (action: () => Promise<void>) => {
    setWatching(null);
    setBusy(true);
    setError(null);
    try {
      await action();
    } catch (cause) {
      setError(failureText(cause, 'Could not update GitHub connection.'));
    } finally {
      setBusy(false);
    }
  };
  const connected = connection?.status === 'connected';
  const withToken = connection?.status === 'connected' && connection.method === 'token';
  return (
    <>
      <DialogHeader showCloseButton={!flowId}>
        <DialogTitle>{connected && !flowId ? 'GitHub connected' : 'Connect GitHub'}</DialogTitle>
      </DialogHeader>
      <DialogContentArea className="space-y-5 pt-0">
        {flowId ? (
          <>
            <p className="flex items-center gap-2 text-sm">
              <Spinner /> Complete authorization in your browser, then return here.
            </p>
            {slowFlowId === flowId && (flowStatus === null || flowStatus === 'pending') && (
              <p className="text-sm text-foreground-muted">{SIGN_IN_HINT}</p>
            )}
          </>
        ) : withToken ? (
          <>
            <p className="flex items-center gap-2 text-sm">
              <CircleCheck className="size-5 text-foreground-success" />
              Connected with a personal access token as <strong>{connection.login}</strong>
            </p>
            <p className="text-sm text-foreground-muted">
              Agents you turn GitHub on for act as you, in every repository the token reaches.
              GitHub ends the token on the date you set; paste a new one then.
            </p>
            <p className="text-xs text-foreground-muted">
              Disconnecting removes the token from Switch. Only GitHub can revoke it:{' '}
              <button
                type="button"
                className="underline underline-offset-2 hover:text-foreground"
                onClick={() => void openExternalUrl(GITHUB_TOKENS_PAGE, 'Could not open GitHub')}
              >
                delete it in GitHub
              </button>{' '}
              to stop it working.
            </p>
          </>
        ) : connected ? (
          <GitHubSetupSteps
            connection={connection}
            busy={busy}
            watching={watching !== null}
            onInstall={() =>
              void act(async () => {
                await rpc.switchServers.openGitHubInstallation(serverId);
                setWatching({
                  baseline: JSON.stringify(connection),
                  expiresAt: Date.now() + 600_000,
                });
              })
            }
            ssoHidden={ssoHidden(connection) ? SSO_HIDDEN : null}
            next={onContinue ? 'Continue to agent.' : 'Click Done, then add agents.'}
          />
        ) : onUseToken ? (
          <>
            <p className="text-sm text-foreground-muted">How should your agents reach GitHub?</p>
            <ConnectWayList service="GitHub" ways={ways} picked={way} busy={busy} onPick={setWay} />
          </>
        ) : (
          <>
            <p className="text-sm text-foreground-muted">
              Give your cloud agents access to the repositories you choose.
            </p>
            <div className="space-y-4 rounded-lg border p-4">
              <div className="flex gap-3">
                <GitBranch className="mt-0.5 size-4 shrink-0 text-foreground-muted" />
                <div className="space-y-1">
                  <h3 className="text-sm font-medium">Choose your repositories</h3>
                  <p className="text-xs text-foreground-muted">
                    Authorize your GitHub account, then install the Switch GitHub App on the
                    repositories you choose.
                  </p>
                </div>
              </div>
              <div className="flex gap-3">
                <GitPullRequest className="mt-0.5 size-4 shrink-0 text-foreground-muted" />
                <div className="space-y-1">
                  <h3 className="text-sm font-medium">Let agents work on your code</h3>
                  <p className="text-xs text-foreground-muted">
                    Repository contents, pull request and issue access let agents clone code, push
                    branches, open pull requests, and work on issues. Review the permissions on
                    GitHub before approving.
                  </p>
                </div>
              </div>
              <div className="flex gap-3">
                <ShieldCheck className="mt-0.5 size-4 shrink-0 text-foreground-muted" />
                <div className="space-y-1">
                  <h3 className="text-sm font-medium">Stay in control</h3>
                  <p className="text-xs text-foreground-muted">
                    No personal token to copy. Change repository access or uninstall the app from
                    GitHub at any time.
                  </p>
                </div>
              </div>
            </div>
          </>
        )}
        <p
          role="status"
          aria-hidden={!busy}
          className={cn('flex items-center gap-2 text-sm', !busy && 'invisible')}
        >
          <Spinner /> Checking GitHub…
        </p>
        {warning && (
          <p role="status" className="rounded-md border p-3 text-sm text-foreground-muted">
            <LinkedText text={warning} />
          </p>
        )}
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
        {!connection && !busy && (
          <Button variant="outline" onClick={() => void load()}>
            Retry
          </Button>
        )}
      </DialogContentArea>
      <DialogFooter>
        {flowId ? (
          <Button
            variant="outline"
            disabled={busy}
            onClick={() =>
              void act(async () => {
                await rpc.switchServers.cancelGitHubConnection(serverId, flowId);
                setFlowId(null);
              })
            }
          >
            Cancel
          </Button>
        ) : onDone && connected && !error ? (
          <Button onClick={onDone} disabled={busy}>
            Done
          </Button>
        ) : (
          <>
            <Button variant="outline" onClick={onBack} disabled={busy}>
              {onDone ? 'Cancel' : 'Back'}
            </Button>
            {connected && !onDone && (
              <Button
                variant="ghost"
                disabled={busy}
                onClick={() =>
                  void act(async () => {
                    const result = await rpc.switchServers.disconnectGitHub(serverId);
                    setWarning(result.warning ?? null);
                    await load();
                  })
                }
              >
                Disconnect
              </Button>
            )}
            {onSkip && (
              <Button variant="ghost" onClick={onSkip} disabled={busy}>
                Set up later
              </Button>
            )}
            {onContinue && connected && !error && (
              <Button
                onClick={onContinue}
                disabled={
                  busy ||
                  // A token reaches what it does, with no installations; a
                  // sign-in needs a repository chosen first.
                  (!withToken &&
                    !connection.installations.some(
                      (installation) => installation.repositories.length > 0
                    ))
                }
              >
                Continue to agent
              </Button>
            )}
            {(!connected || error) && onUseToken && way === 'token' && (
              <Button disabled={busy} onClick={onUseToken}>
                Continue
              </Button>
            )}
            {(!connected || error) && !(onUseToken && way === 'token') && (
              <Button
                disabled={busy || appUnavailable !== null}
                onClick={() =>
                  void act(async () => {
                    setFlowId(await rpc.switchServers.startGitHubConnection(serverId));
                  })
                }
              >
                Connect GitHub <ExternalLink className="size-4" />
              </Button>
            )}
          </>
        )}
      </DialogFooter>
    </>
  );
}

type StepState = 'done' | 'current' | 'upcoming';

function SetupStep({
  n,
  state,
  title,
  children,
}: {
  n: number;
  state: StepState;
  title: string;
  children: ReactNode;
}) {
  return (
    <li
      aria-current={state === 'current' ? 'step' : undefined}
      className={cn(
        'flex gap-3 rounded-lg border p-3',
        state === 'current' ? 'border-foreground' : 'border-border'
      )}
    >
      <span
        aria-hidden
        className={cn(
          'flex size-6 shrink-0 items-center justify-center rounded-full text-xs font-semibold',
          state === 'done' && 'bg-background-success text-foreground-success',
          state === 'current' && 'bg-background-neutral text-foreground-neutral',
          state === 'upcoming' && 'border text-foreground-muted'
        )}
      >
        {state === 'done' ? <Check className="size-3.5" /> : n}
      </span>
      <div className="flex min-w-0 flex-1 flex-col gap-2">
        <h3 className="text-sm font-medium">
          {n}. {title}
          {state === 'done' && <span className="sr-only"> (done)</span>}
        </h3>
        {children}
      </div>
    </li>
  );
}

/**
 * GitHub's setup once signed in through the App: install it where the
 * repositories are, then choose agents. Each step is ticked from what GitHub
 * reports, never from what the person says they did.
 */
function GitHubSetupSteps({
  connection,
  busy,
  watching,
  onInstall,
  ssoHidden,
  next,
}: {
  connection: Extract<GitHubConnection, { status: 'connected' }>;
  busy: boolean;
  watching: boolean;
  onInstall: () => void;
  ssoHidden: string | null;
  next: string;
}) {
  const repositories = connection.installations.reduce(
    (sum, installation) => sum + installation.repositories.length,
    0
  );
  const installed = repositories > 0;
  return (
    <section aria-label="Set up GitHub" className="space-y-2">
      <ol className="space-y-2">
        <SetupStep n={1} state="done" title="Sign in with GitHub">
          <p className="text-xs text-foreground-muted">{connection.login}</p>
        </SetupStep>
        <SetupStep n={2} state={installed ? 'done' : 'current'} title="Install on GitHub">
          <p className="text-xs text-foreground-muted">
            {installed
              ? repositories === 1
                ? '1 repository'
                : `${repositories} repositories`
              : 'Pick an account and repositories.'}
          </p>
          <div>
            <Button
              variant={installed ? 'outline' : 'default'}
              size={installed ? 'sm' : 'default'}
              disabled={busy}
              onClick={onInstall}
            >
              {installed ? 'Change repositories' : 'Install on GitHub'}{' '}
              <ExternalLink className="size-4" />
            </Button>
          </div>
          {watching && (
            <p role="status" className="flex items-center gap-2 text-xs text-foreground-muted">
              <Spinner /> Waiting for GitHub… An org owner may need to approve.
            </p>
          )}
          {ssoHidden && (
            <p role="alert" className="text-xs text-foreground-warning">
              {ssoHidden}
            </p>
          )}
        </SetupStep>
        <SetupStep n={3} state={installed ? 'current' : 'upcoming'} title="Choose agents">
          <p className="text-xs text-foreground-muted">
            {installed ? next : 'Available once repositories appear.'}
          </p>
        </SetupStep>
      </ol>
    </section>
  );
}
