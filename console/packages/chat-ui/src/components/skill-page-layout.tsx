import { ChevronLeft, MoreHorizontal, Plus, X } from 'lucide-react';
import { type ReactNode, type RefObject, useState } from 'react';
import { cn } from '../model/cn';
import { SHARED_UI_CLASS } from '../model/scope';
import { groupOldControllerNotice, type SkillAttachVocabulary } from '../model/skill-attach-picker';
import {
  agentsJumpLinkText,
  attachedJumpLinkText,
  type SkillPanelAgent,
  skillPanelAgentDetail,
} from '../model/skill-page';
import { Button } from '../primitives/button';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '../primitives/dropdown-menu';
import { SegmentedControl } from '../primitives/segmented-control';
import type { ParticipantMarks } from './participant-picker';
import { SkillAttachOldControllerNotice } from './skill-attach-picker';

export type SkillMenuAction = {
  id: string;
  label: string;
  icon?: ReactNode;
  destructive?: boolean;
  disabled?: boolean;
  separatorBefore?: boolean;
  onSelect: () => void;
};

/**
 * Full-width skill page header shared by Console and the web dashboard:
 * back link, larger title + slug + badges, meta line with the stacked-only
 * jump link to the agents panel, and right-hand actions + overflow menu.
 */
export function SkillPageHeader({
  backLabel = 'Skills',
  onBack,
  title,
  slug,
  badges,
  meta,
  attachedCount,
  attachedRooms,
  onJumpToAgents,
  actions,
  menuActions = [],
}: {
  backLabel?: string;
  onBack: () => void;
  title: string;
  slug: string;
  badges?: ReactNode;
  meta: ReactNode;
  /** Number of the viewer's agents that have the skill, for the stacked jump link. */
  attachedCount: number;
  /** Rooms it is on, where the server has skills on rooms: the link then counts both. */
  attachedRooms?: number;
  onJumpToAgents: () => void;
  /** Primary right-hand controls (e.g. Private/Shared toggle, or Duplicate button). */
  actions?: ReactNode;
  /** Secondary actions tucked into the ⋯ overflow menu. */
  menuActions?: readonly SkillMenuAction[];
}) {
  return (
    <header className={cn(SHARED_UI_CLASS, 'mb-5 border-b border-border pb-4')}>
      <button
        type="button"
        onClick={onBack}
        className="mb-2 inline-flex cursor-pointer items-center gap-0.5 text-[13px] text-foreground-muted transition-colors hover:text-foreground"
      >
        <ChevronLeft className="size-4" />
        {backLabel}
      </button>

      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2.5">
            <h1 className="m-0 text-2xl font-semibold tracking-tight text-foreground">{title}</h1>
            <span className="rounded-md border border-border bg-[var(--fill)] px-1.5 py-0.5 font-mono text-xs text-foreground-muted">
              {slug}
            </span>
            {badges}
          </div>
          <div className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-[13px] text-foreground-muted">
            {meta}
            <button
              type="button"
              onClick={onJumpToAgents}
              className="inline cursor-pointer text-[13px] text-foreground underline underline-offset-2 @[860px]:hidden"
            >
              {attachedRooms === undefined
                ? agentsJumpLinkText(attachedCount)
                : attachedJumpLinkText(attachedCount, attachedRooms)}
            </button>
          </div>
        </div>

        {(actions || menuActions.length > 0) && (
          <div className="flex shrink-0 flex-wrap items-center justify-end gap-2">
            {actions}
            {menuActions.length > 0 && (
              <DropdownMenu>
                <DropdownMenuTrigger
                  render={
                    <Button
                      type="button"
                      variant="outline"
                      size="icon-sm"
                      aria-label="More actions"
                    >
                      <MoreHorizontal className="size-4" />
                    </Button>
                  }
                />
                <DropdownMenuContent align="end" className="min-w-48">
                  {menuActions.map((item) => (
                    <div key={item.id}>
                      {item.separatorBefore && <DropdownMenuSeparator />}
                      <DropdownMenuItem
                        variant={item.destructive ? 'destructive' : 'default'}
                        disabled={item.disabled}
                        onClick={item.onSelect}
                      >
                        {item.icon}
                        {item.label}
                      </DropdownMenuItem>
                    </div>
                  ))}
                </DropdownMenuContent>
              </DropdownMenu>
            )}
          </div>
        )}
      </div>
    </header>
  );
}

/**
 * Sticky right-hand "Agents with this skill" panel (320px wide on wide
 * layouts, stacked below details under 860px container width).
 */
