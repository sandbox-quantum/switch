/**
 * A stand-in for Switch's gateway with sample data, for looking at the
 * playground without a server or an agent (`?sample`). It answers the same
 * routes, in the same shapes, so everything still goes through the client
 * library and its contracts. Nothing here reaches a server.
 */
import type { ChatsRequest } from "@switch-console/switch-client/client/chats-client";

const ME = { id: "u-louis", name: "Louis Amaudruz", email: "louis@example.com" };
const MAYA = { id: "u-maya", name: "Maya Kern", email: "maya@example.com" };
const WORKSPACE = { id: "t-1", slug: "studio", name: "Studio", role: "admin" };
const DESIGNER = { id: "a-designer", name: "designer", displayName: "Designer", iconUrl: null, provider: "claude", alias: null, ownerName: "Louis Amaudruz", ownedByViewer: true };
const CRITIC = { id: "a-critic", name: "critic", displayName: "Critic", iconUrl: null, provider: "codex", alias: null, ownerName: "Maya Kern", ownedByViewer: false };

const now = Date.now();
const at = (minutesAgo: number, seconds = 0) => new Date(now - minutesAgo * 60_000 + seconds * 1000).toISOString();

function summary(roomId: string, name: string, agents: object[], last: { seq: number; sentAt: string; preview: string; senderName: string } | null, unreadCount = 0) {
  return {
    roomId,
    name,
    channelType: "group",
    bridgeType: null,
    channelName: null,
    agents,
    canManage: true,
    canAddMembers: true,
    ownsAgent: true,
    memberUserIds: [ME.id, MAYA.id],
    memberCount: 2,
    unreadCount,
    lastMessage: last,
    roomKind: "design",
  };
}

const ROOM = "r-roastery";
const CHATS = [
  summary(ROOM, "Roastery landing page", [DESIGNER, CRITIC], { seq: 7, sentAt: at(1), preview: "Do both, and add this week's three coffees under the top section.", senderName: ME.name }),
  summary("r-bookshop", "Bookshop home", [DESIGNER], { seq: 4, sentAt: at(42), preview: "Can we try a darker header?", senderName: MAYA.name }, 2),
  summary("r-florist", "Florist order form", [DESIGNER], { seq: 12, sentAt: at(60 * 20), preview: "Published version 7.", senderName: "Designer" }),
  summary("r-clinic", "Clinic booking flow", [DESIGNER], { seq: 9, sentAt: at(60 * 70), preview: "Moved the calendar above the form.", senderName: "Designer" }),
];

function message(seq: number, minutesAgo: number, sender: { kind: "human" | "agent" | "system"; id: string; name: string }, body: string, extra: object = {}) {
  return {
    messageId: `m${seq}`,
    seq,
    roomId: ROOM,
    sentAt: at(minutesAgo),
    sender: {
      clientId: `c-${sender.id}`,
      name: sender.name,
      kind: sender.kind,
      agentId: sender.kind === "agent" ? sender.id : null,
      userId: sender.kind === "human" ? sender.id : null,
    },
    source: "switch",
    body,
    format: null,
    threadRootId: null,
    attachments: [],
    clientTxn: null,
    mentions: [],
    ...extra,
  };
}

const human = (person: typeof ME) => ({ kind: "human" as const, id: person.id, name: person.name });
const agent = (each: typeof DESIGNER) => ({ kind: "agent" as const, id: each.id, name: each.name });

const MESSAGES = [
  message(1, 30, { kind: "system", id: "sys", name: "Switch" }, "Maya Kern was added to this design."),
  message(2, 28, human(ME), "A landing page for a small coffee roastery. Calm and precise, not hipster. The first thing people should see is what was roasted this week."),
  message(3, 26, agent(DESIGNER), "Published a first version. It opens with this week's roast and one **Order beans** button, then the three coffees you can buy now."),
  message(4, 6, human(MAYA), "Love the top. @critic anything that would stop someone ordering on a phone?", {
    mentions: [{ kind: "agent", id: CRITIC.id, offset: 14, length: 7 }],
  }),
  message(5, 5, agent(CRITIC), "- The order button drops below the photo on small screens. Keep it above.\n- Opening hours for the shop are missing. People check those before anything else."),
  message(7, 1, human(ME), "Do both, and add this week's three coffees under the top section."),
];

