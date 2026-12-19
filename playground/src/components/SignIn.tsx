import { ssoReturn, ssoReturnsTo, startSsoHandoff, type SsoHandoff } from "@switch-console/switch-client/client/session-client";
import type { AuthConfig, SessionState } from "@switch-console/switch-client/contracts/session";
import { type FormEvent, useEffect, useRef, useState } from "react";
import { describe, session } from "../switch";

const HANDOFF_KEY = "playground.signIn";

/** Why a single sign-on did not finish, in words, by the code Switch sends back. */
const SSO_ERRORS: Record<string, string> = {
  cancelled: "Single sign-on was cancelled.",
  expired: "Single sign-on took too long. Try again.",
  refused: "Your identity provider refused the sign-in.",
  email_unverified: "Your identity provider hasn't verified your email address.",
  account_conflict: "That email belongs to another Switch account. Sign in the way you did before.",
  misconfigured: "Single sign-on isn't set up right on this server. Tell whoever runs it.",
};

/** Starts single sign-on that comes back to this page with a code, which the page trades for its own session. */
async function startSso(provider: string | null): Promise<void> {
  const { path, handoff } = await startSsoHandoff(provider, window.location.href);
  sessionStorage.setItem(HANDOFF_KEY, JSON.stringify(handoff));
  window.location.assign(`/gateway${path}`);
}

/** Sign in with a Switch account: email and password, or the server's single sign-on. */
export function SignIn({ onSignedIn }: { onSignedIn: (state: SessionState) => void }) {
  const [config, setConfig] = useState<AuthConfig | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);

  const finishing = useRef(false);

  useEffect(() => {
    session.authConfig().then(setConfig, (failure: unknown) => setError(`Could not read how to sign in: ${describe(failure)}`));
  }, []);

  // Back from single sign-on: trade the code for a session, with the verifier kept when it began.
  useEffect(() => {
    const back = ssoReturn(window.location.href);
    if (!back || finishing.current) return;
    finishing.current = true;
    const kept = JSON.parse(sessionStorage.getItem(HANDOFF_KEY) ?? "null") as SsoHandoff | null;
    sessionStorage.removeItem(HANDOFF_KEY);
    window.history.replaceState(null, "", window.location.pathname);
    if (!kept || kept.state !== back.state) {
      setError("This sign-in was started somewhere else, or already used. Sign in again.");
      return;
    }
    if ("error" in back) {
      setError(SSO_ERRORS[back.error] ?? `Single sign-on did not finish (${back.error}).`);
      return;
    }
    setBusy(true);
    session.exchangeSsoCode(back.code, kept.verifier).then(onSignedIn, (failure: unknown) => {
      setError(`Single sign-on did not finish: ${describe(failure)}`);
      setBusy(false);
    });
  }, [onSignedIn]);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      onSignedIn(await session.signIn(email, password));
    } catch (failure) {
      setError(describe(failure));
    } finally {
      setBusy(false);
    }
  };

  // Single sign-on hands back only to a page of an app installed with this address.
  const returns = config !== null && ssoReturnsTo(config, window.location.href);
  const sso = config?.oidc
    ? config.oidcOptions.length > 0
      ? config.oidcOptions.map((option) => ({ key: option.id, label: option.label, provider: option.id as string | null }))
      : [{ key: "sso", label: config.oidcLabel ?? "single sign-on", provider: null }]
    : [];

  // The server's only way in is its identity provider: go there, as the dashboard does.
  const only = config !== null && !config.passwordLogin && sso.length === 1 && returns && !error && !ssoReturn(window.location.href) ? sso[0] : null;
  useEffect(() => {
    if (only && !finishing.current) void startSso(only.provider);
  }, [only]);

  return (
    <>
      <div>
        <h1>Design with an agent</h1>
        <p className="muted" style={{ margin: "6px 0 0" }}>
          Sign in with your Switch account.
        </p>
      </div>
      {config === null && !error && (
        <>
          <div className="skel" style={{ height: 38 }} />
          <div className="skel" style={{ height: 38 }} />
        </>
      )}
      {config?.passwordLogin && (
        <form onSubmit={(event) => void submit(event)}>
          <div className="field">
            <label htmlFor="email">Email</label>
            <input id="email" className="input" type="email" value={email} onChange={(e) => setEmail(e.target.value)} required autoFocus autoComplete="username" />
          </div>
          <div className="field">
            <label htmlFor="password">Password</label>
            <input id="password" className="input" type="password" value={password} onChange={(e) => setPassword(e.target.value)} required autoComplete="current-password" />
          </div>
          <button type="submit" className="btn big" disabled={busy}>
            {busy ? "Signing in…" : "Sign in"}
          </button>
        </form>
      )}
      {config?.passwordLogin && sso.length > 0 && <div className="or">or</div>}
      {sso.map((each) => (
        <button
          key={each.key}
          type="button"
          className="btn ghost big"
          disabled={busy || !returns}
          onClick={() => {
            setBusy(true);
            startSso(each.provider).catch((failure: unknown) => {
              setError(`Single sign-on could not start: ${describe(failure)}`);
              setBusy(false);
            });
          }}
        >
          Continue with {each.label}
        </button>
      ))}
      {sso.length > 0 && !returns && (
        <small className="muted">
          Single sign-on can't come back here: this Switch server has no app installed at this address. An admin can add it to the
          playground app's addresses in Settings → Apps.
        </small>
      )}
      {config !== null && !config.passwordLogin && !config.oidc && (
        <div className="inline-error">This Switch server offers no way to sign in from a browser.</div>
      )}
      {error && <div className="inline-error">{error}</div>}
    </>
  );
}
