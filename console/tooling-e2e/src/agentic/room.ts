import { stringify } from 'yaml';
import {
  MattermostClient,
  type MattermostUser,
} from '../clients/mattermost-client.ts';
import { SlackSimClient } from '../clients/slack-sim-client.ts';
import type { AgentRef, RoomDetail } from '../clients/switch-client.ts';
import type { NameScope } from '../core/run.ts';
import { message } from '../core/suite.ts';
import { waitForBridgeReady } from '../fixtures/fixtures.ts';
import {
  AGENT_INSTRUCTIONS,
  createOnController,
  waitForSession,
  type Harness,
} from '../provider/harness.ts';
import { MattermostPlatform, type ChatPlatform, type PlatformActor } from './platform.ts';
import { slackAuthorKeyForAgent, SlackPlatform } from './slack-platform.ts';
import type { AgenticScenario, RoomSpec, RoutingMode } from './scenario-file.ts';

/**
 * Provisioning for an agentic scenario:
 * - Single-actor scenarios reuse the lane's agent and human (and optionally
 *   provision one dedicated room from `scenario.room`).
 * - Multi-actor / multi-room scenarios provision additional Mattermost human
 *   accounts, additional real managed agents on `agent-controller`, and one or
 *   more dedicated rooms with optional per-room routing modes, tearing every
 *   created resource down in reverse order on exit.
 */

export interface ScenarioRoom {
  harness: Harness;
  remove: (log: (message: string) => void) => Promise<void>;
}

export interface ProvisionedAgent {
  id: string;
  agent: AgentRef;
  bot: MattermostUser | null;
}

export interface ProvisionedRoom {
  id: string;
  room: RoomDetail;
  channel: { id: string; name?: string };
  /** Platform author id (Mattermost bot user id or `slack-agent:<name>`) -> logical agent id. */
  agentsByBotId: Map<string, string>;
  /** Logical human ids who are members of this room's channel. */
  humanIds: string[];
  setupMessages: string[];
}

export interface ScenarioEnvironment {
  platform: ChatPlatform;
  humans: Map<string, PlatformActor>;
  agents: Map<string, ProvisionedAgent>;
  rooms: Map<string, ProvisionedRoom>;
  defaultRoomId: string;
  defaultHumanId: string;
  defaultAgentId: string;
  /** True when the scenario reused the lane's shared room (named under the setup scope tag). */
  usesSharedRoom: boolean;
  /** Every Switch agent name participating in this scenario (for usage/spend tracking). */
  agentNames: Set<string>;
  remove: (log: (message: string) => void) => Promise<void>;
}

const API_ROUTING_MODE: Record<RoutingMode, 'mentions_only' | 'follow_ups' | 'auto_route'> = {
  mentions: 'mentions_only',
  'follow-ups': 'follow_ups',
  'auto-route': 'auto_route',
};

export async function provisionScenarioRoom(
  base: Harness,
  scenario: AgenticScenario,
  names: NameScope,
  sessionDeadlineMs: number
): Promise<ScenarioRoom> {
  if (scenario.room === null) throw new Error(`${scenario.header.id} declares no room`);
  const { switch: switchClient, mattermost } = base;
  const bridge = await switchClient.defaultBridge('mattermost');
  const document = {
    room: {
      description: `${scenario.header.id}: Switch end-to-end agentic scenario (run ${base.runId}). Safe to delete.`,
      ...scenario.room,
      name: names.name('room'),
      bridge: bridge.displayName,
      agents: [base.agent.name, base.witness.name],
      users: [base.human.username],
    },
  };
  const room = await switchClient.createRoomFromYaml(stringify(document));
  const channelId = room.externalChannelId;
  const remove = async (log: (message: string) => void): Promise<void> => {
    try {
      await switchClient.deleteRoom(room.id);
    } catch (error) {
      log(`could not delete room ${room.name} (${room.id}) — delete it by hand: ${message(error)}`);
    }
    if (channelId === null) return;
    try {
      const left = await mattermost.getChannel(channelId);
      if (!left.delete_at) await mattermost.archiveChannel(channelId);
    } catch (error) {
      log(
        `could not archive Mattermost channel ${channelId} of room ${room.name} — archive it by hand: ${message(error)}`
      );
    }
  };
  try {
    if (channelId === null) {
      throw new Error(`Room ${room.id} was provisioned without a Mattermost channel.`);
    }
    const channel = await mattermost.getChannel(channelId);
    await waitForBridgeReady({
      switchClient,
      mattermost,
      agent: base.witness,
      room,
      channel,
      runId: base.runId,
    });
    const harness: Harness = { ...base, room, channel };
    await waitForSession(harness, sessionDeadlineMs);
    return { harness, remove };
  } catch (error) {
    await remove(console.warn);
    throw error;
  }
}

