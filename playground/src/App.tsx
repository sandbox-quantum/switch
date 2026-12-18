import type { SessionState } from "@switch-console/switch-client/contracts/session";
import { useCallback, useEffect, useState } from "react";
import { DesignList } from "./components/DesignList";
import { DesignRoom } from "./components/DesignRoom";
import { SignIn } from "./components/SignIn";
import { WorkspacePicker } from "./components/WorkspacePicker";
import { DesignsProvider } from "./state/designs-context";
import { describe, session } from "./switch";

type Route = { page: "list" } | { page: "design"; roomId: string };

function readRoute(): Route {
  const match = /^#\/d\/([^/]+)$/.exec(window.location.hash);
  return match ? { page: "design", roomId: decodeURIComponent(match[1]) } : { page: "list" };
}

export function navigate(route: Route): void {
  window.location.hash = route.page === "design" ? `#/d/${encodeURIComponent(route.roomId)}` : "#/";
}

function useRoute(): Route {
  const [route, setRoute] = useState(readRoute);
  useEffect(() => {
    const onChange = () => setRoute(readRoute());
    window.addEventListener("hashchange", onChange);
    return () => window.removeEventListener("hashchange", onChange);
  }, []);
  return route;
}

type Loaded = { status: "loading" } | { status: "error"; message: string } | { status: "done"; state: SessionState | null };

export function App() {
  const [loaded, setLoaded] = useState<Loaded>({ status: "loading" });
  const route = useRoute();

  const reload = useCallback(() => {
    setLoaded({ status: "loading" });
    session.session().then(
      (state) => setLoaded({ status: "done", state }),
      (error: unknown) => setLoaded({ status: "error", message: describe(error) }),
    );
  }, []);

  useEffect(reload, [reload]);

  if (loaded.status === "loading") return <main className="centered">Loading…</main>;
  if (loaded.status === "error")
    return (
      <main className="centered">
        <p className="error">{loaded.message}</p>
        <button onClick={reload}>Try again</button>
      </main>
    );
  const state = loaded.state;
  if (state === null) return <SignIn onSignedIn={(next) => setLoaded({ status: "done", state: next })} />;
  if (state.state === "needs_selection")
    return <WorkspacePicker state={state} onChosen={(next) => setLoaded({ status: "done", state: next })} />;
  if (state.state === "needs_workspace" || state.workspace === null)
    return (
      <main className="centered">
        <p>You are not in any Switch workspace yet. Ask someone to invite you, then come back.</p>
      </main>
    );

  const signOut = async () => {
    await session.signOut();
    setLoaded({ status: "done", state: null });
  };

  return (
    <DesignsProvider key={state.workspace.id}>
      <div className="app">
        <header className="topbar">
          <a href="#/" className="brand">
            Design playground
          </a>
          <span className="who">
            {state.user.name} · {state.workspace.name}
          </span>
          <button className="link" onClick={() => void signOut()}>
            Sign out
          </button>
        </header>
        {route.page === "design" ? (
          <DesignRoom key={route.roomId} roomId={route.roomId} session={state} />
        ) : (
          <DesignList />
        )}
      </div>
    </DesignsProvider>
  );
}
