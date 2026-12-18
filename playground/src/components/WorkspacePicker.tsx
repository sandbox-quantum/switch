import type { SessionState } from "@switch-console/switch-client/contracts/session";
import { useState } from "react";
import { describe, session } from "../switch";

/** For a person in several workspaces whose session has none selected. */
export function WorkspacePicker({ state, onChosen }: { state: SessionState; onChosen: (state: SessionState) => void }) {
  const [error, setError] = useState<string | null>(null);
  const choose = async (id: string) => {
    try {
      onChosen(await session.selectWorkspace(id));
    } catch (failure) {
      setError(describe(failure));
    }
  };
  return (
    <main className="centered">
      <h1>Choose a workspace</h1>
      <ul className="plain">
        {state.workspaces.map((workspace) => (
          <li key={workspace.id}>
            <button onClick={() => void choose(workspace.id)}>{workspace.name}</button>
          </li>
        ))}
      </ul>
      {error && <p className="error">{error}</p>}
    </main>
  );
}
