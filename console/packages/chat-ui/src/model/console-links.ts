/**
 * Links to places in Switch Console: `switchdash://open/<page>[/<id>]`.
 *
 * What switch-buddy, a room message or a web page uses to point someone at a
 * screen instead of describing the way there. They ride the scheme the OS
 * already hands to Switch Console for room links, so a click anywhere opens
 * the app on the page; a click inside the app's own chat moves it there
 * directly.
 *
 * `server` names the Switch server the link means, by its address.
 * Without it the link opens on the server the person is looking at, which is
 * what an agent wants: it talks to them on that server and does not know the
 * address Console reaches it by. `workspace` names the workspace there, by its
 * id on the server, for a link from the web dashboard: what it points at may
 * only exist in the workspace the dashboard was showing. `use`, on a link to a
 * template, opens its Use form rather than its page. An older Console ignores
 * both and opens the page in the workspace it is on.
 *
 * `agent-rule` is an agent's settings with a rule filled in for its owner to
 * check and save: who else may talk to it (`allow_user` by chat account id,
 * `allow_username` by chat username, `allow_agent` by agent id, or
 * `allow_anyone=1` for anyone) and where (`in_room` by room, or `in_group` by
 * room group; neither for every room). It is a page of its own rather than
 * a query on `agent`, so an older Console says it cannot open it instead of
 * opening the settings without the rule.
 *
 * `CONSOLE_PAGES` is the whole catalogue. switch-buddy's instructions list the
 * same pages, and a test holds the two together.
 */

export const CONSOLE_LINK_SCHEME = 'switchdash';
export const CONSOLE_LINK_PREFIX = `${CONSOLE_LINK_SCHEME}://open/`;

type PageSpec = {
  /** What the page is, for the catalogue a person or agent reads. */
  description: string;
  /** Whether the page names one thing, as the link's last segment. */
  id?: 'agent' | 'room' | 'template' | 'connector';
  /** The values `tab` may take, when the page has tabs. */
  tabs?: readonly string[];
  /**
   * Tabs the page had before, still accepted: an older server's switch-buddy
   * may write them, and the page sends each where it went.
   */
  formerTabs?: readonly string[];
};

export const CONSOLE_PAGES = {
  home: { description: "The server's home: the workspace at a glance." },
  server: {
    description:
      "This server's own settings, where this Switch Console runs it: start, stop, update.",
  },
  agents: { description: 'Every agent on the server.' },
  'agents/new': { description: 'Add a new agent.' },
  agent: {
    description: "An agent's page.",
    id: 'agent',
    tabs: ['chats', 'connections', 'settings'],
  },
  'agent-rule': {
    description:
      "An agent's settings with a rule letting more people or agents talk to it filled in, for its owner to check and save.",
    id: 'agent',
  },
  rooms: { description: 'Every room on the server.' },
  room: { description: 'A room.', id: 'room' },
  chat: { description: 'A direct chat with an agent.', id: 'room' },
  buddy: { description: "switch-buddy's own page.", tabs: ['chats', 'connections', 'settings'] },
  templates: { description: 'Templates.', tabs: ['agent', 'room', 'group'] },
  template: { description: 'A template.', id: 'template' },
  'messaging-apps/connect': {
    description: 'Connect a messaging app (Slack, Discord, Telegram, Teams).',
  },
  connections: { description: 'Connectors: services such as GitHub, for you and your agents.' },
  connector: {
    description: 'One connector, by its slug (github, atlassian…): connect it, or turn it on.',
    id: 'connector',
  },
  invite: { description: 'Invite people to the workspace.' },
  admin: {
    description:
      "Where Admin was. Its pages are in Switch Console's settings now, and this opens the one each tab became.",
    tabs: ['messaging-apps', 'connectors', 'switch-trust', 'apps'],
  },
  settings: {
    description: "Switch Console's settings.",
    tabs: [
      'preferences',
      'messaging-apps',
      'clis-models',
      'connectors',
      'decision-routing',
      'guardrails',
      'connector-apps',
      'api-keys',
      'devices',
      'remote-hosts',
      'managed-agents',
      'status',
      'account',
    ],
    formerTabs: ['general', 'interface'],
  },
} as const satisfies Record<string, PageSpec>;

