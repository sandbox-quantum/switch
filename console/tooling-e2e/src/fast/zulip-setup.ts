import { randomBytes } from 'node:crypto';
import { createServer, type IncomingMessage, type ServerResponse } from 'node:http';
import type { AddressInfo } from 'node:net';
import { expect } from 'vitest';
import { SwitchHttpError, errorDetail } from '../clients/switch-client.ts';
import type { FastScenario } from './scenario.ts';

const GENERIC_BOT = 'switch-bot@zulip.example.com';
const INCOMING_WEBHOOK_BOT = 'hook-bot@zulip.example.com';
const OUTGOING_WEBHOOK_BOT = 'outgoing-bot@zulip.example.com';
/** The bots it knows, by email: Zulip's `bot_type` and full name for each. */
const BOTS = new Map([
  [GENERIC_BOT, { botType: 1, fullName: 'Switch' }],
  [INCOMING_WEBHOOK_BOT, { botType: 2, fullName: 'Hook' }],
  [OUTGOING_WEBHOOK_BOT, { botType: 3, fullName: 'Relay' }],
]);
const OWNER_ID = 7;
const QUEUE_ID = 'e2e-queue';

/** A Zulip as far as the guided setup asks one, answering as Zulip's API does. */
interface StandInZulip {
  /** Its address, which it also gives as the organization's own. */
  origin: string;
  /** Every request it answered, as `METHOD /path`, with the bot it was signed in as. */
  asked: { route: string; bot: string | null }[];
  /** The event queues deleted through it. */
  deletedQueues: string[];
  close(): Promise<void>;
}

function signedInAs(request: IncomingMessage): { email: string; key: string } | null {
  const header = request.headers.authorization ?? '';
  if (!header.startsWith('Basic ')) return null;
  const decoded = Buffer.from(header.slice('Basic '.length), 'base64').toString('utf8');
  const colon = decoded.indexOf(':');
  return colon < 0 ? null : { email: decoded.slice(0, colon), key: decoded.slice(colon + 1) };
}

/**
 * Why Zulip refuses a bot's email and key, in its own words, or null when it
 * takes them. Zulip answers every one of these with the code UNAUTHORIZED, so
 * only the words say which it was; an incoming webhook bot may call nothing
 * the setup asks.
 */
function credentialRefusal(bot: { email: string; key: string }, key: string): string | null {
  if (!/^[A-Za-z0-9]{32}$/.test(bot.key)) return 'Malformed API key';
  if (bot.key !== key || !BOTS.has(bot.email)) return 'Invalid API key';
  if (bot.email === INCOMING_WEBHOOK_BOT) {
    return 'This API is not available to incoming webhook bots.';
  }
  return null;
}

/**
 * Served on this machine's loopback, which the stack's outbound policy lets
 * Switch reach by the name `localhost`. Every bot it knows shares `key`, a
 * well-formed Zulip API key.
 */
