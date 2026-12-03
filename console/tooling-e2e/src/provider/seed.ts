/**
 * Phase one of a provider-session run, on its own: create the throwaway agent
 * on the agent controller (`SWITCH_E2E_CONTROLLER_ID`), its bridge witness,
 * room and channel, and record all of it in `SWITCH_E2E_MANIFEST`, so the
 * scenarios can run later, from another process:
 *
 *     SWITCH_E2E_LANE=provider SWITCH_E2E_MANIFEST=… SWITCH_E2E_CONTROLLER_ID=… \
 *       node --experimental-strip-types src/provider/seed.ts
 *     SWITCH_E2E_LANE=provider SWITCH_E2E_MANIFEST=… … vitest run src/provider
 *
 * The scenario run finds the manifest, reuses what is in it rather than
 * creating a second agent, and deletes it during teardown. The manifest holds
 * the witness's controller credential, so it is written readable by its owner
 * alone.
 *
 * `SWITCH_E2E_AGENT_TYPE` picks which provider is under test: the agent is
 * defined with that provider, which the controller must have installed and
 * signed in.
 */
import { resolveLane } from '../core/suite.ts';
import { setupHarness } from './harness.ts';

export async function seed(log: (message: string) => void = console.log): Promise<void> {
  const lane = await resolveLane('provider');
  if (!lane.target) throw new Error(`Cannot seed: ${lane.skip}`);
  const env = lane.target.env;
  if (!env.provider.manifestPath) {
    throw new Error('SWITCH_E2E_MANIFEST must name the file to record the agent and room in.');
  }
  const harness = await setupHarness(lane.target);
  log(
    [
      `type     ${env.provider.agentType} (question mode: ${env.provider.questionMode})`,
      `agent    ${harness.agent.name} (${harness.agent.id})`,
      `bot      @${harness.bot.username} (${harness.bot.id})`,
      `channel  ${harness.channel.name} (${harness.channel.id})`,
      `room     ${harness.room.name} (${harness.room.id})`,
      `manifest ${env.provider.manifestPath}`,
    ].join('\n')
  );
}

if (import.meta.url === `file://${process.argv[1]}`) {
  seed().catch((error: unknown) => {
    console.error(error instanceof Error ? error.message : String(error));
    process.exitCode = 1;
  });
}
