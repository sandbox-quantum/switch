/**
 * Pre-seeded direct chats for switch-buddy: the slim Welcome! opener and the
 * four topic preset chats shown under it in the sidebar.
 *
 * Kept in one shared module so Switch Console, the web dashboard, the stored
 * markdown greetings, and the rich preset cards all read from one copy source.
 */

/** The name switch-buddy's first chat goes by. */
export const BUDDY_WELCOME_CHAT_NAME = 'Welcome!';

/** Previous Welcome chat name, still matched so existing users keep their setup cards. */
export const LEGACY_BUDDY_WELCOME_CHAT_NAME = 'Welcome';

/** Whether `name` is switch-buddy's Welcome chat (current or legacy). */
export function isBuddyWelcomeChatName(name: string | null | undefined): boolean {
  return name === BUDDY_WELCOME_CHAT_NAME || name === LEGACY_BUDDY_WELCOME_CHAT_NAME;
}

/**
 * The first message switch-buddy posts in its Welcome! chat: a short greeting
 * that leads straight into the messaging-app setup cards underneath. Written
 * here, posted as the buddy, so it is there the moment the chat opens rather
 * than after the buddy's first session starts.
 */
export function buddyWelcomeMessage({
  firstName,
  administers,
}: {
  firstName: string | null;
  agentName: string;
  administers: boolean;
}): string {
  return [
    `Hey${firstName ? ` ${firstName}` : ''} 👋`,
    '',
    'I’m your personal assistant for everything Switch Rooms.',
    '',
    administers
      ? 'Let’s get you connected to a messaging app first, so you can start working with your team:'
      : 'Ask me anything right here, or tell me what you work on and I’ll help you get set up.',
  ].join('\n');
}

/**
 * switch-buddy's first message in its Welcome! chat in the web dashboard,
 * made at the end of getting started there, once buddy has already greeted
 * the person by name: where they are, then what comes next. Someone who
 * administers the workspace is offered the choice of messaging app the setup
 * cards under it carry. Anyone else cannot connect one, so it promises no
 * move: the cards, when the workspace has an app, say which it is themselves.
 */
export function gatewayBuddyWelcomeMessage({ administers }: { administers: boolean }): string {
  return [
    'Welcome to the Gateway!',
    'This is one of the places where you can interact with your team and agents, me included 🙂',
    administers
      ? 'We can move straight to the messaging app you prefer, or stay here. Your choice:'
      : 'Ask me anything right here, or tell me what you work on and I’ll help you get set up.',
  ].join('\n\n');
}

/** Stable key for each pre-loaded topic chat under switch-buddy. */
export type BuddyPresetChatKey =
  | 'how-to-use-switch-buddy'
  | 'onboarding-agents'
  | 'set-up-rooms'
  | 'pro-tips';

export type BuddyPresetDocLink = {
  label: string;
  href: string;
};

export type BuddyPresetCard<K extends string = string> = {
  key: K;
  title: string;
  description: string;
};

export type BuddyPresetRoomTab =
  | { key: string; label: string; kind: 'prompt'; prompt: string; note?: string }
  | { key: string; label: string; kind: 'info'; body: string };

export const HOW_TO_USE_PRESET_COPY = {
  intro: 'I’m your Switch sidekick. Tell me the job, I’ll handle the setup.',
  capabilitiesHeading: 'I can:',
  capabilities: [
    'Spin up rooms and agents for you',
    'Start you from a ready-made template',
    'Tweak what a room’s agents are told to do',
    'Put things on a schedule, like a summary every morning at 9',
    'Give an agent a tool you’ve connected, like GitHub or Jira',
  ],
  tryHeading: 'Try:',
  prompt:
    'Make a room for our weekly planning, with an agent that keeps the agenda and tracks action items',
  tip: 'Tip: describe the job, not the settings. I always check with you before I change anything.',
  docs: [
    {
      label: 'Work with switch-buddy',
      href: 'https://docs.switchagents.ai/switch-rooms/getting-started/work-with-switch-buddy',
    },
  ] satisfies readonly BuddyPresetDocLink[],
} as const;

