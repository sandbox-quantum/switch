import { oidcSignInButtons } from '@switch-console/chat-ui/model/sign-in-options';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { Input } from '@switch-console/chat-ui/primitives/input';
import { Label } from '@switch-console/chat-ui/primitives/label';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { TriangleAlert } from 'lucide-react';
import { observer } from 'mobx-react-lite';
import { useEffect, useRef, useState } from 'react';
import { reportOnboardingAction } from '@renderer/features/onboarding/onboarding-telemetry';
import type { SignupMachine, SwitchAuthConfig } from '@shared/core/switch-servers/switch-servers';
import { SignInProviderLogo } from './sign-in-provider-logo';
import { switchServersStore } from './switch-servers-store';
import { warmCloudMachine } from './warm-cloud-machine';

/**
 * Signing in to a Switch server, wherever that is asked for.
 *
 * Two surfaces ask: the wizard that connects to a server for the first time,
 * and the panel on the page of a server whose session has gone. They read the
 * same auth config and call the same methods, so both live here — a login
 * method added to one and not the other would be invisible until someone tried
 * to use it.
 */
export type ServerSignInMode = 'signIn' | 'signUp';

export type SignUpFieldErrors = {
  email?: string;
  password?: string;
  confirmPassword?: string;
};

/** What a successful submit hands on: the new account's machine status after
 * a sign-up, null after a sign-in. */
export type SignedIn = { machine: SignupMachine | null };

/** Why a just-created account's cloud machine is not starting, or null when it
 * is (or when this was a sign-in, which warms it separately). */
export function machineUnavailableReason({ machine }: SignedIn): string | null {
  if (machine?.status !== 'unavailable') return null;
  return machine.reason ?? 'The server did not say why.';
}

export type ServerSignIn = {
  /** Which methods the server offers, or null while that is still unknown. */
  config: SwitchAuthConfig | null;
  /** Whether the last attempt to read sign-in options failed. The page never
   * lets this evict a reachable server (see `isUnreachable` on the store), so
   * this is the only place that failure is visible — `config` may be a stale
   * answer from before the endpoint broke, or null if it never succeeded. */
  configCheckFailed: boolean;
  /** Why that read failed, while `configCheckFailed` holds: for a server that
   * cannot be reached, the address and the reason ("Can't reach host: the
   * address doesn't resolve."). */
  configFailure: string | null;
  /** Whether a sign-in-options read is in flight right now — checked before
   * `configCheckFailed` so a fresh retry after a failure is not reported as
   * still failing while it is still running. */
  configChecking: boolean;
  /** Signing in to an existing account, or creating one. Only `signIn` unless
   * the server allows sign-up. */
  mode: ServerSignInMode;
  setMode: (mode: ServerSignInMode) => void;
  email: string;
  password: string;
  confirmPassword: string;
  setEmail: (value: string) => void;
  setPassword: (value: string) => void;
  setConfirmPassword: (value: string) => void;
  /** Per-field problems found before a sign-up was sent. */
  fieldErrors: SignUpFieldErrors;
  submitting: boolean;
  /** The server's own refusal, kept out of the global banner so it lands
   * beside the form that caused it. */
  error: string | null;
  canSubmitPassword: boolean;
  /** Both resolve true only when the session is live afterwards. */
  signInWithPassword: () => Promise<boolean>;
  /**
   * `provider`: one of the server's sign-in options, or null for its one SSO
   * button. `inApp`: WorkOS AuthKit's page in a window of Console's own, on a
   * server signing in through it (`signsInWithAuthKit`), rather than the
   * system browser.
   */
  signInWithOidc: (provider: string | null, inApp: boolean) => Promise<boolean>;
  /** The sign-in option waiting on the browser or the window, or null; `undefined` for none. */
  oidcWaiting: string | null | undefined;
  /** Whether the sign-in waited on is in Console's AuthKit window. */
  oidcWaitingInApp: boolean;
  /** Gives up the sign-in this form is waiting on in the browser, if it is
   * waiting on one. Leaving the form does it too. */
  cancelOidc: () => void;
  /** The email form's action for the current mode; null when not signed in. */
  submitForm: () => Promise<SignedIn | null>;
  /** Whether the email form's button can be pressed in the current mode. */
  canSubmitForm: boolean;
  submitLabel: string;
};

