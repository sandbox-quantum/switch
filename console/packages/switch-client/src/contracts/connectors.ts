/** Service connections, the connector apps an operator sets up, custom connectors, who uses each, and the secrets a person seals for their agents, as their routes answer for them. */

import type { CustomLinks } from '../model/custom-connectors';

// ── Service connections and grants ───────────────────────────────────────────
/** A grant giving an agent access to its owner's connection to a service. */
export interface ServiceGrant {
  /** Made for another account than the one connected now, so it gives no
   * access until it is made again. */
  account_changed: boolean;
  service: string;
  name: string;
  access: 'read' | 'write';
  tool_mode: 'allow' | 'deny';
  tools: string[];
  destructive_mode?: 'off' | 'allow';
  allowed_destructive_tools?: string[];
  effective_tools: string[];
  resources: Record<string, unknown>;
  /** For a grant that names repositories (GitHub's), each one its owner
   * chose and whether it is reached now; null for one that names none, or
   * was made before Switch kept them. */
  reach: GrantReach | null;
  /** What the grant's last token was made without, and who can change
   * that; an older server leaves it out. */
  withheld_permissions?: WithheldPermission[];
  /** What the grant lets the agent do, in a sentence. */
  summary: string;
}

/** A permission a grant's level asks for that its last token got less of
 * (`given`) or none of (null): GitHub's Issues, where the Switch GitHub App
 * does not ask for it (`missing_from` "app": `account` owns the App, `url` is
 * its settings page) or the installation on `account` has not accepted it
 * ("installation": `url` is the installation's page). All three are null
 * where Switch could not tell which. */
export interface WithheldPermission {
  permission: string;
  level: 'read' | 'write';
  given: 'read' | 'write' | null;
  missing_from?: 'app' | 'installation' | null;
  account?: string | null;
  url?: string | null;
}

/** Why a repository a grant chose is not reached now, each with its own fix. */
export type MissingReason =
  | 'not_in_installation'
  | 'app_not_installed'
  | 'sso_hidden'
  | 'suspended'
  | 'other_account'
  | 'not_writable'
  | 'unreachable';

export interface GrantRepository {
  id: number;
  /** "owner/name"; null for one Switch has not seen the name of. */
  name: string | null;
  state: 'ok' | 'missing';
  reason: MissingReason | null;
  /** Where on GitHub a missing one is fixed, where there is such a place. */
  fix_url: string | null;
}

export interface GrantReach {
  /** ok: every repository is reached; partial: some; no_access: none. */
  state: 'ok' | 'partial' | 'no_access';
  repositories: GrantRepository[];
  checked_at: string | null;
}

export interface ServiceGrants {
  grants: ServiceGrant[];
  /** Whether anyone can address the agent, and so use its grants. */
  addressing_open: boolean;
}

/** A catalog service, with the signed-in person's connection to it. */
/**
 * Whether the service is GitHub reached through the Switch GitHub App, whose
 * grants name repositories and a level. GitHub connected with a pasted token
 * is on or off for an agent, like any service that hands out the owner's own
 * token.
 */
export function githubThroughApp(
  service: Pick<ServiceConnection, 'slug' | 'pass_through'>
): boolean {
  return service.slug === 'github' && !service.pass_through;
}

/** Who allows Switch's address at the vendor, where, the vendor's page on it,
 * and the address itself. */
export interface WebAllowList {
  admin: string;
  steps: string;
  docs: string;
  callback_url: string;
}

/** The level a person connects a service at. */
export type ConnectLevel = 'read' | 'write';