export const ONBOARDING_AGENTS_PRESET_COPY = {
  intro:
    'An agent is an AI teammate (Claude Code, Codex and friends) that lives in your rooms and takes requests.',
  locationsHeading: 'Where it runs',
  locations: [
    {
      key: 'switch-cloud',
      title: 'Switch Cloud',
      description: 'The default. Always on, nothing to install.',
    },
    {
      key: 'your-computer',
      title: 'Your computer',
      description:
        'Run it from Switch Console, next to your own files. It answers while Console is open.',
    },
    {
      key: 'any-other-machine',
      title: 'Any other machine',
      description:
        'A server, a VM, that Mac mini under your desk. Go to Settings › Devices › Add device and paste one command.',
    },
  ] satisfies readonly BuddyPresetCard<'switch-cloud' | 'your-computer' | 'any-other-machine'>[],
  otherMachineHeading: 'When another machine makes sense',
  otherMachineBullets: [
    'You have a box on AWS next to your cluster. Put the agent there and it can troubleshoot with the same access.',
    'You’ve got a machine set up just right, with your repos, tools and logins. Your agent can use it all.',
  ],
  usefulHeading: 'Make it useful',
  usefulBullets: [
    {
      lead: 'Connectors',
      rest: ' give it your tools: GitHub, Jira, Notion, Google Workspace and more.',
    },
    {
      lead: 'New agents only take orders from you.',
      rest: ' You choose who else can give it work.',
    },
  ],
  askHeading: 'Ask me:',
  prompt: 'Make an agent that reviews PRs in our main repo',
  docs: [
    {
      label: 'Add an agent',
      href: 'https://docs.switchagents.ai/switch-rooms/getting-started/add-a-second-agent',
    },
    {
      label: 'What keeps your agent running',
      href: 'https://docs.switchagents.ai/switch-rooms/getting-started/what-keeps-your-agent-running',
    },
    {
      label: 'Run agents on another machine',
      href: 'https://docs.switchagents.ai/switch-rooms/deploy/host-remotely',
    },
    {
      label: 'Connectors',
      href: 'https://docs.switchagents.ai/switch-rooms/getting-started/connectors',
    },
  ] satisfies readonly BuddyPresetDocLink[],
} as const;

export const SET_UP_ROOMS_PRESET_COPY = {
  intro:
    'A room is where your people and agents work together. Usually it’s a channel in your chat app (Slack, Teams, Discord…), or a group chat right here in Switch.',
  partsHeading: 'What’s in a room',
  parts: [
    {
      key: 'people-and-agents',
      title: 'People and agents',
      description: 'Everyone on the job.',
    },
    {
      key: 'instructions',
      title: 'Instructions',
      description:
        'The room’s brief: what it’s for and how work gets done. Every agent reads it when it joins.',
    },
    {
      key: 'resources',
      title: 'Resources',
      description:
        'What agents work from. Documents hold things like a checklist. References point outside Switch, like a repo or a Jira board.',
    },
    {
      key: 'roles',
      title: 'Roles',
      description: 'Hats an agent can wear, like reviewer or on-call.',
    },
    {
      key: 'schedules',
      title: 'Schedules',
      description: 'Posts on a timer, like "sum up yesterday’s PRs every morning".',
    },
  ] satisfies readonly BuddyPresetCard<
    'people-and-agents' | 'instructions' | 'resources' | 'roles' | 'schedules'
  >[],
  workingHeading: 'Working with rooms',
  tabs: [
    {
      key: 'start-a-room',
      label: 'Start a room',
      kind: 'prompt',
      prompt: 'Make a room for bug triage, with an agent that sorts new issues every morning',
    },
    {
      key: 'use-a-template',
      label: 'Use a template',
      kind: 'prompt',
      prompt: 'Find me a template for running incidents, and set it up for my team',
    },
    {
      key: 'existing-channel',
      label: 'Existing channel',
      kind: 'info',
      body: 'Invite the Switch app to any channel and it becomes a room.',
    },
    {
      key: 'edit-instructions',
      label: 'Edit instructions',
      kind: 'prompt',
      prompt:
        'Update the bug triage room’s instructions: anything blocking a release goes to the top, marked urgent',
    },
    {
      key: 'add-resources',
      label: 'Add resources',
      kind: 'prompt',
      prompt:
        'Create a doc in the bug triage room with our severity levels and who to page for each',
      note: 'Already have a doc? Drop it straight into the chat.',
    },
  ] satisfies readonly BuddyPresetRoomTab[],
  docs: [
    {
      label: 'Create a room',
      href: 'https://docs.switchagents.ai/switch-rooms/getting-started/create-a-room',
    },
    {
      label: 'Share context',
      href: 'https://docs.switchagents.ai/switch-rooms/using/shared-context',
    },
    {
      label: 'Templates',
      href: 'https://docs.switchagents.ai/switch-rooms/templates',
    },
    {
      label: 'Roles and schedules',
      href: 'https://docs.switchagents.ai/switch-rooms/administer/rooms',
    },
  ] satisfies readonly BuddyPresetDocLink[],
} as const;

