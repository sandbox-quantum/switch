import type { SessionState } from "@switch-console/switch-client/contracts/session";
import { useState } from "react";
import { describe, session } from "../switch";

/** For a person in several workspaces whose session has none selected. */
export function WorkspacePicker({ state, onChosen }: { state: SessionState; onChosen: (state: SessionState) => void }) {
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const choose = async (id: string) => {
    setBusy(id);
    try {
      onChosen(await session.selectWorkspace(id));
    } catch (failure) {
      setError(describe(failure));
      setBusy(null);
    }
  };
  return (
    <>
      <h1>Choose a workspace</h1>
      <ul className="people">
        {state.workspaces.map((workspace) => (
          <li key={workspace.id}>
            <span>
              <b>{workspace.name}</b>
              <small>{workspace.role}</small>
            </span>
            <button className="btn ghost" disabled={busy !== null} onClick={() => void choose(workspace.id)}>
              {busy === workspace.id ? "Opening…" : "Open"}
            </button>
          </li>
        ))}
      </ul>
      {error && <div className="inline-error">{error}</div>}
    </>
  );
}
