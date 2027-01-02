import type {
  AgentModelOption,
  RoomAgentSettings,
  RoomSettingField,
} from '@switch-console/switch-client/contracts/room-settings';

/**
 * An agent's settings of its own in a room as labelled values, in the order a
 * person reads them: the provider, model, each advanced setting, then its
 * instructions for the room. Empty for an agent that runs there as it does
 * everywhere.
 */
export function roomSettingsRows(
  settings: RoomAgentSettings | undefined,
  models?: AgentModelOption[]
): [string, string][] {
  if (!settings) return [];
  const rows: [string, string][] = [];
  if (settings.provider) rows.push(['Provider', settings.provider]);
  if (settings.model) {
    const matched = models?.find(
      (entry) =>
        entry.name === settings.model &&
        (!settings.provider || !entry.provider || entry.provider === settings.provider)
    );
    rows.push(['Model', matched?.display_name ?? settings.model]);
  }
  for (const [key, value] of Object.entries(settings.advanced_config ?? {}))
    rows.push([
      key.charAt(0).toUpperCase() + key.slice(1),
      typeof value === 'string' ? value : JSON.stringify(value),
    ]);
  if (settings.instructions) rows.push(['Instructions', settings.instructions]);
  return rows;
}

/** Distinct non-empty providers advertised by `models`, in advertised order. */
export function advertisedProviders(models: AgentModelOption[]): string[] {
  const seen: string[] = [];
  for (const entry of models) {
    const provider = entry.provider?.trim();
    if (provider && !seen.includes(provider)) seen.push(provider);
  }
  return seen;
}

/** Models from `models` matching `provider` (or all models when `provider` is empty). */
export function modelsForProvider(
  models: AgentModelOption[],
  provider: string
): AgentModelOption[] {
  const trimmed = provider.trim();
  if (!trimmed) return models;
  return models.filter((entry) => entry.provider?.trim() === trimmed);
}

/** The fields a room's form can offer as one control each: a choice, text or a number. */
export function offeredFields(fields: RoomSettingField[]): RoomSettingField[] {
  return fields.filter(
    (field) =>
      (field.type === 'select' && (field.options?.length ?? 0) > 0) ||
      field.type === 'text' ||
      field.type === 'number'
  );
}

/**
 * `current` advanced settings with the form's `values` over them: an offered
 * field left empty is unset, a number is stored as one, and whatever the form
 * does not offer stays as it is.
 */
export function advancedConfigFrom(
  current: Record<string, unknown>,
  fields: RoomSettingField[],
  values: Record<string, string>
): Record<string, unknown> {
  const next = { ...current };
  for (const field of offeredFields(fields)) {
    const value = (values[field.key] ?? '').trim();
    if (!value) delete next[field.key];
    else next[field.key] = field.type === 'number' ? Number(value) : value;
  }
  return next;
}