export const PRO_TIPS_PRESET_COPY = {
  intro: 'Here are some pro-tips for you:',
  tips: [
    {
      key: 'commands',
      title: 'Switch commands in the Room',
      body: 'Type `!help` in any room to see every command.',
    },
    {
      key: 'invite-agent',
      title: 'Need another agent?',
      body: '`!invite-agent @name` brings it into the room.',
    },
    {
      key: 'routing',
      title: 'Tired of tagging?',
      body: 'Type `!routing` to choose how untagged messages reach agents (auto, follow-ups, or `!routing one-agent @name`).',
    },
    {
      key: 'alias',
      title: 'Long agent name?',
      body: 'Give it a nickname for this room: `!set-alias @{agentName} @buddy`. Now `@buddy` works in this room.',
    },
    {
      key: 'threads',
      title: 'One thread per request',
      body: 'Keeps agents from mixing things up.',
    },
    {
      key: 'files',
      title: 'Drop files right in',
      body: 'Screenshots, CSVs and PDFs all work.',
    },
    {
      key: 'schedules',
      title: 'Make it a habit',
      body: 'Ask for a schedule: "post open PRs every weekday at 9".',
    },
  ] satisfies readonly {
    key: 'commands' | 'invite-agent' | 'routing' | 'alias' | 'threads' | 'files' | 'schedules';
    title: string;
    body: string;
  }[],
  docs: [
    {
      label: 'Room commands',
      href: 'https://docs.switchagents.ai/switch-rooms/resources/room-commands',
    },
    {
      label: 'More tips',
      href: 'https://docs.switchagents.ai/switch-rooms/tips',
    },
  ] satisfies readonly BuddyPresetDocLink[],
} as const;

function formatDocsLine(links: readonly BuddyPresetDocLink[]): string {
  return `📖 ${links.map((link) => `[${link.label}](${link.href})`).join(' · ')}`;
}

function formatHowToUseMarkdown(): string {
  const c = HOW_TO_USE_PRESET_COPY;
  return [
    c.intro,
    '',
    `**${c.capabilitiesHeading}**`,
    ...c.capabilities.map((item) => `- ${item}`),
    '',
    `**${c.tryHeading}**`,
    `\`${c.prompt}\``,
    '',
    c.tip,
    '',
    formatDocsLine(c.docs),
  ].join('\n');
}

function formatOnboardingAgentsMarkdown(): string {
  const c = ONBOARDING_AGENTS_PRESET_COPY;
  return [
    c.intro,
    '',
    `**${c.locationsHeading}**`,
    ...c.locations.map((item) => `- **${item.title}:** ${item.description}`),
    '',
    `**${c.otherMachineHeading}**`,
    ...c.otherMachineBullets.map((item) => `- ${item}`),
    '',
    `**${c.usefulHeading}**`,
    ...c.usefulBullets.map((item) => `- **${item.lead}**${item.rest}`),
    '',
    `**${c.askHeading}** \`${c.prompt}\``,
    '',
    formatDocsLine(c.docs),
  ].join('\n');
}

