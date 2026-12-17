import { mkdirSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import { sleep } from '../clients/mattermost-client.ts';
import type { UsageTotal } from '../clients/switch-client.ts';
import { describeEnv } from '../core/env.ts';
import { HistoryCheck } from '../core/history.ts';
import { RunContext } from '../core/run.ts';
import { admit, assertValidHeaders } from '../core/scenario.ts';
import {
  describeErrors,
  describeServerLogCheck,
  expectNoServerErrors,
  ServerLogWatch,
} from '../core/server-log.ts';
import { resolveLane, type LaneResolution } from '../core/suite.ts';
import {
  setupHarness,
  teardownHarness,
  waitForSession,
  type Harness,
} from '../provider/harness.ts';
import {
  observeSilence,
  postMessage,
  reconcileAgentPosts,
  waitForAgentReplies,
} from './conversation.ts';
import {
  checkFacts,
  checkInvariants,
  undelivered,
  type FactResult,
  type SilenceObservation,
} from './facts.ts';
import { ModelClient } from './model.ts';
import {
  actorDriverTurn,
  driverTurn,
  DRIVER_VERSION,
  judge,
  JUDGE_VERSION,
  type Judgement,
  type Turn,
} from './roles.ts';
import {
  provisionScenarioEnvironment,
  type ProvisionedRoom,
  type ScenarioEnvironment,
} from './room.ts';
import { AGENTIC_SCENARIO_DIR, loadAgenticScenarios } from './scenario-file.ts';
import { describeUsage, Ledger, usageCostUsd } from './spend.ts';

/**
 * The agentic lane: scenario files played against one or more real agent
 * sessions through {@link ChatPlatform}. Runs when `SWITCH_E2E_LANE=agentic`.
 *
 * What fails a scenario is what can be decided without a model: an agent did
 * not answer when addressed, a message never reached the Switch room, a fact
 * or declarative invariant does not hold, the server logged an error, the
 * Postgres delivery history check failed, or the run reached its spend limit.
 * The judge's verdicts are reported in output and `agentic/<id>.json` without
 * failing the scenario.
 */

const SCENARIOS = loadAgenticScenarios(AGENTIC_SCENARIO_DIR);
assertValidHeaders(SCENARIOS.map((scenario) => scenario.header));

const REPLY_DEADLINE_MS = Number(process.env.SWITCH_E2E_REPLY_TIMEOUT_MS ?? 5 * 60_000);
const SESSION_DEADLINE_MS = Number(process.env.SWITCH_E2E_SESSION_TIMEOUT_MS ?? 120_000);
/** The most a single driver or judge call may spend. */
const CALL_LIMIT_USD = 0.5;
/** How long to wait for Switch's usage count to stop moving after a conversation. */
const USAGE_SETTLE_MS = 30_000;

const historyCheck = HistoryCheck.fromEnv(process.env);

interface ScenarioReport {
  id: string;
  turns: Turn[];
  failure: string | null;
  facts: FactResult[];
  invariants: FactResult[];
  driver: { model: string; version: number };
  judge: { model: string; version: number };
  judgement: Judgement | null;
  agentUsd: number;
  harnessUsd: number;
  durationMs: number;
}

let lane: LaneResolution;
let harness: Harness | null = null;
let scopes: RunContext;
let setupTag: string;
let watch: ServerLogWatch;
let ledger: Ledger;
let models: ModelClient;
let tenantId: string;
let runStart: Date;
const allAgentNames = new Set<string>();
const reports: ScenarioReport[] = [];

beforeAll(async () => {
  lane = await resolveLane('agentic');
  if (!lane.target) return;
  if (!SCENARIOS.some((scenario) => admit(scenario.header, lane.target!.env).run)) return;
  const { env } = lane.target;
  watch = new ServerLogWatch(env.serverLog);
  ledger = new Ledger(env.agentic.budgetUsd!);
  models = new ModelClient(env.agentic.providerEnvFile);
  runStart = new Date();
  tenantId = await lane.target.switchClient.tenantId();

  harness = await setupHarness(lane.target);
  allAgentNames.add(harness.agent.name);
  scopes = new RunContext(harness.runId);
  // The first scope named the setup's agent and shared channel; scenarios start after it.
  setupTag = scopes.scope().tag;
  console.log(
    [
      '',
      `Agentic lane run ${harness.runId}`,
      `  ${describeEnv(env)}`,
      `  ${describeServerLogCheck(env.serverLog)}`,
      `  history  ${historyCheck === null ? 'off (SWITCH_E2E_HISTORY_CHECK unset)' : 'on'}`,
      `  driver   ${env.agentic.driverModel}`,
      `  driver prompt v${DRIVER_VERSION}, judge prompt v${JUDGE_VERSION}`,
      `  judge    ${env.agentic.judgeModel} (runs once the facts hold; reported, does not fail a scenario)`,
      `  limit    $${ledger.budgetUsd.toFixed(2)}`,
      `  agent    ${harness.agent.name} in ${harness.channel.name}`,
      '',
    ].join('\n')
  );
  const status = await waitForSession(harness, SESSION_DEADLINE_MS);
  console.log(`  Switch reports the agent as '${status}' in the room — running scenarios.\n`);
}, 600_000);

afterAll(async () => {
  if (reports.length > 0) console.log(formatReport(reports, ledger));
  await teardownHarness(harness);
  if (!lane.target || harness === null) return;
  const late = await watch.sweep();
  if (late !== null && late.length > 0) {
    throw new Error(
      `the server logged errors after the last scenario (teardown):\n  ${describeErrors(late, null)}`
    );
  }
});

/** Usage for all agents participating in this run, as Switch records it. */
async function agentUsage(): Promise<UsageTotal[]> {
  const until = new Date(Date.now() + 60 * 60_000);
  const rows = await harness!.switch.usage(tenantId, runStart, until);
  return rows.filter((row) => row.clientName !== null && allAgentNames.has(row.clientName));
}

/** Bring the ledger's agent spend up to date, waiting for Switch's count to stop moving. */
async function settleAgentSpend(): Promise<UsageTotal[]> {
  const deadline = Date.now() + USAGE_SETTLE_MS;
  let rows = await agentUsage();
  let usd = usageCostUsd(rows);
  for (;;) {
    await sleep(3_000);
    const next = await agentUsage();
    const nextUsd = usageCostUsd(next);
    rows = next;
    if (nextUsd === usd || Date.now() >= deadline) {
      usd = nextUsd;
      break;
    }
    usd = nextUsd;
  }
  ledger.setAgent(usd);
  return rows;
}

describe('agentic lane', () => {
  for (const scenario of SCENARIOS) {
    it(scenario.header.id, async (context) => {
      if (!lane.target) return context.skip(lane.skip);
      const admission = admit(scenario.header, lane.target.env);
      if (!admission.run) {
        if (admission.failure) {
          throw new Error(
            `${scenario.header.id} cannot run (SWITCH_E2E_STRICT=1): ${admission.reason}`
          );
        }
        return context.skip(admission.reason);
      }
      const h = harness!;
      const { env } = lane.target;
      const driverModel = env.agentic.driverModel!;
      const judgeModel = env.agentic.judgeModel!;
      const log = (message: string): void => console.log(`[${scenario.header.id}] ${message}`);
      const started = Date.now();
      const agentBefore = usageCostUsd(await agentUsage());
      let harnessUsd = 0;
      const spendOnHarness = (usd: number): void => {
        harnessUsd += usd;
        ledger.addHarness(usd);
      };

      ledger.assertWithin(`${scenario.header.id} started`);
      const names = scopes.scope();
      const observer = watch.begin(h.switch, names.tag, scenario.header.id);
      let turns: Turn[] = [];
      const silences: SilenceObservation[] = [];
      let facts: FactResult[] = [];
      let invariants: FactResult[] = [];
      let failure: unknown = null;
      let scEnv: ScenarioEnvironment | null = null;

      try {
        scEnv = await provisionScenarioEnvironment(h, scenario, names, SESSION_DEADLINE_MS);
        const scenarioStartedMs = Date.now() - 1;
        for (const name of scEnv.agentNames) allAgentNames.add(name);
        if (scEnv.rooms.size > 1 || scenario.room !== null) {
          log(
            `provisioned room(s): ${[...scEnv.rooms.values()].map((r) => `${r.id}=${r.room.name}`).join(', ')}`
          );
        }

        const primaryActor = scEnv.humans.get(scEnv.defaultHumanId)!;
        for (const roomEntry of scEnv.rooms.values()) {
          const setupPoster = scEnv.humans.get(roomEntry.humanIds[0]!) ?? primaryActor;
          for (const msg of roomEntry.setupMessages) {
            const postId = await postMessage({
              platform: scEnv.platform,
              channelId: roomEntry.channel.id,
              actor: setupPoster,
              text: msg,
            });
            turns.push({
              from: 'channel',
              text: msg,
              room: roomEntry.id,
              postIds: [postId],
              timestampMs: Date.now(),
            });
          }
        }

        const resolveRoom = (roomId?: string): ProvisionedRoom => {
          const id = roomId ?? scEnv!.defaultRoomId;
          const found = scEnv!.rooms.get(id);
          if (!found) throw new Error(`Scenario referenced unknown room '${id}'`);
          return found;
        };

        const mentionFor = (agentId: string | null): string | null =>
          agentId === null ? null : scEnv!.agents.get(agentId)!.agent.name;

        if (scenario.steps.length === 0) {
          // ── Classic single-actor loop ────────────────────────────────────
          const activeRoom = resolveRoom();
          const defaultAgent = scEnv.agents.get(scEnv.defaultAgentId)!;
          let next: string | null = scenario.opening;
          while (next !== null) {
            log(`human: ${next}`);
            const sinceMs = Date.now() - 1;
            const postId = await postMessage({
              platform: scEnv.platform,
              channelId: activeRoom.channel.id,
              actor: primaryActor,
              text: next,
              mention: defaultAgent.agent.name,
            });
            turns.push({
              from: 'human',
              speaker: primaryActor.id,
              room: activeRoom.id,
              addressed: defaultAgent.id,
              text: next,
              postIds: [postId],
              timestampMs: sinceMs,
            });
            const replies = await waitForAgentReplies({
              platform: scEnv.platform,
              channelId: activeRoom.channel.id,
              agentsByBotId: activeRoom.agentsByBotId,
              sinceMs,
              replyDeadlineMs: REPLY_DEADLINE_MS,
              promptText: next,
            });
            const replyText = replies.map((r) => r.text).join('\n\n');
            turns.push({
              from: 'agent',
              speaker: defaultAgent.id,
              room: activeRoom.id,
              text: replyText,
              postIds: replies.flatMap((r) => r.postIds),
              posts: replies.flatMap((r) => r.posts),
              timestampMs: replies[0]?.createdAtMs ?? Date.now(),
            });
            log(`agent: ${replyText.replace(/\s+/g, ' ').slice(0, 300)}`);
            ledger.setAgent(usageCostUsd(await agentUsage()));
            ledger.assertWithin(`the next turn of ${scenario.header.id}`);
            if (turns.filter((turn) => turn.from === 'human').length >= scenario.maxTurns) break;
            const driven = await driverTurn(
              models,
              driverModel,
              Math.min(CALL_LIMIT_USD, ledger.remainingUsd),
              scenario,
              turns
            );
            spendOnHarness(driven.costUsd);
            next = driven.message;
          }
        } else {
          // ── Multi-party / scheduled steps ────────────────────────────────
          // Per-room timestamp of when the last expected-reply step finished,
          // so a following `silence` step catches turns triggered by earlier
          // unaddressed `expect_reply: false` chatter in that room too.
          const silenceSinceByRoom = new Map<string, number>();
          for (const step of scenario.steps) {
            const activeRoom = resolveRoom(step.room);

            if (step.kind === 'silence') {
              const sinceMs = silenceSinceByRoom.get(activeRoom.id) ?? Date.now() - 1;
              log(`observing silence for ${step.seconds}s in ${activeRoom.id}`);
              const unexpected = await observeSilence({
                platform: scEnv.platform,
                channelId: activeRoom.channel.id,
                agentBotIds: [...activeRoom.agentsByBotId.keys()],
                sinceMs,
                windowMs: step.seconds * 1_000,
              });
              silences.push({
                room: activeRoom.id,
                seconds: step.seconds,
                unexpectedPosts: unexpected.map((p) =>
                  p.isStatusCard ? `[status card: ${p.turnState}] ${p.text}` : p.text
                ),
              });
              silenceSinceByRoom.set(activeRoom.id, Date.now());
              continue;
            }

            if (step.kind === 'message') {
              const actor = scEnv.humans.get(step.as)!;
              const sinceMs = Date.now() - 1;
              if (!step.expectReply && !silenceSinceByRoom.has(activeRoom.id)) {
                silenceSinceByRoom.set(activeRoom.id, sinceMs);
              }
              const postId = await postMessage({
                platform: scEnv.platform,
                channelId: activeRoom.channel.id,
                actor,
                text: step.text,
                mention: mentionFor(step.address),
              });
              turns.push({
                from: 'human',
                speaker: actor.id,
                room: activeRoom.id,
                addressed: step.address,
                text: step.text,
                postIds: [postId],
                timestampMs: sinceMs,
              });
              log(`${actor.id}${step.address ? ` -> @${step.address}` : ''}: ${step.text}`);

              const onRunning = step.interrupt
                ? async () => {
                    const intr = step.interrupt!;
                    const intrActor = scEnv!.humans.get(intr.as)!;
                    const intrAt = Date.now();
                    const intrPostId = await postMessage({
                      platform: scEnv!.platform,
                      channelId: activeRoom.channel.id,
                      actor: intrActor,
                      text: intr.text,
                      mention: mentionFor(intr.address),
                    });
                    turns.push({
                      from: 'human',
                      speaker: intrActor.id,
                      room: activeRoom.id,
                      addressed: intr.address,
                      text: intr.text,
                      postIds: [intrPostId],
                      timestampMs: intrAt,
                    });
                    log(`interrupt ${intrActor.id}: ${intr.text}`);
                  }
                : undefined;

              if (step.expectReply || step.interrupt !== undefined) {
                const replies = await waitForAgentReplies({
                  platform: scEnv.platform,
                  channelId: activeRoom.channel.id,
                  agentsByBotId: activeRoom.agentsByBotId,
                  sinceMs,
                  replyDeadlineMs: REPLY_DEADLINE_MS,
                  promptText: step.text,
                  onRunning,
                  requireReply: step.expectReply,
                  requiredAgents: step.waitForAgents,
                });
                for (const reply of replies) {
                  turns.push({
                    from: 'agent',
                    speaker: reply.agentId,
                    room: activeRoom.id,
                    text: reply.text,
                    postIds: reply.postIds,
                    posts: reply.posts,
                    timestampMs: reply.createdAtMs,
                  });
                  log(`agent ${reply.agentId}: ${reply.text.replace(/\s+/g, ' ').slice(0, 300)}`);
                }
                silenceSinceByRoom.set(activeRoom.id, Date.now());
                ledger.setAgent(usageCostUsd(await agentUsage()));
                ledger.assertWithin(`step in ${scenario.header.id}`);
              }
              continue;
            }

            if (step.kind === 'exchange') {
              const actor = scEnv.humans.get(step.as)!;
              const humanSpec =
                scenario.humans.find((hSpec) => hSpec.id === step.as) ?? {
                  id: step.as,
                  persona: scenario.persona,
                  goal: scenario.goal,
                  role: 'cooperative' as const,
                };
              // Only show this actor the rooms they are actually a member of so
              // private-room content never leaks through the driver prompt.
              const actorRooms = new Set(
                [...scEnv.rooms.values()]
                  .filter((r) => r.humanIds.includes(step.as))
                  .map((r) => r.id)
              );
              let next: string | null = step.opening;
              let sent = 0;
              while (next !== null && sent < step.maxTurns) {
                sent += 1;
                const sinceMs = Date.now() - 1;
                const postId = await postMessage({
                  platform: scEnv.platform,
                  channelId: activeRoom.channel.id,
                  actor,
                  text: next,
                  mention: mentionFor(step.address),
                });
                turns.push({
                  from: 'human',
                  speaker: actor.id,
                  room: activeRoom.id,
                  addressed: step.address,
                  text: next,
                  postIds: [postId],
                  timestampMs: sinceMs,
                });
                log(`${actor.id}: ${next}`);
                const replies = await waitForAgentReplies({
                  platform: scEnv.platform,
                  channelId: activeRoom.channel.id,
                  agentsByBotId: activeRoom.agentsByBotId,
                  sinceMs,
                  replyDeadlineMs: REPLY_DEADLINE_MS,
                  promptText: next,
                });
                for (const reply of replies) {
                  turns.push({
                    from: 'agent',
                    speaker: reply.agentId,
                    room: activeRoom.id,
                    text: reply.text,
                    postIds: reply.postIds,
                    posts: reply.posts,
                    timestampMs: reply.createdAtMs,
                  });
                  log(`agent ${reply.agentId}: ${reply.text.replace(/\s+/g, ' ').slice(0, 300)}`);
                }
                silenceSinceByRoom.set(activeRoom.id, Date.now());
                ledger.setAgent(usageCostUsd(await agentUsage()));
                ledger.assertWithin(`exchange in ${scenario.header.id}`);
                if (sent >= step.maxTurns) break;
                const visibleTurns = turns.filter(
                  (t) => t.room === undefined || actorRooms.has(t.room)
                );
                const driven = await actorDriverTurn(
                  models,
                  driverModel,
                  Math.min(CALL_LIMIT_USD, ledger.remainingUsd),
                  humanSpec,
                  step.maxTurns,
                  sent,
                  visibleTurns
                );
                spendOnHarness(driven.costUsd);
                next = driven.message;
              }
            }
          }
        }

        // Reconcile any spoken agent posts that arrived outside reply-wait windows
        // (e.g. during silence steps, after expect_reply: false, or late handoffs).
        for (const roomEntry of scEnv.rooms.values()) {
          const allChannelPosts = await scEnv.platform.postsFrom({
            channelId: roomEntry.channel.id,
            authorIds: [...roomEntry.agentsByBotId.keys()],
            sinceMs: scenarioStartedMs,
          });
          turns = reconcileAgentPosts(
            turns,
            roomEntry.id,
            allChannelPosts,
            roomEntry.agentsByBotId
          );
        }

        // Verify every human/setup message reached its Switch room.
        for (const roomEntry of scEnv.rooms.values()) {
          const history = await h.switch.roomHistory(h.witness, roomEntry.room.id, 100);
          const lost = undelivered(
            turns,
            history
              .toSorted((a, b) => (a.timestamp ?? 0) - (b.timestamp ?? 0))
              .map((event) => event.body),
            roomEntry.id
          );
          if (lost.length > 0) {
            throw new Error(
              `${lost.length} message(s) never reached Switch room ${roomEntry.id}: ` +
                lost.map((text) => `«${text}»`).join(' ')
            );
          }
        }

        facts = checkFacts(scenario.facts, turns);
        for (const fact of facts)
          log(`fact ${fact.holds ? 'holds' : 'FAILS'} ${fact.id}: ${fact.detail}`);
        invariants = checkInvariants(scenario.invariants, turns, silences);
        for (const inv of invariants)
          log(`invariant ${inv.holds ? 'holds' : 'FAILS'} ${inv.id}: ${inv.detail}`);

        const failedChecks = [...facts, ...invariants].filter((check) => !check.holds);
        if (failedChecks.length > 0) {
          throw new Error(
            `${failedChecks.length} of ${facts.length + invariants.length} deterministic check(s) failed: ` +
              failedChecks.map((c) => `${c.id} (${c.detail})`).join('; ')
          );
        }

        if (historyCheck !== null) {
          await historyCheck.verify(scEnv.usesSharedRoom ? setupTag : names.tag);
        }
      } catch (error) {
        failure = error;
      } finally {
        observer.stop();
        if (scEnv !== null && !env.keepArtifacts) await scEnv.remove(log);
      }

      let judgement: Judgement | null = null;
      if (failure === null) {
        try {
          ledger.assertWithin(`judging ${scenario.header.id}`);
          judgement = await judge(
            models,
            judgeModel,
            Math.min(CALL_LIMIT_USD, ledger.remainingUsd),
            scenario,
            turns
          );
          spendOnHarness(judgement.costUsd);
        } catch (error) {
          failure = error;
        }
      }
      let usage: UsageTotal[] = [];
      try {
        usage = await settleAgentSpend();
      } catch (error) {
        if (failure === null) failure = error;
      }
      const agentUsd = usage.length === 0 ? 0 : usageCostUsd(usage) - agentBefore;
      const report: ScenarioReport = {
        id: scenario.header.id,
        turns,
        failure:
          failure === null ? null : failure instanceof Error ? failure.message : String(failure),
        facts,
        invariants,
        driver: { model: driverModel, version: DRIVER_VERSION },
        judge: { model: judgeModel, version: JUDGE_VERSION },
        judgement,
        agentUsd,
        harnessUsd,
        durationMs: Date.now() - started,
      };
      reports.push(report);
      log(`agent tokens this run so far: ${describeUsage(usage)}`);
      log(
        `spent: agent $${agentUsd.toFixed(4)}, driver and judge $${report.harnessUsd.toFixed(4)}; run ${ledger.describe()}`
      );
      log(describeJudgement(judgement));
      writeReport(env.outputDir, report);

      const serverErrors = observer.errors(failure, log);
      if (failure !== null) throw failure;
      expectNoServerErrors(serverErrors, observer.tag, 'while this ran');
    });
  }

  it('the server is still ready after the run', async (context) => {
    if (!lane.target) return context.skip(lane.skip);
    await lane.target.switchClient.ready();
  });

  it('the server logged no errors outside the scenarios', async (context) => {
    if (!lane.target || harness === null) return context.skip(lane.skip ?? 'no scenario ran');
    expectNoServerErrors(await watch.sweep(), null, 'during setup or between scenarios');
  });

  it('the history check saw the suite\'s events', (context) => {
    if (!lane.target) return context.skip(lane.skip);
    if (historyCheck === null) return context.skip('SWITCH_E2E_HISTORY_CHECK is not set');
    if (historyCheck.checks === 0) return context.skip('no scenario ran, so no history was checked');
    expect(
      historyCheck.mostEvents,
      'the history check ran but never saw a single agent event'
    ).toBeGreaterThan(0);
  });

  it('the run stayed within its spending limit', async (context) => {
    if (!lane.target || harness === null) return context.skip(lane.skip ?? 'no scenario ran');
    await settleAgentSpend();
    console.log(`agentic lane spent ${ledger.describe()}`);
    expect(ledger.totalUsd, `spent ${ledger.describe()}`).toBeLessThanOrEqual(ledger.budgetUsd);
  });
});

function describeJudgement(judgement: Judgement | null): string {
  if (judgement === null)
    return 'judge: not run (the conversation or a deterministic check failed)';
  if (!judgement.ok)
    return `judge: no usable verdict (${judgement.error}); it said: ${judgement.raw.slice(0, 300)}`;
  const passed = judgement.verdicts.filter((verdict) => verdict.pass).length;
  return [
    `judge: ${passed}/${judgement.verdicts.length} criteria met (reported, not failing)`,
    ...judgement.verdicts.map(
      (verdict) => `  ${verdict.pass ? 'met    ' : 'not met'} ${verdict.id}: ${verdict.reason}`
    ),
  ].join('\n');
}

function writeReport(outputDir: string | null, report: ScenarioReport): void {
  if (outputDir === null) return;
  const dir = path.join(outputDir, 'agentic');
  mkdirSync(dir, { recursive: true });
  writeFileSync(path.join(dir, `${report.id}.json`), `${JSON.stringify(report, null, 2)}\n`);
}

function formatReport(all: readonly ScenarioReport[], spent: Ledger): string {
  const rows = all.map((report) => {
    const humans = report.turns.filter((turn) => turn.from === 'human').length;
    const verdict =
      report.judgement === null
        ? 'not judged'
        : report.judgement.ok
          ? `${report.judgement.verdicts.filter((v) => v.pass).length}/${report.judgement.verdicts.length} met`
          : 'judge error';
    return (
      `  ${report.failure === null ? 'ok  ' : 'FAIL'}  ${report.id.padEnd(28)} ` +
      `${String(humans).padStart(2)} turns  ${verdict.padEnd(11)} ` +
      `agent $${report.agentUsd.toFixed(4)}  driver+judge $${report.harnessUsd.toFixed(4)}  ` +
      `${Math.round(report.durationMs / 1000)} s`
    );
  });
  return ['', 'Agentic lane', ...rows, `  total ${spent.describe()}`, ''].join('\n');
}
