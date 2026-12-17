import { onboardingStore } from '@renderer/features/onboarding/onboarding-store';
import { report } from '@renderer/lib/telemetry/report';
import type { RendererTelemetryEvents } from '@shared/core/telemetry/renderer-events';

type BuddyAction = RendererTelemetryEvents['buddy_step']['action'];
type TelemetryProvider = RendererTelemetryEvents['buddy_step']['provider'];

const PROVIDERS: readonly TelemetryProvider[] = [
  'claude',
  'codex',
  'opencode',
  'cursor',
  'antigravity',
  'deepseek-harness',
  'pi',
  'copilot',
  'kiro',
  'mistral-vibe',
  'goose',
  'qwen',
  'droid',
  'cline',
  'junie',
  'hermes',
  'muse',
];

/** A provider id as telemetry may carry it: one of these, else `none`. */
function asTelemetryProvider(provider: string | null): TelemetryProvider {
  return PROVIDERS.find((known) => known === provider) ?? 'none';
}

/**
 * Something done on the way to switch-buddy, on the server it is being made
 * on: the event says which kind of server that is, and carries the person as
 * that server reports them. Whether it happened in a rehearsal of the first
 * run, rather than a real one, is said too, so rehearsals can be left out.
 */
export function reportBuddyStep(
  action: BuddyAction,
  provider: string | null,
  serverId: string | null
): void {
  report(
    'buddy_step',
    { action, provider: asTelemetryProvider(provider), rehearsal: onboardingStore.rehearsal },
    serverId
  );
}
