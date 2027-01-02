import type { ZulipAccount } from '../contracts/switch-servers';
import { readZuliprc, sameZulipOrg } from './zuliprc';

/**
 * Agent bots on a Zulip connection that already exists: one Zulip bot per
 * agent, made with a person's account (the "agent bots owner"), so each agent
 * posts under its own name and picture. The connect guide asks for that
 * account once; this is how an admin adds, re-keys or drops it afterwards.
 */

/** Whether a connection of this platform makes a bot per agent with a person's account,
 * so an admin is offered the setting. */
export function offersAgentBots(bridgeType: string): boolean {
  return bridgeType === 'zulip';
}

/** The account a person's zuliprc gives, or why it was refused. Never the text. */
export type AgentBotsOwnerRead =
  | { kind: 'read'; account: ZulipAccount }
  | { kind: 'refused'; reason: string };

/**
 * The account a person's zuliprc gives, to make the agents' bots on the
 * connection to `orgUrl`. Refused where the text is not a zuliprc, or where
 * it names another organization, whose key is never sent to this one.
 */
export function agentBotsOwnerFrom(text: string, orgUrl: string): AgentBotsOwnerRead {
  const read = readZuliprc(text, 'account');
  if (read.kind === 'refused') return read;
  const { email, key, site } = read.zuliprc;
  if (site !== null && !sameZulipOrg(site, orgUrl)) {
    return {
      kind: 'refused',
      reason: `This zuliprc is for ${site}, but this connection is to ${orgUrl}. Use the zuliprc of an account there.`,
    };
  }
  return { kind: 'read', account: { email, apiKey: key } };
}
