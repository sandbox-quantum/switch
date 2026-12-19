import type { ChatAgent } from "@switch-console/switch-client/contracts/chats";
import type {
  AgentRoomSettings as Settings,
  AgentSettingField,
  RoomAgentSettings,
} from "@switch-console/switch-client/contracts/room-agent-settings";
import { type FormEvent, useEffect, useState } from "react";
import { describe, roomAgents } from "../switch";
import { Avatar } from "../ui/avatar";

/** The settings offered up front, as Switch Console's room settings have them; the rest are under "More settings". */
const MAIN_FIELDS = new Set(["effort", "variant"]);

/** What the agent runs with in this room, in a few words; null when it runs as everywhere. */
function summary(settings: Settings | undefined, fields: AgentSettingField[]): string | null {
  if (!settings) return null;
  const parts: string[] = [];
  if (settings.model) parts.push(`model ${settings.model}`);
  for (const [key, value] of Object.entries(settings.advanced_config ?? {})) {
    const field = fields.find((each) => each.key === key);
    const label = field?.options?.find((option) => option.value === String(value))?.label ?? String(value);
    parts.push(`${(field?.label ?? key).toLowerCase()} ${label.toLowerCase()}`);
  }
  if (settings.instructions) parts.push("instructions for this room");
  return parts.length > 0 ? parts.join(" · ") : null;
}

/**
 * Each agent's settings in this room, as Switch Console's room settings
 * have them: a model, some of its provider's advanced settings, and
 * instructions added after its own, in this room only. Whoever may change
 * them (the room's owner and admins, and an agent's own owner, for agents
 * that run on a machine Switch manages) sees an Edit button.
 */
export function AgentRoomSettings({ roomId, agents }: { roomId: string; agents: ChatAgent[] }) {
  const [state, setState] = useState<RoomAgentSettings | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [editing, setEditing] = useState<string | null>(null);

  useEffect(() => {
    roomAgents.get(roomId).then(setState, (failure: unknown) => setError(`Could not read the agents' settings: ${describe(failure)}`));
  }, [roomId]);

  if (error) return <div className="inline-error">{error}</div>;
  if (!state) return <div className="skel" style={{ height: 64 }} />;
  const shown = agents.filter((agent) => state.agent_settings_editable.includes(agent.id) || state.agent_room_settings[agent.id]);

  return (
    <div className="field">
      <label>Agents in this room</label>
      {shown.length === 0 ? (
        <small className="muted">
          None of this room's agents can be set up here by you. The room's owner and admins, and each agent's owner, can change
          the model and instructions of an agent that Switch runs on a machine.
        </small>
      ) : (
        <ul className="people agent-settings">
          {shown.map((agent) => {
            const fields = state.agent_settings_fields[agent.id] ?? [];
            const settings = state.agent_room_settings[agent.id];
            const may = state.agent_settings_editable.includes(agent.id);
            const name = agent.displayName ?? agent.name;
            return (
              <li key={agent.id}>
                <div className="agent-settings-row">
                  <Avatar name={name} seed={agent.id} agent iconUrl={agent.iconUrl} />
                  <span>
                    <b>{name}</b>
                    <small>{summary(settings, fields) ?? "Runs as it does everywhere"}</small>
                  </span>
                  {may && editing !== agent.id && (
                    <button type="button" className="btn ghost" onClick={() => setEditing(agent.id)}>
                      Edit
                    </button>
                  )}
                </div>
                {editing === agent.id && (
                  <SettingsForm
                    settings={settings}
                    fields={fields}
                    onCancel={() => setEditing(null)}
                    onSave={async (next) => {
                      setState(await roomAgents.set(roomId, agent.id, next));
                      setEditing(null);
                    }}
                  />
                )}
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}

function SettingsForm({
  settings,
  fields,
  onCancel,
  onSave,
}: {
  settings: Settings | undefined;
  fields: AgentSettingField[];
  onCancel: () => void;
  onSave: (settings: Settings) => Promise<void>;
}) {
  const [model, setModel] = useState(settings?.model ?? "");
  const [advanced, setAdvanced] = useState<Record<string, string>>(() =>
    Object.fromEntries(Object.entries(settings?.advanced_config ?? {}).map(([key, value]) => [key, String(value)])),
  );
  const [instructions, setInstructions] = useState(settings?.instructions ?? "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const offered = fields.filter((field) => field.type === "select" || field.type === "text" || field.type === "number");
  const main = offered.filter((field) => MAIN_FIELDS.has(field.key));
  const more = offered.filter((field) => !MAIN_FIELDS.has(field.key));
  const input = (field: AgentSettingField) => (
    <div className="field" key={field.key}>
      <label htmlFor={`room-${field.key}`}>{field.label}</label>
      {field.type === "select" ? (
        <select
          id={`room-${field.key}`}
          className="input"
          value={advanced[field.key] ?? ""}
          onChange={(e) => setAdvanced((held) => ({ ...held, [field.key]: e.target.value }))}
        >
          {(field.options ?? []).map((option) => (
            <option key={option.value} value={option.value}>
              {option.value === "" ? "The agent's own" : option.label}
            </option>
          ))}
        </select>
      ) : (
        <input
          id={`room-${field.key}`}
          className="input"
          inputMode={field.type === "number" ? "decimal" : undefined}
          value={advanced[field.key] ?? ""}
          placeholder={field.placeholder ?? "The agent's own"}
          onChange={(e) => setAdvanced((held) => ({ ...held, [field.key]: e.target.value }))}
        />
      )}
      {field.help && <small className="muted">{field.help}</small>}
    </div>
  );

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    const config: Record<string, unknown> = {};
    for (const field of offered) {
      const value = (advanced[field.key] ?? "").trim();
      if (value === "") continue;
      if (field.type === "number") {
        const number = Number(value);
        if (!Number.isFinite(number)) {
          setError(`${field.label} must be a number.`);
          return;
        }
        config[field.key] = number;
      } else config[field.key] = value;
    }
    setBusy(true);
    setError(null);
    try {
      await onSave({ model: model.trim() || null, advanced_config: config, instructions: instructions.trim() || null });
    } catch (failure) {
      setError(describe(failure));
      setBusy(false);
    }
  };

  return (
    <form className="agent-settings-form" onSubmit={(event) => void submit(event)}>
      <div className="field">
        <label htmlFor="room-model">Model</label>
        <input id="room-model" className="input" value={model} onChange={(e) => setModel(e.target.value)} placeholder="The agent's own, or a model alias like opus" />
      </div>
      {main.map(input)}
      {more.length > 0 && (
        <details className="more-settings" open={more.some((field) => (advanced[field.key] ?? "") !== "")}>
          <summary>More settings</summary>
          {more.map(input)}
        </details>
      )}
      <div className="field">
        <label htmlFor="room-instructions">Instructions for this room</label>
        <textarea
          id="room-instructions"
          className="input"
          rows={3}
          value={instructions}
          onChange={(e) => setInstructions(e.target.value)}
          placeholder="Added after the agent's own instructions, in this room only"
        />
      </div>
      {error && <div className="inline-error">{error}</div>}
      <footer style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
        <button type="button" className="btn ghost" onClick={onCancel} disabled={busy}>
          Cancel
        </button>
        <button type="submit" className="btn" disabled={busy}>
          {busy ? "Saving…" : "Save"}
        </button>
      </footer>
    </form>
  );
}
