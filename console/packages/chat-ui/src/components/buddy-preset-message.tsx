import {
  ArrowUpIcon,
  AtSign,
  BookOpen,
  CalendarClock,
  Cloud,
  FileText,
  HardHat,
  HelpCircle,
  Laptop,
  Library,
  MessageSquare,
  Paperclip,
  Server,
  Tag,
  UserPlus,
  Users,
} from 'lucide-react';
import {
  type ComponentType,
  Fragment,
  type KeyboardEvent,
  type ReactNode,
  useId,
  useRef,
  useState,
} from 'react';
import { useChatHost } from '../host';
import type { BuddyPresetChat, BuddyPresetChatKey } from '../model/buddy-welcome-message';
import { cn } from '../model/cn';
import { contentLinkHandlers } from '../model/content-link';
import { Spinner } from '../primitives/spinner';
import { PROMPT_INPUT_BAR_CLASS, PROMPT_INPUT_SUBMIT_SHAPE } from '../ui/prompt-input';

type DocLink = { label: string; href: string };

type InfoCardItem = {
  icon: ComponentType<{ className?: string }>;
  title: string;
  description: string;
};

type RoomTab =
  | { key: string; label: string; kind: 'prompt'; prompt: string; note?: string }
  | { key: string; label: string; kind: 'info'; body: string };

const ROOM_PARTS: readonly InfoCardItem[] = [
  {
    icon: Users,
    title: 'People and agents',
    description: 'Everyone on the job.',
  },
  {
    icon: FileText,
    title: 'Instructions',
    description:
      'The room’s brief: what it’s for and how work gets done. Every agent reads it when it joins.',
  },
  {
    icon: Library,
    title: 'Resources',
    description:
      'What agents work from. Documents hold things like a checklist. References point outside Switch, like a repo or a Jira board.',
  },
  {
    icon: HardHat,
    title: 'Roles',
    description: 'Hats an agent can wear, like reviewer or on-call.',
  },
  {
    icon: CalendarClock,
    title: 'Schedules',
    description: 'Posts on a timer, like "sum up yesterday’s PRs every morning".',
  },
];

const ROOM_TABS: readonly RoomTab[] = [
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
    prompt: 'Create a doc in the bug triage room with our severity levels and who to page for each',
    note: 'Already have a doc? Drop it straight into the chat.',
  },
];

const AGENT_LOCATIONS: readonly InfoCardItem[] = [
  {
    icon: Cloud,
    title: 'Switch Cloud',
    description: 'The default. Always on, nothing to install.',
  },
  {
    icon: Laptop,
    title: 'Your computer',
    description:
      'Run it from Switch Console, next to your own files. It answers while Console is open.',
  },
  {
    icon: Server,
    title: 'Any other machine',
    description:
      'A server, a VM, that Mac mini under your desk. Go to Settings › Devices › Add device and paste one command.',
  },
];

function InlineCode({ children }: { children: ReactNode }) {
  return (
    <code className="rounded bg-background-2 px-1.5 py-0.5 font-mono text-[0.88em] text-foreground">
      {children}
    </code>
  );
}

function PromptBox({
  prompt,
  sending,
  onSend,
}: {
  prompt: string;
  sending: boolean;
  onSend: (prompt: string) => void;
}) {
  return (
    <div
      className={cn(
        'flex items-center justify-between gap-3 py-2 pr-2 pl-4',
        PROMPT_INPUT_BAR_CLASS
      )}
    >
      <p className="min-w-0 flex-1 text-sm leading-snug text-foreground">{prompt}</p>
      <button
        type="button"
        disabled={sending}
        aria-label={sending ? `Sending prompt: ${prompt}` : `Send prompt: ${prompt}`}
        onClick={() => onSend(prompt)}
        className={cn(
          'flex h-8 min-w-8 shrink-0 cursor-pointer items-center justify-center transition-colors disabled:cursor-not-allowed',
          PROMPT_INPUT_SUBMIT_SHAPE
        )}
      >
        {sending ? <Spinner size="sm" className="size-3.5" /> : <ArrowUpIcon className="size-4" />}
      </button>
    </div>
  );
}

