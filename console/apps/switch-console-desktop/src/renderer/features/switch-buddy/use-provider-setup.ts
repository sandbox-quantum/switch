import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { useFeatureFlags } from '@renderer/lib/hooks/useFeatureFlags';
import { events, rpc } from '@renderer/lib/ipc';
import { log } from '@renderer/utils/logger';
import type { MachineProvider } from '@shared/core/managed-agents/managed-agents';
import { offeredAgentProviders } from '@shared/core/providers/agent-provider-registry';
import { providerLoginExitChannel, providerLoginLineChannel } from '@shared/events/appEvents';
import { type BuddyProvider, buddyProviders } from './buddy-providers';
import { reportBuddyStep } from './buddy-telemetry';
import { useHeldFor } from './cloud-buddy-start';
import { installFailure } from './install-failure';
import { useStartBuddy } from './use-start-buddy';
import { PROVIDER_CHECK_PATIENCE_MS, type ThisComputer } from './use-this-computer';

/** How many lines of a sign-in command's output are kept on screen. */
const KEPT_LINES = 40;

/** The least time between re-checks run because the window was focused. */
const FOCUS_RECHECK_INTERVAL_MS = 15_000;

export type Login = {
  attemptId: string;
  providerId: string;
  lines: string[];
  /** Null while it runs; then how it ended. */
  ended: { ok: boolean; error: string | null } | null;
};

/** What the card is busy with, which disables the rest. */
export type SetupBusy = 'install' | 'check' | 'create' | null;

/**
 * Getting a provider ready on this computer and starting switch-buddy with
 * it: everything the provider card does, without drawing it.
 *
 * What a provider needs is read from where it stands on this computer
 * (`known`): as its agent controller reports it to Switch, which is what
 * Switch checks before creating an agent, or as Console's own check found it
 * before the controller runs. Installing a CLI or signing it in is followed
 * by checking again straight away, so the card moves on as soon as it is
 * true. A check that has not come back after a while is said, with a way to
 * check again (`outOfPatience`).
 *
 * Starting switch-buddy here makes this computer run agents for the
 * workspace if it does not yet (`turnOn`): choosing to run buddy here is the
 * person's say-so.
 *
 * `startWith` is a provider the person already chose to start with, as from
 * Home's "Start switch-buddy with …": it is picked, checked again, and
 * started once if that check finds it ready here. One that turns out not to
 * be ready is left picked, so the card says what it needs, and nothing
 * starts.
 */