export interface ServiceConnection {
  slug: string;
  name: string;
  /** Null for a custom connector filed under none. */
  category: string | null;
  description: string;
  enabled: boolean;
  beta?: boolean;
  connectable: boolean;
  /** Why the service cannot be granted to agents on this server; null when it can. */
  unavailable_reason: string | null;
  /** Whether it waits on the server's operator setting up its app under Connectors. */
  /** Why a person cannot sign in to it here though pasting a credential
   * connects it (GitHub with no App set up); null where signing in works. */
  sign_in_unavailable_reason: string | null;
  server_setup_needed: boolean;
  /** Whose app it signs in through here: the workspace's organization's own, or the server's. */
  app_source: 'organization' | 'server';
  /** GitHub only: the App it signs in through, as its URL names it; absent from older servers. */
  github_app_slug?: string | null;
  /**
   * Whose registered app a sign-in goes through, for a connector whose app
   * the server's operator or an organization registers at the vendor; null
   * for any other, and absent from older servers.
   */
  sign_in_app?: 'organization' | 'server' | null;
  /** Whether that app is the server's and the vendor is still reviewing it, so its sign-in page warns it is unverified. */
  app_in_review?: boolean;
  /**
   * Why it can be granted for reading only here (its GitHub App lacks the
   * write permissions), said beside the write choice it disables; null where
   * writing can be granted too.
   */
  read_only_reason: string | null;
  status: 'not_connected' | 'active' | 'needs_reauthorization';
  /**
   * Whether a grant hands the agent the owner's own token: on or off, at the
   * connection's level. False for GitHub through its App, whose grant names
   * repositories; true for GitHub connected with a pasted token.
   */
  pass_through: boolean;
  /**
   * Whether a pass-through grant still names Read or Write: the service lists
   * its tools by level, and a Read grant is offered only the reading ones.
   */
  grant_levels: boolean;
  /** Whether those levels follow the vendor's own labels on its tools, not lists in Switch. */
  levels_from_vendor: boolean;
  /** The longest a token handed out lives, in seconds; null when the catalog does not say. */
  token_lifetime: number | null;
  /** What a person pastes to connect a service connected with a key, and
   * where they make one; null for any other. */
  key: ServiceKeyForm | null;
  /** `none`: a custom connector to a server that takes no credentials. */
  auth_type: 'oauth' | 'api_key' | 'none';
  /** Whether the server can grant it here; `unavailable_reason` says why not. */
  configured: boolean;
  unavailable_code: string | null;
  /** Who makes it, and its own pages; null for one not built yet. A custom one may name only some pages. */
  publisher: string | null;
  links: CustomLinks | null;
  /** The vendor's MCP servers its agents' sessions call, if any. */
  mcp_urls: string[];
  /** Whether it is on in this workspace. */
  workspace_enabled: boolean;
  /** The workspace's organization locked it on or off, out of the workspace admin's reach. */
  organization_locked: boolean;
  /** Which setting `workspace_enabled` comes from; null where workspaces have no switch. */
  decided_by: WorkspaceServiceDecider | null;
  /** Whether a sign-in can start and finish here in the browser; false where
   * it returns only to Switch Console, and for a key. */
  web_sign_in: boolean;
  /** What the vendor's admin must allow before a web sign-in comes back
   * here, with this server's address to allow; null where nothing is. */
  web_allow_list: WebAllowList | null;
  /** Whether the dashboard can also sign in with a manual step (paste the
   * address back), which needs no admin approval at the vendor. */
  manual_sign_in: boolean;
  /** What a person picks before signing in or pasting (a vendor's site),
   * each from its fixed list; null where nothing is asked. */
  sign_in_choices: ServiceKeyField[] | null;
  /** What a person may paste in place of signing in (a token, or keys);
   * empty where the service takes none here. */
  paste: ServicePasteMethod[];
  /** Why the connection must be reconnected, where it must: `token_refused`
   * and `token_never_expires` ask for a new pasted credential, and
   * `sign_in_unavailable` for one in place of a sign-in this server can no
   * longer make. */
  reconnect_code: string | null;
  reconnect_reason: string | null;
  /** The level the person allowed when connecting; null while not connected. */
  consent: 'read' | 'write' | null;
  /** The levels it can be connected at, lowest first; a sign-in naming none
   * asks for the highest. Absent from older servers. */
  connect_levels?: ConnectLevel[];
  /** The connectors that replace this one: it is no longer connected anew,
   * and its connection keeps working until disconnected. Absent from older
   * servers. */
  replaced_by?: string[];
  /** What its levels leave out, in one line for people to read (the server's
   * access profile, such as Drive's own files only); null for most, absent
   * from older servers. */
  access_limit?: string | null;
  /** The connector app it signs in through, as Connector apps lists it: its
   * own, or the one it shares (Google Docs signs in through Google
   * Workspace's). Absent from older servers. */
  app?: { slug: string; name: string };
  /** The account connected, as the vendor names it. */
  external_identity: string | null;
  /** Whether the person may disconnect it: their own, while they have one. */
  can_revoke: boolean;
  /** How the person connected, and what they picked (a site); null while
   * not connected. */
  method: 'oauth' | 'token' | 'keys' | null;
  choices: Record<string, string> | null;
  /** What a pasted credential reaches, said in place of an access level;
   * null for a sign-in. */
  access_note: string | null;
  /** A remote MCP server added in the workspace; null for a catalogue connector. */
  custom: CustomConnectorFacts | null;
}

