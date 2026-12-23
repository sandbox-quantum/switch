import "@switch-console/chat-ui/theme.css";
import {
  FIRST_RUN_OUTLINE_BUTTON,
  FIRST_RUN_PRIMARY_BUTTON,
  OrDivider,
  SignUpSteps,
} from "@switch-console/chat-ui/components/first-run";
import { JoinWithInvite as SharedJoinWithInvite } from "@switch-console/chat-ui/components/join-with-invite";
import type { LicenseAcceptance } from "@switch-console/chat-ui/contracts/onboarding";
import { buddyIntro, greeting, licenseLines } from "@switch-console/chat-ui/model/first-run";
import { Alert } from "@switch-console/chat-ui/primitives/alert";
import { Button } from "@switch-console/chat-ui/primitives/button";
import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
import { pickSubtitle } from "@switch-console/chat-ui/model/workspace-offers";
import { ArrowLeft } from "lucide-react";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import { type ReactNode, useCallback, useEffect, useState } from "react";
import { useAuth } from "../../data/AuthContext";
import { oidcLoginUrl } from "../../data/signIn";
import { accountClient } from "../../data/clients";
import OrganizationsWithoutWorkspace from "../account/OrganizationsWithoutWorkspace";
import { storePendingInvite } from "../../data/sessionState";
import BuddyFrame, { BuddyFrameBackdrop } from "./BuddyFrame";
import CenteredCard from "./CenteredCard";
import { AGENT_MANAGEMENT, HOSTED_AGENTS } from "../../data/featureFlags";
import { GET_STARTED } from "../get-started/paths";
import CreateWorkspaceForm from "./CreateWorkspaceForm";
import { LicenseStep } from "./License";
import OrganizationSetupForm from "./OrganizationSetupForm";
import { WorkspaceOfferRows, useWorkspaceOffers } from "./WorkspaceOffers";
import { ONBOARDING_TELEMETRY, useOnboardingPage } from "../../telemetry/onboarding";

/** Joining a workspace with the link from an invitation: the token is kept
 * for this tab, and the session read again goes on to accepting it. */
function JoinWithInvite() {
  const { refresh } = useAuth();
  return (
    <SharedJoinWithInvite
      onJoin={async (token) => {
        storePendingInvite(token);
        await refresh();
      }}
      telemetry={ONBOARDING_TELEMETRY}
    />
  );
}

const CREATE_OR_JOIN = "Create a new organization for your team, or join one you’ve been invited to.";
/** Where organizations are kept in that shared account, people join one through its own invitation email. */
const CREATE = "Create a new organization for your team.";

/** How far the forms slide sideways as one takes over from the other. */
const SLIDE_PX = 24;
const SLIDE = {
  enter: (direction: number) => ({ opacity: 0, x: direction * SLIDE_PX }),
  center: { opacity: 1, x: 0 },
  exit: (direction: number) => ({ opacity: 0, x: -direction * SLIDE_PX }),
};

/** Creating an organization (`create`) or joining one with an invite link,
 * one form at a time, each sliding sideways into the other's place. */
function CreateOrJoin({ create }: { create: ReactNode }) {
  const [joining, setJoining] = useState(false);
  const reduced = useReducedMotion() ?? false;
  // Towards the invite link is forwards, back to creating is backwards.
  const direction = joining ? 1 : -1;
  return (
    <AnimatePresence mode="wait" initial={false} custom={direction}>
      <motion.div
        key={joining ? "join" : "create"}
        className="space-y-6 [&>*:empty]:hidden"
        custom={direction}
        variants={reduced ? undefined : SLIDE}
        initial="enter"
        animate="center"
        exit="exit"
        transition={{ type: "spring", stiffness: 260, damping: 30, opacity: { duration: 0.18 } }}
      >
        {joining ? (
          <>
            <JoinWithInvite />
            <button
              type="button"
              className="flex cursor-pointer items-center gap-2 text-sm font-medium text-neutral-900 hover:text-neutral-700 emdark:text-white"
              onClick={() => setJoining(false)}
            >
              <ArrowLeft aria-hidden className="size-4" />
              Create organization
            </button>
          </>
        ) : (
          <>
            {create}
            <OrDivider />
            <Button variant="outline" className={FIRST_RUN_OUTLINE_BUTTON} onClick={() => setJoining(true)}>
              Join with invite link
            </Button>
          </>
        )}
      </motion.div>
    </AnimatePresence>
  );
}

