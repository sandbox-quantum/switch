import type { DirectoryAgent } from "@switch-console/switch-client/contracts/agents";
import type { ChatMember, ChatSummary, WorkspaceMember } from "@switch-console/switch-client/contracts/chats";
import { useCallback, useEffect, useState } from "react";
import { usePlayground } from "../state/context";
import { SERVER } from "../state/workspace";
import { agents, describe, designs } from "../switch";
import { Avatar } from "../ui/avatar";
import { Dialog } from "../ui/dialog";

type Loaded = { members: ChatMember[]; people: WorkspaceMember[]; agents: DirectoryAgent[] };

/** Who is in the design, and inviting other Switch users and agents to it. */
export function InviteDialog({ chat, onClose }: { chat: ChatSummary; onClose: () => void }) {
  const { workspace, session } = usePlayground();
  const [loaded, setLoaded] = useState<Loaded | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [filter, setFilter] = useState("");
  const workspaceId = session.workspace?.id;

  const load = useCallback(async () => {
    if (workspaceId === undefined) throw new Error("This session has no workspace.");
    const [members, people, candidates, all] = await Promise.all([
      designs.listChatMembers(chat.roomId),
      designs.listWorkspaceMembers(workspaceId),
      designs.listAgentCandidates(chat.roomId),
      agents.listAgents(),
    ]);
    const allowed = new Set(candidates);
    setLoaded({ members, people, agents: all.filter((agent) => allowed.has(agent.id)) });
  }, [chat.roomId, workspaceId]);

  useEffect(() => {
    load().catch((failure: unknown) => setError(`Could not read who can be invited: ${describe(failure)}`));
  }, [load]);

  const act = async (key: string, action: () => Promise<void>) => {
    setBusy(key);
    setError(null);
    try {
      await action();
      await load();
    } catch (failure) {
      setError(describe(failure));
    } finally {
      setBusy(null);
    }
  };

  const q = filter.trim().toLowerCase();
  const matches = (...texts: (string | null | undefined)[]) => !q || texts.some((text) => text?.toLowerCase().includes(q));
  const inRoom = new Set(loaded?.members.map((member) => member.userId) ?? []);
  const invitablePeople = (loaded?.people ?? []).filter((person) => !inRoom.has(person.userId) && !person.serviceAccount && matches(person.name, person.email));
  const agentsInRoom = new Set(chat.agents.map((agent) => agent.id));
  const invitableAgents = (loaded?.agents ?? []).filter((agent) => !agentsInRoom.has(agent.id) && matches(agent.name, agent.displayName));

  return (
    <Dialog title="People and agents" onClose={onClose}>
      <input className="input" placeholder="Search people and agents" value={filter} onChange={(e) => setFilter(e.target.value)} autoFocus />
      {error && <div className="inline-error">{error}</div>}
      {loaded === null && !error && (
        <>
          <div className="skel" style={{ height: 36 }} />
          <div className="skel" style={{ height: 36 }} />
          <div className="skel" style={{ height: 36 }} />
        </>
      )}
      {loaded !== null && (
        <>
          <h3>In this design</h3>
          <ul className="people">
            {loaded.members.map((member) => (
              <li key={member.userId}>
                <Avatar name={member.name} seed={member.userId} agent={false} />
                <span>
                  <b>{member.name}</b>
                  <small>{member.isOwner ? "Owner" : member.userId === session.user.id ? "You" : "Can chat"}</small>
                </span>
                {chat.canManage && !member.isOwner && member.userId !== session.user.id && (
                  <button className="btn ghost" disabled={busy !== null} onClick={() => void act(`rm-user:${member.userId}`, () => designs.removeChatMember(chat.roomId, member.userId))}>
                    Remove
                  </button>
                )}
              </li>
            ))}
            {chat.agents.map((agent, index) => (
              <li key={agent.id}>
                <Avatar name={agent.displayName ?? agent.name} seed={agent.id} agent iconUrl={agent.iconUrl} />
                <span>
                  <b>
                    {agent.displayName ?? agent.name} <span className="tag">agent</span>
                  </b>
                  <small>{index === 0 ? "Designer · answers every message that names nobody" : `Answers when mentioned as @${agent.name}`}</small>
                </span>
                {chat.canManage && index > 0 && (
                  <button
                    className="btn ghost"
                    disabled={busy !== null}
                    onClick={() =>
                      void act(`rm-agent:${agent.id}`, async () => {
                        await designs.removeChatAgent(chat.roomId, agent.id);
                        workspace.chats.dropAgent(chat.roomId, agent.id);
                      })
                    }
                  >
                    Remove
                  </button>
                )}
              </li>
            ))}
          </ul>
          <h3>Invite people</h3>
          {invitablePeople.length === 0 ? (
            <p className="muted" style={{ margin: 0 }}>
              {q ? "Nobody in the workspace matches." : "Everyone in the workspace is already here."}
            </p>
          ) : (
            <ul className="people">
              {invitablePeople.map((person) => (
                <li key={person.userId}>
                  <Avatar name={person.name} seed={person.userId} agent={false} />
                  <span>
                    <b>{person.name}</b>
                    {person.email && <small>{person.email}</small>}
                  </span>
                  <button
                    className="btn"
                    disabled={busy !== null}
                    onClick={() =>
                      void act(`add-user:${person.userId}`, async () => {
                        await designs.addChatMember(chat.roomId, person.userId);
                      })
                    }
                  >
                    {busy === `add-user:${person.userId}` ? "Inviting…" : "Invite"}
                  </button>
                </li>
              ))}
            </ul>
          )}
          <h3>Invite agents</h3>
          {invitableAgents.length === 0 ? (
            <p className="muted" style={{ margin: 0 }}>
              {q ? "No agent matches." : "No other agent can be added here."}
            </p>
          ) : (
            <ul className="people">
              {invitableAgents.map((agent) => (
                <li key={agent.id}>
                  <Avatar name={agent.displayName ?? agent.name} seed={agent.id} agent iconUrl={agent.iconUrl} />
                  <span>
                    <b>{agent.displayName ?? agent.name}</b>
                    <small>{agent.ownerName ? `${agent.ownerName}'s agent` : agent.description || `@${agent.name}`}</small>
                  </span>
                  <button
                    className="btn"
                    disabled={busy !== null}
                    onClick={() =>
                      void act(`add-agent:${agent.id}`, async () => {
                        workspace.chats.add(SERVER, await designs.addChatAgent(chat.roomId, agent.id));
                      })
                    }
                  >
                    {busy === `add-agent:${agent.id}` ? "Inviting…" : "Invite"}
                  </button>
                </li>
              ))}
            </ul>
          )}
        </>
      )}
    </Dialog>
  );
}
