import { firstRunShown } from "@switch-console/chat-ui/components/buddy-frame";
import { FIRST_RUN_PRIMARY_BUTTON } from "@switch-console/chat-ui/components/first-run";
import type { LicenseAcceptance, TeamSurvey } from "@switch-console/chat-ui/contracts/onboarding";
import {
  TEAM_SURVEY_LINES,
  buddyIntro,
  clearPendingAccept,
  greeting,
  licenseLines,
} from "@switch-console/chat-ui/model/first-run";
import { Alert } from "@switch-console/chat-ui/primitives/alert";
import { Button } from "@switch-console/chat-ui/primitives/button";
import { type ReactNode, useCallback, useEffect, useState } from "react";
import { fetchLicenseAcceptance, fetchTeamSurvey } from "../../data/api";
import { useAuth } from "../../data/AuthContext";
import { HOSTED_AGENTS } from "../../data/featureFlags";
import CenteredCard from "./CenteredCard";
import BuddyFrame, { BuddyFrameBackdrop } from "./BuddyFrame";
import { Spinner } from "@switch-console/chat-ui/primitives/spinner";
import { LicenseStep } from "./License";
import TeamSurveyStep from "./TeamSurveyStep";

interface Steps {
  survey: TeamSurvey | null;
  license: LicenseAcceptance;
}

/** Where the dashboard onboards people or keeps organizations in WorkOS, asks
 * each person to accept the license once per version, before anything else.
 * Where it onboards people, also asks the person who set up the organization
 * once about their team. Signing up asks for the license before the
 * organization is set up (`OnboardingPage`), so here it is someone who joined
 * one, someone who never accepted it, or a license that changed. Elsewhere,
 * shows the dashboard as it is. */
export default function SetupGate({ children }: { children: ReactNode }) {
  const { capabilities, session } = useAuth();
  const onboarding = capabilities.features[HOSTED_AGENTS] === true;
  if (!onboarding && session?.organizations_in_directory !== true) return <>{children}</>;
  return <FirstRunSteps onboarding={onboarding}>{children}</FirstRunSteps>;
}

function FirstRunSteps({ onboarding, children }: { onboarding: boolean; children: ReactNode }) {
  const { user } = useAuth();
  const [steps, setSteps] = useState<Steps | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => {
    setError(null);
    Promise.all([onboarding ? fetchTeamSurvey() : null, fetchLicenseAcceptance()]).then(
      ([survey, license]) => setSteps({ survey, license }),
      (err: unknown) => setError(err instanceof Error ? err.message : String(err)),
    );
  }, [onboarding]);
  useEffect(load, [load]);
  // Get started follows these steps: fetched now, it opens without a wait.
  useEffect(() => {
    if (onboarding) void import("../get-started/GetStartedPage");
  }, [onboarding]);
  // Accepted, perhaps by a click whose answer the page never saw: nothing is pending.
  const accepted = steps !== null && steps.license.accepted_version === steps.license.version;
  useEffect(() => {
    if (accepted && user) clearPendingAccept(user.id);
  }, [accepted, user]);

  if (error !== null)
    return (
      <CenteredCard title="Something went wrong" subtitle="Switch couldn't check whether your account is set up.">
        <div className="flex flex-col gap-5">
          <Alert variant="destructive">{error}</Alert>
          <Button className={FIRST_RUN_PRIMARY_BUTTON} onClick={load}>
            Try again
          </Button>
        </div>
      </CenteredCard>
    );
  if (steps === null)
    return (
      firstRunShown() ? (
        // Straight on from the step before.
        <BuddyFrameBackdrop />
      ) : (
        <div className="flex h-screen items-center justify-center">
          <Spinner className="size-6" />
        </div>
      )
    );
  // Someone who has never accepted one is still signing up, even when the
  // gate loads again (a reload, coming back): only someone who accepted an
  // older version is told the license changed.
  const signingUp = steps.license.accepted_version === null;
  const step = !accepted ? (
    <BuddyFrame carriedLineId={null} lastLineId={null} cardDelay={0} exit={null} actions={null} leaving={false}
      intro={signingUp ? buddyIntro(user?.name) : null}
      step="license"
      wide
      title="Review the license"
      lines={signingUp ? [greeting(user?.name), ...licenseLines("first")] : licenseLines("changed")}
    >
      <LicenseStep
        userId={user?.id ?? "unknown"}
        showSteps={false}
        onAccepted={(license) => setSteps({ ...steps, license })}
      />
    </BuddyFrame>
  ) : steps.survey !== null && steps.survey.answers === null && steps.survey.asked !== false ? (
    <BuddyFrame carriedLineId={null} lastLineId={null} cardDelay={0} exit={null} actions={null} leaving={false} intro={null} step="team" title="Tell us about your team" lines={TEAM_SURVEY_LINES}>
      <TeamSurveyStep survey={steps.survey} onAnswered={(survey) => setSteps({ ...steps, survey })} />
    </BuddyFrame>
  ) : null;
  return step ?? <>{children}</>;
}
