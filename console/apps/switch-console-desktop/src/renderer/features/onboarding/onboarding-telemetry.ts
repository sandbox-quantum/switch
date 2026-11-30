import { report } from '@renderer/lib/telemetry/report';
import type { RendererTelemetryEvents } from '@shared/core/telemetry/renderer-events';
import { onboardingStore } from './onboarding-store';

type OnboardingAction = RendererTelemetryEvents['onboarding_action'];

/**
 * Something done on the way through the first run, and how it went. Whether
 * the flow is a rehearsal (opened on purpose from a build that already has
 * servers) is said, so a rehearsal is not counted as someone's first run.
 */
export function reportOnboardingAction(
  action: OnboardingAction['action'],
  serverId: string | null,
  outcome: OnboardingAction['outcome'] = 'success'
): void {
  report('onboarding_action', { action, outcome, rehearsal: onboardingStore.rehearsal }, serverId);
}