async function provisionSlackScenarioEnvironment(
  base: Harness,
  scenario: AgenticScenario,
  names: NameScope,
  sessionDeadlineMs: number
): Promise<ScenarioEnvironment> {
  const { switch: switchClient, env } = base;
  if (!env.slackSimUrl) {
    throw new Error(`Scenario '${scenario.header.id}' requires SLACK_SIM_URL.`);
  }
  const sim = new SlackSimClient(env.slackSimUrl);
  const health = await sim.health();
  const platform = new SlackPlatform(sim, health.bot_user_id);
  const cleanupSteps: { label: string; fn: () => Promise<void> }[] = [];

  const remove = async (log: (message: string) => void): Promise<void> => {
    for (const step of [...cleanupSteps].reverse()) {
      try {
        await step.fn();
      } catch (error) {
        log(`cleanup failed for ${step.label}: ${message(error)}`);
      }
    }
  };

  try {
    const humans = new Map<string, PlatformActor>();
    const humanSpecs =
      scenario.humans.length > 0
        ? scenario.humans
        : [{ id: 'human', persona: scenario.persona, goal: scenario.goal, role: 'cooperative' as const }];

    for (let i = 0; i < humanSpecs.length; i++) {
      const spec = humanSpecs[i]!;
      const created = await sim.createUser(names.name(`sh${i + 1}`), spec.id);
      platform.registerActor(created.id);
      humans.set(spec.id, { id: spec.id, username: created.name, userId: created.id });
    }

    const agents = new Map<string, ProvisionedAgent>();
    const agentSpecs = scenario.agents.length > 0 ? scenario.agents : [{ id: 'agent' }];
    for (let i = 0; i < agentSpecs.length; i++) {
      const spec = agentSpecs[i]!;
      if (i === 0 && spec.instructions === undefined) {
        agents.set(spec.id, { id: spec.id, agent: base.agent, bot: null });
        continue;
      }
      const controllerId = env.provider.controllerId;
      if (controllerId === null) {
        throw new Error(
          `Scenario '${scenario.header.id}' requires agent-controller for '${spec.id}'.`
        );
      }
      const created = await createOnController(
        switchClient,
        env,
        names.name(`sa${i + 1}`),
        base.runId,
        controllerId,
        spec.instructions ?? AGENT_INSTRUCTIONS
      );
      cleanupSteps.push({
        label: `agent ${created.name} (${created.id})`,
        fn: () => switchClient.deleteAgentByName(created.name),
      });
      await switchClient.openAddressing(created.id);
      agents.set(spec.id, { id: spec.id, agent: created, bot: null });
    }

    const bridge = await switchClient.slackBridgeForWorkspace(health.team_id);
    const listedAgents = await switchClient.listAgents();
    const displayNameById = new Map(
      listedAgents
        .filter((a) => a.displayName && a.displayName.trim() !== '')
        .map((a) => [a.id, a.displayName!.trim()])
    );
    for (const entry of agents.values()) {
      const authorKey = slackAuthorKeyForAgent(entry.agent.name);
      platform.registerAgentLabel(entry.agent.name, authorKey);
      const displayName = displayNameById.get(entry.agent.id);
      if (displayName) platform.registerAgentLabel(displayName, authorKey);
    }
    const roomSpecs: RoomSpec[] =
      scenario.rooms.length > 0
        ? scenario.rooms
        : [{ id: 'default', config: scenario.room ?? {}, setupMessages: scenario.setupMessages }];

    const rooms = new Map<string, ProvisionedRoom>();
    for (let idx = 0; idx < roomSpecs.length; idx++) {
      const spec = roomSpecs[idx]!;
      const roomAgentIds = spec.agents ?? [...agents.keys()];
      const roomHumanIds = spec.humans ?? [...humans.keys()];
      const roomAgents = roomAgentIds.map((id) => agents.get(id)!);
      const roomHumans = roomHumanIds.map((id) => humans.get(id)!);

      const document = {
        room: {
          description: `${scenario.header.id} (${spec.id}): Switch E2E Slack scenario (run ${base.runId}).`,
          channel_type: 'channel_public',
          ...spec.config,
          name: names.name(roomSpecs.length === 1 ? 'sroom' : `sr${idx + 1}`),
          bridge: bridge.displayName,
          agents: [...roomAgents.map((a) => a.agent.name), base.witness.name],
          users: roomHumans.map((h) => h.username),
        },
      };
      const createdRoom = await switchClient.createRoomFromYaml(stringify(document));
      const channelId = createdRoom.externalChannelId;
      cleanupSteps.push({
        label: `room ${createdRoom.name} (${createdRoom.id})`,
        fn: () => switchClient.deleteRoom(createdRoom.id),
      });
      if (channelId === null) {
        throw new Error(`Slack room ${createdRoom.id} was provisioned without an external channel.`);
      }
      if (spec.routingMode !== undefined) {
        await switchClient.setRoomRouting(createdRoom.id, API_ROUTING_MODE[spec.routingMode]);
      }
      for (const agentEntry of roomAgents) {
        await waitForSession(
          { ...base, agent: agentEntry.agent, room: createdRoom },
          sessionDeadlineMs
        );
      }
      rooms.set(spec.id, {
        id: spec.id,
        room: createdRoom,
        channel: { id: channelId },
        agentsByBotId: new Map(
          roomAgents.map((a) => [slackAuthorKeyForAgent(a.agent.name), a.id])
        ),
        humanIds: roomHumanIds,
        setupMessages: spec.setupMessages,
      });
    }

    return {
      platform,
      humans,
      agents,
      rooms,
      defaultRoomId: [...rooms.keys()][0]!,
      defaultHumanId: humanSpecs[0]!.id,
      defaultAgentId: agentSpecs[0]!.id,
      usesSharedRoom: false,
      agentNames: new Set([...agents.values()].map((a) => a.agent.name)),
      remove,
    };
  } catch (error) {
    await remove(console.warn);
    throw error;
  }
}

