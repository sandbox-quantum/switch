import { TeamSurveyStep as SharedTeamSurveyStep } from "@switch-console/chat-ui/components/team-survey-step";
import type { TeamSurvey } from "@switch-console/chat-ui/contracts/onboarding";
import { answerTeamSurvey } from "../../data/api";
import { ONBOARDING_TELEMETRY } from "../../telemetry/onboarding";

/** "Tell us about your team", answered through the dashboard's API. The
 * card's content; `BuddyFrame` draws the page around it. */
export default function TeamSurveyStep({
  survey,
  onAnswered,
}: {
  survey: TeamSurvey;
  onAnswered: (survey: TeamSurvey) => void;
}) {
  return (
    <SharedTeamSurveyStep
      survey={survey}
      answerSurvey={answerTeamSurvey}
      onAnswered={onAnswered}
      telemetry={ONBOARDING_TELEMETRY}
    />
  );
}
