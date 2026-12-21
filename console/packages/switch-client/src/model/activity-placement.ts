import type { ChatApproval } from '../contracts/activity';
import type { ChatMessage } from '../contracts/chats';
import {
  foldTurnEndNotices,
  placeRequests,
  placeTurns,
  splitTurn,
  type TurnActivity,
} from './activity-join';

/** What placing needs of an agent's activity in a room: whose it is, and its turns by the message each answers. */
export type PlacedActivity = { agentId: string; turns: () => Map<string, TurnActivity> };

export type ActivityPlacement<A extends PlacedActivity> = {
  /** Each message's turns: the ones it started. */
  turnsByMessage: Map<string, { activity: A; turn: TurnActivity }[]>;
  /** Each turn's work log, in parts by the message each part shows under (`splitTurn`). */
  blocksByAnchor: Map<
    string,
    { activity: A; turn: TurnActivity; withReasoning: boolean; last: boolean }[]
  >;
  /** Requests shown after the agent's text that led up to them rather than with their turn. */
  requestsByAnchor: Map<string, { activity: A; requests: ChatApproval[] }[]>;
  /** Each turn's requests that stay in its work log, by `agentId:turnId`. */
  blockRequests: Map<string, ChatApproval[]>;
  /** Turn-end notices shown on their turn's status row, by message id → `agentId:turnId`. */
  foldedNotices: Map<string, string>;
};

/**
 * Where every agent's work shows in a room's conversation: each turn under
 * the message it answers, split around the agent's own messages so it reads
 * in the order it worked, with its requests beside it.
 */
export function placeActivity<A extends PlacedActivity>(
  messages: readonly ChatMessage[],
  activities: readonly A[]
): ActivityPlacement<A> {
  const placement: ActivityPlacement<A> = {
    turnsByMessage: new Map(),
    blocksByAnchor: new Map(),
    requestsByAnchor: new Map(),
    blockRequests: new Map(),
    foldedNotices: new Map(),
  };
  for (const activity of activities) {
    const bound = activity.turns();
    for (const [messageId, turn] of bound) {
      const list = placement.turnsByMessage.get(messageId) ?? [];
      list.push({ activity, turn });
      placement.turnsByMessage.set(messageId, list);
    }
    for (const [anchorId, turns] of placeTurns(messages, activity.agentId, bound)) {
      for (const turn of turns) {
        const parts = splitTurn(messages, activity.agentId, bound, anchorId, turn);
        // The part that carries the turn's state, and the requests placed with it.
        const blockAnchor = parts[parts.length - 1].anchorId;
        parts.forEach((part, index) =>
          placement.blocksByAnchor.set(part.anchorId, [
            ...(placement.blocksByAnchor.get(part.anchorId) ?? []),
            {
              activity,
              turn: part.turn,
              withReasoning: part.reasoning,
              last: index === parts.length - 1,
            },
          ])
        );
        for (const [requestAnchor, requests] of placeRequests(
          messages,
          activity.agentId,
          bound,
          anchorId,
          turn
        )) {
          if (requestAnchor === blockAnchor)
            placement.blockRequests.set(`${activity.agentId}:${turn.turnId}`, requests);
          else
            placement.requestsByAnchor.set(requestAnchor, [
              ...(placement.requestsByAnchor.get(requestAnchor) ?? []),
              { activity, requests },
            ]);
        }
      }
    }
    for (const [noticeId, turnId] of foldTurnEndNotices(messages, activity.agentId, bound))
      placement.foldedNotices.set(noticeId, `${activity.agentId}:${turnId}`);
  }
  return placement;
}
