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
import {
  type BuddyPresetCard,
  type BuddyPresetChat,
  type BuddyPresetChatKey,
  type BuddyPresetDocLink,
  HOW_TO_USE_PRESET_COPY,
  ONBOARDING_AGENTS_PRESET_COPY,
  PRO_TIPS_PRESET_COPY,
  SET_UP_ROOMS_PRESET_COPY,
} from '../model/buddy-welcome-message';
import { cn } from '../model/cn';
import { contentLinkHandlers } from '../model/content-link';
import { Spinner } from '../primitives/spinner';
import { PROMPT_INPUT_BAR_CLASS, PROMPT_INPUT_SUBMIT_SHAPE } from '../ui/prompt-input';

type IconComponent = ComponentType<{ className?: string; 'aria-hidden'?: boolean }>;

const AGENT_LOCATION_ICONS: Record<
  (typeof ONBOARDING_AGENTS_PRESET_COPY.locations)[number]['key'],
  IconComponent
> = {
  'switch-cloud': Cloud,
  'your-computer': Laptop,
  'any-other-machine': Server,
};

const ROOM_PART_ICONS: Record<
  (typeof SET_UP_ROOMS_PRESET_COPY.parts)[number]['key'],
  IconComponent
> = {
  'people-and-agents': Users,
  instructions: FileText,
  resources: Library,
  roles: HardHat,
  schedules: CalendarClock,
};

const PRO_TIP_ICONS: Record<(typeof PRO_TIPS_PRESET_COPY.tips)[number]['key'], IconComponent> = {
  commands: HelpCircle,
  'invite-agent': UserPlus,
  routing: AtSign,
  alias: Tag,
  threads: MessageSquare,
  files: Paperclip,
  schedules: CalendarClock,
};

function InlineCode({ children }: { children: ReactNode }) {
  return (
    <code className="rounded bg-background-2 px-1.5 py-0.5 font-mono text-[0.88em] text-foreground">
      {children}
    </code>
  );
}

