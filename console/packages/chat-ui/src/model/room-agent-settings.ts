/** What an agent runs with in one room in place of its own settings, as the server gives it. */
export type RoomAgentSettings = {
  model?: string | null;
  advanced_config?: Record<string, unknown>;
  instructions?: string | null;
};

/**
 * An agent's settings of its own in a room, one short phrase each, for the
 * room's roster. Empty for an agent that runs there as it does everywhere.
 */
export function roomSettingsPhrases(settings: RoomAgentSettings | undefined): string[] {
  if (!settings) return [];
  const phrases: string[] = [];
  if (settings.model) phrases.push(`model ${settings.model}`);
  for (const [key, value] of Object.entries(settings.advanced_config ?? {}))
    phrases.push(`${key} ${typeof value === 'string' ? value : JSON.stringify(value)}`);
  if (settings.instructions) phrases.push('instructions of its own');
  return phrases;
}
