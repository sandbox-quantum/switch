import { configureFailures } from "@switch-console/switch-client/model/failures";
import { browserFailures } from "@switch-console/switch-client/client/browser-failures";
import type { SessionState } from "@switch-console/switch-client/contracts/session";
import { useCallback, useEffect, useMemo, useState } from "react";
import { Shell } from "./components/Shell";
import { SignIn } from "./components/SignIn";
import { WorkspacePicker } from "./components/WorkspacePicker";
import { PlaygroundProvider } from "./state/context";
import { createWorkspace } from "./state/workspace";
import { describe, SAMPLE, session, warn } from "./switch";
import { useTheme } from "./theme";
import { Logo } from "./ui/icons";

configureFailures(browserFailures(warn));

type Loaded = { status: "loading" } | { status: "error"; message: string } | { status: "done"; state: SessionState | null };

function Gate({ children }: { children: React.ReactNode }) {
  return (
    <main className="gate">
      <div className="gate-card">
        <div className="brand">
          <Logo />
          <span>Playground</span>
        </div>
        {children}
      </div>
    </main>
  );
}

export function App() {
  const [loaded, setLoaded] = useState<Loaded>({ status: "loading" });
  const [theme, toggleTheme] = useTheme();

  const reload = useCallback(() => {
    setLoaded({ status: "loading" });
    session.session().then(
      (state) => setLoaded({ status: "done", state }),
      (error: unknown) => setLoaded({ status: "error", message: describe(error) }),
    );
  }, []);
  useEffect(reload, [reload]);

  if (loaded.status === "loading")
    return (
      <Gate>
        <div className="skel" style={{ height: 24, width: "70%" }} />
        <div className="skel" style={{ height: 38 }} />
        <div className="skel" style={{ height: 38 }} />
      </Gate>
    );
  if (loaded.status === "error")
    return (
      <Gate>
        <h1>Switch did not answer</h1>
        <div className="inline-error">{loaded.message}</div>
        <button className="btn big" onClick={reload}>
          Try again
        </button>
      </Gate>
    );
  const state = loaded.state;
  if (state === null)
    return (
      <Gate>
        <SignIn onSignedIn={(next) => setLoaded({ status: "done", state: next })} />
      </Gate>
    );
  if (state.state === "needs_selection")
    return (
      <Gate>
        <WorkspacePicker state={state} onChosen={(next) => setLoaded({ status: "done", state: next })} />
      </Gate>
    );
  if (state.state === "needs_workspace" || state.workspace === null)
    return (
      <Gate>
        <h1>No workspace yet</h1>
        <p className="muted">You are not in any Switch workspace. Ask someone to invite you, then come back.</p>
      </Gate>
    );
  return (
    <SignedIn
      key={`${state.user.id}:${state.workspace.id}`}
      state={state}
      theme={theme}
      toggleTheme={toggleTheme}
      onSignedOut={() => setLoaded({ status: "done", state: null })}
    />
  );
}

function SignedIn({
  state,
  theme,
  toggleTheme,
  onSignedOut,
}: {
  state: SessionState;
  theme: "light" | "dark";
  toggleTheme: () => void;
  onSignedOut: () => void;
}) {
  const workspace = useMemo(
    () => createWorkspace({ userId: state.user.id, tenantId: state.workspace!.id }),
    [state.user.id, state.workspace],
  );
  useEffect(() => {
    workspace.start();
    return () => workspace.stop();
  }, [workspace]);
  const signOut = () => {
    void session.signOut().then(onSignedOut, (error: unknown) => warn("Signing out failed", { error: describe(error) }));
  };
  return (
    <PlaygroundProvider value={{ workspace, session: state, theme, toggleTheme, signOut }}>
      {SAMPLE && <div className="sample-ribbon">Sample data, no server</div>}
      <Shell />
    </PlaygroundProvider>
  );
}