/** A credential a person may paste in place of signing in: its fields, and
 * whether it ends on a date the vendor holds or only when revoked. */
export interface ServicePasteMethod {
  method: 'token' | 'keys';
  label: string;
  fields: ServiceKeyField[];
  help_url: string | null;
  /** The vendor's form for a new one, already filled in for Switch, where it offers one. */
  create_url: string | null;
  /** The vendor's page listing the ones a person has made, where one is deleted. */
  manage_url: string | null;
  /** One short line for what the vendor's form gets wrong most often. */
  tip: string | null;
  expires: 'vendor' | 'never';
  access_note: string;
}

/** One value a person pastes (a key: secret) or picks (a site, among `choices`) to connect. */
export interface ServiceKeyField {
  name: string;
  label: string;
  secret: boolean;
  help: string | null;
  choices: string[] | null;
  /** On a sign-in choice: the app pins it, so `choices` holds its one value. */
  pinned?: boolean;
}

export interface ServiceKeyForm {
  fields: ServiceKeyField[];
  help_url: string | null;
}

/** Why nobody in a workspace can use a service: `UnavailableCode` in
 * `core/switch_core/connections/broker.py`. A server newer than this
 * dashboard may send one it doesn't know yet. */
export type UnavailableCode =
  | 'coming_soon'
  | 'switched_off'
  | 'needs_https'
  | 'needs_public_url'
  | 'app_not_set_up'
  | 'not_set_up'
  | 'organization_app_unusable'
  | 'not_fully_set_up'
  | 'key_never_expires';

/** Which setting decides whether a service is on in the workspace. */
export type WorkspaceServiceDecider =
  | 'organization_locked'
  | 'workspace'
  | 'organization_default'
  | 'workspace_default';

/** A catalog service as the workspace's settings show it: on or off here, and why. */
export interface WorkspaceService {
  slug: string;
  name: string;
  category: string;
  description: string;
  auth_type: ServiceConnection['auth_type'];
  enabled: boolean;
  decided_by: WorkspaceServiceDecider;
  organization_locked: boolean;
  /** The organization's unlocked setting, which applies once the workspace drops its own; null where it has none. */
  organization_default: boolean | null;
  /** Whether the caller may switch it here: an admin, on a service the organization has not locked. */
  can_change: boolean;
  /** Who made the setting that decides it; null for the workspace's default or a deleted account. */
  updated_by_name: string | null;
  updated_at: string | null;
  /** Whether the workspace's admin set it themselves. */
  workspace_set: boolean;
  /** Whose app it signs in through here: the workspace's organization's own, or the server's. */
  app_source: 'organization' | 'server';
  /** Why nobody here can use it whatever the switch says; null when they can. */
  unavailable_reason: string | null;
  unavailable_code: string | null;
  /** How many people have connected it and agents are granted it; null for anyone but an admin. */
  connected_members: number | null;
  granted_agents: number | null;
  /** The connectors that replace it, each switched on its own; absent from older servers. */
  replaced_by?: string[];
}

export interface WorkspaceServices {
  /** Whether the caller administers the workspace, and so may switch what isn't locked. */
  can_change: boolean;
  /** Whether a service nobody has set is on here. */
  on_by_default: boolean;
  /** The workspace's organization, where it has a say in connectors; null where it has none. */
  organization_name: string | null;
  services: WorkspaceService[];
}

/** What each level of a service offers, by its vendor's own tool labels. */
export type ToolLevels = {
  read: string[];
  write: string[];
  destructive?: string[];
  never: string[];
};

export interface GitHubRepository {
  id: number;
  name: string;
}

export interface GitHubInstallation {
  id: number;
  account: string;
  repositories: GitHubRepository[];
}

/** The signed-in person's GitHub connection, and the repositories the App lets them reach. */
/** The GitHub App a workspace signs in through: its organization's own, or
 * Switch's (the server's). */
export interface GitHubAppUsed {
  slug: string;
  url: string;
  source: 'organization' | 'server';
}

