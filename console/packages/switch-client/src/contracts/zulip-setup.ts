/**
 * The checks before connecting Zulip, as Console and the dashboard show them:
 * the organization, the account Switch makes its bot with, and a bot of your
 * own. The wire shapes are in `client/zulip-setup-wire`.
 */

/** A Zulip organization, as its server describes itself. */
export type ZulipServerInfo = {
  /** The organization's own address, which the connection uses. */
  realmUrl: string;
  realmName: string;
  zulipVersion: string;
  featureLevel: number;
  /** Whether it runs a Zulip Switch works with: 11.0 or later. */
  supported: boolean;
};

/** A person's Zulip account, as its zuliprc gives it. */
export type ZulipAccount = { email: string; apiKey: string };

/** A person's Zulip account, to check before Switch makes its bot with it. */
export type ZulipAccountToCheck = ZulipAccount & { serverUrl: string };

/** A Zulip bot of your own, to check before connecting it. */
export type ZulipBot = {
  serverUrl: string;
  botEmail: string;
  apiKey: string;
  /** The account that makes one bot per agent, checked too; null to check the bot alone. */
  owner: ZulipAccount | null;
};

/**
 * How Switch shows an agent at work on Zulip: by editing its own message as
 * it goes, or, where the organization limits editing, with a 👀 reaction and
 * the answer as a new message.
 */
export type ZulipTurnMode = 'live' | 'reactions';

/** A person's account Switch can make its bot with: its organization, the name Zulip gives
 * the person, and the turn mode the organization gets. */
export type ZulipAccountChecked = ZulipServerInfo & {
  fullName: string;
  turnMode: ZulipTurnMode;
};

/** A Zulip bot that works: its organization, its name, who owns it and the turn mode it gets. */
export type ZulipBotChecked = ZulipServerInfo & {
  botFullName: string;
  botEmail: string;
  /** As Zulip names them; null where Zulip names no owner. */
  ownerName: string | null;
  /** The account that makes the agents' bots, as Zulip names it; null where none was given. */
  agentBotsOwnerName: string | null;
  turnMode: ZulipTurnMode;
};
