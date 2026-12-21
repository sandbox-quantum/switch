/** The messaging apps a workspace is connected to, the chat accounts people link, Teams placements and app installs, as their routes answer for them. */

export interface BridgeDetail {
  bridge_id: string;
  bridge_type: string;
  display_name: string;
  status: string;
  agent_greetings_enabled: boolean;
  // Whether the platform can create channels at all. Fixed per platform —
  // not something an operator can change.
  channel_creation_supported: boolean;
  // Whether this operator has allowed this connection to create channels.
  // Only meaningful when channel_creation_supported is true.
  channel_creation_enabled: boolean;
  // Why a new channel cannot be made here yet even so — a Teams connection
  // with no default team — or null. Absent on an older server.
  channel_creation_blocker?: string | null;
  // Why no existing channel can be linked by id on this connection, or null
  // when one can — the Switch Telegram app, whose chats come from connecting.
  channel_ids_refused?: string | null;
  // Whether a new room here can have a private channel, and whether that needs
  // the person asking to have linked their account there (Teams names them its
  // owner). Absent on an older server.
  private_channels_supported?: boolean;
  private_channel_needs_linked_account?: boolean;
  public_channel_adds_creator?: boolean;
  room_count: number;
  created_at: string;
  // Empty for platforms whose app is installed through their own admin UI.
  install_links?: BridgeInstallLink[];
  // What those links do not cover — chats that have to be joined by hand.
  install_note?: string | null;
  // Something only the platform's side can fix, found while the bridge runs —
  // an approval withdrawn, the app blocked by the organisation's admin — in
  // plain words for a banner on the connection. Null while nothing is known
  // to be wrong, or the bridge is not running.
  attention: string | null;
  // What resolves `attention` from here, for a connection linked as a device
  // of a phone that has to be linked again: "link_again" on Switch's own app,
  // "link_again_own_daemon" on the workspace's own daemon, linked again into
  // this connection. Absent on a server predating it.
  attention_action?: 'link_again' | 'link_again_own_daemon' | null;
  // The email of the account the connection makes a bot per agent with (a
  // Zulip connection's agent bots owner), for a workspace admin. Null when it
  // makes none, or to anyone else.
  agent_bots_owner: string | null;
  // Whether the workspace chooses, here, which of the platform's teams the
  // connection's app is in (the distributed Teams app). False while the
  // bridge is not running.
  team_placement_supported: boolean;
  // What the caller may do to the connection: change it, and delete it. A
  // connection an install holds is refused at the time, with the reason.
  can_manage: boolean;
  can_delete: boolean;
  // The app new rooms use when none is named.
  is_default: boolean;
  // Opens the app's workspace in the platform itself. Null when the bridge is
  // not running or the platform has no such link.
  home_url: string | null;
  // Whether the platform delivers this app's events to an address of its
  // own, and that address. Null where Switch's configuration has no public
  // address to give it.
  receives_webhooks: boolean;
  webhook_url: string | null;
  // Whether the platform's user directory can be searched. Where it cannot
  // (Telegram), only people who have written in a connected chat can be
  // found.
  directory_search_supported: boolean;
  // What the account search can find a person by here, as its placeholder
  // ("Your name or handle"): only what really matches.
  directory_search_hint: string;
  // Whether deleting it keeps its rooms in Switch, no longer linked to the
  // platform, with their messages up to then deleted 30 days later, rather
  // than deleting them: a Signal connection made by an earlier release.
  keeps_rooms_on_delete: boolean;
}

export interface ExternalUserSummary {
  id: string;
  bridge_id: string;
  external_user_id: string;
  external_username: string;
}

// ── Types ────────────────────────────────────────────────────────────────────
export interface BridgeInstallLink {
  key: string;
  label: string;
  description: string;
  url: string;
}

// ── Collaborations ───────────────────────────────────────────────────────────
export interface BridgeConfigSchema {
  type: string;
  properties: Record<
    string,
    {
      type?: string;
      title?: string;
      description?: string;
      default?: unknown;
      format?: string;
    }
  >;
  required?: string[];
}