async function standInZulip(key: string): Promise<StandInZulip> {
  const asked: StandInZulip['asked'] = [];
  const deletedQueues: string[] = [];
  let origin = '';
  const server = createServer((request: IncomingMessage, response: ServerResponse) => {
    const url = new URL(request.url ?? '/', origin);
    const route = `${request.method} ${url.pathname}`;
    const bot = signedInAs(request);
    asked.push({ route, bot: bot?.email ?? null });
    const send = (status: number, body: Record<string, unknown>) => {
      response.writeHead(status, { 'Content-Type': 'application/json' });
      response.end(
        JSON.stringify({ result: status === 200 ? 'success' : 'error', msg: '', ...body })
      );
    };
    if (route === 'GET /api/v1/server_settings') {
      send(200, {
        realm_url: origin,
        realm_name: 'E2E Zulip',
        zulip_version: '11.2',
        zulip_feature_level: 400,
      });
      return;
    }
    if (bot === null) {
      send(401, {
        code: 'UNAUTHORIZED',
        msg: 'Not logged in: API authentication or user session required',
      });
      return;
    }
    const refused = credentialRefusal(bot, key);
    if (refused !== null) {
      send(401, { code: 'UNAUTHORIZED', msg: refused });
      return;
    }
    switch (route) {
      case 'GET /api/v1/users/me':
        send(200, {
          is_bot: true,
          bot_type: BOTS.get(bot.email)?.botType,
          full_name: BOTS.get(bot.email)?.fullName,
          email: bot.email,
          bot_owner_id: OWNER_ID,
        });
        return;
      case `GET /api/v1/users/${OWNER_ID}`:
        send(200, { user: { full_name: 'Ada Lovelace' } });
        return;
      case 'POST /api/v1/register':
        send(200, {
          queue_id: QUEUE_ID,
          realm_allow_message_editing: true,
          realm_message_content_edit_limit_seconds: null,
        });
        return;
      case 'DELETE /api/v1/events':
        deletedQueues.push(url.searchParams.get('queue_id') ?? '');
        send(200, {});
        return;
      default:
        send(404, { code: 'BAD_REQUEST', msg: `No ${route} here` });
    }
  });
  await new Promise<void>((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', () => resolve());
  });
  origin = `http://localhost:${(server.address() as AddressInfo).port}`;
  return {
    origin,
    asked,
    deletedQueues,
    close: () =>
      new Promise<void>((resolve) => {
        server.close(() => resolve());
        server.closeAllConnections();
      }),
  };
}

/** The status and the server's sentence a refused request gets. */
async function refusal(call: () => Promise<unknown>): Promise<[number, string]> {
  try {
    await call();
  } catch (error) {
    if (error instanceof SwitchHttpError) return [error.status, errorDetail(error.body)];
    throw error;
  }
  throw new Error('The request was not refused');
}

/**
 * The two checks the guided setup of a Zulip bot of your own makes before
 * anything is stored, through the gateway as the workspace's admin, against a
 * stand-in Zulip the harness serves on this machine:
 *
 * 1. the organization at an address answers with its own address, name and
 *    version, and whether Switch works with it; an address with a path is
 *    refused in a sentence without Zulip being asked;
 * 2. a Generic bot's email and key check out, with its owner and the turn
 *    mode the organization's edit settings give, and the event queue the
 *    check registers is deleted again. The key is not in the answer. A key
 *    Zulip doesn't know, a malformed one, and a bot that is not a Generic bot
 *    are each refused in a sentence: an incoming webhook bot by Zulip's own
 *    refusal, read by its words as Zulip sends it, and an outgoing webhook
 *    bot by its type;
 * 3. a plain member may make neither check.
 *
 * It needs a server that offers Zulip and may reach this machine's
 * `localhost`, which only the throwaway stack is set up for
 * (`scripts/ephemeral-stack.sh`).
 */
