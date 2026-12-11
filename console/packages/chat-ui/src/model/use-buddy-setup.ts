import { useCallback, useEffect, useRef, useState } from 'react';
import type { BuddyLogin } from '../components/buddy-login-form';
import type { OperationOutcome } from '../components/give-machine-login';
import type {
  BrowserSignInHost,
  BrowserSignInState,
  MachineLoginInput,
} from '../contracts/machine-logins';
import {
  type BuddySetupStage,
  LONG_SETUP_MS,
  noLongerSignedIn,
  READY_SHOWN_MS,
} from './buddy-setup';

/** How often a login being taken up, or a browser sign-in, is read again. */
const POLL_MS = 1500;

/** Where the machine buddy is set up on stands, as the app last read it. */
export type BuddySetupDevice = {
  /** It runs and can be given a login. */
  up: boolean;
  /** It reports the provider installed and signed in. */
  providerReady: boolean;
  /** Why it says a login given to it does not sign it in; null while it has not said. */
  loginProblem: string | null;
};

/** How the app gives the machine a login, follows it, and makes buddy there. */
export type BuddySetupHost = {
  /** Seals and sends the login; answers the operation the machine takes it up with. */
  give: (login: MachineLoginInput) => Promise<string>;
  outcome: (operationId: string) => Promise<OperationOutcome>;
  browser: BrowserSignInHost;
  /** Makes switch-buddy on the machine with the provider, or answers the one the person has. */
  create: () => Promise<{ agentId: string; name: string }>;
  /** Reads the machine again now. */
  refresh: () => void;
  failureText: (error: unknown, fallback: string) => string;
};

/** Something that happened while setting up, for the app to count. */
export type BuddySetupStep =
  | 'device_ready'
  | 'login_given'
  | 'login_failed'
  | 'long_setup'
  | 'created'
  | 'create_failed';

