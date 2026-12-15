import { useEffect, useRef } from 'react';
import type { OnboardingStepPage, OnboardingTelemetry } from '../model/first-run';

/** The page behind every first-run step, from sign-in to buddy's chat. */
export const FIRST_RUN_BACKGROUND =
  'bg-[linear-gradient(180deg,#b9d6e5_0%,#cfdfe8_32%,#e6e9ea_64%,#f3ddd3_100%)] emdark:bg-[linear-gradient(180deg,#0e3946_0%,#16313b_35%,#22292f_65%,#3a2826_100%)]';

/** The full-width black button that moves a first-run card on. */
export const FIRST_RUN_PRIMARY_BUTTON =
  'h-10 w-full border-transparent bg-neutral-900 text-white hover:bg-neutral-800 emdark:bg-white emdark:text-neutral-900 emdark:hover:bg-neutral-200';

/** A full-width secondary button on a first-run card, such as a sign-in provider's. */
export const FIRST_RUN_OUTLINE_BUTTON =
  'h-10 w-full gap-2 border-black/10 bg-white/90 text-neutral-900 hover:bg-white emdark:border-white/15 emdark:bg-white/5 emdark:text-white emdark:hover:bg-white/10';

const SIGN_UP_STEPS = ['Account', 'License', 'Organization', 'Team'];

/** Where a new person is in signing up: account, license, organization, team. */
export function SignUpSteps({ active }: { active: number }) {
  return (
    <ol className="mb-6 flex items-center gap-2 text-xs" aria-label="Sign-up steps">
      {SIGN_UP_STEPS.map((label, index) => (
        <li
          key={label}
          aria-current={index === active ? 'step' : undefined}
          className="flex min-w-0 flex-1 flex-col items-center gap-1.5 text-center"
        >
          <span
            className={`h-1 w-full rounded-full ${
              index <= active ? 'bg-neutral-900 emdark:bg-white' : 'bg-black/10 emdark:bg-white/15'
            }`}
          />
          <span
            className={
              index === active
                ? 'font-medium text-foreground'
                : 'text-neutral-600 emdark:text-neutral-400'
            }
          >
            {label}
          </span>
        </li>
      ))}
    </ol>
  );
}

/** "OR" between two ways on: a form and the sign-in providers, or creating an organization and joining one. */
export function OrDivider() {
  return (
    <div className="flex items-center gap-4 text-xs text-neutral-500 uppercase emdark:text-neutral-400">
      <span className="h-px flex-1 bg-black/10 emdark:bg-white/15" />
      or
      <span className="h-px flex-1 bg-black/10 emdark:bg-white/15" />
    </div>
  );
}

/** Reports `page` as opened once while the step stays on screen, not on every render. */
export function useStepShown(page: OnboardingStepPage, telemetry: OnboardingTelemetry): void {
  const reported = useRef(false);
  useEffect(() => {
    if (reported.current) return;
    reported.current = true;
    telemetry.pageShown(page);
  }, [page, telemetry]);
}
