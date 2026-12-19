import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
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
import {
  ParticipantChip,
  type ParticipantMarks,
  PICKER_OPTION_CLASS,
  PickerFieldBox,
  usePickerOutsideClick,
} from './participant-picker';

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
 * Chip-field picker for attaching a skill to agents, reusing `ParticipantPicker`'s
 * field, chips, and outside-click behaviour with grouped old-controller and
 * greyed-out blocked rows rendered inline inside the dialog.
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
  const [lockedListHeight, setLockedListHeight] = useState<number | null>(null);
  const containerRef = useRef<HTMLDivElement>(null);
  const fieldRef = useRef<HTMLInputElement>(null);
  const listboxRef = useRef<HTMLDivElement>(null);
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
  const close = useCallback(() => setOpen(false), []);

  usePickerOutsideClick(containerRef, menuOpen, close);

  useEffect(() => {
    if (menuOpen) {
      activeOptionRef.current?.scrollIntoView?.({ block: 'nearest' });
    }
  }, [menuOpen, current]);

  // Lock the results box once to its initial full-list height (already capped
  // by max-h-60) while the dialog stays open, so typing or picking never
  // bounces the dialog.
  useLayoutEffect(() => {
    if (
      lockedListHeight !== null ||
      !menuOpen ||
      query !== '' ||
      pickedIds.length > 0 ||
      candidates.length === 0
    ) {
      return;
    }
    const el = listboxRef.current;
    if (!el) return;
    const measured = Math.round(el.getBoundingClientRect().height);
    if (measured > 0) {
      setLockedListHeight(measured);
    }
  }, [lockedListHeight, menuOpen, query, pickedIds.length, candidates.length]);

  const add = (id: string) => {
    if (busy || fieldDisabled || pickedIds.includes(id)) return;
    onChange([...pickedIds, id]);
    setQuery('');
    setActive(0);
    fieldRef.current?.focus();
  };

  const remove = (id: string) => {
    if (busy || fieldDisabled) return;
    onChange(pickedIds.filter((each) => each !== id));
    fieldRef.current?.focus();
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
        className={cn(PICKER_OPTION_CLASS, isCurrent && 'bg-[var(--sel-soft)]')}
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
        <PickerFieldBox
          fieldRef={fieldRef}
          inputId={inputId}
          ariaLabel="Add agents"
          placeholder={
            picked.length > 0 ? '' : loading ? 'Loading your agents…' : 'Search your agents…'
          }
          query={query}
          onQueryChange={(next) => {
            setQuery(next);
            setActive(0);
            setOpen(true);
          }}
          open={menuOpen}
          onFocus={() => {
            if (!fieldDisabled && !busy) setOpen(true);
          }}
          autoFocus={autoFocus}
          disabled={fieldDisabled}
          busy={busy}
          busyLabel="Attaching…"
          chips={picked.map((candidate) => (
            <ParticipantChip
              key={candidate.id}
              participant={{
                kind: 'agent',
                id: candidate.id,
                name: candidate.name,
                iconUrl: candidate.iconUrl,
                detail: '',
              }}
              serverId={serverId}
              onRemove={() => remove(candidate.id)}
              disabled={busy || fieldDisabled}
              marks={marks}
              title={
                candidate.oldController ? 'Needs an update before it can use skills' : undefined
              }
              badge={
                candidate.oldController ? (
                  <span
                    aria-label="needs an update"
                    className="-ml-0.5 size-1.5 shrink-0 rounded-full bg-amber-500"
                  />
                ) : undefined
              }
            />
          ))}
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
              if (!busy && pickedIds.length > 0) onChange(pickedIds.slice(0, -1));
            } else {
              setOpen(false);
            }
          }}
        />

        {/* Rendered inline so the list stays inside the dialog and scrolls within it. */}
        {menuOpen && (
          <div
            ref={listboxRef}
            id={`${inputId}-results`}
            role="listbox"
            aria-label="Your agents"
            onMouseDown={(event) => event.preventDefault()}
            style={lockedListHeight !== null ? { height: `${lockedListHeight}px` } : undefined}
            className={cn('mt-1 max-h-60 overflow-y-auto p-1 outline-hidden', MENU_SURFACE_CLASS)}
          >
            {grouped.pickable.length === 0 &&
            grouped.checking.length === 0 &&
            grouped.blocked.length === 0 ? (
              <p className="px-2.5 py-2 text-sm text-foreground-muted">
                {query.trim() === ''
                  ? 'All your agents are picked.'
                  : `None of your agents matches “${query.trim()}”.`}
              </p>
            ) : (
              <>
                {grouped.ready.map((candidate, index) => renderPickableRow(candidate, index))}

                {grouped.checking.map((candidate) => (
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
                      <span className="truncate text-xs text-foreground-muted">Checking…</span>
                    </span>
                  </div>
                ))}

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
                            <span
                              title={candidate.blockReason}
                              className="truncate text-xs text-foreground-muted"
                            >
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
