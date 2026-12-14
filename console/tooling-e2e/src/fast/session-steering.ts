import { expect } from 'vitest';
import { SwitchHttpError, errorDetail } from '../clients/switch-client.ts';
import type { FastScenario } from './scenario.ts';

async function statusOf(call: () => Promise<unknown>): Promise<[number, string]> {
  try {
    await call();
  } catch (error) {
    if (error instanceof SwitchHttpError) return [error.status, errorDetail(error.body)];
    throw error;
  }
  return [200, ''];
}

/**
 * Mid-turn steering, turn & activity item lifecycle, strict wire-contract
 * validation, and interactive approval authorization & single-settlement over
 * the live agent and gateway HTTP routes.
 *
 * @property steering.capability-respected
 * @property steering.order-preserved
 * @property steering.turn-end-race-no-loss
 * @property steering.work-markers-cleared
 * @property session.item-revision-monotonic
 * @property session.turn-ended-terminal
 * @property session.contract-strict-no-provider-leak
 * @property session.approval-authz
 * @property session.approval-single-settlement
 */
export const sessionSteeringAndApprovals: FastScenario = {
  header: {
    id: 'session-steering-and-approvals',
    covers: [
      'GET /gateway/chats/{room_id}/activity',
      'GET /gateway/agent-sessions/approvals',
      'POST /gateway/agent-sessions/{agent_id}/{session_id}/approvals/{request_id}/answer',
    ],
    lane: 'fast',
    environments: ['ephemeral'],
    owner: 'platform',
    requires: [],
  },
  async run({ fixtures, names, switchClient }) {
    const agent = await switchClient.registerAgentAsUser({
      name: names.name('steer'),
      description: `Switch end-to-end harness steering agent (run ${names.runId}).`,
    });
    fixtures.defer(`the steering agent ${agent.name}`, () =>
      switchClient.deleteAgentByName(agent.name)
    );
    const roomId = await switchClient.createDirectChat(agent.id);
    fixtures.defer(`the steering chat room ${roomId}`, async () => {
      const [code, detail] = await statusOf(() => switchClient.deleteRoom(roomId));
      if (code !== 200 && code !== 404) throw new Error(`${code}: ${detail}`);
    });

    const sessionId = `sess-${crypto.randomUUID().slice(0, 8)}`;
    const turn1 = 'turn-1';
    const turn2 = 'turn-2';
    const nowIso = new Date().toISOString();
    const activityPath = `/agent-sessions/${encodeURIComponent(sessionId)}/activity`;

    // 1. Strict contract: unknown provider-native field is rejected with 422.
    const extraKey = await switchClient.agentAttempt(agent, 'POST', activityPath, {
      turn_id: turn1,
      item_id: 'turn',
      kind: 'turn',
      revision: 1,
      status: 'running',
      title: '',
      text: '',
      command_id: null,
      room_id: roomId,
      thread_id: null,
      message_id: null,
      occurred_at: nowIso,
      provider_native_blob: { secret: true },
    });
    expect(extraKey.status, `unknown key should be rejected (${extraKey.detail})`).toBe(422);

    // 2. Capability/delivery rule: non-user-message item with delivery is rejected.
    const badDelivery = await switchClient.agentAttempt(agent, 'POST', activityPath, {
      turn_id: turn1,
      item_id: 'tool-bad',
      kind: 'tool-activity',
      revision: 1,
      status: 'in-progress',
      title: 'run',
      text: '',
      command_id: null,
      room_id: roomId,
      thread_id: null,
      message_id: null,
      occurred_at: nowIso,
      delivery: 'steered',
    });
    expect(
      [400, 422],
      `delivery on non-user-message should be refused (${badDelivery.detail})`
    ).toContain(badDelivery.status);

    // 3. Start turn-1 and steer two messages in order, with duplicate replay.
    const postItem = async (body: Record<string, unknown>): Promise<boolean> => {
      const res = await switchClient.agentAttempt(agent, 'POST', activityPath, body);
      expect(res.status, `activity report failed: ${res.detail}`).toBe(200);
      return true;
    };

    await postItem({
      turn_id: turn1,
      item_id: 'turn',
      kind: 'turn',
      revision: 1,
      status: 'running',
      title: '',
      text: '',
      command_id: null,
      room_id: roomId,
      thread_id: null,
      message_id: 'm-root',
      occurred_at: nowIso,
    });
    await postItem({
      turn_id: turn1,
      item_id: 'msg-1',
      kind: 'user-message',
      revision: 1,
      status: 'completed',
      title: '',
      text: 'first steer',
      command_id: null,
      room_id: roomId,
      thread_id: null,
      message_id: 'm-steer-1',
      occurred_at: nowIso,
      delivery: 'steered',
    });
    await postItem({
      turn_id: turn1,
      item_id: 'msg-2',
      kind: 'user-message',
      revision: 1,
      status: 'completed',
      title: '',
      text: 'second steer',
      command_id: null,
      room_id: roomId,
      thread_id: null,
      message_id: 'm-steer-2',
      occurred_at: nowIso,
      delivery: 'steered',
    });
    // Replay msg-1 at same revision (must not duplicate) and tool-1 at rev 2 then stale rev 1.
    await postItem({
      turn_id: turn1,
      item_id: 'msg-1',
      kind: 'user-message',
      revision: 1,
      status: 'completed',
      title: '',
      text: 'first steer replay',
      command_id: null,
      room_id: roomId,
      thread_id: null,
      message_id: 'm-steer-1',
      occurred_at: nowIso,
      delivery: 'steered',
    });
    await postItem({
      turn_id: turn1,
      item_id: 'tool-1',
      kind: 'tool-activity',
      revision: 2,
      status: 'completed',
      title: 'v2',
      text: '',
      command_id: null,
      room_id: roomId,
      thread_id: null,
      message_id: null,
      occurred_at: nowIso,
    });
    await postItem({
      turn_id: turn1,
      item_id: 'tool-1',
      kind: 'tool-activity',
      revision: 1,
      status: 'in-progress',
      title: 'stale-v1',
      text: '',
      command_id: null,
      room_id: roomId,
      thread_id: null,
      message_id: null,
      occurred_at: nowIso,
    });

    const active = await switchClient.roomActivity(roomId);
    const steeredMsgs = active.items
      .filter((i) => i.turnId === turn1 && i.kind === 'user-message' && i.delivery === 'steered')
      .map((i) => i.messageId);
    expect(steeredMsgs, 'steered messages preserve arrival order with no duplicates').toEqual([
      'm-steer-1',
      'm-steer-2',
    ]);
    const tool1 = active.items.find((i) => i.turnId === turn1 && i.itemId === 'tool-1');
    expect(tool1?.revision, 'stale revision must not regress stored item').toBe(2);
    expect(tool1?.status).toBe('completed');

    // 4. End turn-1, verify stale running report is ignored, and land a post-end message on turn-2.
    await postItem({
      turn_id: turn1,
      item_id: 'turn',
      kind: 'turn',
      revision: 2,
      status: 'completed',
      title: '',
      text: '',
      command_id: null,
      room_id: roomId,
      thread_id: null,
      message_id: 'm-root',
      occurred_at: nowIso,
    });
    await postItem({
      turn_id: turn1,
      item_id: 'turn',
      kind: 'turn',
      revision: 1,
      status: 'running',
      title: '',
      text: '',
      command_id: null,
      room_id: roomId,
      thread_id: null,
      message_id: 'm-root',
      occurred_at: nowIso,
    });
    await postItem({
      turn_id: turn2,
      item_id: 'turn',
      kind: 'turn',
      revision: 1,
      status: 'running',
      title: '',
      text: '',
      command_id: null,
      room_id: roomId,
      thread_id: null,
      message_id: 'm-after-end',
      occurred_at: nowIso,
    });

    const afterEnd = await switchClient.roomActivity(roomId);
    expect(
      afterEnd.items.find((i) => i.turnId === turn1 && i.itemId === 'turn')?.status,
      'ended turn must remain terminal against stale reports'
    ).toBe('completed');
    expect(
      afterEnd.items.find((i) => i.turnId === turn2 && i.itemId === 'turn')?.status,
      'subsequent turn receives message arriving after turn-1 ended'
    ).toBe('running');

    // 5. Approval authz and single-settlement.
    const requestId = `req-${crypto.randomUUID().slice(0, 8)}`;
    const expiresAt = new Date(Date.now() + 3600_000).toISOString();
    const opened = await switchClient.agentAttempt(
      agent,
      'POST',
      `/agent-sessions/${encodeURIComponent(sessionId)}/approvals`,
      {
        request_id: requestId,
        turn_id: turn2,
        kind: 'approval',
        title: 'Run command?',
        detail: null,
        options: [
          { id: 'yes', label: 'Approve', decision: 'accept' },
          { id: 'no', label: 'Decline', decision: 'decline' },
        ],
        questions: [],
        room_id: roomId,
        thread_id: null,
        expires_at: expiresAt,
      }
    );
    expect(opened.status, `open approval failed: ${opened.detail}`).toBe(200);

    const openList = await switchClient.openApprovals();
    expect(
      openList.some((r) => r.requestId === requestId && r.state === 'open'),
      'owner should see the open approval request'
    ).toBe(true);

    // Non-owner workspace member cannot answer an owner-only agent's approval.
    const bystander = await fixtures.account('appr-bystander');
    const [unauthStatus] = await statusOf(() =>
      bystander.client.answerApproval(agent.id, sessionId, requestId, 'yes')
    );
    expect(unauthStatus, 'unauthorized member answering approval').toBe(403);

    // Invalid option is rejected.
    const [badOptStatus] = await statusOf(() =>
      switchClient.answerApproval(agent.id, sessionId, requestId, 'invalid-option')
    );
    expect([400, 422], 'invalid approval option should be refused').toContain(badOptStatus);

    // Owner's valid answer settles the request once.
    const settled = await switchClient.answerApproval(agent.id, sessionId, requestId, 'yes');
    expect(settled.state).toBe('answered');
    expect(settled.answer).toBe('yes');

    // A conflicting second answer is refused (single settlement).
    const [secondStatus] = await statusOf(() =>
      switchClient.answerApproval(agent.id, sessionId, requestId, 'no')
    );
    expect([400, 409], 'second conflicting approval answer should be refused').toContain(
      secondStatus
    );
  },
};
