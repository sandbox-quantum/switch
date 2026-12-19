import { oidcLoginPath, ssoReturnsTo } from "@switch-console/switch-client/client/session-client";
import type { AuthConfig, SessionState } from "@switch-console/switch-client/contracts/session";
import { type FormEvent, useEffect, useState } from "react";
import { describe, session } from "../switch";

/** Sign in with a Switch account: email and password, or the server's single sign-on. */
export function SignIn({ onSignedIn }: { onSignedIn: (state: SessionState) => void }) {
  const [config, setConfig] = useState<AuthConfig | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    session.authConfig().then(setConfig, (failure: unknown) => setError(`Could not read how to sign in: ${describe(failure)}`));
  }, []);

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

  // Single sign-on comes back here only when the server lists this app; otherwise it lands on the dashboard.
  const returns = config !== null && ssoReturnsTo(config, window.location.href);
  const next = returns ? window.location.href : null;
  const sso = config?.oidc
    ? config.oidcOptions.length > 0
      ? config.oidcOptions.map((option) => ({ key: option.id, label: option.label, href: `/gateway${oidcLoginPath(option.id, next)}` }))
      : [{ key: "sso", label: config.oidcLabel ?? "single sign-on", href: `/gateway${oidcLoginPath(null, next)}` }]
    : [];

  // The server's only way in is its identity provider: go there, as the dashboard does.
  const only = config !== null && !config.passwordLogin && sso.length === 1 && returns ? sso[0] : null;
  useEffect(() => {
    if (only) window.location.replace(only.href);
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
        <a key={each.key} className="btn ghost big" href={each.href}>
          Continue with {each.label}
        </a>
      ))}
      {sso.length > 0 && !returns && (
        <small className="muted">
          Single sign-on finishes on Switch's dashboard on this server, which does not list the playground as a place to come back to
          (`GATEWAY_CLIENT_APP_URLS`). Come back to this page once you are signed in.
        </small>
      )}
      {config !== null && !config.passwordLogin && !config.oidc && (
        <div className="inline-error">This Switch server offers no way to sign in from a browser.</div>
      )}
      {error && <div className="inline-error">{error}</div>}
    </>
  );
}