const BOOKSHOP = "r-bookshop";
const bookshop = (seq: number, minutesAgo: number, sender: { kind: "human" | "agent" | "system"; id: string; name: string }, body: string, extra: object = {}) => ({
  ...message(seq, minutesAgo, sender, body, extra),
  roomId: BOOKSHOP,
  messageId: `b${seq}`,
});
const BOOKSHOP_MESSAGES = [
  bookshop(1, 50, human(MAYA), "Can we try a darker header?"),
  bookshop(2, 50, agent(DESIGNER), "You can't talk to me in this room: my owner, @Louis Amaudruz, has limited who can talk to me here. @Louis Amaudruz, do you want to let @Maya Kern talk to me in this room? Reply yes here and I'll ask you to approve it."),
  bookshop(3, 44, human(ME), "yes"),
  bookshop(4, 43, { kind: "system", id: "sys", name: "Switch" }, "", {
    agentChange: {
      agentName: "designer",
      nonce: "n-1",
      text: "**designer** asks to let **Maya Kern** talk to it in **Bookshop home**. Only Louis Amaudruz can approve this.",
      ownerName: "Louis Amaudruz",
      expiresAt: Math.floor(now / 1000) + 9 * 60,
    },
  }),
];

function item(agentId: string, turnId: string, itemId: string, kind: string, status: string, title: string, start: number, end: number, messageId: string, text = "") {
  return {
    agentId,
    sessionId: "s-1",
    turnId,
    itemId,
    kind,
    revision: 3,
    status,
    title,
    text,
    commandId: null,
    roomId: ROOM,
    threadId: null,
    messageId,
    occurredAt: at(0, start),
    createdAt: at(0, start),
    updatedAt: at(0, end),
  };
}

function shifted<T extends { occurredAt: string; createdAt: string; updatedAt: string }>(row: T, minutes: number): T {
  const move = (iso: string) => new Date(Date.parse(iso) - minutes * 60_000).toISOString();
  return { ...row, occurredAt: move(row.occurredAt), createdAt: move(row.createdAt), updatedAt: move(row.updatedAt) };
}

const ACTIVITY = {
  items: [
    // The first turn, finished: answering message 2.
    ...[
      item(DESIGNER.id, "t1", "turn", "turn", "completed", "", -40, 8, "m2"),
      item(DESIGNER.id, "t1", "i1", "tool-activity", "completed", "Bash mkdir -p designs/roastery", -38, -37, "m2"),
      item(DESIGNER.id, "t1", "i2", "tool-activity", "completed", "Write designs/roastery/index.html", -36, -15, "m2"),
      item(DESIGNER.id, "t1", "i3", "tool-activity", "completed", "Write designs/roastery/styles.css", -14, -6, "m2"),
      item(DESIGNER.id, "t1", "i4", "tool-activity", "completed", "mcp__switch__get_item_pass", -5, -4, "m2"),
      item(DESIGNER.id, "t1", "i5", "tool-activity", "completed", "Bash python3 /Users/sam/switch/playground/designer/publish.py --url http://localhost:8300 /Users/sam/agents/designer/designs/r-roastery/", -4, 2, "m2"),
    ].map((row) => shifted(row, 26.6)),
    // The turn running now, answering message 7.
    item(DESIGNER.id, "t2", "turn", "turn", "running", "", -40, 0, "m7"),
    item(DESIGNER.id, "t2", "j1", "tool-activity", "completed", "Read /Users/sam/agents/designer/designs/r-roastery/index.html", -38, -36, "m7"),
    item(DESIGNER.id, "t2", "j2", "tool-activity", "completed", "Edit designs/roastery/index.html", -35, -26, "m7"),
    item(DESIGNER.id, "t2", "j3", "tool-activity", "completed", "Grep \"@media\" designs/roastery", -25, -23, "m7"),
    item(DESIGNER.id, "t2", "j4", "tool-activity", "failed", "Bash npx playwright screenshot --viewport-size=390,844 index.html", -22, -18, "m7", "Executable doesn't exist: run npx playwright install"),
    item(DESIGNER.id, "t2", "j5", "tool-activity", "in-progress", "Write /Users/sam/agents/designer/designs/r-roastery/styles.css", -7, -7, "m7"),
  ],
  approvals: [
    {
      agentId: DESIGNER.id,
      sessionId: "s-1",
      requestId: "q-1",
      turnId: "t2",
      kind: "permission",
      roomId: ROOM,
      threadId: null,
      title: "Designer wants to run a command",
      detail: "npx playwright install chromium\n(to check the phone layout in a real browser)",
      options: [
        { id: "allow", label: "Allow", decision: "allow" },
        { id: "deny", label: "Don't allow", decision: "deny" },
      ],
      questions: [],
      state: "open",
      expiresAt: null,
      answer: null,
      answers: null,
      answeredBy: null,
      answeredAt: null,
    },
  ],
};

