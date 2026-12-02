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

/** Deterministic request id for switch-buddy's Welcome! chat. */
export function buddyWelcomeChatRequestId(agentId: string): string {
  return `buddy-welcome:${agentId}`;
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
export function buddyPresetChatGreeting(preset: BuddyPresetChat): string {
  if (!preset.image) return preset.body;
  return `![${preset.image.alt}](${preset.image.src})\n\n${preset.body}`;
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
      '**💬 How to use Switch Buddy**',
      '',
      'I’m your Switch sidekick. Tell me the job, I’ll handle the setup.',
      '',
      '**I can:**',
      '- Spin up rooms and agents for you',
      '- Start you from a ready-made template',
      '- Tweak what a room’s agents are told to do',
      '- Put things on a schedule, like a summary every morning at 9',
      '- Give an agent a tool you’ve connected, like GitHub or Jira',
      '',
      '**You’ll do:** connect your chat app and your tools. I can’t sign in for you.',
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
      '**🤖 Onboarding agents**',
      '',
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
    key: 'setting-up-rooms',
    name: 'Setting up Rooms',
    body: [
      '**🏠 Setting up Rooms**',
      '',
      'A room is where your people and agents work together. Usually it’s a channel in your chat app (Slack, Teams, Discord…), or a group chat right here in Switch.',
      '',
      '**What’s in a room**',
      '- **People and agents:** everyone on the job.',
      '- **Instructions:** the room’s brief, covering what it’s for and how work gets done. Every agent reads it when it joins.',
      '- **Resources:** what agents work from. Documents hold things like a checklist. References point to things outside Switch, like a repo or a Jira board.',
      '- **Roles:** hats an agent can wear, like reviewer or on-call.',
      '- **Schedules:** posts on a timer, like "sum up yesterday’s PRs every morning".',
      '',
      '**Three ways to start**',
      '- **Ask me:** `Make a room for bug triage, with an agent that sorts new issues every morning`',
      '- **Pick a template:** ready-made rooms for incidents, launches, hiring and more.',
      '- **Already have a channel?** Invite the Switch app and it becomes a room.',
      '',
      '📖 [Create a room](https://docs.switchagents.ai/switch-rooms/getting-started/create-a-room) · [Share context](https://docs.switchagents.ai/switch-rooms/using/shared-context) · [Templates](https://docs.switchagents.ai/switch-rooms/templates) · [Roles and schedules](https://docs.switchagents.ai/switch-rooms/administer/rooms)',
    ].join('\n'),
  },
  {
    key: 'pro-tips',
    name: 'Pro-tips!',
    body: [
      '**⚡ Pro-tips!**',
      '',
      '- **Lost?** Type `!help` in any room to see every command.',
      '- **Tired of tagging?** `!assign-agent @name` sends every message in the room to that agent.',
      '- **One thread per request** keeps agents from mixing things up.',
      '- **Drop files right in.** Screenshots, CSVs and PDFs all work.',
      '- **Make it a habit.** Ask for a schedule: "post open PRs every weekday at 9".',
      '- **Need another agent?** `!invite-agent @name` brings it into the room.',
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
