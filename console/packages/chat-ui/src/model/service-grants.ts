import type {
  GrantGitHub,
  GrantableService,
  ServiceGrant,
  WithheldPermission,
} from '../contracts/service-grants';

/** Whether a grant gives access: it exists, and was made for the account connected now. */
export function grantStands(grant: ServiceGrant | null): boolean {
  return grant !== null && grant.account_changed !== true;
}

const otherAccount = (serviceName: string) =>
  `This was granted for another ${serviceName} account, so it gives no access now.`;

/** Said of a grant made for another account than the one connected now. */
export function accountChangedNote(serviceName: string): string {
  return `${otherAccount(serviceName)} Turn it on again for the account connected now.`;
}

/** A grant card's line, which names only the controls the card has. */
export function grantCardNote(grant: ServiceGrant, changeable: boolean): string {
  if (grantStands(grant)) return grant.summary;
  return `${otherAccount(grant.name)} ${changeable ? 'Change it, or remove it.' : 'Remove it.'}`;
}

/** The repository ids a GitHub grant names. */
export function grantedRepositoryIds(resources: Record<string, unknown>): number[] {
  const ids = resources.repository_ids;
  return Array.isArray(ids) ? ids.filter((id): id is number => typeof id === 'number') : [];
}

/**
 * The repositories a GitHub grant names, by their full name (`owner/name`, as
 * GitHub gives it) where the person can still see them and by id where they
 * no longer can.
 */
export function grantedRepositoryNames(
  github: GrantGitHub | undefined,
  resources: Record<string, unknown>
): string[] {
  const installation =
    github?.status === 'connected'
      ? github.installations.find((candidate) => candidate.id === resources.installation_id)
      : undefined;
  return grantedRepositoryIds(resources).map((id) => {
    const repository = installation?.repositories.find((candidate) => candidate.id === id);
    return repository ? repository.name : `repository ${id}`;
  });
}