const DESIGN = {
  itemId: "i-design",
  roomId: ROOM,
  plugin: { slug: "playground", name: "Design playground", baseUrl: `${location.origin}/sample-design` },
  type: "design",
  ref: "roastery",
  title: "Landing page",
  summary: { version: 1, files: 2 },
  revision: 1,
  updatedAt: at(26),
};

const MENU_PAGE = { ...DESIGN, itemId: "i-menu", ref: "roastery-menu", title: "Menu", summary: { version: 1, files: 1 }, revision: 1, updatedAt: at(40) };

const AGENT_ROOM_SETTINGS: Record<string, Record<string, unknown>> = { [CRITIC.id]: { model: "gpt-5-codex" } };

const ROUTING = new Map<string, { mode: string; agent: { id: string; name: string } | null; source: string }>();

const json = (body: unknown, headers: Record<string, string> = {}) =>
  new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json", ...headers } });

export async function sampleCall(path: string, request: ChatsRequest): Promise<Response> {
  const method = request.method ?? "GET";
  const [route] = path.split("?");
  await new Promise((resolve) => setTimeout(resolve, 120));
  if (route === "/auth/session") return json({ user: { ...ME, is_operator: false }, tenant: WORKSPACE, tenants: [WORKSPACE], state: "ready" });
  if (route === "/auth/config") return json({ password_login_enabled: true, oidc_enabled: false, oidc_provider_label: null, oidc_login_options: [] });
  if (route === "/auth/logout") return json({});
  if (route === "/chats") return json({ chats: new URLSearchParams(location.search).get("sample") === "empty" ? [] : CHATS });
  if (route === "/chats/archived") return json({ chats: [] });
  if (route === "/agents")
    return json(
      [DESIGNER, CRITIC, { id: "a-copy", name: "copywriter", displayName: "Copywriter", iconUrl: null }].map((each) => ({
        id: each.id,
        name: each.name,
        display_name: each.displayName,
        icon_url: null,
        description: "",
        owner_id: ME.id,
        owner_name: ME.name,
      })),
    );
  if (route === "/chats/agent-candidates")
    return json({ agentIds: path.includes("roomId=") ? ["a-copy"] : [DESIGNER.id, CRITIC.id, "a-copy"] });
  if (route.startsWith("/tenants/")) return json([ME, MAYA, { id: "u-sam", name: "Sam Ortiz", email: "sam@example.com" }].map((person) => ({ user_id: person.id, name: person.name, email: person.email })));
  const roomSettings = /^\/rooms\/([^/]+)(?:\/agents\/([^/]+)\/settings)?$/.exec(route);
  if (roomSettings) {
    if (method === "PUT" && roomSettings[2]) {
      const body = request.body as { model: string | null; advanced_config: Record<string, unknown>; instructions: string | null };
      const kept = Object.fromEntries(Object.entries({ model: body.model, advanced_config: Object.keys(body.advanced_config).length ? body.advanced_config : null, instructions: body.instructions }).filter(([, value]) => value));
      if (Object.keys(kept).length) AGENT_ROOM_SETTINGS[roomSettings[2]] = kept;
      else delete AGENT_ROOM_SETTINGS[roomSettings[2]];
    }
    return json({
      agent_room_settings: AGENT_ROOM_SETTINGS,
      agent_settings_editable: [DESIGNER.id],
      agent_settings_fields: {
        [DESIGNER.id]: [
          {
            key: "effort",
            label: "Effort",
            type: "select",
            help: "How hard the model thinks before answering.",
            placeholder: null,
            options: [{ value: "", label: "Default" }, { value: "low", label: "Low" }, { value: "medium", label: "Medium" }, { value: "high", label: "High" }],
          },
        ],
      },
    });
  }
  if (route === "/plugins/playground")
    return json({
      pluginId: "p-playground",
      slug: "playground",
      name: "Design playground",
      description: "Design web pages with an agent, shown live beside the chat.",
      store: {
        baseUrl: `${location.origin}/sample-design`,
        itemTypes: [{ name: "design", instructions: "A design: a static web page shown beside the chat.", accesses: ["read", "write"] }],
      },
      urls: [`${location.origin}/`],
      roomKinds: ["design"],
      agents: [{ key: "designer", description: "Builds and publishes the pages of a design room.", instructions: "" }],
      settings: { designerAgent: "designer" },
      declared: true,
      createdAt: at(0),
      actions: [
        {
          name: "new-design",
          title: "New design",
          agentsMayRun: true,
          params: [
            { name: "name", type: "string", multiple: false, required: true },
            { name: "designer", type: "agent", multiple: false, required: true },
            { name: "other_agents", type: "agent", multiple: true, required: false },
            { name: "people", type: "person", multiple: true, required: false },
            { name: "route_to_designer", type: "boolean", multiple: false, required: false, default: true },
            { name: "brief", type: "string", multiple: false, required: false },
          ],
        },
      ],
    });
  if (route === "/plugins/playground/actions/new-design") {
    const params = (request.body as { params: { name: string } }).params;
    return json({ rooms: [summary(`r-${Date.now()}`, params.name, [DESIGNER], null)] });
  }
  const routingRoute = /^\/rooms\/([^/]+)\/routing$/.exec(route);
  if (routingRoute) {
    if (method === "PUT") {
      const body = request.body as { mode: string; agent: string | null };
      const named = [DESIGNER, CRITIC].find((each) => each.id === body.agent);
      ROUTING.set(routingRoute[1], { mode: body.mode, agent: named ? { id: named.id, name: named.name } : null, source: "own" });
    }
    return json(ROUTING.get(routingRoute[1]) ?? { mode: "one_agent", agent: { id: DESIGNER.id, name: DESIGNER.name }, source: "own" });
  }
  const roomRoute = /^\/chats\/([^/]+)\/(.+)$/.exec(route);
  if (roomRoute) {
    const [, roomId, rest] = roomRoute;
    const here = roomId === ROOM;
    if (rest === "messages" && method === "GET") {
      const page = here ? MESSAGES : roomId === BOOKSHOP ? BOOKSHOP_MESSAGES : [];
      return json({ messages: page, headSeq: page.at(-1)?.seq ?? 0, hasMore: false });
    }
    if (rest === "messages" && method === "POST") {
      const body = request.body as { body: string; requestId: string };
      return json({ messages: [message(8 + Math.floor(Math.random() * 1000), 0, human(ME), body.body)] });
    }
    if (rest === "activity") return json(here ? ACTIVITY : { items: [], approvals: [] });
    if (rest === "items") return json({ items: here ? [DESIGN, MENU_PAGE] : [] });
    if (rest.endsWith("/pass")) return json({ pass: "sample", url: `${location.origin}/sample-design`, expiresAt: at(-5) });
    if (rest === "members") return json({ members: [{ userId: ME.id, name: ME.name, isOwner: true }, { userId: MAYA.id, name: MAYA.name, isOwner: false }] });
    if (rest === "read") return json({});
  }
  return new Response(JSON.stringify({ detail: `The sample has no answer for ${method} ${path}.` }), { status: 404 });
}

/** A live feed that says it is caught up and then only pings. */
export async function sampleFeed(_path: string, signal: AbortSignal): Promise<Response> {
  const encoder = new TextEncoder();
  let timer: ReturnType<typeof setInterval> | undefined;
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(encoder.encode("event: ready\ndata: {}\n\n"));
      timer = setInterval(() => controller.enqueue(encoder.encode(": ping\n\n")), 20_000);
      signal.addEventListener("abort", () => {
        clearInterval(timer);
        controller.error(new DOMException("aborted", "AbortError"));
      });
    },
    cancel() {
      clearInterval(timer);
    },
  });
  return new Response(body, { status: 200, headers: { "Content-Type": "text/event-stream" } });
}
