import "@switch-console/chat-ui/theme.css";
import { Alert } from "@switch-console/chat-ui/primitives/alert";
import { Button } from "@switch-console/chat-ui/primitives/button";
import { Field } from "@switch-console/chat-ui/primitives/field";
import { Input } from "@switch-console/chat-ui/primitives/input";
import { Label } from "@switch-console/chat-ui/primitives/label";
import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
import { pickSubtitle } from "@switch-console/chat-ui/model/workspace-offers";
import { useCallback, useEffect, useState } from "react";
import { useAuth } from "../../data/AuthContext";
import { type LicenseAcceptance, fetchLicenseAcceptance, oidcLoginUrl } from "../../data/api";
import OrganizationsWithoutWorkspace from "../account/OrganizationsWithoutWorkspace";
import { inviteTokenFrom, storePendingInvite } from "../../data/sessionState";
import { OUTLINE_BUTTON, OrDivider, PRIMARY_BUTTON, SignUpSteps } from "../auth/AuthLayout";
import BuddyFrame, { BuddyFrameBackdrop, greeting } from "./BuddyFrame";
import CenteredCard from "./CenteredCard";
import { AGENT_MANAGEMENT, GATEWAY_ONBOARDING } from "../../data/featureFlags";
import { GET_STARTED } from "../get-started/paths";
import CreateWorkspaceForm from "./CreateWorkspaceForm";
import { LicenseStep, licenseLines } from "./License";
import OrganizationSetupForm from "./OrganizationSetupForm";
import { WorkspaceOfferRows, useWorkspaceOffers } from "./WorkspaceOffers";
import { reportDone, reportFailed, useOnboardingPage } from "../../telemetry/onboarding";

/** Joining a workspace with the link from an invitation. */
function JoinWithInvite() {
  const { refresh } = useAuth();
  const [invite, setInvite] = useState("");
  const [inviteError, setInviteError] = useState<string | null>(null);

  const joinWithInvite = async (e: React.FormEvent) => {
    e.preventDefault();
    const token = inviteTokenFrom(invite);
    if (token === null) {
      reportFailed("invite_link_entered", "invalid_input");
      setInviteError("That doesn't look like an invite link.");
      return;
    }
    reportDone("invite_link_entered");
    storePendingInvite(token);
    await refresh();
  };

  return (
    <form onSubmit={joinWithInvite} className="space-y-4">
      <h3 className="text-base font-semibold">Have an invite link?</h3>
      {inviteError && <Alert variant="destructive">{inviteError}</Alert>}
      <Field>
        <Label htmlFor="invite-link">Invite link</Label>
        <Input
          id="invite-link"
          className="h-10 bg-white"
          placeholder="Paste the link you were sent"
          value={invite}
          onChange={(e) => {
            setInvite(e.target.value);
            setInviteError(null);
          }}
        />
      </Field>
      <Button type="submit" variant="outline" disabled={invite.trim() === ""} className={OUTLINE_BUTTON}>
        Join with invite
      </Button>
    </form>
  );
}

const CREATE_OR_JOIN = "Create a new organization for your team, or join one you’ve been invited to.";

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
    fetchLicenseAcceptance().then(setAcceptance, (err: unknown) =>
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
          <Button className={PRIMARY_BUTTON} onClick={load}>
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
        step="license"
        title="Review the license"
        lines={[greeting(user?.name), ...licenseLines("first")]}
      >
        <LicenseStep showSteps={steps} userId={user?.id ?? "unknown"} onAccepted={setAcceptance} />
      </BuddyFrame>
    );
  return (
    <BuddyFrame carriedLineId={null} lastLineId={null} cardDelay={0} exit={null} actions={null} leaving={false} step="organization" title={title} lines={lines(askedForLicense)}>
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
        <Button className={PRIMARY_BUTTON} onClick={() => void refresh()}>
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
          unfollowed ? "Your organization isn't on Switch Rooms yet" : "You're not in an organization yet"
        }
        subtitle={
          unfollowed
            ? "You're already in an organization in your organization's account, and Switch Rooms doesn't follow it yet. Ask its admin to get it connected, then sign in again."
            : "Ask an admin of your organization to invite you. If you've just been invited or added, sign in again to pick it up."
        }
      >
        <div className="space-y-6">
          <OrganizationsWithoutWorkspace />
          <Button
            className={PRIMARY_BUTTON}
            onClick={() => window.location.assign(oidcLoginUrl(null, "/"))}
          >
            Sign in again
          </Button>
          <OrDivider />
          <JoinWithInvite />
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
        CREATE_OR_JOIN,
      ]}
    >
      <div className="space-y-6 [&>*:empty]:hidden">
        <NewOrganizationHeading />
        <OrganizationsWithoutWorkspace />
        <OrganizationSetupForm landing={landing} />
        <OrDivider />
        <JoinWithInvite />
      </div>
    </LicenseThenOrganization>
  );
}

/** Signed in, and in no workspace yet. Where the dashboard onboards people,
 * the license comes first: sign-up goes account, license, organization, then
 * the team questions (`SetupGate`). */
export default function OnboardingPage() {
  const { session, capabilities, user } = useAuth();
  const onboarding = capabilities.features[GATEWAY_ONBOARDING] === true;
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
      <div className="space-y-6 [&>*:empty]:hidden">
        <OrganizationsWithoutWorkspace />
        <WorkspaceOfferRows offers={offers} landing={landing} disabled={false} onBusy={setJoining} />
        {canCreate && !joining && (
          <>
            <NewOrganizationHeading />
            <CreateWorkspaceForm landing={landing} />
          </>
        )}
        {canCreate && <OrDivider />}
        <JoinWithInvite />
      </div>
    </LicenseThenOrganization>
  );
}