function DocsFooter({ links }: { links: readonly DocLink[] }) {
  const { openLink } = useChatHost();
  return (
    <div className="flex flex-wrap items-center gap-x-1.5 gap-y-1 pt-1 text-sm text-foreground-muted">
      <BookOpen className="mr-0.5 size-4 shrink-0 text-foreground-passive" aria-hidden />
      {links.map((link, index) => (
        <Fragment key={link.href}>
          {index > 0 && <span aria-hidden>·</span>}
          <a
            href={link.href}
            target="_blank"
            rel="noopener noreferrer"
            className="text-foreground underline decoration-foreground-passive underline-offset-2 hover:decoration-foreground"
            {...contentLinkHandlers(() => openLink(link.href))}
          >
            {link.label}
          </a>
        </Fragment>
      ))}
    </div>
  );
}

function InfoCardGrid({ items }: { items: readonly InfoCardItem[] }) {
  return (
    <div className="grid grid-cols-1 gap-2.5 @md:grid-cols-3">
      {items.map((item) => {
        const Icon = item.icon;
        return (
          <div
            key={item.title}
            className="flex flex-col gap-2.5 rounded-xl border border-border bg-background p-3.5"
          >
            <div className="flex size-7 items-center justify-center rounded-lg bg-background-1 text-foreground-muted">
              <Icon className="size-4" aria-hidden />
            </div>
            <div className="flex flex-col gap-1">
              <div className="text-sm font-semibold text-foreground">{item.title}</div>
              <p className="text-xs leading-relaxed text-foreground-muted">{item.description}</p>
            </div>
          </div>
        );
      })}
    </div>
  );
}

function HowToUsePreset({
  pendingPrompts,
  onSendPrompt,
}: {
  pendingPrompts?: ReadonlySet<string>;
  onSendPrompt: (prompt: string) => void;
}) {
  const prompt =
    'Make a room for our weekly planning, with an agent that keeps the agenda and tracks action items';
  return (
    <div className="@container flex flex-col gap-3.5 text-sm leading-relaxed text-foreground">
      <p>I’m your Switch sidekick. Tell me the job, I’ll handle the setup.</p>
      <div className="flex flex-col gap-1.5">
        <div className="font-semibold">I can:</div>
        <ul className="list-disc space-y-1 pl-5 text-foreground">
          <li>Spin up rooms and agents for you</li>
          <li>Start you from a ready-made template</li>
          <li>Tweak what a room’s agents are told to do</li>
          <li>Put things on a schedule, like a summary every morning at 9</li>
          <li>Give an agent a tool you’ve connected, like GitHub or Jira</li>
        </ul>
      </div>
      <div className="flex flex-col gap-2.5 rounded-[10px] bg-(--surface-2) p-4">
        <div className="text-sm font-semibold">Try:</div>
        <PromptBox
          prompt={prompt}
          sending={pendingPrompts?.has(prompt) ?? false}
          onSend={onSendPrompt}
        />
        <p className="text-xs text-foreground-muted">
          Tip: describe the job, not the settings. I always check with you before I change anything.
        </p>
      </div>
      <DocsFooter
        links={[
          {
            label: 'Work with switch-buddy',
            href: 'https://docs.switchagents.ai/switch-rooms/getting-started/work-with-switch-buddy',
          },
        ]}
      />
    </div>
  );
}

function OnboardingAgentsPreset({
  pendingPrompts,
  onSendPrompt,
}: {
  pendingPrompts?: ReadonlySet<string>;
  onSendPrompt: (prompt: string) => void;
}) {
  const prompt = 'Make an agent that reviews PRs in our main repo';
  return (
    <div className="@container flex flex-col gap-4 text-sm leading-relaxed text-foreground">
      <p>
        An agent is an AI teammate (Claude Code, Codex and friends) that lives in your rooms and
        takes requests.
      </p>
      <div className="flex flex-col gap-2">
        <div className="font-semibold">Where it runs</div>
        <InfoCardGrid items={AGENT_LOCATIONS} />
      </div>
      <div className="flex flex-col gap-1.5">
        <div className="font-semibold">When another machine makes sense</div>
        <ul className="list-disc space-y-1 pl-5 text-foreground">
          <li>
            You have a box on AWS next to your cluster. Put the agent there and it can troubleshoot
            with the same access.
          </li>
          <li>
            You’ve got a machine set up just right, with your repos, tools and logins. Your agent
            can use it all.
          </li>
        </ul>
      </div>
      <div className="flex flex-col gap-1.5">
        <div className="font-semibold">Make it useful</div>
        <ul className="list-disc space-y-1 pl-5 text-foreground">
          <li>
            <span className="font-semibold">Connectors</span> give it your tools: GitHub, Jira,
            Notion, Google Workspace and more.
          </li>
          <li>
            <span className="font-semibold">New agents only take orders from you.</span> You choose
            who else can give it work.
          </li>
        </ul>
      </div>
      <div className="flex flex-col gap-2.5 rounded-[10px] bg-(--surface-2) p-4">
        <div className="text-sm font-semibold">Ask me:</div>
        <PromptBox
          prompt={prompt}
          sending={pendingPrompts?.has(prompt) ?? false}
          onSend={onSendPrompt}
        />
      </div>
      <DocsFooter
        links={[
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
        ]}
      />
    </div>
  );
}