/** Splits inline backtick code spans (e.g. `` `!help` ``) into text and `<InlineCode>` nodes. */
function InlineCodeText({ text }: { text: string }) {
  const parts = text.split(/(`[^`]+`)/g);
  return (
    <>
      {parts.map((part, index) =>
        part.startsWith('`') && part.endsWith('`') && part.length > 2 ? (
          <InlineCode key={index}>{part.slice(1, -1)}</InlineCode>
        ) : (
          <Fragment key={index}>{part}</Fragment>
        )
      )}
    </>
  );
}

function PromptBox({
  prompt,
  disabled,
  sending,
  onSend,
}: {
  prompt: string;
  disabled?: boolean;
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
        disabled={disabled || sending}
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

function DocsFooter({ links }: { links: readonly BuddyPresetDocLink[] }) {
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

function InfoCardGrid<K extends string>({
  items,
  icons,
}: {
  items: readonly BuddyPresetCard<K>[];
  icons: Record<K, IconComponent>;
}) {
  return (
    <div className="grid grid-cols-1 gap-2.5 @md:grid-cols-3">
      {items.map((item) => {
        const Icon: IconComponent = icons[item.key];
        return (
          <div
            key={item.key}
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
  disabled,
  pendingPrompts,
  onSendPrompt,
}: {
  disabled?: boolean;
  pendingPrompts?: ReadonlySet<string>;
  onSendPrompt: (prompt: string) => void;
}) {
  const copy = HOW_TO_USE_PRESET_COPY;
  return (
    <div className="@container flex flex-col gap-3.5 text-sm leading-relaxed text-foreground">
      <p>{copy.intro}</p>
      <div className="flex flex-col gap-1.5">
        <div className="font-semibold">{copy.capabilitiesHeading}</div>
        <ul className="list-disc space-y-1 pl-5 text-foreground">
          {copy.capabilities.map((item) => (
            <li key={item}>{item}</li>
          ))}
        </ul>
      </div>
      <div className="flex flex-col gap-2.5 rounded-[10px] bg-(--surface-2) p-4">
        <div className="text-sm font-semibold">{copy.tryHeading}</div>
        <PromptBox
          prompt={copy.prompt}
          disabled={disabled}
          sending={pendingPrompts?.has(copy.prompt) ?? false}
          onSend={onSendPrompt}
        />
        <p className="text-xs text-foreground-muted">{copy.tip}</p>
      </div>
      <DocsFooter links={copy.docs} />
    </div>
  );
}

function OnboardingAgentsPreset({
  disabled,
  pendingPrompts,
  onSendPrompt,
}: {
  disabled?: boolean;
  pendingPrompts?: ReadonlySet<string>;
  onSendPrompt: (prompt: string) => void;
}) {
  const copy = ONBOARDING_AGENTS_PRESET_COPY;
  return (
    <div className="@container flex flex-col gap-4 text-sm leading-relaxed text-foreground">
      <p>{copy.intro}</p>
      <div className="flex flex-col gap-2">
        <div className="font-semibold">{copy.locationsHeading}</div>
        <InfoCardGrid items={copy.locations} icons={AGENT_LOCATION_ICONS} />
      </div>
      <div className="flex flex-col gap-1.5">
        <div className="font-semibold">{copy.otherMachineHeading}</div>
        <ul className="list-disc space-y-1 pl-5 text-foreground">
          {copy.otherMachineBullets.map((item) => (
            <li key={item}>{item}</li>
          ))}
        </ul>
      </div>
      <div className="flex flex-col gap-1.5">
        <div className="font-semibold">{copy.usefulHeading}</div>
        <ul className="list-disc space-y-1 pl-5 text-foreground">
          {copy.usefulBullets.map((item) => (
            <li key={item.lead}>
              <span className="font-semibold">{item.lead}</span>
              {item.rest}
            </li>
          ))}
        </ul>
      </div>
      <div className="flex flex-col gap-2.5 rounded-[10px] bg-(--surface-2) p-4">
        <div className="text-sm font-semibold">{copy.askHeading}</div>
        <PromptBox
          prompt={copy.prompt}
          disabled={disabled}
          sending={pendingPrompts?.has(copy.prompt) ?? false}
          onSend={onSendPrompt}
        />
      </div>
      <DocsFooter links={copy.docs} />
    </div>
  );
}

function SetUpRoomsPreset({
  disabled,
  pendingPrompts,
  onSendPrompt,
}: {
  disabled?: boolean;
  pendingPrompts?: ReadonlySet<string>;
  onSendPrompt: (prompt: string) => void;
}) {
  const copy = SET_UP_ROOMS_PRESET_COPY;
  const tabsId = useId();
  const tabRefs = useRef<(HTMLButtonElement | null)[]>([]);
  const [activeKey, setActiveKey] = useState<string>(copy.tabs[0].key);
  const activeIndex = Math.max(
    0,
    copy.tabs.findIndex((tab) => tab.key === activeKey)
  );
  const activeTab = copy.tabs[activeIndex] ?? copy.tabs[0];

  const selectByIndex = (nextIndex: number) => {
    const normalized = (nextIndex + copy.tabs.length) % copy.tabs.length;
    setActiveKey(copy.tabs[normalized]!.key);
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
      selectByIndex(copy.tabs.length - 1);
    }
  };

  return (
    <div className="@container flex flex-col gap-4 text-sm leading-relaxed text-foreground">
      <p>{copy.intro}</p>
      <div className="flex flex-col gap-2">
        <div className="font-semibold">{copy.partsHeading}</div>
        <InfoCardGrid items={copy.parts} icons={ROOM_PART_ICONS} />
      </div>
      <div className="flex flex-col gap-3 rounded-[10px] bg-(--surface-2) p-4">
        <div className="text-sm font-semibold">{copy.workingHeading}</div>
        <div role="tablist" aria-label={copy.workingHeading} className="flex flex-wrap gap-1">
          {copy.tabs.map((tab, index) => {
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
                disabled={disabled}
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
      <DocsFooter links={copy.docs} />
    </div>
  );
}

function ProTipsPreset({ agentName }: { agentName: string }) {
  const copy = PRO_TIPS_PRESET_COPY;
  return (
    <div className="@container flex flex-col gap-3 text-sm leading-relaxed text-foreground">
      <p>{copy.intro}</p>
      <div className="divide-y divide-border">
        {copy.tips.map((tip) => {
          const Icon = PRO_TIP_ICONS[tip.key];
          const body = tip.body.replaceAll('{agentName}', agentName);
          return (
            <div key={tip.key} className="flex items-center justify-between gap-4 py-3 first:pt-1">
              <div className="min-w-0 flex-1">
                <div className="text-sm font-semibold text-foreground">{tip.title}</div>
                <div className="mt-0.5 text-sm text-foreground-muted">
                  <InlineCodeText text={body} />
                </div>
              </div>
              <Icon className="size-4 shrink-0 text-foreground-muted" aria-hidden />
            </div>
          );
        })}
      </div>
      <DocsFooter links={copy.docs} />
    </div>
  );
}

/**
 * Rich presentation of switch-buddy's four pre-seeded topic chat openers
 * (shared by Switch Console and the web dashboard). Both this component and
 * the stored markdown greetings read from the same copy objects in
 * `buddy-welcome-message.ts`.
 */
export function BuddyPresetMessage({
  presetKey,
  agentName,
  image,
  disabled,
  pendingPrompts,
  onSendPrompt,
}: {
  presetKey: BuddyPresetChatKey;
  agentName: string;
  image?: BuddyPresetChat['image'];
  disabled?: boolean;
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
        <HowToUsePreset
          disabled={disabled}
          pendingPrompts={pendingPrompts}
          onSendPrompt={onSendPrompt}
        />
      )}
      {presetKey === 'onboarding-agents' && (
        <OnboardingAgentsPreset
          disabled={disabled}
          pendingPrompts={pendingPrompts}
          onSendPrompt={onSendPrompt}
        />
      )}
      {presetKey === 'set-up-rooms' && (
        <SetUpRoomsPreset
          disabled={disabled}
          pendingPrompts={pendingPrompts}
          onSendPrompt={onSendPrompt}
        />
      )}
      {presetKey === 'pro-tips' && <ProTipsPreset agentName={resolvedAgentName} />}
    </div>
  );
}