export interface BridgeTypeInfo {
  key: string;
  // How a person names the platform ("Microsoft Teams").
  display_name: string;
  // The platform's logo as SVG markup, or null where Switch ships none. Drawn
  // as an image from a data: URL, never inlined into the page.
  icon_svg: string | null;
  config_schema: BridgeConfigSchema;
  // Whether this platform can create channels at all. Fixed per platform.
  channel_creation_supported: boolean;
  // The platform's page under the messaging-apps docs, or null where there is none.
  docs_slug: string | null;
  // Whether its people can be searched, which linking an account needs.
  directory_search_supported: boolean;
  // Whether its connections receive the platform's events on an address of their own.
  receives_webhooks: boolean;
  // For a platform that receives webhooks, whether Switch has a public address
  // for it to send them to; null for one that receives none. Absent on an
  // older server.
  public_address?: boolean | null;
}

export interface BridgeUpdateInput {
  agent_greetings_enabled?: boolean;
  channel_creation_enabled?: boolean;
  // Merged over the stored config, not substituted for it. Used to set the
  // distributed Teams app's default team — see `updateBridge`'s callers in
  // the Teams placements panel.
  connection_config?: Record<string, unknown>;
}

// ── Your chat accounts ───────────────────────────────────────────────────────
//
// Which account in each messaging app is the signed-in person. A link waits
// until the account itself confirms it, by posting a one-time code from it,
// and counts for nothing before then. Every call here raises the refusal with
// the server's words: they say what to do next (the app is not running, the
// account is a bot nobody can link, the code has already been used).
/** An account linked to the signed-in person, from `GET /auth/me/identities`. */
export interface LinkedIdentity {
  /** The account's row id, which the calls below take. */
  id: string;
  bridge_id: string;
  bridge_display_name: string;
  bridge_type: string;
  external_user_id: string;
  external_username: string;
  /** How to name the account: absent (older servers) or `has_handle` true
   *  means `@external_username`; else the person's name, as the platform
   *  shows it, because the handle is one Switch made up. */
  external_display_name?: string;
  has_handle?: boolean;
  /** False for a link made before links had to be confirmed: it counts, and
   *  its owner is asked to confirm it. */
  verified: boolean;
  /** When the link started counting. */
  linked_at: string;
  /** For an older link: whether a request to confirm it is waiting for the
   *  account. It ending while the link stays means the confirmation was
   *  cancelled (a wrong number tapped, say), not the link. */
  awaiting_confirmation: boolean;
}

/** An account waiting to confirm a link to the signed-in person. It counts
 *  for nothing yet. */
export interface PendingIdentity {
  id: string;
  bridge_id: string;
  bridge_display_name: string;
  bridge_type: string;
  external_user_id: string;
  external_username: string;
  /** How to name the account: absent (older servers) or `has_handle` true
   *  means `@external_username`; else the person's name, as the platform
   *  shows it, because the handle is one Switch made up. */
  external_display_name?: string;
  has_handle?: boolean;
  /** Who started it, when that was an admin rather than the person. */
  requested_by_name: string | null;
  /** When the last code stops working; null when none has been issued. */
  code_expires_at: string | null;
}

/** A one-time code that confirms a link when posted from the account. The
 *  server keeps no copy: asking again issues a new one and retires this. */
export interface LinkCode {
  code: string;
  expires_at: string;
  /** Its lifetime when issued, to count down on this machine's clock rather
   *  than compare `expires_at` with a clock that may be wrong. */
  expires_in_seconds: number;
  /** How to post it on this platform, in Markdown whose only markup is the
   *  command in backticks. */
  instructions: string;
  /** The message Switch sent the account with numbers to tap, the quicker way
   *  to confirm; absent from a server that sends none. */
  prompt?: LinkPrompt | null;
}

/** The direct message offering numbers to tap: tapping `number` confirms
 *  the link, the same proof as posting the code. */
export interface LinkPrompt {
  number: number;
  sent: boolean;
  /** Why no message went out, when `sent` is false. */
  unavailable_reason: string | null;
  /** Opens the message on the platform, where it can link to one. */
  link: string | null;
}

export interface IdentityClaimant {
  user_id: string;
  user_name: string;
  verified: boolean;
  can_unlink: boolean;
}

/** The account a claim was made on, with everyone recognised on it and, when
 *  the link now waits for the account, the code that confirms it. */
export interface ClaimedAccount extends ExternalUserSummary {
  claimed_by: IdentityClaimant[];
  link_request: { user_id: string; code: LinkCode | null } | null;
}