export function SkillAgentsPanel({
  panelRef,
  heading = 'Agents with this skill',
  agents,
  canAttach,
  onOpenAttach,
  onRemoveAgent,
  renderAgentName,
  removingAgentId,
  removeError,
  detailsError,
  emptyText,
  othersFooter,
  serverId,
  vocabulary,
  marks,
  roomsTab,
}: {
  panelRef?: RefObject<HTMLElement | null>;
  heading?: string;
  agents: readonly SkillPanelAgent[];
  canAttach: boolean;
  onOpenAttach: () => void;
  onRemoveAgent?: (agent: SkillPanelAgent) => void;
  /** Optional custom renderer for the agent name (e.g. a link to the agent's page). */
  renderAgentName?: (agent: SkillPanelAgent) => ReactNode;
  removingAgentId?: string | null;
  removeError?: string | null;
  /** Shown when managed-agent device/provider details couldn't be loaded. */
  detailsError?: string | null;
  emptyText: string;
  /** Optional footer line for own shared skills ("Other people's agents: …"). */
  othersFooter?: ReactNode;
  serverId: string | null;
  vocabulary: SkillAttachVocabulary;
  marks: ParticipantMarks;
  /** The rooms it is on, where the server has skills on rooms: the panel is
   * then "Attached to", with an Agents | Rooms toggle. `action` is the
   * Rooms tab's header button, or null. */
  roomsTab?: { count: number; content: ReactNode; action: ReactNode | null };
}) {
  const notice = groupOldControllerNotice(agents, vocabulary, 'attached');
  const [tab, setTab] = useState<'agents' | 'rooms'>('agents');
  const showingRooms = roomsTab !== undefined && tab === 'rooms';
  const title = roomsTab !== undefined ? 'Attached to' : heading;

  return (
    <aside
      ref={panelRef}
      id="skill-agents-panel"
      aria-label={title}
      className={cn(
        SHARED_UI_CLASS,
        'static mb-6 rounded-xl border border-border bg-background p-3.5 @[860px]:sticky @[860px]:top-4'
      )}
    >
      <div className="mb-2.5 flex items-center justify-between gap-2">
        <h2 className="m-0 text-sm font-semibold text-foreground">
          {title}
          {roomsTab === undefined && agents.length > 0 && (
            <span className="ml-1.5 font-normal text-foreground-muted">{agents.length}</span>
          )}
        </h2>
        {showingRooms
          ? roomsTab.action
          : canAttach &&
            agents.length > 0 && (
              <Button type="button" variant="outline" size="sm" onClick={onOpenAttach}>
                <Plus className="size-3.5" />
                Attach
              </Button>
            )}
      </div>

      {roomsTab !== undefined && (
        <SegmentedControl
          ariaLabel="Attached to"
          className="mb-2.5 grid w-full grid-cols-2"
          value={tab}
          onChange={setTab}
          options={[
            { value: 'agents', label: `Agents (${agents.length})` },
            { value: 'rooms', label: `Rooms (${roomsTab.count})` },
          ]}
        />
      )}

      {showingRooms ? (
        roomsTab.content
      ) : (
        <>
          {removeError && (
            <p role="alert" className="mb-2 text-xs text-destructive">
              {removeError}
            </p>
          )}

          {agents.length === 0 ? (
            <div className="flex flex-col items-center gap-2.5 rounded-lg border border-dashed border-border px-3.5 py-4 text-center text-[13px] text-foreground-muted">
              <p className="m-0">{emptyText}</p>
              {canAttach && (
                <Button type="button" size="sm" onClick={onOpenAttach}>
                  <Plus className="size-3.5" />
                  Attach to agents…
                </Button>
              )}
            </div>
          ) : (
            <ul className="m-0 flex max-h-72 list-none flex-col gap-0.5 overflow-y-auto p-0">
              {agents.map((agent) => {
                const detail = skillPanelAgentDetail(agent);
                return (
                  <li
                    key={agent.id}
                    className="group flex items-center gap-2.5 rounded-lg px-1.5 py-1.5 transition-colors hover:bg-[var(--sel-soft)]"
                  >
                    <span className="relative inline-flex shrink-0">
                      <marks.AgentAvatar
                        agentId={agent.id}
                        name={agent.name}
                        iconUrl={agent.iconUrl}
                        serverId={serverId}
                        size={28}
                      />
                      {agent.oldController && (
                        <span
                          title="Needs an update before it can use skills"
                          aria-label="needs an update"
                          className="absolute -right-0.5 -bottom-0.5 size-2.5 rounded-full border-2 border-background bg-amber-500"
                        />
                      )}
                    </span>
                    <span className="flex min-w-0 flex-1 flex-col">
                      {renderAgentName ? (
                        renderAgentName(agent)
                      ) : (
                        <span className="truncate text-[13.5px] text-foreground">{agent.name}</span>
                      )}
                      {detail !== '' && (
                        <span className="truncate text-xs text-foreground-muted">{detail}</span>
                      )}
                    </span>
                    {onRemoveAgent && (
                      <button
                        type="button"
                        aria-label={`Remove from ${agent.name}`}
                        title={`Remove from ${agent.name}`}
                        disabled={removingAgentId !== null && removingAgentId !== undefined}
                        onClick={() => onRemoveAgent(agent)}
                        className="flex size-6 shrink-0 cursor-pointer items-center justify-center rounded-md text-foreground-muted opacity-60 transition-opacity group-hover:opacity-100 hover:bg-[var(--fill)] hover:text-foreground disabled:cursor-wait disabled:opacity-40"
                      >
                        <X className="size-3.5" />
                      </button>
                    )}
                  </li>
                );
              })}
            </ul>
          )}

          {detailsError && agents.length > 0 && (
            <p role="alert" className="mt-2 text-xs text-destructive">
              {detailsError}
            </p>
          )}

          {notice !== null && (
            <div className="mt-2.5">
              <SkillAttachOldControllerNotice notice={notice} />
            </div>
          )}

          {othersFooter && (
            <div className="mt-3 border-t border-border pt-2.5 text-xs text-foreground-muted">
              {othersFooter}
            </div>
          )}
        </>
      )}
    </aside>
  );
}