function SetUpRoomsPreset({
  pendingPrompts,
  onSendPrompt,
}: {
  pendingPrompts?: ReadonlySet<string>;
  onSendPrompt: (prompt: string) => void;
}) {
  const tabsId = useId();
  const tabRefs = useRef<(HTMLButtonElement | null)[]>([]);
  const [activeKey, setActiveKey] = useState<string>(ROOM_TABS[0].key);
  const activeIndex = Math.max(
    0,
    ROOM_TABS.findIndex((tab) => tab.key === activeKey)
  );
  const activeTab = ROOM_TABS[activeIndex] ?? ROOM_TABS[0];

  const selectByIndex = (nextIndex: number) => {
    const normalized = (nextIndex + ROOM_TABS.length) % ROOM_TABS.length;
    setActiveKey(ROOM_TABS[normalized]!.key);
    tabRefs.current[normalized]?.focus();
  };

  const onTabKeyDown = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    if (event.key === 'ArrowRight') {
      event.preventDefault();
      selectByIndex(index + 1);
    } else if (event.key === 'ArrowLeft') {
      event.preventDefault();
      selectByIndex(index - 1);
    } else if (event.key === 'Home') {
      event.preventDefault();
      selectByIndex(0);
    } else if (event.key === 'End') {
      event.preventDefault();
      selectByIndex(ROOM_TABS.length - 1);
    }
  };

  return (
    <div className="@container flex flex-col gap-4 text-sm leading-relaxed text-foreground">
      <p>
        A room is where your people and agents work together. Usually it’s a channel in your chat
        app (Slack, Teams, Discord…), or a group chat right here in Switch.
      </p>
      <div className="flex flex-col gap-2">
        <div className="font-semibold">What’s in a room</div>
        <InfoCardGrid items={ROOM_PARTS} />
      </div>
      <div className="flex flex-col gap-3 rounded-[10px] bg-(--surface-2) p-4">
        <div className="text-sm font-semibold">Working with rooms</div>
        <div role="tablist" aria-label="Working with rooms" className="flex flex-wrap gap-1">
          {ROOM_TABS.map((tab, index) => {
            const selected = tab.key === activeTab.key;
            return (
              <button
                key={tab.key}
                ref={(el) => {
                  tabRefs.current[index] = el;
                }}
                id={`${tabsId}-tab-${tab.key}`}
                type="button"
                role="tab"
                tabIndex={selected ? 0 : -1}
                aria-selected={selected}
                aria-controls={`${tabsId}-panel-${tab.key}`}
                onClick={() => setActiveKey(tab.key)}
                onKeyDown={(event) => onTabKeyDown(event, index)}
                className={cn(
                  'cursor-pointer rounded-lg px-2.5 py-1 text-xs transition-colors',
                  selected
                    ? 'bg-background font-medium text-foreground shadow-2xs'
                    : 'text-foreground-muted hover:text-foreground'
                )}
              >
                {tab.label}
              </button>
            );
          })}
        </div>
        <div
          id={`${tabsId}-panel-${activeTab.key}`}
          role="tabpanel"
          aria-labelledby={`${tabsId}-tab-${activeTab.key}`}
          className="flex flex-col gap-2"
        >
          {activeTab.kind === 'prompt' ? (
            <>
              <PromptBox
                prompt={activeTab.prompt}
                sending={pendingPrompts?.has(activeTab.prompt) ?? false}
                onSend={onSendPrompt}
              />
              {activeTab.note && <p className="text-xs text-foreground-muted">{activeTab.note}</p>}
            </>
          ) : (
            <p className="px-1 py-1 text-sm text-foreground-muted">{activeTab.body}</p>
          )}
        </div>
      </div>
      <DocsFooter
        links={[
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
        ]}
      />
    </div>
  );
}

