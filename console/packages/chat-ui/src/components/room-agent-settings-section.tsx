import type { ReactNode } from 'react';
import { type RoomAgentSettings, roomSettingsRows } from '../model/room-agent-settings';

/**
 * What each agent runs with in this room in place of its own settings: its
 * model, advanced settings and instructions for the room. Shown, not edited:
 * they are set from the room with `!agent-settings`, or asked for by the agent
 * and approved by its owner.
 */
export function RoomAgentSettingsSection({
  settings,
  agents,
}: {
  /** The settings by agent id; an agent that runs here as everywhere is missing. */
  settings: Record<string, RoomAgentSettings>;
  /** The room's agents, named and drawn as this app names and draws them. */
  agents: { id: string; name: string; mark: ReactNode }[];
}) {
  const withSettings = agents
    .map((agent) => ({ agent, rows: roomSettingsRows(settings[agent.id]) }))
    .filter(({ rows }) => rows.length > 0);
  return (
    <section id="room-settings-agent-settings" className="flex flex-col gap-3">
      <div className="space-y-0.5">
        <h2 className="text-sm font-semibold text-foreground">Agent settings in this room</h2>
        <p className="text-xs text-foreground-muted">
          An agent can run with another model, effort or extra instructions in this room only.
          Change them in the room with <code>!agent-settings @agent</code>.
        </p>
      </div>
      {withSettings.length === 0 ? (
        <p className="text-sm text-foreground-muted">
          Every agent runs here as it does everywhere.
        </p>
      ) : (
        <ul className="flex flex-col gap-3">
          {withSettings.map(({ agent, rows }) => (
            <li
              key={agent.id}
              aria-label={agent.name}
              className="flex flex-col gap-2 rounded-md border border-border px-3 py-2"
            >
              <span className="flex items-center gap-2 text-sm font-medium text-foreground">
                {agent.mark}
                {agent.name}
              </span>
              <dl className="grid grid-cols-[140px_1fr] gap-x-4 gap-y-1 text-sm">
                {rows.map(([label, value]) => (
                  <div key={label} className="contents">
                    <dt className="text-foreground-muted">{label}</dt>
                    <dd className="min-w-0 break-words whitespace-pre-wrap text-foreground">
                      {value}
                    </dd>
                  </div>
                ))}
              </dl>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