/**
 * Sticky Save bar at the bottom of the skill details column. Appears only when
 * there are unsaved changes (or a save is in flight / failed), stays in normal
 * flow after the last field so scrolling to the end never leaves the last field
 * covered, and shows a quiet "All changes saved" line right after saving.
 */
export function SkillSaveBar({
  dirty,
  saving,
  saved,
  canSave,
  disabledReason,
  error,
  onDiscard,
  submitLabel = 'Save changes',
}: {
  dirty: boolean;
  saving: boolean;
  saved: boolean;
  canSave: boolean;
  /** Shown in place of the default subtitle when validation disables Save. */
  disabledReason?: string | null;
  error?: string | null;
  onDiscard: () => void;
  submitLabel?: string;
}) {
  const showBar = dirty || saving || Boolean(error);
  if (!showBar) {
    if (!saved) return null;
    return (
      <div
        role="status"
        className={cn(SHARED_UI_CLASS, 'flex justify-end py-2 text-xs text-foreground-muted')}
      >
        All changes saved
      </div>
    );
  }

  return (
    <div
      role={error ? 'alert' : 'status'}
      className={cn(
        SHARED_UI_CLASS,
        'sticky bottom-3 z-10 mt-4 mb-6 flex flex-wrap items-center gap-2.5 rounded-xl border bg-background py-2.5 pr-3 pl-4 shadow-lg',
        error ? 'border-destructive/40' : 'border-border'
      )}
    >
      <span
        aria-hidden
        className={cn('size-2 shrink-0 rounded-full', error ? 'bg-destructive' : 'bg-amber-500')}
      />
      <div className="min-w-0 flex-1 text-sm leading-snug">
        {error ? (
          <span className="font-medium text-destructive">{error}</span>
        ) : (
          <>
            <span className="font-medium text-foreground">
              {saving ? 'Saving changes…' : 'Unsaved changes'}
            </span>
            {!saving && !canSave && disabledReason ? (
              <span className="block text-xs text-destructive">{disabledReason}</span>
            ) : (
              <span className="block text-xs text-foreground-muted">
                Agents keep the saved version until you save.
              </span>
            )}
          </>
        )}
      </div>
      <div className="flex shrink-0 items-center gap-2">
        <Button type="button" variant="ghost" size="sm" disabled={saving} onClick={onDiscard}>
          Discard
        </Button>
        <Button type="submit" size="sm" disabled={saving || !canSave}>
          {saving ? 'Saving…' : submitLabel}
        </Button>
      </div>
    </div>
  );
}

/**
 * Container-query two-column shell shared by both apps' skill detail pages:
 * header spans full width, details sit left, and the 320px agents panel sits
 * right (stacking under details below 860px container width).
 */
export function SkillPageShell({
  header,
  details,
  panel,
  className,
}: {
  header: ReactNode;
  details: ReactNode;
  panel: ReactNode;
  className?: string;
}) {
  return (
    <div className={cn('@container w-full max-w-[1280px]', className)}>
      {header}
      <div className="grid grid-cols-1 items-start gap-6 @[860px]:grid-cols-[minmax(0,1fr)_320px]">
        <div className="min-w-0">{details}</div>
        {panel}
      </div>
    </div>
  );
}