/** The card's heading over the form that creates an organization. */
function NewOrganizationHeading() {
  return <h2 className="text-xl font-semibold tracking-tight">New organization</h2>;
}

/** The license, when `askLicense`, then the organization step, in one frame so
 * buddy stays on screen between them. In the account every Switch product
 * shares the server creates nothing until the current license is accepted,
 * and where the dashboard onboards people it comes straight after the account.
 * `steps` marks both as sign-up's steps. */
function LicenseThenOrganization({
  askLicense,
  steps,
  title,
  lines,
  children,
}: {
  askLicense: boolean;
  steps: boolean;
  title: string;
  /** What buddy says over the organization step: after the license, it has said hello already. */
  lines: (afterLicense: boolean) => string[];
  children: React.ReactNode;
}) {
  const { user } = useAuth();
  const [acceptance, setAcceptance] = useState<LicenseAcceptance | null>(null);
  const [error, setError] = useState<string | null>(null);
  // Whether this page asked for the license: buddy has said hello by then.
  const [askedForLicense, setAskedForLicense] = useState(false);
  const needsLicense =
    askLicense && acceptance !== null && acceptance.accepted_version !== acceptance.version;

  const load = useCallback(() => {
    setError(null);
    accountClient.licenseAcceptance().then(setAcceptance, (err: unknown) =>
      setError(err instanceof Error ? err.message : String(err)),
    );
  }, []);
  useEffect(() => {
    if (askLicense) load();
  }, [askLicense, load]);
  useEffect(() => {
    if (needsLicense) setAskedForLicense(true);
  }, [needsLicense]);

  if (askLicense && error !== null)
    return (
      <CenteredCard
        title="Something went wrong"
        subtitle="Switch couldn't check whether you've accepted its license."
      >
        <div className="flex flex-col gap-5">
          <Alert variant="destructive">{error}</Alert>
          <Button className={FIRST_RUN_PRIMARY_BUTTON} onClick={load}>
            Try again
          </Button>
        </div>
      </CenteredCard>
    );
  if (askLicense && acceptance === null)
    return (
      <BuddyFrameBackdrop />
    );
  if (needsLicense)
    return (
      <BuddyFrame carriedLineId={null} lastLineId={null} cardDelay={0} exit={null} actions={null} leaving={false}
        // Someone who has never accepted a license has just signed up: buddy introduces itself first.
        intro={steps && acceptance.accepted_version === null ? buddyIntro(user?.name) : null}
        step="license"
        wide
        title="Review the license"
        lines={[greeting(user?.name), ...licenseLines("first")]}
      >
        <LicenseStep showSteps={steps} userId={user?.id ?? "unknown"} onAccepted={setAcceptance} />
      </BuddyFrame>
    );
  return (
    <BuddyFrame carriedLineId={null} lastLineId={null} cardDelay={0} exit={null} actions={null} leaving={false} intro={null} step="organization" title={title} lines={lines(askedForLicense)}>
      {steps && <SignUpSteps active={2} />}
      {children}
    </BuddyFrame>
  );
}

/** Where organizations are kept in the account every Switch product shares:
 * the license first, then the organization, set up the way Switch Trust sets
 * one up, with one workspace. Someone who may not create one is told they
 * aren't in one yet, and how to get into one. */
