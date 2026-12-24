/** Each line that has something in it, after `lead`, as one message. */
function message(lead: string, lines: [label: string, value: string][]): string {
  const filled = lines
    .map(([label, value]) => [label, value.trim()] as const)
    .filter(([, value]) => value !== '')
    .map(([label, value]) => `${label}: ${value}`);
  return [lead, ...filled].join('\n');
}

/** What switch-buddy is asked from the New agent dialog, with what was typed there so far. */
export function newAgentMessage(typed: { name: string; description: string }): string {
  return message('Help me create a new agent.', [
    ['Name', typed.name],
    ["What it's for", typed.description],
  ]);
}

/** What switch-buddy is asked from the New room dialog, with what was filled in there so far. */
export function newRoomMessage(typed: {
  name: string;
  participants: string[];
  description: string;
  instructions: string;
}): string {
  return message('Help me set up a new room.', [
    ['Name', typed.name],
    ['Who should be in it', typed.participants.join(', ')],
    ["What it's for", typed.description],
    ['Instructions for its agents', typed.instructions],
  ]);
}

/** What switch-buddy is asked from the Templates page. */
export const NEW_TEMPLATE_MESSAGE = 'Help me create a template.';