export type GitHubConnection =
  | { status: 'not_connected'; install_url: string | null; app?: GitHubAppUsed | null }
  | {
      status: 'connected';
      /** The App in use; null where none is (a pasted token only). */
      app?: GitHubAppUsed | null;
      /** `oauth` through the App; a pasted token reaches no installations. */
      method: 'oauth' | 'token' | 'keys';
      login: string;
      /** Where the App is installed; null where this server has no App. */
      install_url: string | null;
      installations: GitHubInstallation[];
      /** Organizations whose single sign-on hides their installation from this sign-in. */
      sso_hidden_organizations: string[];
    };

// ── Connector app credentials (the server's operator only) ───────────────
export type ConnectorAppKind = 'github_app' | 'oauth_client';

export type ConnectorAppField = 'client_id' | 'client_secret' | 'private_key' | 'choices';

/** Whether a secret is set, and how the operator recognises it; never the secret. */
export interface ConnectorAppSecret {
  set: boolean;
  /** A client secret's last four characters. */
  last4?: string | null;
  /** A private key's SHA-256 fingerprint, as GitHub lists it. */
  fingerprint?: string | null;
}

/** The app one connector signs in through, and where it comes from. */
export interface ConnectorApp {
  slug: string;
  name: string;
  kind: ConnectorAppKind;
  source: 'configuration' | 'saved' | 'none';
  /** The variables that set it from configuration. */
  configuration_variables: string[];
  /** GitHub's HOSTED_GITHUB_CONFIG_PATH: no private key, so it can't be copied. */
  deprecated: boolean;
  client_id: string | null;
  /** The client saved here, when there is one. */
  saved_client_id: string | null;
  fields: { slug?: string | null };
  /**
   * What the app pins, for a vendor whose app is made in one account (its
   * host): each value asked for when the app is saved. Empty for most.
   */
  choice_fields?: ConnectorAppChoiceField[];
  /** The values saved for `choice_fields`. */
  choices?: Record<string, string>;
  secrets: Record<string, ConnectorAppSecret>;
  /** Saved here, but configuration is set, so Switch uses that. */
  saved_ignored: boolean;
  /** Saved here under a key the server no longer has. */
  unreadable: boolean;
  /** Why the app saved here can't be used. */
  load_error: string | null;
  /** Where the vendor sends people back to Switch; null without a GATEWAY_PUBLIC_URL it accepts. */
  redirect_uri: string | null;
  /** Every address to register at the vendor: Core's own callback, or one per port of Switch Console's listener. */
  redirect_uris: string[];
  /** Whether the vendor sends people back to the server, so it needs GATEWAY_PUBLIC_URL. */
  needs_public_url: boolean;
  /** The scopes a sign-in asks for, where the vendor's app must list them:
   * those of every connector that signs in through it. */
  scopes: string[];
  /** The other connectors, by name, that sign in through this app. Absent
   * from older servers. */
  serves?: string[];
  /** Why it can't be set up here, before any vendor is asked; null when nothing stops it. */
  setup_blocked: string | null;
  /**
   * A GitHub App short of the write permissions, as GitHub last answered:
   * agents can only read through it, and a write grant is refused.
   */
  read_only: boolean;
  /** The permissions it lacks to write, as the App's settings page names them. */
  lacks_write: string[];
  install_url: string | null;
  /** When the app saved here was first saved; null with none saved. */
  created_at: string | null;
  updated_by_name: string | null;
  updated_at: string | null;
  connected_members: number;
  workspaces: number;
  /** Agents' grants on the connections made through the app in use. */
  agent_grants: number;
  /** A GitHub App's: the GitHub accounts those grants name repositories on. Absent from older servers. */
  grant_accounts?: GrantAccount[];
  /** Connections made through an app this server no longer uses. */
  stale_connections: number;
  /** The server's page only: organizations that use an app of their own,
   * so this one doesn't apply in their workspaces. Absent from older servers. */
  organizations_with_own_app?: number;
  /** An organization's page only: whether the server has an app its
   * workspaces use while the organization saves none of its own. */
  server_app?: boolean;
}

/** One value an app pins, typed when it is saved and held to `pattern` (in full). */
export interface ConnectorAppChoiceField {
  name: string;
  label: string;
  help: string | null;
  pattern: string;
}

/** The server's connector apps; a service that needs no app of the operator's is not listed. */
export interface ConnectorApps {
  public_url: string | null;
  apps: ConnectorApp[];
}