export type ConsolePage = keyof typeof CONSOLE_PAGES;

export type ConsoleLink = {
  page: ConsolePage;
  /** The agent, room, template or connector the page shows; null for a page with no id. */
  id: string | null;
  tab: string | null;
  /** The address of the server the link means, or null for the current one. */
  server: string | null;
  /** The workspace the link means, by its tenant id on the server, or null for the current one. */
  workspace: string | null;
  /** On a link to a template: open its Use form rather than its page. */
  use: boolean;
  /** On an `agent-rule` link: the rule it suggests. */
  rule: RuleSuggestion | null;
};

/**
 * Who an `agent-rule` link suggests letting talk to an agent, and where. Ids
 * are as the server names them; a username is matched among the chat
 * accounts the workspace knows when the rule is shown.
 */
export type RuleSuggestion = {
  /** Chat accounts, by their id on the server. */
  users: string[];
  /** Chat accounts, by their username on the chat app. */
  usernames: string[];
  agents: string[];
  /** Anyone, person or agent, in the rooms or room groups the rule is for. */
  anyone: boolean;
  /** The rooms the rule is for. */
  rooms: string[];
  /** The room groups the rule is for; with no rooms either, every room. */
  roomGroups: string[];
};

/** The query keys of a suggested rule, as `RuleSuggestion` names each. */
export const RULE_SUGGESTION_PARAMS = {
  users: 'allow_user',
  usernames: 'allow_username',
  agents: 'allow_agent',
  anyone: 'allow_anyone',
  rooms: 'in_room',
  roomGroups: 'in_group',
} as const satisfies Record<keyof RuleSuggestion, string>;

const RULE_LIST_KEYS = ['users', 'usernames', 'agents', 'rooms', 'roomGroups'] as const;
const RULE_MAX_PER_KEY = 20;
const USERNAME_MAX = 200;

export type ConsoleLinkResult = { ok: true; link: ConsoleLink } | { ok: false; reason: string };

/** A suggested rule as a link or an address carries it, or why it cannot be read. */
export type RuleSuggestionResult =
  | { ok: true; rule: RuleSuggestion }
  | { ok: false; reason: string };

const ID = /^[A-Za-z0-9_.:-]{1,200}$/;

/**
 * The rule a query suggests, read by the same rules on every client and on
 * the server (`rule_suggestion_problem` in switch-core's `deeplinks.py`); a
 * reason, for the person, when it names nobody or is malformed.
 */
export function parseRuleSuggestion(params: URLSearchParams): RuleSuggestionResult {
  const anyone = params.getAll(RULE_SUGGESTION_PARAMS.anyone);
  const rule: RuleSuggestion = {
    users: params.getAll(RULE_SUGGESTION_PARAMS.users),
    usernames: params.getAll(RULE_SUGGESTION_PARAMS.usernames),
    agents: params.getAll(RULE_SUGGESTION_PARAMS.agents),
    anyone: anyone.length > 0,
    rooms: params.getAll(RULE_SUGGESTION_PARAMS.rooms),
    roomGroups: params.getAll(RULE_SUGGESTION_PARAMS.roomGroups),
  };
  const named = rule.users.length + rule.usernames.length + rule.agents.length > 0;
  if (rule.anyone) {
    if (anyone.length !== 1 || anyone[0] !== '1') {
      return { ok: false, reason: 'This link is malformed where it says anyone.' };
    }
    if (named) {
      return {
        ok: false,
        reason: 'This link suggests letting anyone in and also names people or agents.',
      };
    }
    if (rule.rooms.length + rule.roomGroups.length === 0) {
      return {
        ok: false,
        reason: 'This link suggests letting anyone in without saying in which rooms.',
      };
    }
  } else if (!named) {
    return { ok: false, reason: 'This link suggests letting nobody talk to the agent.' };
  }
  if (rule.rooms.length > 0 && rule.roomGroups.length > 0) {
    return { ok: false, reason: 'This link names both rooms and room groups.' };
  }
  for (const key of RULE_LIST_KEYS) {
    if (rule[key].length > RULE_MAX_PER_KEY) {
      return {
        ok: false,
        reason: `This link names more than ${RULE_MAX_PER_KEY} values for ${RULE_SUGGESTION_PARAMS[key]}.`,
      };
    }
  }
  if (rule.usernames.some((name) => name.trim() === '' || name.length > USERNAME_MAX)) {
    return { ok: false, reason: 'This link names a chat username that is empty or too long.' };
  }
  const ids = [...rule.users, ...rule.agents, ...rule.rooms, ...rule.roomGroups];
  if (ids.some((id) => !ID.test(id))) {
    return { ok: false, reason: 'This link names something by a malformed id.' };
  }
  return { ok: true, rule };
}