function validateSignUp(email: string, password: string, confirm: string): SignUpFieldErrors {
  const errors: SignUpFieldErrors = {};
  if (!email.trim()) errors.email = 'Enter your email.';
  if (!password) errors.password = 'Enter a password.';
  if (!confirm) errors.confirmPassword = 'Confirm your password.';
  else if (password && confirm !== password) errors.confirmPassword = 'Passwords do not match.';
  return errors;
}

export function useServerSignIn(serverId: string): ServerSignIn {
  const [mode, setModeState] = useState<ServerSignInMode>('signIn');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [fieldErrors, setFieldErrors] = useState<SignUpFieldErrors>({});
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [oidcWaiting, setOidcWaiting] = useState<string | null | undefined>(undefined);
  const [oidcWaitingInApp, setOidcWaitingInApp] = useState(false);
  // Read when the form goes, where state would be the first render's.
  const waitingOnBrowser = useRef(false);

  useEffect(() => {
    void switchServersStore.ensureAuthConfig(serverId);
  }, [serverId]);

  const cancelOidc = () => {
    if (waitingOnBrowser.current) switchServersStore.cancelOidcLogin(serverId);
  };
  // A form left behind (Back, the dialog closed, another page) gives up its
  // sign-in, which would otherwise finish in the browser with nothing here to
  // move on, and close the listener the browser comes back to.
  useEffect(
    () => () => {
      if (waitingOnBrowser.current) switchServersStore.cancelOidcLogin(serverId);
    },
    [serverId]
  );

  const attempt = async (run: () => Promise<boolean>): Promise<boolean> => {
    setSubmitting(true);
    setError(null);
    try {
      const ok = await run();
      if (!ok) setError(switchServersStore.signInError(serverId) ?? 'Could not sign in.');
      // A returning account's machine; a new one has no workspace to start it
      // in yet, and first run asks once it has.
      if (ok) void warmCloudMachine(serverId);
      return ok;
    } finally {
      setSubmitting(false);
    }
  };

  const signInWithPassword = () =>
    attempt(() => switchServersStore.passwordLogin(serverId, email, password));

  const signUp = async (): Promise<SignupMachine | null> => {
    const errors = validateSignUp(email, password, confirmPassword);
    setFieldErrors(errors);
    setError(null);
    if (Object.keys(errors).length > 0) return null;
    setSubmitting(true);
    try {
      const machine = await switchServersStore.signup({ serverId, email: email.trim(), password });
      if (!machine)
        setError(switchServersStore.signInError(serverId) ?? 'Could not create the account.');
      return machine;
    } finally {
      setSubmitting(false);
    }
  };

  const canSubmitPassword = email.length > 0 && password.length > 0;

  return {
    config: switchServersStore.authConfigFor(serverId),
    configCheckFailed: switchServersStore.authConfigCheckFailed(serverId),
    configFailure: switchServersStore.authConfigFailure(serverId),
    configChecking: switchServersStore.authConfigChecking(serverId),
    mode,
    setMode: (next) => {
      if (next !== mode)
        reportOnboardingAction(next === 'signUp' ? 'sign_up_chosen' : 'sign_in_chosen', serverId);
      setModeState(next);
      setFieldErrors({});
      setError(null);
    },
    email,
    password,
    confirmPassword,
    setEmail,
    setPassword,
    setConfirmPassword,
    fieldErrors,
    submitting,
    error,
    canSubmitPassword,
    signInWithPassword,
    signInWithOidc: async (provider, inApp) => {
      setOidcWaiting(provider);
      setOidcWaitingInApp(inApp);
      waitingOnBrowser.current = true;
      try {
        return await attempt(() => switchServersStore.oidcLogin(serverId, provider, inApp));
      } finally {
        waitingOnBrowser.current = false;
        setOidcWaiting(undefined);
        setOidcWaitingInApp(false);
      }
    },
    oidcWaiting,
    oidcWaitingInApp,
    cancelOidc,
    submitForm: async () => {
      if (mode === 'signUp') {
        const machine = await signUp();
        return machine ? { machine } : null;
      }
      return (await signInWithPassword()) ? { machine: null } : null;
    },
    canSubmitForm: !submitting && (mode === 'signUp' || canSubmitPassword),
    submitLabel:
      mode === 'signUp'
        ? submitting
          ? 'Creating account…'
          : 'Create account'
        : submitting
          ? 'Signing in…'
          : 'Sign in',
  };
}

/**
 * Whether the server signs people in through WorkOS AuthKit's hosted page and
 * can hand a sign-in back to this computer, so Console can show that page in a
 * window of its own. False for a server predating `signInProvider`.
 */
