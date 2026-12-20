import type {
  DefaultRoutingMode,
  RoomRouting,
  RoutingAgent,
  RoutingMode,
} from '@switch-console/switch-client/contracts/room-settings';

/** Each routing mode's name, the same in every surface and in `!routing`'s replies. */
export const ROUTING_MODE_LABELS = {
  auto_route: 'Auto-route',
  follow_ups: 'Follow-ups',
  mentions_only: 'Mentions only',
  one_agent: 'One agent',
} as const satisfies Record<RoutingMode, string>;

/** What each mode does with a message that tags no agent, in a line. */
export const ROUTING_MODE_HINTS = {
  auto_route: 'Switch picks the agent best placed to answer, or nobody.',
  follow_ups: 'A reply goes to the agent the person was just talking with.',
  mentions_only: 'Nobody gets it. Only a message that tags an agent reaches one.',
  one_agent: 'One agent you choose gets every message that tags nobody.',
} as const satisfies Record<RoutingMode, string>;

/** The modes a room may choose, in the order they are offered. */
export const ROUTING_MODES = [
  'auto_route',
  'follow_ups',
  'mentions_only',
  'one_agent',
] as const satisfies readonly RoutingMode[];

/** The modes a workspace may make its default, in the order they are offered. */
export const DEFAULT_ROUTING_MODES = [
  'auto_route',
  'follow_ups',
  'mentions_only',
] as const satisfies readonly DefaultRoutingMode[];

/** What a room's routing control has selected: a mode of its own, or the workspace default. */
export type RoomRoutingSelection = RoutingMode | 'default';

/** The control's selection for a room as the server holds it. */
export function routingSelection(routing: RoomRouting): RoomRoutingSelection {
  return routing.source === 'own' ? routing.mode : 'default';
}

/**
 * The "Workspace default" choice's name: with what it currently comes to
 * while the room follows it, since the room's own `mode` then is the
 * default's. A room with its own choice can't see the default, so it is
 * named without.
 */
export function defaultChoiceLabel(routing: RoomRouting): string {
  return routing.source === 'own'
    ? 'Workspace default'
    : `Workspace default (currently ${ROUTING_MODE_LABELS[routing.mode]})`;
}

/** A mode with the agent One agent names: "One agent: helper". */
export function modeText(mode: RoutingMode, agent: RoutingAgent | null): string {
  return mode === 'one_agent' && agent !== null
    ? `${ROUTING_MODE_LABELS.one_agent}: ${agent.name}`
    : ROUTING_MODE_LABELS[mode];
}

/** Which setting applies to the room and what it comes to, in a sentence. */
export function routingSourceText(routing: RoomRouting): string {
  const now = modeText(routing.mode, routing.agent);
  switch (routing.source) {
    case 'own':
      return `${now}. This room’s own choice.`;
    case 'workspace_default':
      return `${now}. This room follows the workspace default.`;
    case 'server_default':
      return `${now}. This room follows the default this server sets, since the workspace hasn’t chosen one.`;
  }
}

/**
 * The agents One agent and the triage picker offer: the room's own, with an
 * agent the setting names that has since left the room kept on the list, so
 * the setting stays visible.
 */
export function agentChoices(
  agents: readonly RoutingAgent[],
  named: RoutingAgent | null
): RoutingAgent[] {
  if (named === null || agents.some((agent) => agent.id === named.id)) return [...agents];
  return [...agents, named];
}
