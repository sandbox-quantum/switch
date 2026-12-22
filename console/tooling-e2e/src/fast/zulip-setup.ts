import { randomBytes } from 'node:crypto';
import { createServer, type IncomingMessage, type ServerResponse } from 'node:http';
import type { AddressInfo } from 'node:net';
import { expect } from 'vitest';
import { SwitchHttpError, errorDetail } from '../clients/switch-client.ts';
import type { FastScenario } from './scenario.ts';

const GENERIC_BOT = 'switch-bot@zulip.example.com';
const INCOMING_WEBHOOK_BOT = 'hook-bot@zulip.example.com';
const OUTGOING_WEBHOOK_BOT = 'outgoing-bot@zulip.example.com';
/** The person whose account Switch makes its bot with, and who owns the bots above. */
const PERSON = 'ada@zulip.example.com';
const OWNER_ID = 7;
const QUEUE_ID = 'e2e-queue';
/** A name another account holds, which Zulip refuses for a new bot. */
const TAKEN_NAME = 'Taken Name';
/** A bot made under this name is then refused its own key, so checking it before the
 * connection is stored fails, and Switch has to take the bot back. */
const REFUSED_BOT_NAME = 'Refused By Zulip';
/** The bot Switch makes and connects, and the short name Zulip's address for it starts from. */
const MADE_NAME = 'E2E Switch';
const MADE_SHORT_NAME = 'e2e-switch';

/** An account the stand-in knows: Zulip's `bot_type` (null for a person), and its key. */
interface Account {
  userId: number;
  fullName: string;
  botType: number | null;
  key: string;
  ownerId: number | null;
  active: boolean;
}

