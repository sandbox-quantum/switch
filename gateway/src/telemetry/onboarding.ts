import type { OnboardingTelemetry } from "@switch-console/chat-ui/model/first-run";
import { useEffect, useRef } from "react";
import type {
  BuddyAction,
  BuddyFailure,
  BuddyProvider,
  BuddySource,
  DevicePath,
  FailureReason,
  LoginKindReported,
  OnboardingAction,
  OnboardingPage,
} from "./events";
import { isListed } from "./events";
import { failureReason } from "./failure";
import { report } from "./report";

/** Reports `onboarding_page` when a page of the way in is arrived at: once
 * per arrival, not per render, and again only after another page. `page` is
 * null while the page cannot say yet (still loading, or not on the way in). */
export function useOnboardingPage(page: OnboardingPage | null, path: DevicePath = "none"): void {
  const last = useRef<OnboardingPage | null>(null);
  useEffect(() => {
    if (page === last.current) return;
    last.current = page;
    if (page !== null) report("onboarding_page", { page, path });
  }, [page, path]);
}

/** Something done on the way in that worked. */
export function reportDone(action: OnboardingAction): void {
  report("onboarding_action", { action, outcome: "success", failure_reason: "none" });
}

/** Something done on the way in that failed, and why. */
export function reportFailed(action: OnboardingAction, reason: FailureReason): void {
  report("onboarding_action", { action, outcome: "failure", failure_reason: reason });
}

/** Where the shared first-run steps report what happens on them: as the
 * `onboarding_page` and `onboarding_action` events above. */
export const ONBOARDING_TELEMETRY: OnboardingTelemetry = {
  pageShown: (page) => report("onboarding_page", { page, path: "none" }),
  done: reportDone,
  failed: (action, error) => reportFailed(action, failureReason(error)),
  refused: (action) => reportFailed(action, "invalid_input"),
};

/** A provider id as `buddy_step` names it, or `none` for one it has no name
 * for (or no provider yet). */
export function providerOf(provider: string | null | undefined): BuddyProvider {
  return provider && isListed("buddy_step", "provider", provider) ? provider : "none";
}

/** The way a login was given, as `buddy_step` names it. */
export function loginKindOf(kind: string | null | undefined): LoginKindReported {
  if (!kind) return "none";
  const named = kind.replace(/-/g, "_");
  return isListed("buddy_step", "login_kind", named) ? named : "none";
}

/** How a login handed to setting up was given: one the device already had,
 * the provider's own browser sign-in, or one typed or chosen here. */
export function givenLoginKind(login: { kind: string } | "browser" | null): LoginKindReported {
  if (login === null) return "already_signed_in";
  if (login === "browser") return "browser";
  return loginKindOf(login.kind);
}

/** A step on the way to switch-buddy. `opened_from` says where Get started
 * was opened from: `pending_entry` when a pending switch-buddy entry asked it
 * to start with a provider (`?start=<provider>`), else `get_started`. Not
 * `source`, which the telemetry service sets on every event itself. */
export function reportBuddyStep(
  action: BuddyAction,
  details: {
    provider?: string | null;
    path: DevicePath;
    source: BuddySource;
    loginKind?: LoginKindReported;
    failure?: BuddyFailure;
  },
): void {
  report("buddy_step", {
    action,
    provider: providerOf(details.provider),
    path: details.path,
    login_kind: details.loginKind ?? "none",
    opened_from: details.source,
    failure_reason: details.failure ?? "none",
  });
}

/** Why a step on the way to switch-buddy failed, from the error its call
 * raised, where nothing more particular is known. */
export function buddyFailure(error: unknown): BuddyFailure {
  const reason = failureReason(error);
  return reason === "timeout" || reason === "network" || reason === "server_error" ? reason : "other";
}