/** Add `rule` to `query`, as a link or a dashboard address carries it. */
export function appendRuleSuggestion(rule: RuleSuggestion, query: URLSearchParams): void {
  for (const key of RULE_LIST_KEYS) {
    for (const value of rule[key]) query.append(RULE_SUGGESTION_PARAMS[key], value);
  }
  if (rule.anyone) query.append(RULE_SUGGESTION_PARAMS.anyone, '1');
}

/** Read a `switchdash://open/…` link; a reason, for the person, when it is not one. */
export function parseConsoleLink(raw: string): ConsoleLinkResult {
  if (!raw.startsWith(CONSOLE_LINK_PREFIX)) {
    return { ok: false, reason: 'Not a Switch Console link.' };
  }
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    return { ok: false, reason: 'This link is malformed.' };
  }
  const segments = raw
    .slice(CONSOLE_LINK_PREFIX.length)
    .split(/[?#]/, 1)[0]!
    .split('/')
    .filter((segment) => segment.length > 0)
    .map((segment) => decodeURIComponent(segment));

  const pages = Object.keys(CONSOLE_PAGES) as ConsolePage[];
  const page =
    pages.find((name) => segments.join('/') === name) ??
    pages.find((name) => 'id' in CONSOLE_PAGES[name] && segments.slice(0, -1).join('/') === name);
  if (!page) {
    return { ok: false, reason: `Switch Console has no page "${segments.join('/')}".` };
  }
  const spec: PageSpec = CONSOLE_PAGES[page];
  const id = spec.id ? (segments.at(-1) ?? null) : null;
  if (spec.id && (id === null || segments.join('/') === page || !ID.test(id))) {
    return { ok: false, reason: `This link to a ${spec.id} does not say which one.` };
  }
  const tab = url.searchParams.get('tab');
  if (tab !== null && ![...(spec.tabs ?? []), ...(spec.formerTabs ?? [])].includes(tab)) {
    return { ok: false, reason: `That page has no "${tab}" tab.` };
  }
  let rule: RuleSuggestion | null = null;
  if (page === 'agent-rule') {
    const suggested = parseRuleSuggestion(url.searchParams);
    if (!suggested.ok) return suggested;
    rule = suggested.rule;
  }
  return {
    ok: true,
    link: {
      page,
      id,
      tab,
      server: url.searchParams.get('server'),
      workspace: url.searchParams.get('workspace'),
      use: page === 'template' && url.searchParams.get('use') === '1',
      rule,
    },
  };
}

/** The link to `page`, as switch-buddy or a test writes it. */
export function consoleLink(
  page: ConsolePage,
  options: {
    id?: string;
    tab?: string;
    server?: string;
    workspace?: string;
    use?: boolean;
    rule?: RuleSuggestion;
  }
): string {
  const path = options.id ? `${page}/${encodeURIComponent(options.id)}` : page;
  const query = new URLSearchParams();
  if (options.tab) query.set('tab', options.tab);
  if (options.server) query.set('server', options.server);
  if (options.workspace) query.set('workspace', options.workspace);
  if (options.use) query.set('use', '1');
  if (options.rule) appendRuleSuggestion(options.rule, query);
  const search = query.toString();
  return `${CONSOLE_LINK_PREFIX}${path}${search ? `?${search}` : ''}`;
}