/** A Zulip as far as setting it up asks one, answering as Zulip's API does. */
interface StandInZulip {
  /** Its address, which it also gives as the organization's own. */
  origin: string;
  /** Every request it answered, as `METHOD /path`, with the account it was signed in as. */
  asked: { route: string; bot: string | null }[];
  /** The event queues deleted through it. */
  deletedQueues: string[];
  /** The bots made through it, by email. */
  made: Map<string, Account & { pictures: number }>;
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
 * Why Zulip refuses an account's email and key, in its own words, or null when
 * it takes them. Zulip answers every one of these with the code UNAUTHORIZED,
 * so only the words say which it was; an incoming webhook bot may call nothing
 * the setup asks.
 */
function credentialRefusal(
  signed: { email: string; key: string },
  account: Account | undefined
): string | null {
  if (!/^[A-Za-z0-9]{32}$/.test(signed.key)) return 'Malformed API key';
  if (account === undefined || account.key !== signed.key) return 'Invalid API key';
  if (!account.active) return 'Account is deactivated';
  if (account.botType === 2) return 'This API is not available to incoming webhook bots.';
  return null;
}

function readBody(request: IncomingMessage): Promise<string> {
  return new Promise((resolve, reject) => {
    const chunks: Buffer[] = [];
    request.on('data', (chunk: Buffer) => chunks.push(chunk));
    request.on('end', () => resolve(Buffer.concat(chunks).toString('utf8')));
    request.on('error', reject);
  });
}

/** A key as Zulip makes one: 32 letters and digits. */
function zulipKey(): string {
  return randomBytes(16).toString('hex');
}

/**
 * Served on this machine's loopback, which the stack's outbound policy lets
 * Switch reach by the name `localhost`. The bots it starts with, and the
 * person, share `key`, a well-formed Zulip API key; a bot made through it gets
 * a key of its own.
 */
async function standInZulip(key: string): Promise<StandInZulip> {
  const asked: StandInZulip['asked'] = [];
  const deletedQueues: string[] = [];
  const made: StandInZulip['made'] = new Map();
  const accounts = new Map<string, Account>([
    [
      GENERIC_BOT,
      { userId: 11, fullName: 'Switch', botType: 1, key, ownerId: OWNER_ID, active: true },
    ],
    [
      INCOMING_WEBHOOK_BOT,
      { userId: 12, fullName: 'Hook', botType: 2, key, ownerId: OWNER_ID, active: true },
    ],
    [
      OUTGOING_WEBHOOK_BOT,
      { userId: 13, fullName: 'Relay', botType: 3, key, ownerId: OWNER_ID, active: true },
    ],
    [
      PERSON,
      {
        userId: OWNER_ID,
        fullName: 'Ada Lovelace',
        botType: null,
        key,
        ownerId: null,
        active: true,
      },
    ],
    // A bot deactivated long ago keeps its address, so a new bot of that name gets the next one.
    [
      `${MADE_SHORT_NAME}-bot@zulip.example.com`,
      { userId: 14, fullName: 'Old', botType: 1, key, ownerId: OWNER_ID, active: false },
    ],
  ]);
  const byId = (userId: number) =>
    [...accounts.entries()].find(([, account]) => account.userId === userId);
  let nextUserId = 100;
  let origin = '';
  const server = createServer((request: IncomingMessage, response: ServerResponse) => {
    void readBody(request).then((body) => {
      const url = new URL(request.url ?? '/', origin);
      const route = `${request.method} ${url.pathname}`;
      const signed = signedInAs(request);
      asked.push({ route, bot: signed?.email ?? null });
      const send = (status: number, fields: Record<string, unknown>) => {
        response.writeHead(status, { 'Content-Type': 'application/json' });
        response.end(
          JSON.stringify({ result: status === 200 ? 'success' : 'error', msg: '', ...fields })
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
      if (signed === null) {
        send(401, {
          code: 'UNAUTHORIZED',
          msg: 'Not logged in: API authentication or user session required',
        });
        return;
      }
      const account = accounts.get(signed.email);
      const refused = credentialRefusal(signed, account);
      if (refused !== null || account === undefined) {
        send(401, { code: 'UNAUTHORIZED', msg: refused });
        return;
      }
      const form = new URLSearchParams(
        (request.headers['content-type'] ?? '').startsWith('application/x-www-form-urlencoded')
          ? body
          : ''
      );
      const bot = /^\/api\/v1\/bots\/(\d+)$/.exec(url.pathname);
      const user = /^\/api\/v1\/users\/(\d+)$/.exec(url.pathname);
      if (route === 'GET /api/v1/users/me') {
        send(200, {
          user_id: account.userId,
          is_bot: account.botType !== null,
          bot_type: account.botType,
          full_name: account.fullName,
          email: signed.email,
          bot_owner_id: account.ownerId,
          role: 400,
        });
      } else if (route === 'POST /api/v1/bots') {
        // As Zulip's `add_bot_backend`, for the one person here.
        const fullName = form.get('full_name') ?? '';
        const email = `${form.get('short_name') ?? ''}-bot@zulip.example.com`;
        if (account.botType !== null) {
          send(400, { code: 'BAD_REQUEST', msg: 'This endpoint does not accept bot requests.' });
        } else if (accounts.has(email)) {
          send(400, { code: 'BAD_REQUEST', msg: 'Email is already in use.' });
        } else if (
          fullName === TAKEN_NAME ||
          [...accounts.values()].some((other) => other.active && other.fullName === fullName)
        ) {
          send(400, { code: 'BAD_REQUEST', msg: 'Name is already in use.' });
        } else {
          const madeBot = {
            userId: nextUserId++,
            fullName,
            botType: Number(form.get('bot_type')),
            // Its own key, except one made to be refused it.
            key: zulipKey(),
            ownerId: account.userId,
            active: true,
            pictures: 0,
          };
          accounts.set(email, {
            ...madeBot,
            key: fullName === REFUSED_BOT_NAME ? zulipKey() : madeBot.key,
          });
          made.set(email, madeBot);
          send(200, { user_id: madeBot.userId, api_key: madeBot.key, avatar_url: '' });
        }
      } else if (user && request.method === 'GET') {
        const found = byId(Number(user[1]));
        if (found === undefined) send(400, { code: 'BAD_REQUEST', msg: 'No such user' });
        else
          send(200, {
            user: { user_id: found[1].userId, email: found[0], full_name: found[1].fullName },
          });
      } else if (bot && (request.method === 'PATCH' || request.method === 'DELETE')) {
        const found = byId(Number(bot[1]));
        const mine = found !== undefined && found[1].ownerId === account.userId;
        if (!mine || found === undefined) {
          send(400, { code: 'BAD_REQUEST', msg: 'Insufficient permission' });
          return;
        }
        const [email, target] = found;
        const record = made.get(email);
        if (request.method === 'DELETE') {
          target.active = false;
          if (record) record.active = false;
        } else if ((request.headers['content-type'] ?? '').startsWith('multipart/')) {
          if (record) record.pictures += 1;
        } else if (form.has('full_name')) {
          target.fullName = form.get('full_name') ?? '';
          if (record) record.fullName = target.fullName;
        }
        send(200, {});
      } else if (route === 'POST /api/v1/register') {
        send(200, {
          queue_id: QUEUE_ID,
          last_event_id: -1,
          max_message_id: 0,
          realm_users: [],
          subscriptions: [],
          realm_allow_message_editing: true,
          realm_message_content_edit_limit_seconds: null,
        });
      } else if (route === 'GET /api/v1/users') {
        send(200, { members: [] });
      } else if (route === 'GET /api/v1/messages') {
        // Nothing unread for a connection to catch up on.
        send(200, { messages: [], found_newest: true, found_oldest: true, found_anchor: false });
      } else if (route === 'GET /api/v1/bots') {
        send(200, {
          bots: [...accounts.entries()]
            .filter(([, other]) => other.active && other.ownerId === account.userId)
            .map(([email, other]) => ({
              username: email,
              user_id: other.userId,
              full_name: other.fullName,
            })),
        });
      } else if (route === 'GET /api/v1/users/me/subscriptions') {
        send(200, { subscriptions: [] });
      } else if (route === 'DELETE /api/v1/events') {
        deletedQueues.push(url.searchParams.get('queue_id') ?? '');
        send(200, {});
      } else if (route === 'GET /api/v1/events') {
        // A connected bridge listens: a heartbeat a moment later, as a quiet Zulip sends.
        setTimeout(() => send(200, { events: [{ type: 'heartbeat', id: 0 }] }), 500);
      } else {
        send(404, { code: 'BAD_REQUEST', msg: `No ${route} here` });
      }
    });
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
    made,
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
 * The checks the guided setup of Zulip makes before anything is stored, and
 * connecting with Switch making the bot, through the gateway as the
 * workspace's admin, against a stand-in Zulip the harness serves on this
 * machine:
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
 * 3. a person's own account checks out as one Switch can make the bot with,
 *    with the turn mode, leaving no queue and no bot behind; a bot's zuliprc
 *    given as the account is refused;
 * 4. connecting with a bot name makes the bot with that account: a name Zulip
 *    has given another account is refused in a sentence; a bot Zulip makes and
 *    then refuses is taken back, renamed out of the way and deactivated, with
 *    nothing stored; a bot whose first address a deactivated bot holds gets
 *    the next, Switch's picture and the person as owner, and the connection
 *    listens as it. No answer carries a key;
 * 5. a plain member may do none of it.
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
      'POST /gateway/collaborations/setup/zulip/account',
      'POST /gateway/collaborations',
      'DELETE /gateway/collaborations/{bridge_id}',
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

    // ── The account Switch makes its bot with ──────────────────────────────
    zulip.asked.length = 0;
    const account = await switchClient.checkZulipAccount({
      serverUrl: zulip.origin,
      email: PERSON,
      apiKey: key,
    });
    expect(account, 'the account that checked out').toEqual({
      realm_url: zulip.origin,
      realm_name: 'E2E Zulip',
      zulip_version: '11.2',
      feature_level: 400,
      supported: true,
      full_name: 'Ada Lovelace',
      turn_mode: 'live',
    });
    expect(JSON.stringify(account), 'the answer to an account check').not.toContain(key);
    expect(
      zulip.asked.filter((request) => request.route !== 'GET /api/v1/server_settings'),
      'what the account check asked as the person'
    ).toEqual([
      { route: 'GET /api/v1/users/me', bot: PERSON },
      { route: 'POST /api/v1/register', bot: PERSON },
      { route: 'DELETE /api/v1/events', bot: PERSON },
    ]);
    expect(zulip.made, 'bots made by an account check').toEqual(new Map());

    const [botAccount, botAccountRefusal] = await refusal(() =>
      switchClient.checkZulipAccount({ serverUrl: zulip.origin, email: GENERIC_BOT, apiKey: key })
    );
    expect(botAccount, "a bot's zuliprc given as the account").toBe(422);
    expect(botAccountRefusal).toMatch(/^This is a bot's zuliprc\./);

    // ── Connecting, with Switch making the bot ──────────────────────────────
    const appsBefore = (await switchClient.messagingApps()).map((app) => app.bridge_id);
    const making = (name: string) => ({
      server_url: zulip.origin,
      owner_email: PERSON,
      owner_api_key: key,
      new_bot_name: name,
    });

    zulip.asked.length = 0;
    const [taken, takenRefusal] = await refusal(() =>
      switchClient.connectMessagingApp('zulip', 'E2E Zulip', making(TAKEN_NAME))
    );
    expect(taken, 'a name Zulip has given another account').toBe(400);
    expect(takenRefusal).toBe(
      `Zulip already has an account named "${TAKEN_NAME}". Give the bot another name.`
    );
    expect(zulip.made, 'bots made under a name Zulip refused').toEqual(new Map());

    // A bot Zulip makes and then won't let in: Switch takes it back, renamed
    // so the name is free for the next try, and stores nothing.
    zulip.asked.length = 0;
    const [refused, refusedRefusal] = await refusal(() =>
      switchClient.connectMessagingApp('zulip', 'E2E Zulip', making(REFUSED_BOT_NAME))
    );
    expect(refused, 'a bot Zulip made and then refused').toBe(400);
    expect(refusedRefusal).toMatch(/doesn't accept that bot email and API key/);
    const refusedEmail = 'refused-by-zulip-bot@zulip.example.com';
    const takenBack = zulip.made.get(refusedEmail);
    expect(takenBack, 'the bot Switch made and took back').toMatchObject({
      fullName: `${REFUSED_BOT_NAME} (unused ${takenBack?.userId})`,
      ownerId: OWNER_ID,
      active: false,
    });
    expect(
      zulip.asked
        .filter((request) => request.route !== 'GET /api/v1/server_settings')
        .map(({ route, bot }) => `${route} as ${bot}`),
      'what connecting asked Zulip before the bot was refused'
    ).toEqual([
      `GET /api/v1/users/me as ${PERSON}`,
      `POST /api/v1/bots as ${PERSON}`,
      `GET /api/v1/users/${takenBack?.userId} as ${PERSON}`,
      `PATCH /api/v1/bots/${takenBack?.userId} as ${PERSON}`,
      `GET /api/v1/users/me as ${refusedEmail}`,
      `PATCH /api/v1/bots/${takenBack?.userId} as ${PERSON}`,
      `DELETE /api/v1/bots/${takenBack?.userId} as ${PERSON}`,
    ]);
    expect(
      (await switchClient.messagingApps()).map((app) => app.bridge_id),
      'messaging apps after connections that failed'
    ).toEqual(appsBefore);

    // ── Admins only ─────────────────────────────────────────────────────────
    // Run before connecting the live bridge so background polling and bot
    // reconciliation across replicas cannot land in `zulip.asked`.
    const member = await fixtures.account('member');
    zulip.asked.length = 0;
    const [memberServer] = await refusal(() => member.client.checkZulipServer(zulip.origin));
    expect(memberServer, 'a plain member checking an organization').toBe(403);
    const [memberBot] = await refusal(() =>
      member.client.checkZulipBot({ serverUrl: zulip.origin, botEmail: GENERIC_BOT, apiKey: key })
    );
    expect(memberBot, 'a plain member checking a bot').toBe(403);
    const [memberAccount] = await refusal(() =>
      member.client.checkZulipAccount({ serverUrl: zulip.origin, email: PERSON, apiKey: key })
    );
    expect(memberAccount, 'a plain member checking an account').toBe(403);
    const [memberConnect] = await refusal(() =>
      member.client.connectMessagingApp('zulip', 'E2E Zulip', making('Member Bot'))
    );
    expect(memberConnect, 'a plain member connecting Zulip').toBe(403);
    expect(zulip.asked, 'Zulip asked for a plain member').toEqual([]);

    zulip.asked.length = 0;
    const connected = await switchClient.connectMessagingApp(
      'zulip',
      'E2E Zulip',
      making(MADE_NAME)
    );
    fixtures.defer(`the Zulip connection ${connected.bridge_id}`, () =>
      switchClient.deleteMessagingApp(connected.bridge_id)
    );
    // The first address is a deactivated bot's, so Zulip gave the next.
    const madeEmail = `${MADE_SHORT_NAME}-2-bot@zulip.example.com`;
    const made = zulip.made.get(madeEmail);
    expect(made, 'the bot Switch made').toMatchObject({
      fullName: MADE_NAME,
      botType: 1,
      ownerId: OWNER_ID,
      active: true,
      pictures: 1,
    });
    expect(connected, 'the connection').toMatchObject({
      bridge_type: 'zulip',
      display_name: 'E2E Zulip',
      agent_bots_owner: PERSON,
    });
    for (const secret of [key, made?.key ?? '']) {
      expect(JSON.stringify(connected), 'the answer to connecting').not.toContain(secret);
      expect(
        JSON.stringify(await switchClient.messagingApps()),
        'the messaging apps'
      ).not.toContain(secret);
    }
    // The bridge listens as the bot it stored: the one Switch made.
    const deadline = Date.now() + 30_000;
    while (
      !zulip.asked.some(
        (request) => request.route === 'POST /api/v1/register' && request.bot === madeEmail
      )
    ) {
      if (Date.now() > deadline) {
        throw new Error(
          `The connection never listened as ${madeEmail}; Zulip was asked: ${JSON.stringify(zulip.asked)}`
        );
      }
      await new Promise((resolve) => setTimeout(resolve, 250));
    }
  },
};
