import { firstRunShown } from '@switch-console/chat-ui/components/buddy-frame';
import { LicenseStep } from '@switch-console/chat-ui/components/license-step';
import { TeamSurveyStep } from '@switch-console/chat-ui/components/team-survey-step';
import type { TeamSurvey } from '@switch-console/chat-ui/contracts/onboarding';
import {
  buddyIntro,
  greeting,
  licenseLines,
  TEAM_SURVEY_LINES,
} from '@switch-console/chat-ui/model/first-run';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { observer } from 'mobx-react-lite';
import { createContext, type ReactNode, useContext, useState } from 'react';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { DescribedFailure, failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { OnboardingSurface, useWizardExit } from '@renderer/lib/ui/wizard-frame';
import type { OnboardingLicense, TeamSurveyChoices } from '@shared/core/switch-servers/onboarding';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';
import { RpcError } from '@shared/lib/ipc/rpc-error';
import { FirstRunBackdrop, FirstRunFrame, FirstRunWaiting } from './first-run-frame';
import { onboardingStepTelemetry } from './onboarding-telemetry';
import { prefetchWorkspaceChoices } from './pick-workspace-page';

/**
 * Where in the first run the server's own steps are asked: in front of the
 * organization step, which asks only the license, or in front of meeting
 * switch-buddy, which asks the license and the team questions. The team
 * questions are read in one of the account's workspaces, so they come once
 * there is one.
 */
export type StepsPlace = 'organization' | 'buddy';

/** Whether the license was accepted on the page in front of this one, so buddy has said hello. */
const AcceptedHere = createContext(false);

/** Whether the license was accepted just now, in front of the page that asks. */
export function useLicenseAcceptedHere(): boolean {
  return useContext(AcceptedHere);
}

/**
 * The steps `server` still asks of the signed-in person before `children`,
 * the way its web dashboard asks them: the license, then (in front of
 * switch-buddy) the team questions.
 *
 * What is asked is the server's answer, read afresh each time this opens and
 * after each step, never a page the flow remembers: a first run picked up
 * after a restart, a second computer, and an organization made on the
 * dashboard all ask exactly what is still missing. A server that asks
 * neither (one older than the questions, or one that onboards nobody) goes
 * straight to `children`.
 */
export const ServerSteps = observer(function ServerSteps({
  server,
  place,
  children,
}: {
  server: SwitchServer;
  place: StepsPlace;
  children: ReactNode;
}) {
  const query = useQuery({
    queryKey: ['onboarding-state', server.id, place],
    queryFn: () => rpc.switchServers.onboardingState(server.id),
    // Each opening asks again: an answer from the page before is not this one's.
    gcTime: 0,
    staleTime: Infinity,
    refetchOnWindowFocus: false,
    retry: false,
  });
  const queryClient = useQueryClient();
  const [acceptedHere, setAcceptedHere] = useState(false);
  // The version on screen was refused for no longer being current.
  const [superseded, setSuperseded] = useState(false);
  const recheck = () => void query.refetch();
  // In front of the organization step, what its picker asks is asked while
  // the accepted license is still up, so the picker opens on the answers and
  // goes on by itself without a page of its own in between.
  const afterAccepting = async () => {
    if (place === 'organization') await prefetchWorkspaceChoices(queryClient, server.id);
    recheck();
  };

  if (query.isError)
    return (
      <StepsCheckFailed
        error={failureText(
          query.error,
          `Switch Console couldn’t check what ${server.name} still needs from you.`
        )}
        retrying={query.isFetching}
        onRetry={recheck}
      />
    );
  if (query.data === undefined) return <StepsChecking place={place} />;

  const { license, teamSurvey } = query.data;
  if (license !== null)
    return (
      <LicenseGateStep
        server={server}
        license={license}
        superseded={superseded}
        onSuperseded={() => {
          setSuperseded(true);
          recheck();
        }}
        onAccepted={() => {
          setAcceptedHere(true);
          void afterAccepting();
        }}
      />
    );
  if (place === 'buddy' && teamSurvey !== null)
    return <SurveyGateStep server={server} choices={teamSurvey.choices} onAnswered={recheck} />;
  return <AcceptedHere.Provider value={acceptedHere}>{children}</AcceptedHere.Provider>;
});

function LicenseGateStep({
  server,
  license,
  superseded,
  onSuperseded,
  onAccepted,
}: {
  server: SwitchServer;
  license: OnboardingLicense;
  superseded: boolean;
  onSuperseded: () => void;
  onAccepted: () => void;
}) {
  const user = switchServersStore.statusFor(server.id)?.user ?? null;
  // Someone who never accepted one is signing up or has just joined; only
  // someone who accepted an older version is told it changed.
  const changed = license.reason === 'changed' || superseded;
  return (
    <FirstRunFrame
      // A new version is a new step: buddy says so, and the new text replaces the old.
      step={`license:${license.version}`}
      title="Review the license"
      wide
      lines={changed ? licenseLines('changed') : [greeting(user?.name), ...licenseLines('first')]}
      intro={license.reason === 'first' && !changed ? buddyIntro(user?.name) : null}
      actions={null}
    >
      <LicenseStep
        key={license.version}
        showSteps={license.reason === 'first'}
        userId={`${server.id}:${user?.id ?? 'unknown'}`}
        readLicense={() => Promise.resolve({ version: license.version, text: license.text })}
        acceptLicense={async (version) => {
          try {
            await rpc.switchServers.acceptLicense({
              serverId: server.id,
              version,
            });
          } catch (cause) {
            if (isConflict(cause)) onSuperseded();
            throw new DescribedFailure(cause, `${server.name} refused it.`);
          }
          return { version, accepted_version: version, accepted_at: null };
        }}
        onAccepted={onAccepted}
        telemetry={onboardingStepTelemetry(server.id)}
      />
    </FirstRunFrame>
  );
}

function SurveyGateStep({
  server,
  choices,
  onAnswered,
}: {
  server: SwitchServer;
  choices: TeamSurveyChoices;
  onAnswered: () => void;
}) {
  const survey: TeamSurvey = {
    choices: {
      company_size: choices.companySize,
      role: choices.role,
      use_cases: choices.useCases,
      heard_from: choices.heardFrom,
    },
    answers: null,
    answered_at: null,
  };
  return (
    <FirstRunFrame
      step="team"
      title="Tell us about your team"
      lines={TEAM_SURVEY_LINES}
      intro={null}
      actions={null}
    >
      <TeamSurveyStep
        survey={survey}
        answerSurvey={async (answers) => {
          try {
            await rpc.switchServers.answerTeamSurvey({
              serverId: server.id,
              answers: {
                companySize: answers.company_size,
                role: answers.role,
                useCases: answers.use_cases,
                heardFrom: answers.heard_from,
              },
            });
          } catch (cause) {
            throw new DescribedFailure(cause, `${server.name} didn’t keep them.`);
          }
          return { ...survey, answers };
        }}
        onAnswered={onAnswered}
        telemetry={onboardingStepTelemetry(server.id)}
      />
    </FirstRunFrame>
  );
}

/**
 * While the server is asked. Straight on from a frame already on screen, the
 * frame with nothing said yet; otherwise the window's own page, saying what
 * the page after it would.
 */
function StepsChecking({ place }: { place: StepsPlace }) {
  const exit = useWizardExit();
  // Right after signing in, nothing is known yet of whether there is a first
  // run to go through at all.
  if (place === 'organization') return <FirstRunWaiting />;
  if (firstRunShown()) return <FirstRunBackdrop />;
  return (
    <OnboardingSurface exit={exit} footer={null}>
      <p className="flex items-center justify-center gap-2 text-sm text-foreground-muted">
        <Spinner className="size-3.5" />
        Getting your workspace ready…
      </p>
    </OnboardingSurface>
  );
}

/** The server could not say what it still asks: said, with a way to ask again, never skipped. */
function StepsCheckFailed({
  error,
  retrying,
  onRetry,
}: {
  error: string;
  retrying: boolean;
  onRetry: () => void;
}) {
  const exit = useWizardExit();
  return (
    <OnboardingSurface
      exit={exit}
      footer={
        <Button onClick={onRetry} disabled={retrying}>
          {retrying && <Spinner className="size-3.5" />}
          Try again
        </Button>
      }
    >
      <p role="alert" className="text-center text-sm text-destructive">
        {error}
      </p>
    </OnboardingSurface>
  );
}

/** The server's refusal of a license version that is no longer the current one. */
function isConflict(cause: unknown): boolean {
  return (
    cause instanceof RpcError &&
    cause.code === 'GatewayError' &&
    cause.numberField('status') === 409
  );
}
