import { expectedBuddyName } from '@switch-console/chat-ui/model/buddy';
import { BUDDY_PRESET_CHATS } from '@switch-console/chat-ui/model/buddy-welcome-message';
import { BUDDY_ICON_URL } from '@switch-console/chat-ui/model/switch-buddy';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { SidebarMenuRow } from '@switch-console/chat-ui/primitives/sidebar';
import { ChevronDown, Cloud, Laptop, MessageSquare } from 'lucide-react';
import { observer } from 'mobx-react-lite';
import { type ReactNode, useEffect } from 'react';
import type { GuardResult, ViewDefinition } from '@renderer/app/view-registry';
import { AgentProfile } from '@renderer/features/managed-agents/agent-profile';
import { agentSections } from '@renderer/features/managed-agents/agent-sections';
import { useManagedAgents } from '@renderer/features/managed-agents/use-managed-agents';
import { homeRedirect } from '@renderer/features/switch-servers/home-target';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { Titlebar } from '@renderer/lib/components/titlebar/Titlebar';
import { useFeatureFlags } from '@renderer/lib/hooks/useFeatureFlags';
import { useParams } from '@renderer/lib/layout/navigation-provider';
import { showModal } from '@renderer/lib/modal/modal-provider';
import { findBuddy, firstNameOf } from './buddy-identity';
import { buddyPerson } from './buddy-person';
import { reportBuddyStep } from './buddy-telemetry';
import { BuddyWelcome } from './buddy-welcome';
import { cloudBoxNames } from './cloud-buddy-start';
import { BUDDY_CHAT_NAME, openBuddyChat } from './open-buddy';
import { useBuddyStartHere } from './use-buddy-start-here';

type SwitchBuddyParams = { serverId: string };

/** The agent page's title bar, as it will be with the Welcome chat open. */
function SwitchBuddyTitlebar() {
  return (
    <Titlebar
      className="pr-0"
      leftClassName="w-[300px] shrink-0 self-stretch border-r border-border [-webkit-app-region:drag]"
      rightClassName="min-w-0 flex-1 justify-between gap-3 self-stretch border-b border-border pr-[7px] pl-4 [-webkit-app-region:drag]"
      rightSlot={<span className="truncate text-sm font-medium">{BUDDY_CHAT_NAME}</span>}
    />
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section aria-label={title} className="flex flex-col gap-[2px] pb-3">
      <p className="flex items-center gap-1 pb-1 text-xs font-medium text-foreground-muted">
        <ChevronDown className="size-3.5" />
        {title}
      </p>
      {children}
    </section>
  );
}

/**
 * switch-buddy before it exists, drawn as its agent page will be: its one
 * chat, Welcome, open beside the list, with its first message, and in place of
 * the message box a way to connect the AI provider it needs — Switch creates
 * no agent until one is ready — or, with one already signed in on this
 * computer, to start it with that one in one click. Once the person has a
 * buddy this opens its real page, on the same Welcome chat, which then works
 * as any chat does.
 */
