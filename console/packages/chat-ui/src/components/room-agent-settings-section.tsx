import { type ReactNode, useState } from 'react';
import type { RoomSettingsHost } from '../contracts/room-settings';
import { type RoomAgentSettings, roomSettingsRows } from '../model/room-agent-settings';
import { Button } from '../primitives/button';
import { Input } from '../primitives/input';
import { Textarea } from '../primitives/textarea';

type RoomAgent = { id: string; name: string; mark: ReactNode };

/**
 * What each agent runs with in this room in place of its own settings: its
 * model, advanced settings and instructions for the room. Whoever may change
 * an agent's changes them here; the room's `!agent-settings` command and the
 * agent's own request, approved by its owner, do the same.
 */
export function RoomAgentSettingsSection({
  settings,
  editable,
  agents,
  host,
}: {
  /** The settings by agent id; an agent that runs here as everywhere is missing. */
  settings: Record<string, RoomAgentSettings>;
  /** The agents whose settings for this room the viewer may change. */
  editable: string[];
  /** The room's agents, named and drawn as this app names and draws them. */
  agents: RoomAgent[];
  host: Pick<RoomSettingsHost, 'setAgentRoomSettings' | 'describe'>;
}) {
  const shown = agents.filter(
    (agent) => roomSettingsRows(settings[agent.id]).length > 0 || editable.includes(agent.id)
  );
  return (
    <section id="room-settings-agent-settings" className="flex flex-col gap-3">
      <div className="space-y-0.5">
        <h2 className="text-sm font-semibold text-foreground">Agent settings in this room</h2>
        <p className="text-xs text-foreground-muted">
          An agent can run with another model, effort or extra instructions in this room only.
          Change them here, by asking the agent in the room, or with{' '}
          <code>!agent-settings @agent</code>.
        </p>
      </div>
      {shown.length === 0 ? (
        <p className="text-sm text-foreground-muted">
          Every agent runs here as it does everywhere.
        </p>
      ) : (
        <ul className="flex flex-col gap-3">
          {shown.map((agent) => (
            <AgentSettings
              // Keyed on what is stored, so a change made elsewhere starts the form afresh.
              key={`${agent.id}:${JSON.stringify(settings[agent.id] ?? null)}`}
              agent={agent}
              settings={settings[agent.id]}
              canEdit={editable.includes(agent.id)}
              host={host}
            />
          ))}
        </ul>
      )}
    </section>
  );
}

function AgentSettings({
  agent,
  settings,
  canEdit,
  host,
}: {
  agent: RoomAgent;
  settings: RoomAgentSettings | undefined;
  canEdit: boolean;
  host: Pick<RoomSettingsHost, 'setAgentRoomSettings' | 'describe'>;
}) {
  const rows = roomSettingsRows(settings);
  const savedEffort = settings?.advanced_config?.effort;
  const [editing, setEditing] = useState(false);
  const [model, setModel] = useState(settings?.model ?? '');
  const [effort, setEffort] = useState(typeof savedEffort === 'string' ? savedEffort : '');
  const [instructions, setInstructions] = useState(settings?.instructions ?? '');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function store(next: RoomAgentSettings) {
    setSaving(true);
    setError(null);
    try {
      await host.setAgentRoomSettings(agent.id, next);
      setEditing(false);
    } catch (cause) {
      setError(host.describe(cause, `Could not change ${agent.name}’s settings in this room.`));
    } finally {
      setSaving(false);
    }
  }

  function save() {
    // Advanced settings this form does not show stay as they are.
    const { effort: _effort, ...otherAdvanced } = settings?.advanced_config ?? {};
    void store({
      model: model.trim() || null,
      advanced_config: effort.trim() ? { ...otherAdvanced, effort: effort.trim() } : otherAdvanced,
      instructions: instructions.trim() || null,
    });
  }

  return (
    <li
      aria-label={agent.name}
      className="flex flex-col gap-2 rounded-md border border-border px-3 py-2"
    >
      <div className="flex items-center gap-2">
        <span className="flex min-w-0 flex-1 items-center gap-2 text-sm font-medium text-foreground">
          {agent.mark}
          <span className="truncate">{agent.name}</span>
        </span>
        {canEdit && !editing && (
          <Button type="button" variant="outline" size="xs" onClick={() => setEditing(true)}>
            {rows.length > 0 ? 'Edit' : 'Set for this room'}
          </Button>
        )}
      </div>
      {editing ? (
        <div className="flex flex-col gap-3">
          <Field label="Model" hint="Leave empty for the agent’s own model.">
            <Input
              className="h-8"
              aria-label={`${agent.name}’s model in this room`}
              placeholder="e.g. opus"
              value={model}
              onChange={(e) => setModel(e.target.value)}
            />
          </Field>
          <Field label="Effort" hint="Leave empty for the agent’s own effort.">
            <Input
              className="h-8"
              aria-label={`${agent.name}’s effort in this room`}
              placeholder="e.g. high"
              value={effort}
              onChange={(e) => setEffort(e.target.value)}
            />
          </Field>
          <Field label="Instructions" hint="Added after the agent’s own, in this room only.">
            <Textarea
              rows={3}
              aria-label={`${agent.name}’s instructions in this room`}
              value={instructions}
              onChange={(e) => setInstructions(e.target.value)}
            />
          </Field>
          <div className="flex items-center justify-end gap-2">
            {error !== null && (
              <span role="alert" className="mr-auto text-xs text-destructive">
                {error}
              </span>
            )}
            {rows.length > 0 && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={saving}
                onClick={() => void store({})}
              >
                Reset to its own
              </Button>
            )}
            <Button
              type="button"
              variant="ghost"
              size="sm"
              disabled={saving}
              onClick={() => {
                setEditing(false);
                setError(null);
              }}
            >
              Cancel
            </Button>
            <Button type="button" size="sm" disabled={saving} onClick={save}>
              {saving ? 'Saving…' : 'Save'}
            </Button>
          </div>
        </div>
      ) : rows.length > 0 ? (
        <dl className="grid grid-cols-[140px_1fr] gap-x-4 gap-y-1 text-sm">
          {rows.map(([label, value]) => (
            <div key={label} className="contents">
              <dt className="text-foreground-muted">{label}</dt>
              <dd className="min-w-0 break-words whitespace-pre-wrap text-foreground">{value}</dd>
            </div>
          ))}
        </dl>
      ) : (
        <p className="text-xs text-foreground-muted">Runs here as it does everywhere.</p>
      )}
    </li>
  );
}

function Field({ label, hint, children }: { label: string; hint: string; children: ReactNode }) {
  return (
    <div className="flex flex-col gap-1">
      <span className="text-xs text-foreground-muted">{label}</span>
      {children}
      <span className="text-xs text-foreground-muted">{hint}</span>
    </div>
  );
}