function ProTipsPreset({ agentName }: { agentName: string }) {
  const tips: readonly {
    title: string;
    description: ReactNode;
    icon: ComponentType<{ className?: string }>;
  }[] = [
    {
      title: 'Switch commands in the Room',
      description: (
        <>
          Type <InlineCode>!help</InlineCode> in any room to see every command.
        </>
      ),
      icon: HelpCircle,
    },
    {
      title: 'Need another agent?',
      description: (
        <>
          <InlineCode>!invite-agent @name</InlineCode> brings it into the room.
        </>
      ),
      icon: UserPlus,
    },
    {
      title: 'Tired of tagging?',
      description: (
        <>
          Type <InlineCode>!routing</InlineCode> to choose how untagged messages reach agents (auto,
          follow-ups, or <InlineCode>!routing one-agent @name</InlineCode>).
        </>
      ),
      icon: AtSign,
    },
    {
      title: 'Long agent name?',
      description: (
        <>
          Give it a nickname for this room:{' '}
          <InlineCode>{`!set-alias @${agentName} @buddy`}</InlineCode>. Now{' '}
          <InlineCode>@buddy</InlineCode> works in this room.
        </>
      ),
      icon: Tag,
    },
    {
      title: 'One thread per request',
      description: 'Keeps agents from mixing things up.',
      icon: MessageSquare,
    },
    {
      title: 'Drop files right in',
      description: 'Screenshots, CSVs and PDFs all work.',
      icon: Paperclip,
    },
    {
      title: 'Make it a habit',
      description: 'Ask for a schedule: "post open PRs every weekday at 9".',
      icon: CalendarClock,
    },
  ];

  return (
    <div className="@container flex flex-col gap-3 text-sm leading-relaxed text-foreground">
      <p>Here are some pro-tips for you:</p>
      <div className="divide-y divide-border">
        {tips.map((tip) => {
          const Icon = tip.icon;
          return (
            <div
              key={tip.title}
              className="flex items-center justify-between gap-4 py-3 first:pt-1"
            >
              <div className="min-w-0 flex-1">
                <div className="text-sm font-semibold text-foreground">{tip.title}</div>
                <div className="mt-0.5 text-sm text-foreground-muted">{tip.description}</div>
              </div>
              <Icon className="size-4 shrink-0 text-foreground-muted" aria-hidden />
            </div>
          );
        })}
      </div>
      <DocsFooter
        links={[
          {
            label: 'Room commands',
            href: 'https://docs.switchagents.ai/switch-rooms/resources/room-commands',
          },
          {
            label: 'More tips',
            href: 'https://docs.switchagents.ai/switch-rooms/tips',
          },
        ]}
      />
    </div>
  );
}

/**
 * Rich presentation of switch-buddy's four pre-seeded topic chat openers
 * (shared by Switch Console and the web dashboard). The underlying room
 * message remains plain markdown so Buddy sees full context in follow-ups.
 */
export function BuddyPresetMessage({
  presetKey,
  agentName,
  image,
  pendingPrompts,
  onSendPrompt,
}: {
  presetKey: BuddyPresetChatKey;
  agentName: string;
  image?: BuddyPresetChat['image'];
  pendingPrompts?: ReadonlySet<string>;
  onSendPrompt: (prompt: string) => void;
}) {
  const resolvedAgentName = agentName || 'switch-buddy';
  return (
    <div data-testid={`buddy-preset-${presetKey}`} className="flex flex-col gap-3">
      {image && (
        <img
          src={image.src}
          alt={image.alt}
          className="max-h-56 w-full rounded-xl border border-border object-cover"
        />
      )}
      {presetKey === 'how-to-use-switch-buddy' && (
        <HowToUsePreset pendingPrompts={pendingPrompts} onSendPrompt={onSendPrompt} />
      )}
      {presetKey === 'onboarding-agents' && (
        <OnboardingAgentsPreset pendingPrompts={pendingPrompts} onSendPrompt={onSendPrompt} />
      )}
      {presetKey === 'set-up-rooms' && (
        <SetUpRoomsPreset pendingPrompts={pendingPrompts} onSendPrompt={onSendPrompt} />
      )}
      {presetKey === 'pro-tips' && <ProTipsPreset agentName={resolvedAgentName} />}
    </div>
  );
}