/** A permission as GitHub's settings name it: `pull_requests` is `Pull requests`. */
function permissionName(permission: string): string {
  const words = permission.replaceAll('_', ' ');
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/**
 * A line on a grant saying what its agent goes without (`short`, for a card
 * with room for little), who can change that (`text`), and where.
 */
export type WithheldNote = {
  short: string;
  text: string;
  link: { label: string; url: string } | null;
};

/**
 * One line per permission a grant's last token was made without: what the
 * agent has of it for now, who can change that, and the page on GitHub where
 * they do.
 */
export function withheldNotes(grant: Pick<ServiceGrant, 'withheld_permissions'>): WithheldNote[] {
  return (grant.withheld_permissions ?? []).map((entry: WithheldPermission) => {
    const name = permissionName(entry.permission);
    const now = entry.given === null ? `No ${name} for now` : `${name} is read-only for now`;
    const later = 'The agent gets it within about ten minutes of that.';
    if (entry.missing_from === 'app') {
      const owner = entry.account ? `Its owner, ${entry.account},` : 'Its owner';
      return {
        short: now,
        text:
          entry.given === null
            ? `${now}: the Switch GitHub App doesn't ask for it yet. ${owner} adds it in the App's settings on GitHub. ${later}`
            : `${now}: the Switch GitHub App asks for no more. ${owner} changes it in the App's settings on GitHub. ${later}`,
        link: entry.url ? { label: 'App settings', url: entry.url } : null,
      };
    }
    if (entry.missing_from === 'installation') {
      const account = entry.account ?? 'the GitHub account the App is installed on';
      return {
        short: now,
        text:
          entry.given === null
            ? `${now}: ${account} hasn't accepted it for the Switch GitHub App yet. An owner of ${account} accepts it on GitHub. ${later}`
            : `${now}: ${account} has accepted only Read for the Switch GitHub App. An owner of ${account} accepts more on GitHub. ${later}`,
        link: entry.url ? { label: 'Review on GitHub', url: entry.url } : null,
      };
    }
    return {
      short: now,
      text: `${now}. Switch couldn't tell whether the Switch GitHub App or its installation lacks it; ask whoever runs Switch.`,
      link: null,
    };
  });
}

const APP_NOTE =
  'Pushes, pull requests, issues and comments show as the Switch GitHub App, not you.';

/** What a GitHub grant means for a cloud agent, which has no other GitHub sign-in. */
export const CLOUD_GITHUB_GRANT_NOTES = [APP_NOTE] as const;

/**
 * What removing a grant does for an agent on the owner's own machine, and
 * what it does not. A cloud agent has no other sign-in, so there removing it
 * simply ends the access.
 */
export const REMOVED_GRANT_NOTE =
  'Removing it stops Switch giving this access. On your computer, the agent may still use your own sign-in, and the session says so when it does.';

/**
 * What turning on a service whose agents use the owner's own token means, and
 * how long turning it off takes: Switch stops handing it out within a minute,
 * and a token that lives longer may keep working at the vendor until it
 * expires. Whether disconnecting ends it sooner is the vendor's to say, so the
 * note does not promise it; the disconnect's own warning says what it could
 * not take back. A service connected with a key hands out the key itself,
 * which does not expire, so its note says only how far the key reaches.
 */
export function onOffGrantNote(
  agentName: string,
  service: Pick<
    GrantableService,
    'name' | 'token_lifetime' | 'key' | 'grant_levels' | 'levels_from_vendor'
  >
): string {
  const { name } = service;
  const off = 'Disabling access takes effect within one minute.';
  if (service.key !== null)
    return `When enabled, ${agentName} accesses ${name} using your key, within the key's permissions. ${off}`;
  const note = !service.grant_levels
    ? `When enabled, ${agentName} accesses ${name} on your behalf, with everything your ${name} connection allows. ${off}`
    : service.levels_from_vendor
      ? `When enabled, ${agentName} accesses ${name} on your behalf. Permissions follow ${name}'s tool classifications, with additional restrictions from Switch. ${off}`
      : `When enabled, ${agentName} accesses ${name} on your behalf. With Read it is offered only the tools that look things up; Read and write adds the tools that make changes. ${off}`;
  if (service.token_lifetime === null || service.token_lifetime <= 3600) return note;
  const hours = Math.ceil(service.token_lifetime / 3600);
  return `${note} A token already handed out may keep working at ${name} until it expires, up to ${hours} hours after it was handed out.`;
}

/**
 * Why the service can't be used by agents here at all, whoever is connected:
 * the server's own reason first, then the workspace's switch. Null when
 * neither stops it.
 */
export function serviceBlockedReason(
  service: Pick<GrantableService, 'name' | 'unavailable_reason' | 'workspace_enabled'>
): string | null {
  if (service.unavailable_reason !== null) return service.unavailable_reason;
  if (service.workspace_enabled === false)
    return `${service.name} is not enabled in this workspace. Ask a workspace admin; they switch it on under Connectors.`;
  return null;
}

/**
 * Why an on/off grant cannot be turned on, or why one that is on does nothing
 * now; null when neither. The server's own reason comes first, then the
 * workspace's switch, then a missing connection. Turning a grant off is never
 * blocked, whatever the server or workspace says.
 */
export function onOffGrantBlock(
  service: Pick<GrantableService, 'name' | 'status' | 'unavailable_reason' | 'workspace_enabled'>,
  granted: boolean
): { reason: string; blocksOn: boolean } | null {
  const blocked = serviceBlockedReason(service);
  if (blocked !== null) return { reason: blocked, blocksOn: !granted };
  if (!granted && service.status !== 'connected')
    return {
      reason: `To turn ${service.name} on, first connect it from Connectors.`,
      blocksOn: true,
    };
  return null;
}

/** What a GitHub grant changes on the machine the agent runs on, and what it does not. */
export const GITHUB_GRANT_NOTES = [
  APP_NOTE,
  "Used first for this agent over HTTPS. For repositories not chosen here, or if Switch can't provide it, your own GitHub login is used and the session says so. SSH still uses your keys.",
  "On your computer, the agent can still use anything you're signed in to.",
  'Not available on Windows yet.',
] as const;
