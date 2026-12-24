import type { AddressingPolicy, AddressingRule } from '../contracts/switch-servers';
import type { RuleSuggestion } from './console-links';

/** Something a rule can name, as the addressing editor offers it. */
type Choice = { id: string; label: string };

/** What the workspace has for a suggested rule to name. */
export type SuggestionChoices = {
  rooms: readonly Choice[];
  roomGroups: readonly Choice[];
  users: readonly Choice[];
  agents: readonly Choice[];
};

/** Who is looking at the agent's setting, as far as a suggestion goes. */
export type SuggestionViewer = {
  /** They may not change the policy at all. */
  readOnly: boolean;
  /** They may let more people or agents talk to the agent. */
  canWiden: boolean;
};

/** A suggested rule, ready to show as a draft, with what it names in words. */
export type ResolvedSuggestion = {
  rule: AddressingRule;
  /** The people and agents it lets in, by name; empty when it lets anyone in. */
  subjects: string[];
  /** The rooms by name. */
  rooms: string[];
  /** The room groups by name; with no rooms either, every room. */
  roomGroups: string[];
};

export type SuggestionResult =
  | { ok: true; suggestion: ResolvedSuggestion }
  | { ok: false; reasons: string[] };

/**
 * The rule an `agent-rule` link suggests, checked against what the workspace
 * has now: every id must name something here, and every username exactly one
 * chat account. A suggestion is refused with every reason, never applied in
 * part, when it is stale, cannot say whom it means, would do nothing on an
 * agent anyone may already talk to, or is shown to someone who may not make
 * the change.
 */
export function resolveRuleSuggestion(
  suggested: RuleSuggestion,
  choices: SuggestionChoices,
  saved: AddressingPolicy | null,
  viewer: SuggestionViewer
): SuggestionResult {
  if (viewer.readOnly) {
    return { ok: false, reasons: ["You can't change who can talk to this agent."] };
  }
  if (!viewer.canWiden) {
    return {
      ok: false,
      reasons: ['Only its owner can let more people or agents talk to this agent.'],
    };
  }
  if (saved === null || saved.rules.length === 0) {
    return {
      ok: false,
      reasons: ["Anyone in this agent's rooms can already talk to it, so the rule adds nothing."],
    };
  }
  const reasons: string[] = [];
  const byId = (list: readonly Choice[], ids: string[], what: string): Choice[] =>
    ids.flatMap((id) => {
      const found = list.find((choice) => choice.id === id);
      if (found === undefined) reasons.push(`No ${what} with the id "${id}" is in this workspace.`);
      return found === undefined ? [] : [found];
    });
  const users = byId(choices.users, suggested.users, 'chat account');
  for (const written of suggested.usernames) {
    const name = bareName(written);
    const matches = choices.users.filter((choice) => bareName(choice.label) === name);
    if (matches.length === 1) users.push(matches[0]!);
    else if (matches.length === 0) {
      reasons.push(`No chat account named "${written}" is in this workspace.`);
    } else {
      reasons.push(
        `${matches.length} chat accounts in this workspace are named "${written}", so the link cannot say which one it means.`
      );
    }
  }
  const agents = byId(choices.agents, suggested.agents, 'agent');
  const rooms = byId(choices.rooms, suggested.rooms, 'room');
  const roomGroups = byId(choices.roomGroups, suggested.roomGroups, 'room group');
  if (reasons.length > 0) return { ok: false, reasons };

  const roomIds = unique(rooms.map((choice) => choice.id));
  const groupIds = unique(roomGroups.map((choice) => choice.id));
  return {
    ok: true,
    suggestion: {
      rule: {
        rooms: roomIds.length > 0 ? roomIds : '*',
        room_groups: groupIds.length > 0 ? groupIds : '*',
        users: suggested.anyone ? '*' : unique(users.map((choice) => choice.id)),
        agents: suggested.anyone ? '*' : unique(agents.map((choice) => choice.id)),
        owner: false,
        owner_agents: false,
      },
      subjects: unique([...users, ...agents].map((choice) => choice.label)),
      rooms: unique(rooms.map((choice) => choice.label)),
      roomGroups: unique(roomGroups.map((choice) => choice.label)),
    },
  };
}

/** A chat username as people write it: with or without its `@`, in any case. */
function bareName(name: string): string {
  return name.trim().replace(/^@/, '').toLowerCase();
}

function unique(values: string[]): string[] {
  return [...new Set(values)];
}