export const zulipSetupChecks: FastScenario = {
  header: {
    id: 'zulip-setup-checks',
    covers: [
      'POST /gateway/collaborations/setup/zulip/server',
      'POST /gateway/collaborations/setup/zulip/check',
    ],
    lane: 'fast',
    environments: ['ephemeral'],
    owner: 'platform',
    requires: [],
  },
  async run({ fixtures, switchClient }) {
    const enabled = await switchClient.enabledFeatureFlags();
    if (!enabled.has('zulip_messaging') && !enabled.has('additional_messaging_platforms')) {
      throw new Error(
        'This server does not offer Zulip. Turn on zulip_messaging, as scripts/ephemeral-stack.sh does for the fast lane.'
      );
    }
    const key = randomBytes(16).toString('hex');
    const zulip = await standInZulip(key);
    fixtures.defer('the stand-in Zulip', () => zulip.close());

    // ── The organization ────────────────────────────────────────────────────
    expect(
      await switchClient.checkZulipServer(`${zulip.origin}/`),
      'the organization at the address'
    ).toEqual({
      realm_url: zulip.origin,
      realm_name: 'E2E Zulip',
      zulip_version: '11.2',
      feature_level: 400,
      supported: true,
    });
    expect(zulip.asked, 'what the server check asked').toEqual([
      { route: 'GET /api/v1/server_settings', bot: null },
    ]);

    const [withPath, pathRefusal] = await refusal(() =>
      switchClient.checkZulipServer(`${zulip.origin}/login/`)
    );
    expect(withPath, 'an address with a path').toBe(422);
    expect(pathRefusal).toMatch(/address alone, with no path/);
    expect(zulip.asked, 'Zulip asked about an address with a path').toHaveLength(1);

    // ── The bot ─────────────────────────────────────────────────────────────
    zulip.asked.length = 0;
    const checked = await switchClient.checkZulipBot({
      serverUrl: zulip.origin,
      botEmail: GENERIC_BOT,
      apiKey: key,
    });
    expect(checked, 'the bot that checked out').toEqual({
      realm_url: zulip.origin,
      realm_name: 'E2E Zulip',
      zulip_version: '11.2',
      feature_level: 400,
      supported: true,
      bot_full_name: 'Switch',
      bot_email: GENERIC_BOT,
      owner_name: 'Ada Lovelace',
      agent_bots_owner_name: null,
      turn_mode: 'live',
    });
    expect(JSON.stringify(checked), 'the answer to a bot check').not.toContain(key);
    expect(
      zulip.asked.filter((request) => request.route !== 'GET /api/v1/server_settings'),
      'what the bot check asked as the bot'
    ).toEqual([
      { route: 'GET /api/v1/users/me', bot: GENERIC_BOT },
      { route: `GET /api/v1/users/${OWNER_ID}`, bot: GENERIC_BOT },
      { route: 'POST /api/v1/register', bot: GENERIC_BOT },
      { route: 'DELETE /api/v1/events', bot: GENERIC_BOT },
    ]);
    expect(zulip.deletedQueues, 'the event queues left behind').toEqual([QUEUE_ID]);

    for (const [apiKey, what] of [
      [randomBytes(16).toString('hex'), 'a key Zulip does not know'],
      [`${key}-not-it`, 'a malformed key'],
    ] as const) {
      const [wrongKey, wrongKeyRefusal] = await refusal(() =>
        switchClient.checkZulipBot({ serverUrl: zulip.origin, botEmail: GENERIC_BOT, apiKey })
      );
      expect(wrongKey, what).toBe(422);
      expect(wrongKeyRefusal, what).toMatch(/doesn't accept that bot email and API key/);
    }

    const [incoming, incomingRefusal] = await refusal(() =>
      switchClient.checkZulipBot({
        serverUrl: zulip.origin,
        botEmail: INCOMING_WEBHOOK_BOT,
        apiKey: key,
      })
    );
    expect(incoming, 'an incoming webhook bot').toBe(422);
    // Switch's own sentence for the kind of bot, not Zulip's words quoted back.
    expect(incomingRefusal).toMatch(/^This bot is an incoming webhook bot, which hears only some/);

    const [outgoing, outgoingRefusal] = await refusal(() =>
      switchClient.checkZulipBot({
        serverUrl: zulip.origin,
        botEmail: OUTGOING_WEBHOOK_BOT,
        apiKey: key,
      })
    );
    expect(outgoing, 'an outgoing webhook bot').toBe(422);
    expect(outgoingRefusal).toMatch(/^This bot is an outgoing webhook bot, which hears only some/);

    // ── Admins only ─────────────────────────────────────────────────────────
    const member = await fixtures.account('member');
    zulip.asked.length = 0;
    const [memberServer] = await refusal(() => member.client.checkZulipServer(zulip.origin));
    expect(memberServer, 'a plain member checking an organization').toBe(403);
    const [memberBot] = await refusal(() =>
      member.client.checkZulipBot({ serverUrl: zulip.origin, botEmail: GENERIC_BOT, apiKey: key })
    );
    expect(memberBot, 'a plain member checking a bot').toBe(403);
    expect(zulip.asked, 'Zulip asked for a plain member').toEqual([]);
  },
};