export function useProviderSetup({
  serverId,
  workspaceId,
  onCreated,
  handOff,
  computer,
  known,
  recheck,
  turnOn,
  startWith,
}: {
  serverId: string;
  workspaceId: string;
  onCreated: (agent: { agentId: string; name: string }) => void;
  /** Takes the provider to the page that sets buddy up instead of creating buddy here; null to create it here. */
  handOff: ((providerId: string) => void) | null;
  computer: ThisComputer;
  /** Where each provider stands on this computer (`useThisComputer`'s `providers`). */
  known: MachineProvider[] | null;
  /** Has this computer check its providers again; a line when nothing new was found. */
  recheck: () => Promise<string | null>;
  /** Makes this computer run agents for the workspace. */
  turnOn: () => Promise<void>;
  /** The provider to start with as soon as it is ready; null to wait for the person. */
  startWith: string | null;
}) {
  const flags = useFeatureFlags(serverId);
  const providers = useMemo(
    () => buddyProviders(offeredAgentProviders(flags), known ? { providers: known } : null),
    [known, flags]
  );
  const [picked, setPicked] = useState<string | null>(startWith);
  const selected =
    providers.find((p) => p.id === picked) ??
    providers.find((p) => p.state === 'ready') ??
    providers.find((p) => p.state === 'sign-in') ??
    null;

  const [working, setWorking] = useState<'install' | 'check' | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const started = useStartBuddy({ serverId, workspaceId, computer, onCreated });
  const busy = working ?? (started.starting !== null ? 'create' : null);
  // One error at a time, as each action clears what the last one said.
  const error = actionError ?? started.error;
  const { clearError } = started;
  const setError = useCallback(
    (message: string | null) => {
      setActionError(message);
      clearError();
    },
    [clearError]
  );

  const [login, setLogin] = useState<Login | null>(null);
  /**
   * The sign-in attempt under way, read where an event has to know whether it
   * is this one's. Not from inside a state updater: React runs those when it
   * renders, which is after the handler has already decided.
   */
  const attempt = useRef<string | null>(null);
  /** The provider that attempt signs in to, for reporting how it ended. */
  const attemptProvider = useRef<string | null>(null);
  /** The provider whose install last failed, so its card offers a way on. */
  const [installFailed, setInstallFailed] = useState<string | null>(null);
  /** What the last Check again found, when it found nothing new: said, not left blank. */
  const [checked, setChecked] = useState<string | null>(null);

  // Bumped by each Check again, which waits afresh for what it checks.
  const [checkRound, setCheckRound] = useState(0);
  const stillChecking = providers.filter((provider) => provider.state === 'checking');
  const outOfPatience = useHeldFor(
    stillChecking.length > 0 && working !== 'check',
    PROVIDER_CHECK_PATIENCE_MS,
    checkRound
  );

  const checkAgain = useCallback(async () => {
    reportBuddyStep('check_again', null, serverId);
    setCheckRound((round) => round + 1);
    setWorking('check');
    setError(null);
    setChecked(null);
    try {
      const nothingNew = await recheck();
      reportBuddyStep(
        nothingNew === null ? 'check_again_found' : 'check_again_none',
        null,
        serverId
      );
      setChecked(nothingNew);
    } catch (cause) {
      reportBuddyStep('check_again_failed', null, serverId);
      setError(failureText(cause, 'Could not check this computer again.'));
    } finally {
      setWorking(null);
    }
  }, [recheck, setError, serverId]);

  // Someone who installed a CLI in a terminal comes back to this window: the
  // controller looks again then, so the card does not keep saying it is
  // missing. Not Console's own check, which would check again every provider
  // already found.
  // When it last did, kept across re-renders: `recheck` changes identity as
  // its query refetches, which re-subscribes this effect.
  const lastFocusRecheck = useRef(0);
  const controllerReports = computer.kind === 'ready';
  useEffect(() => {
    if (working !== null || !controllerReports) return;
    const onFocus = () => {
      if (Date.now() - lastFocusRecheck.current < FOCUS_RECHECK_INTERVAL_MS) return;
      lastFocusRecheck.current = Date.now();
      recheck().catch((cause: unknown) =>
        log.warn('switch-buddy: re-checking providers on focus failed', { error: String(cause) })
      );
    };
    window.addEventListener('focus', onFocus);
    return () => window.removeEventListener('focus', onFocus);
  }, [recheck, working, controllerReports]);

  useEffect(() => {
    const offLine = events.on(providerLoginLineChannel, ({ attemptId, line }) =>
      setLogin((current) =>
        current?.attemptId === attemptId
          ? { ...current, lines: [...current.lines, line].slice(-KEPT_LINES) }
          : current
      )
    );
    const offExit = events.on(providerLoginExitChannel, ({ attemptId, exitCode, error: why }) => {
      if (attempt.current !== attemptId) return;
      attempt.current = null;
      reportBuddyStep(
        exitCode === 0 && why === null ? 'sign_in_succeeded' : 'sign_in_failed',
        attemptProvider.current,
        serverId
      );
      setLogin((current) =>
        current?.attemptId === attemptId
          ? { ...current, ended: { ok: exitCode === 0 && why === null, error: why } }
          : current
      );
      void checkAgain();
    });
    return () => {
      offLine();
      offExit();
    };
  }, [checkAgain, serverId]);

  useEffect(() => () => void rpc.providers.cancelLogin(), []);

  const signIn = async (provider: BuddyProvider) => {
    reportBuddyStep('sign_in', provider.id, serverId);
    setError(null);
    try {
      const { attemptId } = await rpc.providers.startLogin(provider.id);
      attempt.current = attemptId;
      attemptProvider.current = provider.id;
      setLogin({ attemptId, providerId: provider.id, lines: [], ended: null });
    } catch (cause) {
      reportBuddyStep('sign_in_failed', provider.id, serverId);
      setError(failureText(cause, `Could not start signing in to ${provider.name}.`));
    }
  };

  const install = async (provider: BuddyProvider) => {
    reportBuddyStep('install', provider.id, serverId);
    setWorking('install');
    setError(null);
    setInstallFailed(null);
    try {
      const result = await rpc.providers.install(provider.id);
      if (!result.success) {
        setError(installFailure(provider.name, result.error));
        setInstallFailed(provider.id);
      }
      await recheck();
    } catch (cause) {
      setError(failureText(cause, `Could not install ${provider.name}.`));
      setInstallFailed(provider.id);
    } finally {
      setWorking(null);
    }
  };

  const start = (provider: BuddyProvider) => {
    setActionError(null);
    if (handOff) {
      handOff(provider.id);
      return;
    }
    started.start(provider.id);
  };

  // A start waits for this computer to run agents, and turns it on if it is
  // off: pressing Start is the person's say-so. Watched rather than checked
  // at the click, as whether this computer runs agents may not be known yet
  // then (the one-click start, as the dialog opens), and a start left waiting
  // on a computer nobody turns on would wait for ever.
  const waitingOnComputer = started.starting !== null && computer.kind === 'off';
  const startingProvider = started.starting;
  useEffect(() => {
    if (!waitingOnComputer) return;
    reportBuddyStep('computer_turned_on', startingProvider, serverId);
    void turnOn();
  }, [waitingOnComputer, startingProvider, serverId, turnOn]);

  const sendSignInCode = async (code: string) => {
    if (!login) return;
    setError(null);
    reportBuddyStep('sign_in_code_sent', login.providerId, serverId);
    try {
      await rpc.providers.loginInput({ attemptId: login.attemptId, line: code });
    } catch (cause) {
      setError(failureText(cause, 'Could not send the code to the sign-in.'));
    }
  };

  const cancelSignIn = () => {
    if (attempt.current !== null)
      reportBuddyStep('sign_in_cancelled', attemptProvider.current, serverId);
    attempt.current = null;
    void rpc.providers.cancelLogin();
    setLogin(null);
    setChecked(null);
  };

  // The provider to start with is checked again first: what the page that
  // offered it saw may be old, and one signed out since must not be started.
  const startWithChecked = useRef(false);
  const [startWithFresh, setStartWithFresh] = useState(false);
  useEffect(() => {
    if (startWith === null || startWithChecked.current) return;
    startWithChecked.current = true;
    setWorking('check');
    recheck()
      .catch((cause: unknown) =>
        log.warn('switch-buddy: checking the provider to start with failed', {
          error: String(cause),
        })
      )
      .finally(() => {
        setWorking(null);
        setStartWithFresh(true);
      });
  }, [startWith, recheck]);

  // Then decided once, on that fresh check: a start that fails is tried again
  // with Start, and one signed in to later in this dialog is started by the
  // person, not by itself.
  const startWithDecided = useRef(false);
  const toStartWith = providers.find((provider) => provider.id === startWith) ?? null;
  useEffect(() => {
    if (!startWithFresh || startWithDecided.current) return;
    if (toStartWith === null || toStartWith.state === 'checking') return;
    startWithDecided.current = true;
    if (toStartWith.state === 'ready' && computer.kind !== 'failed') start(toStartWith);
  });

  return {
    providers,
    selected,
    pick: setPicked,
    busy: busy as SetupBusy,
    error,
    login,
    checked,
    installFailed,
    /** The providers whose check has not come back after a while; empty while there is patience left. */
    overdue: outOfPatience ? stillChecking : [],
    checkAgain,
    signIn,
    cancelSignIn,
    sendSignInCode,
    install,
    start,
  };
}
