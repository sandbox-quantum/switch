import type { DirectoryAgent } from "@switch-console/switch-client/contracts/agents";
import type { ChatMember, ChatSummary, WorkspaceMember } from "@switch-console/switch-client/contracts/chats";
import type { SessionState } from "@switch-console/switch-client/contracts/session";
import { useCallback, useEffect, useState } from "react";
import { useDesignsStore } from "../state/designs-context";
import { agents, describe, designs } from "../switch";

type Loaded = {
  members: ChatMember[];
  people: WorkspaceMember[];
  agents: DirectoryAgent[];
};

/** Who is in the design, and inviting other Switch users and agents to it. */
export function InviteDialog({
  chat,
  session,
  onClose,
}: {
  chat: ChatSummary;
  session: SessionState;
  onClose: () => void;
}) {
  const store = useDesignsStore();
  const [loaded, setLoaded] = useState<Loaded | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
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
    load().catch((failure: unknown) => setError(describe(failure)));
  }, [load]);

  const act = async (key: string, action: () => Promise<void>) => {
    setBusy(key);
    setError(null);
    try {
      await action();
      await Promise.all([load(), store.loadPeople(chat.roomId)]);
    } catch (failure) {
      setError(describe(failure));
    } finally {
      setBusy(null);
    }
  };

  const inRoom = new Set(loaded?.members.map((member) => member.userId) ?? []);
  const invitablePeople = (loaded?.people ?? []).filter(
    (person) => !inRoom.has(person.userId) && !person.serviceAccount,
  );
  const agentsInRoom = new Set(chat.agents.map((agent) => agent.id));
  const invitableAgents = (loaded?.agents ?? []).filter((agent) => !agentsInRoom.has(agent.id));

  return (
    <div className="dialog-backdrop" onClick={onClose}>
      <div className="dialog" role="dialog" aria-label="Invite" onClick={(event) => event.stopPropagation()}>
        <header>
          <h2>People and agents</h2>
          <button className="link" onClick={onClose}>
            Close
          </button>
        </header>
        {error && <p className="error">{error}</p>}
        {loaded === null && !error && <p className="muted">Loading…</p>}
        {loaded !== null && (
          <>
            <h3>In this design</h3>
            <ul className="plain roster">
              {loaded.members.map((member) => (
                <li key={member.userId}>
                  {member.name}
                  {member.isOwner && <span className="muted"> · owner</span>}
                  {chat.canManage && !member.isOwner && member.userId !== session.user.id && (
                    <button
                      className="link"
                      disabled={busy !== null}
                      onClick={() => void act(`remove-user:${member.userId}`, () => designs.removeChatMember(chat.roomId, member.userId))}
                    >
                      Remove
                    </button>
                  )}
                </li>
              ))}
              {chat.agents.map((agent) => (
                <li key={agent.id}>
                  {agent.displayName ?? agent.name} <span className="muted">· agent</span>
                  {chat.canManage && chat.agents.length > 1 && (
                    <button
                      className="link"
                      disabled={busy !== null}
                      onClick={() =>
                        void act(`remove-agent:${agent.id}`, () => designs.removeChatAgent(chat.roomId, agent.id))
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
              <p className="muted">Everyone in the workspace is already here.</p>
            ) : (
              <ul className="plain roster">
                {invitablePeople.map((person) => (
                  <li key={person.userId}>
                    {person.name}
                    {person.email && <span className="muted"> · {person.email}</span>}
                    <button
                      disabled={busy !== null}
                      onClick={() =>
                        void act(`add-user:${person.userId}`, async () => {
                          await designs.addChatMember(chat.roomId, person.userId);
                        })
                      }
                    >
                      Invite
                    </button>
                  </li>
                ))}
              </ul>
            )}
            <h3>Invite agents</h3>
            {invitableAgents.length === 0 ? (
              <p className="muted">No other agent can be added here.</p>
            ) : (
              <ul className="plain roster">
                {invitableAgents.map((agent) => (
                  <li key={agent.id}>
                    {agent.displayName ?? agent.name}
                    {agent.ownerName && <span className="muted"> · {agent.ownerName}</span>}
                    <button
                      disabled={busy !== null}
                      onClick={() =>
                        void act(`add-agent:${agent.id}`, async () => {
                          store.changed(await designs.addChatAgent(chat.roomId, agent.id));
                        })
                      }
                    >
                      Invite
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </>
        )}
      </div>
    </div>
  );
}