const SwitchBuddyPanel = observer(function SwitchBuddyPanel() {
  const { params } = useParams('switchBuddy');
  const { serverId } = params;
  const managed = useManagedAgents(serverId);
  const buddy = findBuddy(managed.data);
  const workspaceId = workspacesStore.idOnServerInScope(serverId);
  const person = buddyPerson(serverId);
  const flags = useFeatureFlags(serverId);
  const serviceConnections = flags.service_connections;
  const start = useBuddyStartHere(serverId, managed.isSuccess && buddy === null);
  // Where a cloud box is offered too, the setup dialog asks where buddy runs
  // rather than starting it here in one click.
  const cloudName = flags.hosted_agents ? cloudBoxNames(flags.switch_cloud).label : null;
  const startWith = start.kind === 'ready' && cloudName === null ? start.provider : null;

  useEffect(() => {
    if (buddy) void openBuddyChat(serverId, buddy, 'in-place');
  }, [buddy, serverId]);

  const connect = () => {
    if (workspaceId === null) return;
    reportBuddyStep('setup_opened', null, serverId);
    showModal('buddySetupModal', {
      serverId,
      workspaceId,
      startWith: startWith?.id ?? null,
      onSuccess: (agent) => void openBuddyChat(serverId, agent, 'in-place'),
    });
  };

  return (
    <div className="flex h-full min-h-0">
      <div className="flex w-[300px] shrink-0 flex-col overflow-y-auto border-r border-border p-2">
        <AgentProfile
          agentId={null}
          name={expectedBuddyName(person)}
          iconUrl={BUDDY_ICON_URL}
          serverId={serverId}
          machine={
            cloudName === null
              ? {
                  icon: Laptop,
                  text: 'This computer',
                  status: null,
                  title: 'switch-buddy runs on this computer.',
                }
              : {
                  icon: Cloud,
                  text: `This computer or ${cloudName}`,
                  status: null,
                  title: 'You pick where switch-buddy runs as you set it up.',
                }
          }
          sections={agentSections(serviceConnections, undefined, null)}
          selected={null}
          onSelect={null}
          onOpenMachine={null}
        />
        <Section title="Direct chats">
          <SidebarMenuRow isActive onClick={() => {}}>
            <span className="flex size-6 shrink-0 items-center justify-center">
              <MessageSquare className="size-4 text-foreground-muted" />
            </span>
            <span className="min-w-0 flex-1 truncate">{BUDDY_CHAT_NAME}</span>
          </SidebarMenuRow>
          {BUDDY_PRESET_CHATS.map((preset) => (
            <SidebarMenuRow key={preset.key} isActive={false} onClick={() => {}}>
              <span className="flex size-6 shrink-0 items-center justify-center">
                <MessageSquare className="size-4 text-foreground-muted" />
              </span>
              <span className="min-w-0 flex-1 truncate">{preset.name}</span>
            </SidebarMenuRow>
          ))}
        </Section>
        <Section title="Rooms">
          <p className="px-2 py-1 text-xs text-foreground-muted">Not in any room yet.</p>
        </Section>
      </div>
      <div className="flex min-w-0 flex-1 flex-col bg-background text-foreground">
        <div className="min-h-0 flex-1 overflow-auto">
          <div className="mx-auto w-full max-w-[860px] px-5 py-6">
            <BuddyWelcome
              firstName={firstNameOf(person.name)}
              agentName={expectedBuddyName(person)}
            />
          </div>
        </div>
        {/* In place of the message box, and plainly not one: the welcome
            above asks a question the person cannot answer until the buddy
            has an AI provider, so this says why and is the one thing to do. */}
        <div className="mx-auto w-full max-w-[860px] px-5 pb-5">
          <div
            data-testid="buddy-needs-provider"
            className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-border bg-background px-4 py-3 shadow-sm"
          >
            <p className="min-w-0 flex-1 text-sm text-foreground-muted">
              {startWith
                ? `${startWith.name} is signed in on this computer. Start ${expectedBuddyName(person)} with it and carry on here.`
                : cloudName !== null
                  ? `${expectedBuddyName(person)} needs an AI provider before it can reply. Set it up on this computer or on ${cloudName}, and carry on here.`
                  : `${expectedBuddyName(person)} needs an AI provider before it can reply. Connect one and carry on here.`}
            </p>
            <Button onClick={connect} disabled={workspaceId === null}>
              {startWith
                ? `Start switch-buddy with ${startWith.name}`
                : cloudName !== null
                  ? 'Set up switch-buddy'
                  : 'Connect an AI provider'}
            </Button>
          </div>
          {workspaceId === null && (
            <p className="mt-2 text-xs text-foreground-muted">
              Open a workspace on this server first.
            </p>
          )}
        </div>
      </div>
    </div>
  );
});

export const switchBuddyView = {
  WrapView: ({ children }: SwitchBuddyParams & { children: React.ReactNode }) => <>{children}</>,
  TitlebarSlot: SwitchBuddyTitlebar,
  MainPanel: SwitchBuddyPanel,
  canActivate: (params: unknown): GuardResult => {
    const value = (params ?? {}) as Partial<Record<keyof SwitchBuddyParams, unknown>>;
    if (typeof value.serverId !== 'string') return { ...homeRedirect(), discardParams: true };
    return { ok: true };
  },
} satisfies ViewDefinition<SwitchBuddyParams>;