function pause(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/**
 * Switch sets switch-buddy up while the person waits, as the web dashboard's
 * Get started does: the machine comes up, takes the login held for it (or
 * runs the browser sign-in picked, or keeps the sign-in it has, for a null
 * `login`), and buddy is made there. A login the machine turns down goes back
 * (`onRefused`) with its reason. Once made, buddy says so for a moment
 * (`shown`, which `onCreated` waits on) before its chat opens.
 */
export function useBuddySetup({
  device,
  host,
  login,
  providerName,
  deviceName,
  onRefused,
  onCreated,
  onStep,
}: {
  device: BuddySetupDevice;
  host: BuddySetupHost;
  login: BuddyLogin | null;
  providerName: string;
  deviceName: string;
  onRefused: (reason: string) => void;
  onCreated: (agent: { agentId: string; name: string }, shown: Promise<void>) => void;
  onStep: (step: BuddySetupStep) => void;
}): {
  stage: BuddySetupStage;
  /** The browser sign-in running on the machine, and where it stands; null when none is. */
  signIn: { id: string; state: BrowserSignInState } | null;
  creating: boolean;
  done: boolean;
  long: boolean;
  /** Why buddy could not be made; Try again (`tryAgain`) makes it once more. */
  error: string | null;
  tryAgain: () => void;
} {
  const { up, providerReady, loginProblem } = device;
  // The latest of each, for the effects below to call without starting over when they change.
  const hostRef = useRef(host);
  hostRef.current = host;
  const refusedRef = useRef(onRefused);
  refusedRef.current = onRefused;
  const createdRef = useRef(onCreated);
  createdRef.current = onCreated;
  const stepRef = useRef(onStep);
  stepRef.current = onStep;
  const refuse = useCallback((reason: string) => refusedRef.current(reason), []);
  const step = useCallback((what: BuddySetupStep) => stepRef.current(what), []);

  const [operation, setOperation] = useState<string | null>(null);
  const [signInId, setSignInId] = useState<string | null>(null);
  const [signInState, setSignInState] = useState<BrowserSignInState>({ state: 'starting' });
  const [given, setGiven] = useState(false);
  const [creating, setCreating] = useState(false);
  const [done, setDone] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [long, setLong] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const giving = useRef(false);
  const created = useRef(false);
  const reported = useRef({ ready: false, long: false, given: false });

  useEffect(() => {
    const timer = setTimeout(() => setLong(true), LONG_SETUP_MS);
    return () => clearTimeout(timer);
  }, []);
  useEffect(() => {
    if (!long || reported.current.long) return;
    reported.current.long = true;
    step('long_setup');
  }, [long, step]);
  useEffect(() => {
    if (!up || reported.current.ready) return;
    reported.current.ready = true;
    step('device_ready');
  }, [up, step]);

  // Once it runs, it is given the login held for it.
  useEffect(() => {
    if (!up || providerReady || given || giving.current) return;
    const { browser, give, failureText } = hostRef.current;
    if (login === null) {
      step('login_failed');
      refuse(noLongerSignedIn(providerName, deviceName));
      return;
    }
    giving.current = true;
    const started =
      login === 'browser'
        ? browser.start().then((id) => setSignInId(id))
        : give(login).then((id) => setOperation(id));
    started
      .then(() => setGiven(true))
      .catch((caught: unknown) => {
        step('login_failed');
        refuse(
          failureText(
            caught,
            login === 'browser'
              ? `${providerName} could not be signed in on ${deviceName}.`
              : `${providerName} could not be given to ${deviceName}.`
          )
        );
      })
      .finally(() => {
        giving.current = false;
      });
  }, [up, providerReady, given, login, providerName, deviceName, refuse, step]);

  // How the machine took the login up.
  useEffect(() => {
    if (operation === null) return;
    let stopped = false;
    const timer = setInterval(() => {
      void hostRef.current.outcome(operation).then(
        (outcome) => {
          if (stopped || outcome.state === 'pending') return;
          setOperation(null);
          if (outcome.state === 'failed') {
            step('login_failed');
            refuse(outcome.message);
          } else hostRef.current.refresh();
        },
        // Read again at the next tick; a machine that never answers is said by the long setup line.
        () => {}
      );
    }, POLL_MS);
    return () => {
      stopped = true;
      clearInterval(timer);
    };
  }, [operation, refuse, step]);

  // Where the browser sign-in on the machine stands, until it ends.
  useEffect(() => {
    if (signInId === null) return;
    let stopped = false;
    const timer = setInterval(() => {
      void hostRef.current.browser.read(signInId).then(
        (state) => {
          if (stopped) return;
          setSignInState(state);
          if (state.state === 'failed') {
            setSignInId(null);
            step('login_failed');
            refuse(state.message);
          } else if (state.state === 'succeeded') {
            setSignInId(null);
            hostRef.current.refresh();
          }
        },
        () => {}
      );
    }, POLL_MS);
    return () => {
      stopped = true;
      clearInterval(timer);
    };
  }, [signInId, refuse, step]);

  // A login it took but cannot sign in with.
  const problem = given && operation === null ? loginProblem : null;
  useEffect(() => {
    if (!problem) return;
    step('login_failed');
    refuse(problem);
  }, [problem, refuse, step]);

  useEffect(() => {
    if (!given || !providerReady || reported.current.given) return;
    reported.current.given = true;
    step('login_given');
  }, [given, providerReady, step]);

  // Signed in: switch-buddy is made there, says so, and its chat opens.
  useEffect(() => {
    if (!up || !providerReady || created.current) return;
    created.current = true;
    setCreating(true);
    setError(null);
    hostRef.current
      .create()
      .then((agent) => {
        step('created');
        setDone(true);
        createdRef.current(agent, pause(READY_SHOWN_MS));
      })
      .catch((caught: unknown) => {
        step('create_failed');
        created.current = false;
        setCreating(false);
        setError(hostRef.current.failureText(caught, 'switch-buddy could not be created.'));
      });
    // `attempt` lets Try again run it once more.
  }, [up, providerReady, attempt, step]);

  const tryAgain = useCallback(() => {
    setError(null);
    setAttempt((count) => count + 1);
  }, []);

  return {
    stage: !up ? 0 : !providerReady ? 1 : 2,
    signIn: signInId === null ? null : { id: signInId, state: signInState },
    creating,
    done,
    long,
    error,
    tryAgain,
  };
}
