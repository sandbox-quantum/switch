import type { OnboardingTelemetry } from '@switch-console/chat-ui/model/first-run';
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

/**
 * What the dashboard's first-run steps report, as this app reports it: the
 * license and the team questions being shown, answered, or failing.
 *
 * Creating an organization or joining with an invite link is reported from
 * the main process (`workspace_created`, `workspace_joined`) with why it
 * failed, so reporting either here would count it twice.
 */
export function onboardingStepTelemetry(serverId: string): OnboardingTelemetry {
  return {
    pageShown: (page) =>
      report(
        'onboarding_page',
        { page, path: onboardingStore.via, rehearsal: onboardingStore.rehearsal },
        serverId
      ),
    done: (action) => {
      if (action === 'license_accepted' || action === 'survey_answered')
        reportOnboardingAction(action, serverId);
    },
    failed: (action) => {
      if (action === 'license_accepted' || action === 'survey_answered')
        reportOnboardingAction(action, serverId, 'failure');
    },
    refused: () => {},
  };
}
