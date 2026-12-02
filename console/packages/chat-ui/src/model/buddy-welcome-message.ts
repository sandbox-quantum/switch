/**
 * Pre-seeded direct chats for switch-buddy: the slim Welcome! opener and the
 * four topic preset chats shown under it in the sidebar.
 *
 * Kept in one shared module so Switch Console, the web dashboard, and future
 * copy/illustration updates all stay in sync.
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
}: {
  firstName: string | null;
  agentName: string;
}): string {
  return [
    `Hey${firstName ? ` ${firstName}` : ''} 👋`,
    '',
    'I’m your personal assistant for everything Switch Rooms.',
    '',
    'Let’s get you connected to a messaging app first, so you can start working with your team:',
  ].join('\n');
}

/**
 * switch-buddy's first message in its Welcome! chat in the web dashboard,
 * made at the end of getting started there, once buddy has already greeted
 * the person by name: where they are, then the choice of messaging app the
 * setup cards under it offer.
 */
export const GATEWAY_BUDDY_WELCOME_MESSAGE = [
  'Welcome to the Gateway!',
  'This is one of the places where you can interact with your team and agents, me included 🙂',
  'We can move straight to the messaging app you prefer, or stay here. Your choice:',
].join('\n\n');

/** A pre-loaded direct chat seeded under switch-buddy on first open. */
export type BuddyPresetChat = {
  /** Stable key used in the deterministic request id (`buddy-preset:<agentId>:<key>`). */
  key: string;
  /** Sidebar title of the direct chat. */
  name: string;
  /** Optional illustration rendered above the preset copy. */
  image?: { src: string; alt: string };
  /** Markdown greeting posted as switch-buddy. */
  body: string;
};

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
    body: [
      'I’m your Switch sidekick. Tell me the job, I’ll handle the setup.',
      '',
      '**I can:**',
      '- Spin up rooms and agents for you',
      '- Start you from a ready-made template',
      '- Tweak what a room’s agents are told to do',
      '- Put things on a schedule, like a summary every morning at 9',
      '- Give an agent a tool you’ve connected, like GitHub or Jira',
      '',
      '**Try:**',
      '`Make a room for our weekly planning, with an agent that keeps the agenda and tracks action items`',
      '',
      'Tip: describe the job, not the settings. I always check with you before I change anything.',
      '',
      '📖 [Work with switch-buddy](https://docs.switchagents.ai/switch-rooms/getting-started/work-with-switch-buddy)',
    ].join('\n'),
  },
  {
    key: 'onboarding-agents',
    name: 'Onboarding agents',
    body: [
      'An agent is an AI teammate (Claude Code, Codex and friends) that lives in your rooms and takes requests.',
      '',
      '**Where it runs**',
      '- **Switch Cloud:** the default. Always on, nothing to install.',
      '- **Your computer:** run it from Switch Console, next to your own files. It answers while Console is open.',
      '- **Any other machine:** a server, a VM, that Mac mini under your desk. Go to Settings › Devices › Add device and paste one command.',
      '',
      '**When another machine makes sense**',
      '- You have a box on AWS next to your cluster. Put the agent there and it can troubleshoot with the same access.',
      '- You’ve got a machine set up just right, with your repos, tools and logins. Your agent can use it all.',
      '',
      '**Make it useful**',
      '- **Connectors** give it your tools: GitHub, Jira, Notion, Google Workspace and more.',
      '- **New agents only take orders from you.** You choose who else can give it work.',
      '',
      '**Ask me:** `Make an agent that reviews PRs in our main repo`',
      '',
      '📖 [Add an agent](https://docs.switchagents.ai/switch-rooms/getting-started/add-a-second-agent) · [What keeps your agent running](https://docs.switchagents.ai/switch-rooms/getting-started/what-keeps-your-agent-running) · [Run agents on another machine](https://docs.switchagents.ai/switch-rooms/deploy/host-remotely) · [Connectors](https://docs.switchagents.ai/switch-rooms/getting-started/connectors)',
    ].join('\n'),
  },
  {
    key: 'set-up-rooms',
    name: 'Set up rooms',
    body: [
      'A room is where your people and agents work together. Usually it’s a channel in your chat app (Slack, Teams, Discord…), or a group chat right here in Switch.',
      '',
      '**What’s in a room**',
      '- **People and agents:** everyone on the job.',
      '- **Instructions:** the room’s brief: what it’s for and how work gets done. Every agent reads it when it joins.',
      '- **Resources:** what agents work from. Documents hold things like a checklist. References point outside Switch, like a repo or a Jira board.',
      '- **Roles:** hats an agent can wear, like reviewer or on-call.',
      '- **Schedules:** posts on a timer, like "sum up yesterday’s PRs every morning".',
      '',
      '**Working with rooms**',
      '- **Start a room:** `Make a room for bug triage, with an agent that sorts new issues every morning`',
      '- **Use a template:** `Find me a template for running incidents, and set it up for my team`',
      '- **Existing channel:** Invite the Switch app to any channel and it becomes a room.',
      '- **Edit instructions:** `Update the bug triage room’s instructions: anything blocking a release goes to the top, marked urgent`',
      '- **Add resources:** `Create a doc in the bug triage room with our severity levels and who to page for each` (Already have a doc? Drop it straight into the chat.)',
      '',
      '📖 [Create a room](https://docs.switchagents.ai/switch-rooms/getting-started/create-a-room) · [Share context](https://docs.switchagents.ai/switch-rooms/using/shared-context) · [Templates](https://docs.switchagents.ai/switch-rooms/templates) · [Roles and schedules](https://docs.switchagents.ai/switch-rooms/administer/rooms)',
    ].join('\n'),
  },
  {
    key: 'pro-tips',
    name: 'Pro-tips!',
    body: [
      'Here are some pro-tips for you:',
      '',
      '- **Switch commands in the Room:** Type `!help` in any room to see every command.',
      '- **Need another agent?** `!invite-agent @name` brings it into the room.',
      '- **Tired of tagging?** Type `!routing` to choose how untagged messages reach agents (auto, follow-ups, or `!routing one-agent @name`).',
      '- **Long agent name?** Give it a nickname for this room: `!set-alias @{agentName} @buddy`. Now `@buddy` works in this room.',
      '- **One thread per request:** Keeps agents from mixing things up.',
      '- **Drop files right in:** Screenshots, CSVs and PDFs all work.',
      '- **Make it a habit:** Ask for a schedule: "post open PRs every weekday at 9".',
      '',
      '📖 [Room commands](https://docs.switchagents.ai/switch-rooms/resources/room-commands) · [More tips](https://docs.switchagents.ai/switch-rooms/tips)',
    ].join('\n'),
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
