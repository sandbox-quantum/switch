import { Alert } from "@switch-console/chat-ui/primitives/alert";
import { Button } from "@switch-console/chat-ui/primitives/button";
import { Spinner } from "@switch-console/chat-ui/primitives/spinner";
import { type ReactNode, useCallback, useEffect, useState } from "react";
import {
  type LicenseAcceptance,
  type TeamSurvey,
  fetchLicenseAcceptance,
  fetchTeamSurvey,
} from "../../data/api";
import { useAuth } from "../../data/AuthContext";
import { GATEWAY_ONBOARDING } from "../../data/featureFlags";
import { PRIMARY_BUTTON } from "../auth/AuthLayout";
import CenteredCard from "./CenteredCard";
import { LicenseStep, clearPendingAccept } from "./License";
import TeamSurveyStep from "./TeamSurveyStep";

interface Steps {
  survey: TeamSurvey;
  license: LicenseAcceptance;
}

/** Where the dashboard onboards people, asks each person to accept the
 * license once per version of it, and the person who set up the organization
 * once about their team, before anything else. Signing up asks for the
 * license before the organization is set up (`OnboardingPage`), so here it is
 * someone who joined one, or a license that changed. Elsewhere, shows the
 * dashboard as it is. */
export default function SetupGate({ children }: { children: ReactNode }) {
  const { capabilities } = useAuth();
  if (capabilities.features[GATEWAY_ONBOARDING] !== true) return <>{children}</>;
  return <FirstRunSteps>{children}</FirstRunSteps>;
}

function FirstRunSteps({ children }: { children: ReactNode }) {
  const { user } = useAuth();
  const [steps, setSteps] = useState<Steps | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => {
    setError(null);
    Promise.all([fetchTeamSurvey(), fetchLicenseAcceptance()]).then(
      ([survey, license]) => setSteps({ survey, license }),
      (err: unknown) => setError(err instanceof Error ? err.message : String(err)),
    );
  }, []);
  useEffect(load, [load]);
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
          <Button className={PRIMARY_BUTTON} onClick={load}>
            Try again
          </Button>
        </div>
      </CenteredCard>
    );
  if (steps === null)
    return (
      <div className="flex h-screen items-center justify-center">
        <Spinner className="size-6" />
      </div>
    );
  if (steps.license.accepted_version !== steps.license.version)
    return (
      <LicenseStep
        userId={user?.id ?? "unknown"}
        // Someone who has never accepted one is still signing up, even when
        // the gate loads again (a reload, coming back): only someone who
        // accepted an older version is told the license changed.
        signingUp={steps.license.accepted_version === null}
        showSteps={false}
        onAccepted={(license) => setSteps({ ...steps, license })}
      />
    );
  if (steps.survey.answers === null && steps.survey.asked !== false)
    return <TeamSurveyStep survey={steps.survey} onAnswered={(survey) => setSteps({ ...steps, survey })} />;
  return <>{children}</>;
}