export interface ConnectorAppCheck {
  name: string;
  ok: boolean;
  message: string;
  field: ConnectorAppField | null;
  /** What the check could not see, for the operator to confirm themselves. */
  note: string | null;
}

export interface SaveConnectorAppInput {
  client_id: string;
  client_secret?: string;
  private_key?: string;
  /** Switching to another app on purpose: everyone connected must reconnect. */
  replace: boolean;
  /** The values the app pins (`ConnectorApp.choice_fields`); left out, the saved ones stay. */
  choices?: Record<string, string>;
}

/** A GitHub account agents' grants name repositories on: how many, and in how many grants. */
export interface GrantAccount {
  account: string;
  repositories: number;
  grants: number;
}

export interface ConnectorAppImpact {
  connected_members: number;
  workspaces: number;
  agent_grants: number;
  /** A GitHub App's: where the new App must be installed for grants to move to it. Absent from older servers. */
  grant_accounts?: GrantAccount[];
}

/**
 * The value a connector app save was refused over, when the vendor refused it
 * (a 422 that names its checks): the error the app's `call` raised carries the
 * route's answer as `body`. Null for any other failure.
 */
export function refusedConnectorAppField(error: unknown): ConnectorAppField | null {
  if (typeof error !== 'object' || error === null) return null;
  const { status, body } = error as { status?: unknown; body?: unknown };
  if (status !== 422 || typeof body !== 'object' || body === null || !('checks' in body))
    return null;
  const field = (body as { field?: unknown }).field;
  return typeof field === 'string' ? (field as ConnectorAppField) : null;
}

/** Whose apps a page manages: the server's, its operator's alone, or the
 * current workspace's organization's, its org admins'. */
export type ConnectorAppScope = 'server' | 'organization';

/** A saved app, and what the vendor said when Switch checked it; none from an older server. */
export interface SavedConnectorApp {
  app: ConnectorApp;
  checks: ConnectorAppCheck[];
}

/** GitHub's new-App form and the manifest to post to it (`POST …/manifest`). */
export interface GitHubAppManifestForm {
  action: string;
  manifest: Record<string, unknown>;
}

/** The App GitHub made from Switch's manifest, as GitHub names it. */
export interface CreatedGitHubApp {
  name: string;
  owner: string;
  html_url: string;
}

// ── Who uses a connector, from its page ──────────────────────────────────
/** One of the signed-in person's own agents, and its grant on a connector. */
export interface ServiceAgent {
  agent_id: string;
  name: string;
  granted: boolean;
  grant: ServiceGrant | null;
  /** Whether Switch Console runs it, so it can be granted a connector at all. */
  grantable: boolean;
  /** Others can address it, so they could have it act as its owner. */
  addressing_open: boolean;
}

/** Someone connected to a connector in this workspace, as its admins see them. */
export interface ConnectedPerson {
  user_id: string;
  name: string;
  status: Exclude<ServiceConnection['status'], 'not_connected'>;
  connected_at: string;
  /** How many of their agents are granted it. */
  agents: number;
  /** Someone else's: an admin's own is disconnected, not revoked. */
  can_revoke: boolean;
}

/** An agent granted a connector in this workspace, whoever owns it. */
export interface GrantedAgent {
  agent_id: string;
  name: string;
  owner_id: string;
  owner_name: string;
  grant: ServiceGrant;
  /** Others than its owner can address it, and so have it act as its owner. */
  addressing_open: boolean;
}

export interface ServiceInWorkspace {
  people: ConnectedPerson[];
  agents: GrantedAgent[];
}

/** How a sign-in ended, as the connector's page reads it on the way back:
 * `pending` while it never got back from the vendor. */
export interface SignInOutcome {
  status: 'pending' | 'checking' | 'connected' | 'failed';
  account: string | null;
  error: string | null;
  warning: string | null;
}

/** A custom connector's own facts: who it is for, who added it, where it is, and what the person looking may change. */
export type CustomConnectorFacts = {
  /** `personal`: the one who added it alone; `workspace`: everyone in it. */
  audience: 'personal' | 'workspace';
  added_by: { id: string; name: string };
  added_at: string;
  url: string;
  header_name: string | null;
  header_prefix: string | null;
  icon_data_url: string | null;
  /** The person looking added it or administers the workspace. */
  can_edit: boolean;
  /** The person looking administers the workspace. */
  can_change_audience: boolean;
};
