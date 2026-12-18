import type { AuthConfig, SessionState } from "@switch-console/switch-client/contracts/session";
import { oidcLoginPath } from "@switch-console/switch-client/client/session-client";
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
    session.authConfig().then(setConfig, (failure: unknown) => setError(describe(failure)));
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

  const next = `${window.location.pathname}${window.location.hash}`;
  return (
    <main className="centered sign-in">
      <h1>Design playground</h1>
      <p className="muted">Sign in with your Switch account.</p>
      {config?.passwordLogin && (
        <form onSubmit={(event) => void submit(event)}>
          <input type="email" placeholder="Email" value={email} onChange={(e) => setEmail(e.target.value)} required autoFocus />
          <input type="password" placeholder="Password" value={password} onChange={(e) => setPassword(e.target.value)} required />
          <button type="submit" disabled={busy}>
            {busy ? "Signing in…" : "Sign in"}
          </button>
        </form>
      )}
      {config?.oidc &&
        (config.oidcOptions.length > 0
          ? config.oidcOptions.map((option) => (
              <a key={option.id} className="button" href={`/gateway${oidcLoginPath(option.id, next)}`}>
                Continue with {option.label}
              </a>
            ))
          : (
              <a className="button" href={`/gateway${oidcLoginPath(null, next)}`}>
                Continue with {config.oidcLabel ?? "single sign-on"}
              </a>
            ))}
      {config !== null && !config.passwordLogin && !config.oidc && (
        <p className="error">This Switch server offers no way to sign in from a browser.</p>
      )}
      {error && <p className="error">{error}</p>}
    </main>
  );
}
