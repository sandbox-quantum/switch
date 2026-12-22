import type { CustomConnectorFacts } from './connectors';

/**
 * What an agent's Connectors page reads of its owner's services and of the
 * agent's grants on them. Each app parses its own wire shape and hands these
 * over, so the page reads the same on both.
 */

export type DestructiveMode = 'off' | 'allow';

/** A grant giving an agent access to its owner's connection to a service. */
export type ServiceGrant = {
  service: string;
  name: string;
  access: 'read' | 'write';
  resources: Record<string, unknown>;
  /** What the grant lets the agent do, in a sentence. */
  summary: string;
  /** Destructive tool policy for write grants (`off` | `allow`); absent from older servers. */
  destructive_mode?: DestructiveMode;
  /** Destructive tool names explicitly confirmed under `allow`; absent from older servers. */
  allowed_destructive_tools?: string[];
  /**
   * The grant was made for another account than the one connected now, so it
   * gives no access until it is made again. An older server leaves it out.
   */
  account_changed?: boolean;
  /**
   * How much of what a GitHub grant chose its App reaches, as Switch last
   * checked; null where it has not checked. An app or server that doesn't
   * say leaves it out.
   */
  reach?: GrantReach | null;
  /**
   * What the grant's last token was made without, and who can change that.
   * An older server leaves it out.
   */
  withheld_permissions?: WithheldPermission[];
};

/**
 * A permission a grant's level asks for that its last token got less of
 * (`given`) or none of (null): GitHub's Issues, where the Switch GitHub App
 * does not ask for it (`missing_from` "app": `account` owns the App, `url` is
 * its settings page) or the installation on `account` has not accepted it
 * ("installation": `url` is the installation's page). All three are null
 * where Switch could not tell which.
 */
export type WithheldPermission = {
  permission: string;
  level: 'read' | 'write';
  given: 'read' | 'write' | null;
  missing_from?: 'app' | 'installation' | null;
  account?: string | null;
  url?: string | null;
};

/** A GitHub grant's repositories as Switch last checked them. */
export type GrantReach = {
  /** ok: every repository is reached; partial: some; no_access: none. */
  state: 'ok' | 'partial' | 'no_access';
  repositories: { id: number; state: 'ok' | 'missing' }[];
};

export type ServiceGrants = {
  grants: ServiceGrant[];
  /** Whether anyone can address the agent, and so use its grants. */
  addressing_open: boolean;
};

/** One catalog service, with the owner's connection to it, as far as a grant needs. */
export type GrantableService = {
  slug: string;
  name: string;
  description: string;
  enabled: boolean;
  /** Whether it can be connected here: there is something to connect it to. */
  connectable: boolean;
  status: 'connected' | 'not_connected' | 'needs_reauthorization' | 'coming_soon';
  /** Why the service cannot be granted to agents here; null when it can. */
  unavailable_reason: string | null;
  /** Why it can be granted for reading only here; null where writing can be granted too. */
  read_only_reason: string | null;
  /** Whether a grant hands the agent the owner's own token: on or off, at the connection's level. */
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
  /** Its key form, for a service connected with a key; else null. Only its presence is read. */
  key: object | null;
  /** Whether the workspace has it switched on; null where workspaces have no switch. */
  workspace_enabled: boolean | null;
  /** Whether the connector is currently active behind `beta_connectors`. */
  beta?: boolean;
  /** A remote MCP server added in the workspace; null for a catalogue connector. */
  custom: CustomConnectorFacts | null;
  /** The services that replace it; a replaced one is no longer offered to connect. */
  replaced_by: string[];
  /** The level the owner's connection was made at; null where it names none. */
  consent: 'read' | 'write' | null;
  /** The levels a sign-in may ask for, to pick before signing in; empty where none is picked. */
  connect_levels: ('read' | 'write')[];
};

/** The owner's GitHub connection, as far as naming a grant's repositories needs. */
export type GrantGitHub =
  | { status: 'not_connected' }
  | {
      status: 'connected';
      installations: { id: number; repositories: { id: number; name: string }[] }[];
    };

/**
 * What each level of a service offers, where the vendor's own tool labels
 * decide (`levels_from_vendor`): the tools it marks read-only, the rest, and
 * those no grant is offered. Read from the vendor when asked.
 */
export type ToolLevels = {
  read: string[];
  write: string[];
  /** Destructive tools (from vendor `destructiveHint` or catalog overrides); absent from older servers. */
  destructive?: string[];
  never: string[];
};
