import { Loader2, X } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import { cn } from '../model/cn';
import { MENU_SURFACE_CLASS } from '../model/menu-surface';
import { pickerKey } from '../model/participant-search';
import {
  groupAttachCandidates,
  groupOldControllerNotice,
  type OldControllerNotice,
  type SkillAttachCandidate,
  skillAttachCandidateDetail,
  type SkillAttachVocabulary,
} from '../model/skill-attach-picker';
import type { ParticipantMarks } from './participant-picker';

/** One picked agent chip, tinted with its avatar's colour, with an amber dot if its controller needs an update. */
function PickedAgentChip({
  candidate,
  serverId,
  onRemove,
  disabled,
  marks,
}: {
  candidate: SkillAttachCandidate;
  serverId: string | null;
  onRemove: () => void;
  disabled: boolean;
  marks: ParticipantMarks;
}) {
  const accent = marks.useAgentAccent(
    { id: candidate.id, name: candidate.name, iconUrl: candidate.iconUrl },
    serverId
  );
  return (
    <span
      title={candidate.oldController ? 'Needs an update before it can use skills' : undefined}
      className={cn(
        'flex h-6 max-w-full items-center gap-1.5 rounded-full py-0.5 pr-0.5 pl-0.5 text-sm text-foreground',
        !accent && 'bg-[var(--fill-2)]'
      )}
      style={
        accent ? { backgroundColor: `color-mix(in srgb, ${accent} 20%, transparent)` } : undefined
      }
    >
      <marks.AgentAvatar
        agentId={candidate.id}
        name={candidate.name}
        iconUrl={candidate.iconUrl}
        serverId={serverId}
        size={18}
      />
      <span className="truncate">{candidate.name}</span>
      {candidate.oldController && (
        <span
          aria-label="needs an update"
          className="-ml-0.5 size-1.5 shrink-0 rounded-full bg-amber-500"
        />
      )}
      <button
        type="button"
        aria-label={`Remove ${candidate.name}`}
        disabled={disabled}
        onClick={(event) => {
          event.stopPropagation();
          onRemove();
        }}
        className="flex size-5 shrink-0 cursor-pointer items-center justify-center rounded-full text-foreground-muted hover:bg-[var(--sel-soft)] hover:text-foreground disabled:cursor-wait disabled:opacity-50"
      >
        <X className="size-3" />
      </button>
    </span>
  );
}

