import type { DirectoryAgent } from "@switch-console/switch-client/contracts/agents";
import type { WorkspaceMember } from "@switch-console/switch-client/contracts/chats";
import { type FormEvent, useEffect, useState } from "react";
import { config } from "../config";
import { usePlayground } from "../state/context";
import { startDesign } from "../state/new-design";
import { agents, describe, designs } from "../switch";
import { Avatar } from "../ui/avatar";
import { Dialog } from "../ui/dialog";

type Choices = { agents: DirectoryAgent[]; people: WorkspaceMember[] };

/**
 * A new design: its name and first request, its designer (the configured one
 * by default), any other agents and people, and whether messages that name
 * nobody go to the designer.
 */
export function NewDesignDialog({ onClose }: { onClose: () => void }) {
  const { workspace, session } = usePlayground();
  const [name, setName] = useState("");
  const [brief, setBrief] = useState("");
  const [choices, setChoices] = useState<Choices | null>(null);
  const [designerId, setDesignerId] = useState<string | null>(null);
  const [others, setOthers] = useState<Set<string>>(new Set());
  const [people, setPeople] = useState<Set<string>>(new Set());
  const [routeToDesigner, setRouteToDesigner] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const workspaceId = session.workspace?.id;
    if (!workspaceId) return;
    Promise.all([agents.listAgents(), designs.listAgentCandidates(null), designs.listWorkspaceMembers(workspaceId)]).then(
      ([all, candidates, members]) => {
        const allowed = new Set(candidates);
        const offered = all.filter((agent) => allowed.has(agent.id));
        setChoices({
          agents: offered,
          people: members.filter((member) => member.userId !== session.user.id && !member.serviceAccount),
        });
        const preferred = offered.find((agent) => agent.name === config.designerAgent()) ?? offered[0];
        setDesignerId(preferred?.id ?? null);
      },
      (failure: unknown) => setError(`Could not read who can take part: ${describe(failure)}`),
    );
  }, [session]);

  const toggle = (set: Set<string>, id: string) => {
    const next = new Set(set);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    return next;
  };

  const designer = choices?.agents.find((agent) => agent.id === designerId) ?? null;

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (!designer || !choices) return;
    setBusy(true);
    setError(null);
    try {
      await startDesign(workspace, {
        name: name.trim(),
        brief: brief.trim() || null,
        designer,
        otherAgents: choices.agents.filter((agent) => others.has(agent.id) && agent.id !== designer.id),
        people: [...people],
        routeToDesigner,
      });
      onClose();
    } catch (failure) {
      setError(`The design was not started: ${describe(failure)}`);
      setBusy(false);
    }
  };

  const label = (agent: DirectoryAgent) => agent.displayName ?? agent.name;

  return (
    <Dialog title="New design" onClose={onClose}>
      <form onSubmit={(event) => void submit(event)} style={{ display: "flex", flexDirection: "column", gap: 16 }}>
        <div className="field">
          <label htmlFor="design-name">Name</label>
          <input id="design-name" className="input" value={name} onChange={(e) => setName(e.target.value)} placeholder="Bakery landing page" required maxLength={120} autoFocus />
        </div>
        <div className="field">
          <label htmlFor="design-brief">What should the designer make? (optional)</label>
          <textarea id="design-brief" className="input" value={brief} onChange={(e) => setBrief(e.target.value)} placeholder="A landing page for a small sourdough bakery. Warm, not rustic." rows={3} />
        </div>
        {choices === null && !error && <div className="skel" style={{ height: 120 }} />}
        {choices !== null && (
          <>
            <div className="field">
              <label htmlFor="designer">Designer</label>
              {choices.agents.length === 0 ? (
                <div className="inline-error">No agent can be added to a design by you. An agent's owner can let you add it.</div>
              ) : (
                <select id="designer" className="input" value={designerId ?? ""} onChange={(e) => setDesignerId(e.target.value)}>
                  {choices.agents.map((agent) => (
                    <option key={agent.id} value={agent.id}>
                      {label(agent)} (@{agent.name}){agent.name === config.designerAgent() ? " · default" : ""}
                    </option>
                  ))}
                </select>
              )}
              <label className="check">
                <input type="checkbox" checked={routeToDesigner} onChange={(e) => setRouteToDesigner(e.target.checked)} />
                Messages that name nobody go to {designer ? label(designer) : "the designer"}
              </label>
              {!routeToDesigner && <small className="muted">Agents then answer only when someone mentions them. You can change this later in the room's settings.</small>}
            </div>
            {choices.agents.length > 1 && (
              <div className="field">
                <label>Other agents</label>
                <ul className="people pick">
                  {choices.agents
                    .filter((agent) => agent.id !== designerId)
                    .map((agent) => (
                      <li key={agent.id}>
                        <label className="check">
                          <input type="checkbox" checked={others.has(agent.id)} onChange={() => setOthers((held) => toggle(held, agent.id))} />
                          <Avatar name={label(agent)} seed={agent.id} agent iconUrl={agent.iconUrl} size="sm" />
                          <span>
                            {label(agent)} <small>@{agent.name}</small>
                          </span>
                        </label>
                      </li>
                    ))}
                </ul>
              </div>
            )}
            {choices.people.length > 0 && (
              <div className="field">
                <label>People</label>
                <ul className="people pick">
                  {choices.people.map((person) => (
                    <li key={person.userId}>
                      <label className="check">
                        <input type="checkbox" checked={people.has(person.userId)} onChange={() => setPeople((held) => toggle(held, person.userId))} />
                        <Avatar name={person.name} seed={person.userId} agent={false} size="sm" />
                        <span>
                          {person.name} {person.email && <small>{person.email}</small>}
                        </span>
                      </label>
                    </li>
                  ))}
                </ul>
                <small className="muted">People you add can ask your own agents for changes in this design.</small>
              </div>
            )}
          </>
        )}
        {error && <div className="inline-error">{error}</div>}
        <footer style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
          <button type="button" className="btn ghost" onClick={onClose}>
            Cancel
          </button>
          <button type="submit" className="btn" disabled={busy || name.trim() === "" || !designer}>
            {busy ? "Starting…" : "Start designing"}
          </button>
        </footer>
      </form>
    </Dialog>
  );
}
