import { z } from 'zod';
import type {
  ZulipAccount,
  ZulipBot,
  ZulipBotChecked,
  ZulipServerInfo,
} from '../contracts/switch-servers';

/**
 * The wire shapes of checking a Zulip bot of your own before connecting it
 * (`/gateway/collaborations/setup/zulip/server` and `…/zulip/check`), and of
 * changing an existing connection's agent bots owner, read and written the
 * same way by Console and the dashboard. Neither check stores anything, and
 * no route answers with a key.
 */

const serverJson = z.object({
  realm_url: z.string(),
  realm_name: z.string(),
  zulip_version: z.string(),
  feature_level: z.number(),
  supported: z.boolean(),
});

const checkedJson = serverJson.extend({
  bot_full_name: z.string(),
  bot_email: z.string(),
  owner_name: z.string().nullable(),
  agent_bots_owner_name: z.string().nullable(),
  turn_mode: z.enum(['live', 'reactions']),
});

/** The body that asks about an organization. */
export function zulipServerBody(serverUrl: string): Record<string, string> {
  return { server_url: serverUrl };
}

/** The body that checks a bot, and the agent bots owner where one is given. It carries
 * the keys: do not log it. */
export function zulipBotBody(bot: ZulipBot): Record<string, string> {
  const body: Record<string, string> = {
    server_url: bot.serverUrl,
    bot_email: bot.botEmail,
    api_key: bot.apiKey,
  };
  if (bot.owner !== null) {
    body.owner_email = bot.owner.email;
    body.owner_api_key = bot.owner.apiKey;
  }
  return body;
}

/** The `PATCH /gateway/collaborations/{id}` body that names the account making an existing
 * connection's agent bots, or with null turns agent bots off. The server merges it over the
 * stored config and checks the account with Zulip before saving. It carries the key: do not
 * log it. */
export function zulipAgentBotsBody(owner: ZulipAccount | null): {
  connection_config: { owner_email: string | null; owner_api_key: string | null };
} {
  return {
    connection_config:
      owner === null
        ? { owner_email: null, owner_api_key: null }
        : { owner_email: owner.email, owner_api_key: owner.apiKey },
  };
}

function serverInfo(body: z.infer<typeof serverJson>): ZulipServerInfo {
  return {
    realmUrl: body.realm_url,
    realmName: body.realm_name,
    zulipVersion: body.zulip_version,
    featureLevel: body.feature_level,
    supported: body.supported,
  };
}

/** What an organization's server said about itself. Throws on a body that is not that. */
export function zulipServerInfoFromJson(json: unknown): ZulipServerInfo {
  return serverInfo(serverJson.parse(json));
}

/** A bot that checked out. Throws on a body that is not one, a turn mode it does not know included. */
export function zulipBotCheckedFromJson(json: unknown): ZulipBotChecked {
  const body = checkedJson.parse(json);
  return {
    ...serverInfo(body),
    botFullName: body.bot_full_name,
    botEmail: body.bot_email,
    ownerName: body.owner_name,
    agentBotsOwnerName: body.agent_bots_owner_name,
    turnMode: body.turn_mode,
  };
}