/** One grouped amber notice for picked agents whose controller needs an update. */
export function SkillAttachOldControllerNotice({ notice }: { notice: OldControllerNotice }) {
  return (
    <div
      role="status"
      className="rounded-lg border border-amber-300/80 bg-amber-50 px-3 py-2 text-xs leading-relaxed text-amber-900 dark:border-amber-700/60 dark:bg-amber-950/40 dark:text-amber-200"
    >
      <div className="flex items-baseline gap-2 font-medium">
        <span aria-hidden className="size-1.5 shrink-0 -translate-y-px rounded-full bg-amber-500" />
        <span>{notice.headline}</span>
      </div>
      {notice.kind === 'multiple' && (
        <ul className="mt-1.5 list-disc space-y-0.5 pl-4 font-normal">
          {notice.items.map((item) => (
            <li key={item.key}>
              <strong className="font-semibold">{item.names}</strong>: {item.text}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

export type SkillAttachPickerProps = {
  candidates: readonly SkillAttachCandidate[];
  pickedIds: readonly string[];
  onChange: (nextIds: string[]) => void;
  serverId: string | null;
  inputId: string;
  loading: boolean;
  disabled?: boolean;
  busy: boolean;
  autoFocus?: boolean;
  vocabulary: SkillAttachVocabulary;
  marks: ParticipantMarks;
};

/**
 * Chip-field picker for attaching a skill to agents, matching `ParticipantPicker`.
 * The dropdown renders inline inside the dialog so it never overflows the dialog's
 * bottom edge, scrolling within itself instead.
 */
export function SkillAttachPicker({
  candidates,
  pickedIds,
  onChange,
  serverId,
  inputId,
  loading,
  disabled = false,
  busy,
  autoFocus = false,
  vocabulary,
  marks,
}: SkillAttachPickerProps) {
  const [query, setQuery] = useState('');
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const containerRef = useRef<HTMLDivElement>(null);
  const fieldRef = useRef<HTMLInputElement>(null);
  const activeOptionRef = useRef<HTMLDivElement>(null);

  const byId = new Map(candidates.map((candidate) => [candidate.id, candidate]));
  const picked = pickedIds
    .map((id) => byId.get(id))
    .filter((candidate): candidate is SkillAttachCandidate => candidate !== undefined);

  const grouped = groupAttachCandidates(candidates, pickedIds, query);
  const current = Math.min(active, Math.max(grouped.pickable.length - 1, 0));
  const fieldDisabled = loading || disabled;
  const menuOpen = open && !fieldDisabled && !busy;
  const notice = groupOldControllerNotice(picked, vocabulary);

  useEffect(() => {
    if (!menuOpen) return;
    // Close on outside click (not mousedown/blur) so buttons below the inline
    // dropdown stay under the pointer and trigger on the first click.
    const handleOutsideClick = (event: MouseEvent) => {
      const container = containerRef.current;
      if (!container) return;
      // Clicking an option removes that row from the DOM before the click
      // reaches `document`; `composedPath()` still includes the picker.
      if (event.composedPath().includes(container)) return;
      if (event.target instanceof Node && container.contains(event.target)) return;
      setOpen(false);
    };
    document.addEventListener('click', handleOutsideClick);
    return () => document.removeEventListener('click', handleOutsideClick);
  }, [menuOpen]);

  useEffect(() => {
    if (menuOpen) {
      activeOptionRef.current?.scrollIntoView?.({ block: 'nearest' });
    }
  }, [menuOpen, current]);

  const add = (id: string) => {
    if (busy || fieldDisabled) return;
    if (pickedIds.includes(id)) return;
    onChange([...pickedIds, id]);
    setQuery('');
    setActive(0);
    fieldRef.current?.focus();
  };

  const remove = (id: string) => {
    if (busy || fieldDisabled) return;
    onChange(pickedIds.filter((each) => each !== id));
  };

  const renderPickableRow = (candidate: SkillAttachCandidate, index: number) => {
    const isCurrent = index === current;
    const detail = skillAttachCandidateDetail(candidate);
    return (
      <div
        key={candidate.id}
        ref={isCurrent ? activeOptionRef : undefined}
        role="option"
        aria-selected={isCurrent}
        aria-disabled={busy}
        onMouseDown={(event) => event.preventDefault()}
        onMouseEnter={() => setActive(index)}
        onClick={() => add(candidate.id)}
        className={cn(
          'flex cursor-pointer items-center gap-2.5 rounded-md px-2.5 py-1.5 text-sm aria-disabled:cursor-wait aria-disabled:opacity-50',
          isCurrent && 'bg-[var(--sel-soft)]'
        )}
      >
        <marks.AgentAvatar
          agentId={candidate.id}
          name={candidate.name}
          iconUrl={candidate.iconUrl}
          serverId={serverId}
          size={22}
        />
        <span className="flex min-w-0 flex-1 flex-col">
          <span className="truncate text-foreground">{candidate.name}</span>
          {detail !== '' && (
            <span className="truncate text-xs text-foreground-muted">{detail}</span>
          )}
        </span>
      </div>
    );
  };

  return (
    <div ref={containerRef} className="flex flex-col gap-2.5">
      <div className="flex items-baseline justify-between gap-2">
        <label htmlFor={inputId} className="text-xs font-medium text-foreground">
          Agents
        </label>
        {picked.length > 0 && (
          <span className="text-xs text-foreground-muted">{picked.length} selected</span>
        )}
      </div>

      <div>
        <div
          className={cn(
            'focus-within:ring-primary/30 dark:bg-input/30 flex min-h-8 w-full flex-wrap items-center gap-1 rounded-md border border-border bg-transparent px-1 py-0.5 transition-[color,box-shadow]',
            !fieldDisabled &&
              'cursor-text focus-within:border-border-primary focus-within:ring-2 hover:border-border-1',
            fieldDisabled && 'cursor-default opacity-55'
          )}
          onClick={() => {
            if (!fieldDisabled) fieldRef.current?.focus();
          }}
        >
          {picked.map((candidate) => (
            <PickedAgentChip
              key={candidate.id}
              candidate={candidate}
              serverId={serverId}
              onRemove={() => remove(candidate.id)}
              disabled={busy || fieldDisabled}
              marks={marks}
            />
          ))}
          <input
            ref={fieldRef}
            id={inputId}
            autoFocus={autoFocus && !fieldDisabled}
            role="combobox"
            aria-expanded={menuOpen}
            aria-controls={`${inputId}-results`}
            aria-label="Add agents"
            placeholder={
              picked.length > 0 ? '' : loading ? 'Loading your agents…' : 'Search your agents…'
            }
            className="h-6 min-w-32 flex-1 bg-transparent px-1.5 text-sm outline-none placeholder:text-foreground-passive disabled:cursor-default aria-disabled:opacity-50"
            disabled={fieldDisabled}
            readOnly={busy}
            aria-disabled={busy || fieldDisabled}
            value={query}
            onChange={(event) => {
              setQuery(event.target.value);
              setActive(0);
              setOpen(true);
            }}
            onFocus={() => {
              if (!fieldDisabled && !busy) setOpen(true);
            }}
            onKeyDown={(event) => {
              if (event.nativeEvent.isComposing || event.keyCode === 229) return;
              if (event.key === 'Tab') {
                setOpen(false);
                return;
              }
              if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) return;
              const action = pickerKey(event.key, {
                query,
                open: menuOpen,
                active: current,
                results: grouped.pickable.length,
                picked: picked.length,
              });
              if (!action) return;
              event.preventDefault();
              event.stopPropagation();
              if (action.type === 'move') {
                setOpen(true);
                setActive(action.active);
              } else if (action.type === 'add') {
                const target = grouped.pickable[current];
                if (target) add(target.id);
              } else if (action.type === 'removeLast') {
                if (!busy && pickedIds.length > 0) {
                  onChange(pickedIds.slice(0, -1));
                }
              } else {
                setOpen(false);
              }
            }}
          />
          {busy && (
            <span
              role="status"
              className="flex items-center gap-1 px-1.5 text-xs text-foreground-muted"
            >
              <Loader2 className="size-3 animate-spin" />
              Attaching…
            </span>
          )}
        </div>

        {/* Rendered inline so the list stays inside the dialog and scrolls within it. */}
        {menuOpen && (
          <div
            id={`${inputId}-results`}
            role="listbox"
            aria-label="Your agents"
            onMouseDown={(event) => event.preventDefault()}
            className={cn('mt-1 max-h-60 overflow-y-auto p-1 outline-hidden', MENU_SURFACE_CLASS)}
          >
            {grouped.pickable.length === 0 && grouped.blocked.length === 0 ? (
              <p className="px-2.5 py-2 text-sm text-foreground-muted">
                {query.trim() === ''
                  ? 'All your agents are picked.'
                  : `None of your agents matches “${query.trim()}”.`}
              </p>
            ) : (
              <>
                {grouped.ready.map((candidate, index) => renderPickableRow(candidate, index))}

                {grouped.waiting.length > 0 && (
                  <>
                    <div
                      role="presentation"
                      className="flex items-center gap-1.5 px-2.5 pt-2 pb-1 text-[11.5px] text-foreground-muted"
                    >
                      <span aria-hidden className="size-1.5 shrink-0 rounded-full bg-amber-500" />
                      <span>Needs an update before it can use skills · you can still attach</span>
                    </div>
                    {grouped.waiting.map((candidate, index) =>
                      renderPickableRow(candidate, grouped.ready.length + index)
                    )}
                  </>
                )}

                {grouped.blocked.length > 0 && (
                  <>
                    <div
                      role="presentation"
                      className="px-2.5 pt-2 pb-1 text-[11.5px] text-foreground-muted"
                    >
                      Can&apos;t attach
                    </div>
                    {grouped.blocked.map((candidate) => (
                      <div
                        key={candidate.id}
                        role="option"
                        aria-selected={false}
                        aria-disabled="true"
                        onMouseDown={(event) => event.preventDefault()}
                        className="flex cursor-default items-center gap-2.5 rounded-md px-2.5 py-1.5 text-sm opacity-55"
                      >
                        <marks.AgentAvatar
                          agentId={candidate.id}
                          name={candidate.name}
                          iconUrl={candidate.iconUrl}
                          serverId={serverId}
                          size={22}
                        />
                        <span className="flex min-w-0 flex-1 flex-col">
                          <span className="truncate text-foreground">{candidate.name}</span>
                          {candidate.blockReason !== null && (
                            <span className="truncate text-xs text-foreground-muted">
                              {candidate.blockReason}
                            </span>
                          )}
                        </span>
                      </div>
                    ))}
                  </>
                )}
              </>
            )}
          </div>
        )}
      </div>

      {notice !== null && <SkillAttachOldControllerNotice notice={notice} />}
    </div>
  );
}
