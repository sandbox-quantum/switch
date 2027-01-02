import type { CurrentTenant, Session } from "@switch-console/switch-client/contracts/workspace";
import {
  AGENT_MANAGEMENT,
  type FeatureFlagKey,
  type FeatureFlags,
  HOSTED_AGENTS,
  APPS,
  SKILLS,
} from "./featureFlags";

/** What the signed-in person may do across the dashboard, from the server's
 * own answers: the session, the current workspace and the deployment's
 * flags. This is the one place a role is read. Pages, the rail and the route
 * guards ask these, never the role; what someone may do to one object comes
 * from that object's own `can_*` flags. */
export interface Capabilities {
  isOperator: boolean;
  /** The server's `administers` for the current workspace: an admin
   * membership, `org_admin` of its organization, or the operator bit. */
  administersWorkspace: boolean;
  /** `org_admin` of the current workspace's organization. The operator is
   * not one by the operator bit alone. */
  administersOrganization: boolean;
  inOrganization: boolean;
  /** The current workspace's own `can_delete`: an admin membership of the
   * caller's, which the reach of an organization admin or the operator does
   * not count as, and never the server's default workspace. */
  canDeleteWorkspace: boolean;
  /** The current workspace's own `can_manage_data_protection`: setting a
   * retention window and erasing people's data, which take an admin
   * membership of the caller's, as deleting it does. */
  canManageDataProtection: boolean;
  /** The current workspace's own `members_from_directory`. Its
   * organization's members come from a directory, so its workspace and its
   * members are not changed here. */
  membersFromDirectory: boolean;
  /** The session's `can_manage_connector_apps`: setting up the deployment's
   * connector apps, which the operator may, and the admins of its only
   * organization while it has no other. */
  canManageConnectorApps: boolean;
  /** The session's `connector_apps_in_dashboard`: whether the deployment's
   * connector apps are set up in the dashboard, by the admins of its one
   * organization, rather than with the server's command; null from a server
   * that does not say. Whom to send someone who may not set them up. */
  connectorAppsInDashboard: boolean | null;
  /** Whether Apps is enabled for the current workspace (per-org/workspace rollout gate). */
  workspaceAppsEnabled: boolean;
  /** Whether Apps carries the Beta label on this server. */
  appsBeta: boolean;
  features: FeatureFlags;
}

export function capabilitiesOf(
  session: Session | null,
  tenant: CurrentTenant | null,
  features: FeatureFlags,
): Capabilities {
  return {
    isOperator: session?.user.is_operator ?? false,
    administersWorkspace: tenant?.administers ?? false,
    administersOrganization: session?.tenant?.organization_role === "org_admin",
    inOrganization: (session?.tenant?.organization_id ?? null) !== null,
    canDeleteWorkspace: tenant?.can_delete ?? false,
    canManageDataProtection: tenant?.can_manage_data_protection ?? false,
    membersFromDirectory: tenant?.members_from_directory ?? false,
    canManageConnectorApps: session?.can_manage_connector_apps ?? false,
    connectorAppsInDashboard: session?.connector_apps_in_dashboard ?? null,
    workspaceAppsEnabled: tenant?.apps_enabled ?? features[APPS],
    appsBeta: tenant?.apps_beta ?? true,
    features,
  };
}

export type Access =
  | { allowed: true }
  | { allowed: false; reason: "not_permitted"; message: string }
  | { allowed: false; reason: "not_enabled"; flag: FeatureFlagKey; message: string };

/** Who may open a page, answered from capabilities alone. */
export type Rule = (caps: Capabilities) => Access;

const ALLOWED: Access = { allowed: true };

function notPermitted(message: string): Access {
  return { allowed: false, reason: "not_permitted", message };
}

export const everyone: Rule = () => ALLOWED;

export const workspaceAdmins: Rule = (caps) =>
  caps.administersWorkspace
    ? ALLOWED
    : notPermitted("Only this workspace's admins can open this page.");

export const inOrganization: Rule = (caps) =>
  caps.inOrganization ? ALLOWED : notPermitted("This workspace belongs to no organization.");

const ONLY_ORGANIZATION_ADMINS = "Only the organization's admins can open this page.";

/** The organization's admins, and the operator, who may need to restore one. */
export const organizationAdmins: Rule = (caps) => {
  if (!caps.inOrganization) return inOrganization(caps);
  return caps.administersOrganization || caps.isOperator
    ? ALLOWED
    : notPermitted(ONLY_ORGANIZATION_ADMINS);
};

/** The organization's admins alone: the operator restores an admin, and
 * goes no further. */
export const organizationAdminsOnly: Rule = (caps) => {
  if (!caps.inOrganization) return inOrganization(caps);
  return caps.administersOrganization ? ALLOWED : notPermitted(ONLY_ORGANIZATION_ADMINS);
};

/** Whoever may set up the deployment's connector apps. */
export const connectorAppManagers: Rule = (caps) =>
  caps.canManageConnectorApps
    ? ALLOWED
    : notPermitted("Only whoever runs Switch, or an admin of its only organization, can open this page.");

function feature(flag: FeatureFlagKey, what: string): Rule {
  return (caps) =>
    caps.features[flag]
      ? ALLOWED
      : { allowed: false, reason: "not_enabled", flag, message: `${what} turned on here.` };
}

export const operatorOnly: Rule = (caps) =>
  caps.isOperator ? ALLOWED : notPermitted("Only Switch operators can open this page.");

export const agentManagement = feature(AGENT_MANAGEMENT, "Agent management isn't");
export const gatewayOnboarding = feature(HOSTED_AGENTS, "Getting started on the web isn't");
export const skills = feature(SKILLS, "Skills aren't");
export const appsFlag = feature(APPS, "Apps aren't");
export const apps: Rule = (caps) => {
  if (!caps.features[APPS]) {
    return { allowed: false, reason: "not_enabled", flag: APPS, message: "Apps aren't turned on here." };
  }
  if (!caps.workspaceAppsEnabled) {
    return {
      allowed: false,
      reason: "not_enabled",
      flag: APPS,
      message: "Apps aren't enabled for this workspace yet.",
    };
  }
  return ALLOWED;
};

/** Allowed when any rule allows; otherwise the first rule's refusal. */
export function anyOf(first: Rule, ...rest: Rule[]): Rule {
  return (caps) => {
    const refusal = first(caps);
    if (refusal.allowed) return refusal;
    return rest.some((rule) => rule(caps).allowed) ? ALLOWED : refusal;
  };
}

/** Allowed when every rule allows; otherwise the first refusal. */
export function allOf(...rules: Rule[]): Rule {
  return (caps) => {
    for (const rule of rules) {
      const access = rule(caps);
      if (!access.allowed) return access;
    }
    return ALLOWED;
  };
}

/** Whether switch-buddy can be set up here: Get started is on (Switch Cloud's
 * hosted agents) and Switch runs agents. The `/get-started` route's rule, so
 * an entry that leads to setting the buddy up never leads to a page the
 * person cannot open. */
export const buddySetup: Rule = allOf(gatewayOnboarding, agentManagement);

/** Whether `buddySetup` allows: Home, Agents and Chats offer a switch-buddy
 * that is not set up yet only when it does. */
export function buddySetupOffered(caps: Capabilities): boolean {
  return buddySetup(caps).allowed;
}
