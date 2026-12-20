import { observer } from "mobx-react-lite";
import type { DirectoryAgent } from "@switch-console/switch-client/contracts/agents";
import type { WorkspaceMember } from "@switch-console/switch-client/contracts/chats";
import { type FormEvent, useEffect, useState } from "react";
import { usePlayground } from "../state/context";
import { startDesign } from "../state/new-design";
import { agents, describe, designs } from "../switch";
import { Avatar } from "../ui/avatar";
import { Dialog } from "../ui/dialog";

type Choices = {
  /** Every agent of the workspace; `allowed` holds those the person may add to a room. */
  agents: DirectoryAgent[];
  allowed: Set<string>;
  people: WorkspaceMember[];
};

/**
 * A new design: its name and first request, its designer (the configured one
 * by default), any other agents and people, and whether messages that name
 * nobody go to the designer.
 */
export const NewDesignDialog = observer(function NewDesignDialog({ onClose }: { onClose: () => void }) {
  const { workspace, session } = usePlayground();
  const [name, setName] = useState("");
  const [brief, setBrief] = useState("");
  const [choices, setChoices] = useState<Choices | null>(null);
  const [designerId, setDesignerId] = useState<string | null>(null);
  const [others, setOthers] = useState<Set<string>>(new Set());
  const [people, setPeople] = useState<Set<string>>(new Set());
  const [routeToDesigner, setRouteToDesigner] = useState(true);
  const [search, setSearch] = useState("");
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
          agents: [...offered, ...all.filter((agent) => !allowed.has(agent.id))],
          allowed,
          people: members.filter((member) => member.userId !== session.user.id && !member.serviceAccount),
        });
        const preferred = offered.find((agent) => agent.name === workspace.plugin.defaultDesigner) ?? offered[0];
        setDesignerId(preferred?.id ?? null);
      },
      (failure: unknown) => setError(`Could not read who can take part: ${describe(failure)}`),
    );
  }, [session, workspace]);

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
        otherAgents: choices.agents.filter((agent) => others.has(agent.id) && agent.id !== designer.id && choices.allowed.has(agent.id)),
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
  const q = search.trim().toLowerCase().replace(/^@/, "");
  const found = (...texts: (string | null | undefined)[]) => !q || texts.some((text) => text?.toLowerCase().includes(q));
  /** An agent the search shows: one it matches, or one already chosen, which a search never hides. */
  const showsAgent = (agent: DirectoryAgent) => agent.id === designerId || others.has(agent.id) || found(agent.name, agent.displayName, agent.ownerName);
  const showsPerson = (person: WorkspaceMember) => people.has(person.userId) || found(person.name, person.email);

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
            {choices.agents.length + choices.people.length > 4 && (
              <input
                className="input"
                type="search"
                placeholder="Search agents and people"
                aria-label="Search agents and people"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
              />
            )}
            <div className="field">
              <label>Designer</label>
              {choices.allowed.size === 0 ? (
                <div className="inline-error">No agent can be added to a design by you. An agent's owner can let you add it.</div>
              ) : (
                <ul className="people pick" role="radiogroup" aria-label="Designer">
                  {choices.agents
                    .filter((agent) => choices.allowed.has(agent.id) && showsAgent(agent))
                    .map((agent) => (
                      <li key={agent.id}>
                        <label className="check">
                          <input type="radio" name="designer" checked={designerId === agent.id} onChange={() => setDesignerId(agent.id)} />
                          <Avatar name={label(agent)} seed={agent.id} agent iconUrl={agent.iconUrl} size="sm" />
                          <span>
                            {label(agent)} <small>@{agent.name}</small>
                            {agent.name === workspace.plugin.defaultDesigner && <span className="tag">default</span>}
                          </span>
                        </label>
                      </li>
                    ))}
                </ul>
              )}
              <label className="check">
                <input type="checkbox" checked={routeToDesigner} onChange={(e) => setRouteToDesigner(e.target.checked)} />
                Messages that name nobody go to {designer ? label(designer) : "the designer"}
              </label>
              {!routeToDesigner && <small className="muted">Agents then answer only when someone mentions them. You can change this later in the room's settings.</small>}
            </div>
            <div className="field">
              <label>Other agents</label>
              {choices.agents.filter((agent) => agent.id !== designerId).length === 0 ? (
                <small className="muted">There is no other agent in this workspace yet.</small>
              ) : (
                <ul className="people pick">
                  {!choices.agents.some((agent) => agent.id !== designerId && showsAgent(agent)) && (
                    <li className="muted">No agent matches the search.</li>
                  )}
                  {choices.agents
                    .filter((agent) => agent.id !== designerId && showsAgent(agent))
                    .map((agent) => {
                      const may = choices.allowed.has(agent.id);
                      return (
                        <li key={agent.id} className={may ? undefined : "unavailable"}>
                          <label className="check" title={may ? undefined : "Its owner hasn't let you add it to rooms"}>
                            <input type="checkbox" disabled={!may} checked={others.has(agent.id)} onChange={() => setOthers((held) => toggle(held, agent.id))} />
                            <Avatar name={label(agent)} seed={agent.id} agent iconUrl={agent.iconUrl} size="sm" />
                            <span>
                              {label(agent)} <small>@{agent.name}{agent.ownerName ? ` · ${agent.ownerName}'s` : ""}</small>
                              {!may && <small className="why">its owner hasn't let you add it</small>}
                            </span>
                          </label>
                        </li>
                      );
                    })}
                </ul>
              )}
            </div>
            <div className="field">
              <label>People</label>
              {choices.people.length === 0 ? (
                <small className="muted">Nobody else is in this workspace yet. Invite people to the workspace first.</small>
              ) : (
                <>
                  <ul className="people pick">
                    {!choices.people.some(showsPerson) && <li className="muted">Nobody matches the search.</li>}
                    {choices.people.filter(showsPerson).map((person) => (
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
                </>
              )}
            </div>
          </>
        )}
        {workspace.plugin.error && <div className="inline-error">{workspace.plugin.error}</div>}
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
});