export interface DirectoryPerson {
  /** The platform's own id for the account, which a claim names. */
  external_user_id: string;
  username: string;
  display_name: string;
  email: string | null;
  /** False when `username` is a handle Switch made up for someone the
   *  platform gave none (Telegram without a username): show the name alone. */
  has_handle: boolean;
  /** The account's row id when Switch has seen it, else null. */
  known_external_user_id: string | null;
  claimed_by: IdentityClaimant[];
}

/** Who a search found. `known` means the platform has no directory and the
 *  answer is only the accounts Switch has seen, which `note` explains. */
export interface DirectorySearch {
  source: 'directory' | 'known';
  note: string | null;
  users: DirectoryPerson[];
}

/** A link made before links had to be confirmed, as an admin reviews them. */
export interface UnconfirmedLink {
  id: string;
  external_user_id: string;
  external_username: string;
  user_id: string;
  user_name: string;
}

// ── Teams placements ─────────────────────────────────────────────────────────
//
// Which of the organisation's teams the distributed Teams app is in. Chosen
// from the connection once a Microsoft admin has approved the app — see
// `BridgeDetail.team_placement_supported`. Every call here is refused (404)
// for a bridge that is not a running connection on that app.
export interface TeamPlacement {
  team_id: string;
  name: string;
  /** Null when the team's apps could not be read (archived, restricted). */
  has_switch: boolean | null;
  is_default: boolean;
}

export interface TeamPlacements {
  teams: TeamPlacement[];
  default_team_id: string | null;
  // Whether the app is in the organisation's catalogue yet, which adding it
  // to a team needs. `catalog_problem` says why when it is not, and the
  // package can be downloaded for a Teams admin to upload by hand.
  in_catalog: boolean;
  catalog_problem: string | null;
}

export interface DownloadedFile {
  blob: Blob;
  filename: string;
}

// ── Installed apps ───────────────────────────────────────────────────────────
//
// The other way a connection comes into being: instead of an operator
// registering their own app and pasting its credentials, they install this
// deployment's app into their workspace and the platform hands the credential
// back. Most deployments have no app of their own, so `fetchInstallablePlatforms`
// answering with an empty list is the ordinary case and not a failure.
export interface InstalledApp {
  id: string;
  platform: string;
  external_workspace_id: string;
  // What a person calls it — a chat's room, or the workspace an OAuth install
  // came from — while it still has one. Null once it has ended, and for a chat
  // whose room the viewer may not see; absent from a server that predates it.
  name?: string | null;
  // "active", "disconnected" (ended here) or "revoked" (ended at the
  // platform). The last two are kept apart because an operator whose
  // connection stopped working needs to know which of the two it was.
  status: string;
  // The platform's own spelling of what was granted, shown verbatim.
  scopes: string;
  bridge_id: string | null;
  installed_at: string;
  ended_at: string | null;
  can_disconnect: boolean;
}

// An install just disconnected, and what disconnecting it left that the
// server hasn't removed, in words for the admin: an account left on a daemon
// whose app is turned off here, or one the daemon couldn't load to delete.
// Null when nothing is.
export interface DisconnectedApp extends InstalledApp {
  left_behind: string | null;
}

// A platform installed by claiming a chat (Telegram) rather than by OAuth, and
// what the signed-in person may do with it. Worked out by the server because
// the split — an admin connects the first chat, members the rest — depends on
// whether the organisation has a connection yet. `connected` outlives the
// chats: the connection stays until an admin deletes it.
export interface ClaimablePlatform {
  platform: string;
  connected: boolean;
  can_add_chat: boolean;
}

// The OAuth platforms, offered to a tenant admin only, as the list they have
// always been read as — with the claim-based platforms and the ones linked as
// a device of the team's phone carried alongside, from the same response,
// rather than fetched a second time. A server that predates either sends none.
export type InstallablePlatforms = string[] & {
  claimable?: ClaimablePlatform[];
  linkable?: string[];
};

// A link that adds the bot to a group and connects it, and the bare code a
// channel admin posts as `/connect <code>` instead, after adding the bot by
// `bot_handle`. The link and code work once, for ten minutes.
export interface ChatClaim {
  url: string;
  code: string;
  bot_handle: string;
}