function DirectoryOnboarding({ landing, onboarding }: { landing: string; onboarding: boolean }) {
  const { session, refresh, user } = useAuth();
  const canCreate = session?.can_create_workspace ?? false;

  if (!canCreate && session?.organizations_unreadable) {
    return (
      <CenteredCard
        title="Couldn't check your organizations"
        subtitle="Switch couldn't reach your organization's account to see which organizations you're in. Try again in a moment."
      >
        <Button className={FIRST_RUN_PRIMARY_BUTTON} onClick={() => void refresh()}>
          Try again
        </Button>
      </CenteredCard>
    );
  }
  if (!canCreate) {
    const unfollowed = session?.in_unfollowed_organization ?? false;
    return (
      <CenteredCard
        title={
          unfollowed ? "Switch Rooms couldn't connect your organization" : "You're not in an organization yet"
        }
        subtitle={
          unfollowed
            ? "If signing in again does not work, please contact support."
            : "Ask an admin of your organization to invite you. If you've just been invited or added, sign in again to pick it up."
        }
      >
        <div className="space-y-6">
          <OrganizationsWithoutWorkspace />
          <Button
            className={FIRST_RUN_PRIMARY_BUTTON}
            onClick={() => window.location.assign(oidcLoginUrl(null, "/"))}
          >
            Sign in again
          </Button>
        </div>
      </CenteredCard>
    );
  }
  return (
    <LicenseThenOrganization
      askLicense
      steps={onboarding}
      title="Welcome to Switch Rooms!"
      lines={(afterLicense) => [
        afterLicense ? "Thanks! Now let’s set up your organization." : greeting(user?.name),
        CREATE,
      ]}
    >
      <div className="space-y-6 [&>*:empty]:hidden">
        <NewOrganizationHeading />
        <OrganizationsWithoutWorkspace />
        <OrganizationSetupForm landing={landing} />
      </div>
    </LicenseThenOrganization>
  );
}

/** Signed in, and in no workspace yet. Where the dashboard onboards people,
 * the license comes first: sign-up goes account, license, organization, then
 * the team questions (`SetupGate`). */
export default function OnboardingPage() {
  const { session, capabilities, user } = useAuth();
  const onboarding = capabilities.features[HOSTED_AGENTS] === true;
  const landing =
    onboarding && capabilities.features[AGENT_MANAGEMENT] === true ? GET_STARTED : "/";
  const canCreate = session?.can_create_workspace ?? false;
  const offers = useWorkspaceOffers();
  const [joining, setJoining] = useState(false);
  useOnboardingPage("create_workspace");

  if (session?.organizations_in_directory) {
    return (
      <div className={SHARED_UI_CLASS}>
        <DirectoryOnboarding landing={landing} onboarding={onboarding} />
      </div>
    );
  }

  const ask =
    offers.count > 0
      ? `${pickSubtitle(0, offers.count)}${canCreate ? " Or create an organization for your team." : ""}`
      : canCreate
        ? CREATE_OR_JOIN
        : "You're not in a workspace yet. Ask a workspace admin for an invite link.";
  return (
    <LicenseThenOrganization
      askLicense={onboarding}
      steps={onboarding && canCreate}
      title="Welcome to Switch"
      lines={(afterLicense) => [
        afterLicense ? "Thanks! Now let’s set up your organization." : greeting(user?.name),
        ask,
      ]}
    >
      {canCreate ? (
        <CreateOrJoin
          create={
            <>
              <OrganizationsWithoutWorkspace />
              <WorkspaceOfferRows offers={offers} landing={landing} disabled={false} onBusy={setJoining} />
              {!joining && (
                <>
                  <NewOrganizationHeading />
                  <CreateWorkspaceForm landing={landing} />
                </>
              )}
            </>
          }
        />
      ) : (
        <div className="space-y-6 [&>*:empty]:hidden">
          <OrganizationsWithoutWorkspace />
          <WorkspaceOfferRows offers={offers} landing={landing} disabled={false} onBusy={setJoining} />
          <JoinWithInvite />
        </div>
      )}
    </LicenseThenOrganization>
  );
}
