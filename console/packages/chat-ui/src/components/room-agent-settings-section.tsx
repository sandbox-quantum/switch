import type {
  AgentModelOption,
  RoomAgentSettings,
  RoomSettingField,
} from '@switch-console/switch-client/contracts/room-settings';
import { type ReactNode, useState } from 'react';
import type { RoomSettingsHost } from '../contracts/room-settings';
import {
  advancedConfigFrom,
  advertisedProviders,
  modelsForProvider,
  offeredFields,
  roomSettingsRows,
} from '../model/room-agent-settings';
import { Button } from '../primitives/button';
import { Input } from '../primitives/input';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '../primitives/select';
import { Textarea } from '../primitives/textarea';

type RoomAgent = { id: string; name: string; mark: ReactNode };

/**
 * What each agent runs with in this room in place of its own settings: its
 * provider (for direct agents that advertise selectable models), model,
 * advanced settings and instructions for the room. Whoever may change an
 * agent's changes them here; the room's `!agent-settings` command and the
 * agent's own request, approved by its owner, do the same.
 */
export function RoomAgentSettingsSection({
  settings,
  fields,
  models = {},
  agents,
  host,
}: {
  /** The settings by agent id; an agent that runs here as everywhere is missing. */
  settings: Record<string, RoomAgentSettings>;
  /**
   * The agents whose settings for this room the viewer may change, each with
   * the advanced settings its provider takes for a room (empty for direct agents).
   */
  fields: Record<string, RoomSettingField[]>;
  /** Advertised selectable models per agent id (populated for direct agents). */
  models?: Record<string, AgentModelOption[]>;
  /** The room's agents, named and drawn as this app names and draws them. */
  agents: RoomAgent[];
  host: Pick<RoomSettingsHost, 'setAgentRoomSettings' | 'describe'>;
}) {
  const shown = agents.filter(
    (agent) =>
      roomSettingsRows(settings[agent.id], models[agent.id]).length > 0 || agent.id in fields
  );
  return (
    <section id="room-settings-agent-settings" className="flex flex-col gap-3">
      <div className="space-y-0.5">
        <h2 className="text-sm font-semibold text-foreground">Agent settings in this room</h2>
        <p className="text-xs text-foreground-muted">
          An agent can run with another provider, model, effort or extra instructions in this room
          only. Change them here, by asking the agent in the room, or with{' '}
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
              fields={fields[agent.id] ?? null}
              models={models[agent.id] ?? []}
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
  fields,
  models,
  host,
}: {
  agent: RoomAgent;
  settings: RoomAgentSettings | undefined;
  /** What the viewer may set beside the model and instructions; null for someone who may not change it. */
  fields: RoomSettingField[] | null;
  /** Advertised selectable models for this agent; empty for managed agents. */
  models: AgentModelOption[];
  host: Pick<RoomSettingsHost, 'setAgentRoomSettings' | 'describe'>;
}) {
  const rows = roomSettingsRows(settings, models);
  const offered = offeredFields(fields ?? []);
  const providers = advertisedProviders(models);
  const [editing, setEditing] = useState(false);
  const [provider, setProvider] = useState(settings?.provider ?? '');
  const [model, setModel] = useState(settings?.model ?? '');
  const [advanced, setAdvanced] = useState<Record<string, string>>(() =>
    Object.fromEntries(
      offered.map((field) => {
        const saved = settings?.advanced_config?.[field.key];
        return [field.key, saved === undefined || saved === null ? '' : String(saved)];
      })
    )
  );
  const [instructions, setInstructions] = useState(settings?.instructions ?? '');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const selectableModels = modelsForProvider(models, provider);
  const selectedModelOption = selectableModels.find((entry) => entry.name === model);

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

  function handleProviderChange(next: string) {
    const nextProvider = next === OWN ? '' : next;
    setProvider(nextProvider);
    if (model) {
      const compatible = modelsForProvider(models, nextProvider).some(
        (entry) => entry.name === model
      );
      if (!compatible) setModel('');
    }
  }

  function handleModelChange(next: string) {
    const nextModel = next === OWN ? '' : next;
    setModel(nextModel);
    if (nextModel && !provider && providers.length > 1) {
      const matched = models.find((entry) => entry.name === nextModel);
      if (matched?.provider) setProvider(matched.provider);
    }
  }

  function save() {
    void store({
      ...(providers.length > 0 ? { provider: provider.trim() || null } : {}),
      model: model.trim() || null,
      advanced_config: advancedConfigFrom(settings?.advanced_config ?? {}, offered, advanced),
      instructions: instructions.trim() || null,
    });
  }

  const advancedField = (field: RoomSettingField) => (
    <Field
      key={field.key}
      label={field.label}
      hint={field.help ?? 'Leave empty for the agent’s own.'}
    >
      <AdvancedInput
        field={field}
        label={`${agent.name}’s ${field.label} in this room`}
        value={advanced[field.key] ?? ''}
        onChange={(value) => setAdvanced({ ...advanced, [field.key]: value })}
      />
    </Field>
  );
  // How hard the agent thinks is asked for with the model; the rest is rarer.
  const main = offered.filter((field) => MAIN_FIELDS.has(field.key));
  const more = offered.filter((field) => !MAIN_FIELDS.has(field.key));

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
        {fields !== null && !editing && (
          <Button type="button" variant="outline" size="xs" onClick={() => setEditing(true)}>
            {rows.length > 0 ? 'Edit' : 'Set for this room'}
          </Button>
        )}
      </div>
      {editing ? (
        <div className="flex flex-col gap-3">
          {providers.length > 0 && (
            <Field label="Provider" hint="Leave empty for the agent’s own provider.">
              <Select
                value={provider || OWN}
                onValueChange={(next) => handleProviderChange(next as string)}
              >
                <SelectTrigger
                  className="w-full"
                  aria-label={`${agent.name}’s provider in this room`}
                >
                  <SelectValue>{provider || 'The agent’s own'}</SelectValue>
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value={OWN}>The agent’s own</SelectItem>
                  {providers.map((p) => (
                    <SelectItem key={p} value={p}>
                      {p}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </Field>
          )}
          <Field label="Model" hint="Leave empty for the agent’s own model.">
            {models.length > 0 ? (
              <Select
                value={model || OWN}
                onValueChange={(next) => handleModelChange(next as string)}
              >
                <SelectTrigger className="w-full" aria-label={`${agent.name}’s model in this room`}>
                  <SelectValue>
                    {selectedModelOption?.display_name ??
                      selectedModelOption?.name ??
                      (model || 'The agent’s own')}
                  </SelectValue>
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value={OWN}>The agent’s own</SelectItem>
                  {selectableModels.map((entry) => (
                    <SelectItem key={`${entry.provider ?? ''}:${entry.name}`} value={entry.name}>
                      {entry.display_name ?? entry.name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            ) : (
              <Input
                className="h-8"
                aria-label={`${agent.name}’s model in this room`}
                placeholder="e.g. opus"
                value={model}
                onChange={(e) => setModel(e.target.value)}
              />
            )}
          </Field>
          {main.map(advancedField)}
          <Field label="Instructions" hint="Added after the agent’s own, in this room only.">
            <Textarea
              rows={3}
              aria-label={`${agent.name}’s instructions in this room`}
              value={instructions}
              onChange={(e) => setInstructions(e.target.value)}
            />
          </Field>
          {more.length > 0 && (
            <details className="flex flex-col gap-3">
              <summary className="cursor-pointer text-xs text-foreground-muted">
                More settings
              </summary>
              <div className="flex flex-col gap-3 pt-3">{more.map(advancedField)}</div>
            </details>
          )}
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

/** The advanced settings offered beside the model: each provider's own name for effort. */
const MAIN_FIELDS = new Set(['effort', 'variant']);

/** The unset choice of a select: the agent's own value, as it runs everywhere. */
const OWN = '__own__';

function AdvancedInput({
  field,
  label,
  value,
  onChange,
}: {
  field: RoomSettingField;
  label: string;
  value: string;
  onChange: (value: string) => void;
}) {
  if (field.type !== 'select')
    return (
      <Input
        className="h-8"
        aria-label={label}
        type={field.type === 'number' ? 'number' : 'text'}
        placeholder={field.placeholder ?? undefined}
        value={value}
        onChange={(e) => onChange(e.target.value)}
      />
    );
  const choices = (field.options ?? []).filter((option) => option.value !== '');
  const chosen = choices.find((option) => option.value === value);
  return (
    <Select
      value={value || OWN}
      onValueChange={(next) => onChange(next === OWN ? '' : (next as string))}
    >
      <SelectTrigger className="w-full" aria-label={label}>
        {/* A stored value the provider no longer lists still shows as itself. */}
        <SelectValue>{chosen?.label ?? (value || 'The agent’s own')}</SelectValue>
      </SelectTrigger>
      <SelectContent>
        <SelectItem value={OWN}>The agent’s own</SelectItem>
        {choices.map((option) => (
          <SelectItem key={option.value} value={option.value}>
            {option.label}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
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
