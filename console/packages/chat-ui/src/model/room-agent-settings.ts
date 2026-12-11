/** What an agent runs with in one room in place of its own settings, as the server gives it. */
export type RoomAgentSettings = {
  model?: string | null;
  advanced_config?: Record<string, unknown>;
  instructions?: string | null;
};

/**
 * An agent's settings of its own in a room as labelled values, in the order a
 * person reads them: the model, each advanced setting, then its instructions
 * for the room. Empty for an agent that runs there as it does everywhere.
 */
export function roomSettingsRows(settings: RoomAgentSettings | undefined): [string, string][] {
  if (!settings) return [];
  const rows: [string, string][] = [];
  if (settings.model) rows.push(['Model', settings.model]);
  for (const [key, value] of Object.entries(settings.advanced_config ?? {}))
    rows.push([
      key.charAt(0).toUpperCase() + key.slice(1),
      typeof value === 'string' ? value : JSON.stringify(value),
    ]);
  if (settings.instructions) rows.push(['Instructions', settings.instructions]);
  return rows;
}