export async function provisionScenarioEnvironment(
  base: Harness,
  scenario: AgenticScenario,
  names: NameScope,
  sessionDeadlineMs: number
): Promise<ScenarioEnvironment> {
  if (scenario.platform === 'slack') {
    return provisionSlackScenarioEnvironment(base, scenario, names, sessionDeadlineMs);
  }
  const { switch: switchClient, mattermost, env } = base;
  const platform = new MattermostPlatform(mattermost, base.human.id);
  const cleanupSteps: { label: string; fn: () => Promise<void> }[] = [];

  const remove = async (log: (message: string) => void): Promise<void> => {
    for (const step of [...cleanupSteps].reverse()) {
      try {
        await step.fn();
      } catch (error) {
        log(`cleanup failed for ${step.label}: ${message(error)}`);
      }
    }
  };

  try {
    // ── 1. Provision humans ────────────────────────────────────────────────
    const humans = new Map<string, PlatformActor>();
    const humanSpecs =
      scenario.humans.length > 0
        ? scenario.humans
        : [{ id: 'human', persona: scenario.persona, goal: scenario.goal, role: 'cooperative' as const }];

    const primaryHumanSpec = humanSpecs[0]!;
    humans.set(primaryHumanSpec.id, {
      id: primaryHumanSpec.id,
      username: base.human.username,
      userId: base.human.id,
    });

    if (humanSpecs.length > 1) {
      if (!env.mattermost) {
        throw new Error('Multi-human scenarios require Mattermost configuration.');
      }
      const team = await mattermost.findTeam(env.mattermost.team);
      for (let i = 1; i < humanSpecs.length; i++) {
        const spec = humanSpecs[i]!;
        const username = names.name(`h${i}`);
        const signed = await MattermostClient.signUp(env.mattermost, env.environment, {
          username,
          email: `${username}@e2e.invalid`,
          password: `SwitchE2E!${base.runId}${i}`,
        });
        cleanupSteps.push({
          label: `Mattermost user ${username}`,
          fn: () => signed.client.leave(signed.user.id),
        });
        await signed.client.joinTeam(team.id, signed.user.id);
        platform.registerActor(signed.user.id, signed.client);
        humans.set(spec.id, {
          id: spec.id,
          username: signed.user.username,
          userId: signed.user.id,
        });
      }
    }

    // ── 2. Provision agents ────────────────────────────────────────────────
    const agents = new Map<string, ProvisionedAgent>();
    const agentSpecs =
      scenario.agents.length > 0 ? scenario.agents : [{ id: 'agent' }];

    for (let i = 0; i < agentSpecs.length; i++) {
      const spec = agentSpecs[i]!;
      const canReuseBase = i === 0 && spec.instructions === undefined;
      if (canReuseBase) {
        agents.set(spec.id, { id: spec.id, agent: base.agent, bot: base.bot });
        continue;
      }
      const controllerId = env.provider.controllerId;
      if (controllerId === null) {
        throw new Error(
          `Scenario '${scenario.header.id}' requires a managed agent on agent-controller for '${spec.id}'.`
        );
      }
      const agentName = names.name(`a${i + 1}`);
      const created = await createOnController(
        switchClient,
        env,
        agentName,
        base.runId,
        controllerId,
        spec.instructions ?? AGENT_INSTRUCTIONS
      );
      cleanupSteps.push({
        label: `agent ${created.name} (${created.id})`,
        fn: () => switchClient.deleteAgentByName(created.name),
      });
      await switchClient.openAddressing(created.id);
      const bot = await mattermost.waitForBotUser(created.name, 60_000);
      agents.set(spec.id, { id: spec.id, agent: created, bot });
    }

    // ── 3. Provision rooms ─────────────────────────────────────────────────
    const rooms = new Map<string, ProvisionedRoom>();
    const needsDedicatedRooms =
      scenario.rooms.length > 0 ||
      scenario.room !== null ||
      scenario.humans.length > 1 ||
      scenario.agents.length > 1 ||
      (scenario.agents.length === 1 && scenario.agents[0]!.instructions !== undefined);

    if (!needsDedicatedRooms) {
      const defaultAgent = agents.get(agentSpecs[0]!.id)!;
      rooms.set('default', {
        id: 'default',
        room: base.room,
        channel: base.channel,
        agentsByBotId: new Map([[defaultAgent.bot!.id, defaultAgent.id]]),
        humanIds: [primaryHumanSpec.id],
        setupMessages: scenario.setupMessages,
      });
    } else {
      const bridge = await switchClient.defaultBridge('mattermost');
      const roomSpecs: RoomSpec[] =
        scenario.rooms.length > 0
          ? scenario.rooms
          : [
              {
                id: 'default',
                config: scenario.room ?? {},
                setupMessages: scenario.setupMessages,
              },
            ];

      for (let idx = 0; idx < roomSpecs.length; idx++) {
        const spec = roomSpecs[idx]!;
        const roomAgentIds = spec.agents ?? [...agents.keys()];
        const roomHumanIds = spec.humans ?? [...humans.keys()];
        const roomAgents = roomAgentIds.map((id) => agents.get(id)!);
        const roomHumans = roomHumanIds.map((id) => humans.get(id)!);

        const roomSuffix = roomSpecs.length === 1 ? 'room' : `r${idx + 1}`;
        const document = {
          room: {
            description: `${scenario.header.id} (${spec.id}): Switch end-to-end agentic scenario (run ${base.runId}). Safe to delete.`,
            ...spec.config,
            name: names.name(roomSuffix),
            bridge: bridge.displayName,
            agents: [...roomAgents.map((a) => a.agent.name), base.witness.name],
            users: roomHumans.map((h) => h.username),
          },
        };
        const createdRoom = await switchClient.createRoomFromYaml(stringify(document));
        const channelId = createdRoom.externalChannelId;
        cleanupSteps.push({
          label: `room ${createdRoom.name} (${createdRoom.id})`,
          fn: async () => {
            await switchClient.deleteRoom(createdRoom.id);
            if (channelId !== null) {
              const left = await mattermost.getChannel(channelId);
              if (!left.delete_at) await mattermost.archiveChannel(channelId);
            }
          },
        });
        if (channelId === null) {
          throw new Error(`Room ${createdRoom.id} was provisioned without a Mattermost channel.`);
        }
        if (spec.routingMode !== undefined) {
          await switchClient.setRoomRouting(createdRoom.id, API_ROUTING_MODE[spec.routingMode]);
        }
        const channel = await mattermost.getChannel(channelId);
        // Ensure every scenario human is in the Mattermost channel (in case the
        // bridge has not yet seen a newly signed-up user by username).
        for (const human of roomHumans) {
          if (human.userId !== base.human.id) {
            await mattermost.addUserToChannel(channel.id, human.userId);
          }
        }
        await waitForBridgeReady({
          switchClient,
          mattermost,
          agent: base.witness,
          room: createdRoom,
          channel,
          runId: base.runId,
        });
        for (const agentEntry of roomAgents) {
          await waitForSession(
            { ...base, agent: agentEntry.agent, bot: agentEntry.bot!, room: createdRoom, channel },
            sessionDeadlineMs
          );
        }
        rooms.set(spec.id, {
          id: spec.id,
          room: createdRoom,
          channel,
          agentsByBotId: new Map(roomAgents.map((a) => [a.bot!.id, a.id])),
          humanIds: roomHumanIds,
          setupMessages: spec.setupMessages,
        });
      }
    }

    const defaultRoomId = [...rooms.keys()][0]!;
    return {
      platform,
      humans,
      agents,
      rooms,
      defaultRoomId,
      defaultHumanId: primaryHumanSpec.id,
      defaultAgentId: agentSpecs[0]!.id,
      usesSharedRoom: !needsDedicatedRooms,
      agentNames: new Set([...agents.values()].map((a) => a.agent.name)),
      remove,
    };
  } catch (error) {
    await remove(console.warn);
    throw error;
  }
}
