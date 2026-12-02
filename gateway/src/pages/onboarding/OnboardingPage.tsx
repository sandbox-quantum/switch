import "@switch-console/chat-ui/theme.css";
import { Alert } from "@switch-console/chat-ui/primitives/alert";
import { Button } from "@switch-console/chat-ui/primitives/button";
import { Field } from "@switch-console/chat-ui/primitives/field";
import { Input } from "@switch-console/chat-ui/primitives/input";
import { Label } from "@switch-console/chat-ui/primitives/label";
import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
import { pickSubtitle } from "@switch-console/chat-ui/model/workspace-offers";
import { Spinner } from "@switch-console/chat-ui/primitives/spinner";
import { useCallback, useEffect, useState } from "react";
import { useAuth } from "../../data/AuthContext";
import { type LicenseAcceptance, fetchLicenseAcceptance, oidcLoginUrl } from "../../data/api";
import OrganizationsWithoutWorkspace from "../account/OrganizationsWithoutWorkspace";
import { inviteTokenFrom, storePendingInvite } from "../../data/sessionState";
import { OrDivider, PRIMARY_BUTTON, SignUpSteps } from "../auth/AuthLayout";
import CenteredCard from "./CenteredCard";
import { AGENT_MANAGEMENT, GATEWAY_ONBOARDING } from "../../data/featureFlags";
import { GET_STARTED } from "../get-started/paths";
import CreateWorkspaceForm from "./CreateWorkspaceForm";
import { LicenseStep } from "./License";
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
      <h3 className="text-sm font-medium">Have an invite link?</h3>
      {inviteError && <Alert variant="destructive">{inviteError}</Alert>}
      <Field>
        <Label htmlFor="invite-link">Invite link</Label>
        <Input
          id="invite-link"
          value={invite}
          onChange={(e) => {
            setInvite(e.target.value);
            setInviteError(null);
          }}
        />
      </Field>
      <Button type="submit" variant="outline" disabled={invite.trim() === ""} className="w-full">
        Join with invite
      </Button>
    </form>
  );
}

/** The license, before an organization is set up: in the account every
 * Switch product shares the server creates nothing until the current one is
 * accepted, and where the dashboard onboards people (`signingUp`, as one of
 * sign-up's steps) it comes straight after the account. Then `children`. */
function LicenseFirst({ signingUp, children }: { signingUp: boolean; children: React.ReactNode }) {
  const { user } = useAuth();
  const [acceptance, setAcceptance] = useState<LicenseAcceptance | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => {
    setError(null);
    fetchLicenseAcceptance().then(setAcceptance, (err: unknown) =>
      setError(err instanceof Error ? err.message : String(err)),
    );
  }, []);
  useEffect(load, [load]);

  if (error !== null)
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
  if (acceptance === null)
    return (
      <div className="flex h-screen items-center justify-center">
        <Spinner className="size-6" aria-label="Checking the license" />
      </div>
    );
  if (acceptance.accepted_version !== acceptance.version)
    return (
      <LicenseStep signingUp showSteps={signingUp} userId={user?.id ?? "unknown"} onAccepted={setAcceptance} />
    );
  return <>{children}</>;
}

/** Where organizations are kept in the account every Switch product shares:
 * the license first, then the organization, set up the way Switch Trust sets
 * one up, with one workspace. Someone who may not create one is told they
 * aren't in one yet, and how to get into one. */
function DirectoryOnboarding({ landing, onboarding }: { landing: string; onboarding: boolean }) {
  const { session, refresh } = useAuth();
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
    <LicenseFirst signingUp={onboarding}>
      <CenteredCard title="Welcome to Switch Rooms!" subtitle="Set up your organization to get started.">
        {onboarding && <SignUpSteps active={2} />}
        <div className="space-y-6">
          <OrganizationsWithoutWorkspace />
          <OrganizationSetupForm landing={landing} />
          <OrDivider />
          <JoinWithInvite />
        </div>
      </CenteredCard>
    </LicenseFirst>
  );
}

/** Signed in, and in no workspace yet. Where the dashboard onboards people,
 * the license comes first: sign-up goes account, license, organization, then
 * the team questions (`SetupGate`). */
export default function OnboardingPage() {
  const { session, capabilities } = useAuth();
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

  const welcome = (
    <CenteredCard
      title="Welcome to Switch"
      subtitle={
        offers.count > 0
          ? `${pickSubtitle(0, offers.count)}${canCreate ? " Or create an organization for your team." : ""}`
          : canCreate
            ? "Create an organization for your team, or join a workspace you've been invited to."
            : "You're not in a workspace yet. Ask a workspace admin for an invite link."
      }
    >
      {onboarding && canCreate && <SignUpSteps active={2} />}
      <div className="space-y-6">
        <OrganizationsWithoutWorkspace />
        <WorkspaceOfferRows offers={offers} landing={landing} disabled={false} onBusy={setJoining} />
        {canCreate && !joining && <CreateWorkspaceForm landing={landing} />}
        {canCreate && <OrDivider />}
        <JoinWithInvite />
      </div>
    </CenteredCard>
  );
  return (
    <div className={SHARED_UI_CLASS}>
      {onboarding ? <LicenseFirst signingUp>{welcome}</LicenseFirst> : welcome}
    </div>
  );
}