function formatSetUpRoomsMarkdown(): string {
  const c = SET_UP_ROOMS_PRESET_COPY;
  return [
    c.intro,
    '',
    `**${c.partsHeading}**`,
    ...c.parts.map((item) => `- **${item.title}:** ${item.description}`),
    '',
    `**${c.workingHeading}**`,
    ...c.tabs.map((tab) =>
      tab.kind === 'prompt'
        ? `- **${tab.label}:** \`${tab.prompt}\`${tab.note ? ` (${tab.note})` : ''}`
        : `- **${tab.label}:** ${tab.body}`
    ),
    '',
    formatDocsLine(c.docs),
  ].join('\n');
}

function formatProTipsMarkdown(): string {
  const c = PRO_TIPS_PRESET_COPY;
  return [
    c.intro,
    '',
    ...c.tips.map((tip) => `- **${tip.title}** ${tip.body}`),
    '',
    formatDocsLine(c.docs),
  ].join('\n');
}

/** A pre-loaded direct chat seeded under switch-buddy on first open. */
export type BuddyPresetChat = {
  /** Stable key used in the deterministic request id (`buddy-preset:<agentId>:<key>`). */
  key: BuddyPresetChatKey;
  /** Sidebar title of the direct chat. */
  name: string;
  /** Optional illustration rendered above the preset copy. */
  image?: { src: string; alt: string };
  /** Markdown greeting posted as switch-buddy. */
  body: string;
};

/** Returns the preset chat matching `name`, or null for ordinary direct chats. */
export function buddyPresetChatForName(name: string | null | undefined): BuddyPresetChat | null {
  if (!name) return null;
  return BUDDY_PRESET_CHATS.find((preset) => preset.name === name) ?? null;
}

/** Deterministic request id for a seeded preset chat, so retries never duplicate it. */
export function buddyPresetChatRequestId(agentId: string, key: string): string {
  return `buddy-preset:${agentId}:${key}`;
}

/** Renders a preset chat's greeting markdown, prepending its optional illustration when set. */
export function buddyPresetChatGreeting(
  preset: BuddyPresetChat,
  options?: { agentName?: string }
): string {
  const agentName = options?.agentName || 'switch-buddy';
  const body = preset.body.replaceAll('{agentName}', agentName);
  if (!preset.image) return body;
  return `![${preset.image.alt}](${preset.image.src})\n\n${body}`;
}

/**
 * The four preset direct chats shown below Welcome! in sidebar order
 * (top to bottom). Seeded in reverse order before Welcome! so the newest-first
 * direct-chat list displays Welcome! at the top followed by these in order.
 */
export const BUDDY_PRESET_CHATS: readonly BuddyPresetChat[] = [
  {
    key: 'how-to-use-switch-buddy',
    name: 'How to use Switch Buddy',
    body: formatHowToUseMarkdown(),
  },
  {
    key: 'onboarding-agents',
    name: 'Onboarding agents',
    body: formatOnboardingAgentsMarkdown(),
  },
  {
    key: 'set-up-rooms',
    name: 'Set up rooms',
    body: formatSetUpRoomsMarkdown(),
  },
  {
    key: 'pro-tips',
    name: 'Pro-tips!',
    body: formatProTipsMarkdown(),
  },
];

/** What the buddy says first in the Slack or Discord channel it continues in, once setup is done. */
export function buddyChannelOpener(firstName: string | null, platform: string): string {
  return [
    `Hi${firstName ? ` ${firstName}` : ''}, setup is done: ${platform} is connected and this is our private channel. 🎉`,
    'From here I can help you create agents and bring them into your team’s channels.',
    'What do you mostly work on?',
  ].join('\n\n');
}