export function signsInWithAuthKit(config: SwitchAuthConfig): boolean {
  return config.signInProvider === 'workos' && config.oidcBrowserHandoff;
}

function FieldError({ id, message }: { id: string; message: string | undefined }) {
  if (!message) return null;
  return (
    <p id={id} className="text-xs text-destructive">
      {message}
    </p>
  );
}

/**
 * The fields themselves: the provider buttons when the server speaks OIDC,
 * and under them, after an "or", email and password when it takes those too. When the server allows sign-up, a link switches the email
 * form to creating an account.
 *
 * `passwordSubmit` is where the caller puts its own submit button. The wizard
 * has a dialog footer to put it in and passes nothing; the server page has no
 * footer, so its button goes under the password field where it belongs.
 */
export const ServerSignInFields = observer(function ServerSignInFields({
  signIn,
  cloud,
  idPrefix,
  serverUrl,
  passwordSubmit,
  onSignedIn,
}: {
  signIn: ServerSignIn;
  /**
   * Whether this is Switch Cloud, where a person new to Switch signs up as
   * well as signs in, in the browser. Its one button then says where it goes
   * rather than naming the identity provider behind it, which means nothing
   * to someone who has never heard of it.
   */
  cloud: boolean;
  /** Distinguishes the label/input pairs when two of these are ever on screen. */
  idPrefix: string;
  /** Shown under the password as the address being signed in to. Omit where
   * the surrounding page already says which server this is. */
  serverUrl?: string;
  passwordSubmit?: React.ReactNode;
  onSignedIn: (signedIn: SignedIn) => void;
}) {
  const { config, mode, fieldErrors } = signIn;
  const signingUp = mode === 'signUp';

  const submitForm = async () => {
    if (!signIn.canSubmitForm) return;
    const signedIn = await signIn.submitForm();
    if (signedIn) onSignedIn(signedIn);
  };

  const submitOidc = async (provider: string | null, inApp: boolean) => {
    if (signIn.submitting) return;
    if (await signIn.signInWithOidc(provider, inApp)) onSignedIn({ machine: null });
  };
  const oidcButtons = oidcSignInButtons(
    config?.oidcLoginOptions ?? [],
    config?.oidcProviderLabel ?? null
  );
  const cloudBrowserButton = cloud && oidcButtons.length === 1 && oidcButtons[0].id === null;

  if (!config) {
    return (
      <p className="text-sm text-foreground-muted">
        {signIn.configCheckFailed && !signIn.configChecking
          ? (signIn.configFailure ?? 'Could not check sign-in options.')
          : 'Checking sign-in options…'}
      </p>
    );
  }

  const showEmailForm = signingUp || config.passwordLoginEnabled;
  const showOidc = !signingUp && config.oidcEnabled;
  // AuthKit's page opens in Console's window, where an email and password, a
  // new account and its emailed code are done; a provider picked there goes
  // on in the browser. The browser stays on offer for the whole sign-in.
  const inApp = signsInWithAuthKit(config);
  const oidcLabel = (label: string) =>
    cloudBrowserButton
      ? inApp
        ? 'Continue'
        : 'Continue in your browser'
      : `Continue with ${label}`;

  return (
    <div className="flex flex-col gap-4">
      {signIn.configCheckFailed && (
        <p className="flex items-center gap-1 text-xs text-amber-600 dark:text-amber-500">
          <TriangleAlert className="size-3 shrink-0" />
          Could not check for updated sign-in options — showing what was last known.
        </p>
      )}

      {showOidc && (
        <div className="flex flex-col gap-3">
          {oidcButtons.map((option) => (
            <Button
              key={option.id ?? 'sso'}
              variant="outline"
              className="w-full justify-center gap-2"
              disabled={signIn.submitting}
              onClick={() => void submitOidc(option.id, inApp)}
            >
              {signIn.oidcWaiting === option.id ? (
                <Spinner className="size-4" />
              ) : (
                <SignInProviderLogo id={option.id} label={option.label} />
              )}
              {oidcLabel(option.label)}
            </Button>
          ))}
          {cloudBrowserButton && signIn.oidcWaiting === undefined && (
            <p className="text-xs text-foreground-muted">
              New to Switch Cloud? You create your account there too.
            </p>
          )}
          {inApp && signIn.oidcWaiting === undefined && (
            <button
              type="button"
              className="self-start bg-transparent p-0 text-xs font-medium text-foreground underline-offset-2 hover:bg-transparent hover:underline"
              disabled={signIn.submitting}
              onClick={() => void submitOidc(null, false)}
            >
              Sign in with your browser instead
            </button>
          )}
          {signIn.oidcWaiting !== undefined && config.oidcBrowserHandoff && (
            <p className="flex items-center justify-between gap-3 text-xs text-foreground-muted">
              <span>
                {signIn.oidcWaitingInApp
                  ? 'Finish signing in in the window that opened. Choosing Google, GitHub, Microsoft or your company’s sign-in there goes on in your browser. This page moves on once you’re done.'
                  : "Finish signing in in your browser. This page moves on once you're done."}
              </span>
              <button
                type="button"
                className="bg-transparent p-0 font-medium text-foreground underline-offset-2 hover:bg-transparent hover:underline"
                onClick={signIn.cancelOidc}
              >
                Cancel
              </button>
            </p>
          )}
          {showEmailForm && (
            <div className="flex items-center gap-3">
              <span className="h-px flex-1 bg-border" />
              <span className="text-xs text-foreground-muted">or</span>
              <span className="h-px flex-1 bg-border" />
            </div>
          )}
        </div>
      )}

      {showEmailForm && (
        <div className="flex flex-col gap-3">
          <div className="space-y-1.5">
            <Label htmlFor={`${idPrefix}-email`}>Email</Label>
            <Input
              id={`${idPrefix}-email`}
              type="email"
              autoComplete="username"
              placeholder="you@company.com"
              value={signIn.email}
              aria-invalid={signingUp && fieldErrors.email ? true : undefined}
              aria-describedby={
                signingUp && fieldErrors.email ? `${idPrefix}-email-error` : undefined
              }
              onChange={(e) => signIn.setEmail(e.target.value)}
            />
            {signingUp && <FieldError id={`${idPrefix}-email-error`} message={fieldErrors.email} />}
          </div>
          <div className="space-y-1.5">
            <Label htmlFor={`${idPrefix}-password`}>Password</Label>
            <Input
              id={`${idPrefix}-password`}
              type="password"
              autoComplete={signingUp ? 'new-password' : 'current-password'}
              value={signIn.password}
              aria-invalid={signingUp && fieldErrors.password ? true : undefined}
              aria-describedby={
                signingUp && fieldErrors.password ? `${idPrefix}-password-error` : undefined
              }
              onChange={(e) => signIn.setPassword(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && !signingUp) void submitForm();
              }}
            />
            {signingUp && (
              <FieldError id={`${idPrefix}-password-error`} message={fieldErrors.password} />
            )}
            {serverUrl && !signingUp && (
              <p className="truncate text-xs text-foreground-muted">Signing in to {serverUrl}</p>
            )}
          </div>
          {signingUp && (
            <div className="space-y-1.5">
              <Label htmlFor={`${idPrefix}-confirm-password`}>Confirm password</Label>
              <Input
                id={`${idPrefix}-confirm-password`}
                type="password"
                autoComplete="new-password"
                value={signIn.confirmPassword}
                aria-invalid={fieldErrors.confirmPassword ? true : undefined}
                aria-describedby={
                  fieldErrors.confirmPassword ? `${idPrefix}-confirm-password-error` : undefined
                }
                onChange={(e) => signIn.setConfirmPassword(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') void submitForm();
                }}
              />
              <FieldError
                id={`${idPrefix}-confirm-password-error`}
                message={fieldErrors.confirmPassword}
              />
              {serverUrl && (
                <p className="truncate text-xs text-foreground-muted">
                  Creating an account on {serverUrl}
                </p>
              )}
            </div>
          )}
          {passwordSubmit}
        </div>
      )}

      {config.signupEnabled && (
        <p className="text-xs text-foreground-muted">
          {signingUp ? 'Already have an account?' : 'New to Switch?'}{' '}
          <button
            type="button"
            className="bg-transparent p-0 font-medium text-foreground underline-offset-2 hover:bg-transparent hover:underline"
            disabled={signIn.submitting}
            onClick={() => signIn.setMode(signingUp ? 'signIn' : 'signUp')}
          >
            {signingUp ? 'Sign in' : 'Create account'}
          </button>
        </p>
      )}

      {!config.passwordLoginEnabled && !config.oidcEnabled && !config.signupEnabled && (
        <p className="text-sm text-destructive">This server has no enabled sign-in methods.</p>
      )}

      {signIn.error && (
        <p role="alert" className="text-xs text-destructive">
          {signIn.error}
        </p>
      )}
    </div>
  );
});
