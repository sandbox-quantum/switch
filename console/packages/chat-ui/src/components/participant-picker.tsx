import { Popover as PopoverPrimitive } from '@base-ui/react/popover';
import { Loader2, X } from 'lucide-react';
import {
  type ComponentType,
  type KeyboardEvent,
  type ReactNode,
  type RefObject,
  useEffect,
  useRef,
  useState,
} from 'react';
import { agentInitials } from '../model/agent-avatar';
import { cn } from '../model/cn';
import { MENU_SURFACE_CLASS } from '../model/menu-surface';
import { type Participant, pickerKey, searchParticipants } from '../model/participant-search';
import { personColour } from '../model/person-colour';
import { SHARED_UI_CLASS } from '../model/scope';

/** How the app draws an agent: its avatar, and the colour its chip is tinted with (null for none). */
export type ParticipantMarks = {
  AgentAvatar: ComponentType<{
    agentId: string;
    name: string;
    iconUrl: string | null;
    serverId: string | null;
    size: number;
  }>;
  useAgentAccent: (
    agent: { id: string; name: string; iconUrl: string | null } | null,
    serverId: string | null
  ) => string | null;
};

/** What a person's colour is seeded by: their Switch user when known. */
function personSeed(participant: Participant): string {
  return participant.kind === 'person'
    ? (participant.userIds?.[0] ?? participant.id)
    : participant.id;
}

/** A person's initials disc in their colour, as the chat timeline draws people. */
function Initials({ name, seed, size }: { name: string; seed: string; size: number }) {
  return (
    <span
      aria-hidden
      style={{
        width: size,
        height: size,
        fontSize: Math.round(size * 0.5),
        ...personColour(seed),
      }}
      className="flex shrink-0 items-center justify-center rounded-full leading-none font-medium"
    >
      {agentInitials(name)}
    </span>
  );
}

function Mark({
  participant,
  serverId,
  size,
  marks,
}: {
  participant: Participant;
  serverId: string | null;
  size: number;
  marks: ParticipantMarks;
}) {
  return participant.kind === 'agent' ? (
    <marks.AgentAvatar
      agentId={participant.id}
      name={participant.name}
      iconUrl={participant.iconUrl}
      serverId={serverId}
      size={size}
    />
  ) : (
    <Initials name={participant.name} seed={personSeed(participant)} size={size} />
  );
}

/**
 * Someone who is in the room whatever is picked, shown first among the chips
 * and not removable: the person creating a private channel, who is put in it.
 * `detail` says how (their account there); `warning` says why they cannot be.
 */
export type FixedParticipant = {
  participant: Participant;
  detail: string;
  warning: boolean;
};

/** Close a picker's dropdown on clicks outside `containerRef` (and optional `popupRef`), using `composedPath` so removed option rows still count as inside. */
export function usePickerOutsideClick(
  containerRef: RefObject<HTMLElement | null>,
  open: boolean,
  onClose: () => void,
  popupRef?: RefObject<HTMLElement | null>
) {
  useEffect(() => {
    if (!open) return;
    const handleOutsideClick = (event: MouseEvent) => {
      const path = event.composedPath();
      const container = containerRef.current;
      const popup = popupRef?.current;
      if ((container && path.includes(container)) || (popup && path.includes(popup))) return;
      onClose();
    };
    document.addEventListener('click', handleOutsideClick);
    return () => document.removeEventListener('click', handleOutsideClick);
  }, [containerRef, popupRef, open, onClose]);
}

/** Shared row styling for a pickable option in a participant/agent picker listbox. */
export const PICKER_OPTION_CLASS =
  'flex cursor-pointer items-center gap-2.5 rounded-md px-2.5 py-1.5 text-sm aria-disabled:cursor-wait aria-disabled:opacity-50';

/** A picked participant: an agent tinted with its avatar's colour, a person in grey. */
export function ParticipantChip({
  participant,
  serverId,
  onRemove,
  disabled,
  marks,
  badge,
  title,
}: {
  participant: Participant;
  serverId: string | null;
  onRemove: () => void;
  disabled: boolean;
  marks: ParticipantMarks;
  /** Optional trailing indicator inside the chip before the remove button (e.g. an amber dot). */
  badge?: ReactNode;
  title?: string;
}) {
  const accent = marks.useAgentAccent(participant.kind === 'agent' ? participant : null, serverId);
  return (
    <span
      title={title}
      className={cn(
        'flex h-6 max-w-full items-center gap-1.5 rounded-full py-0.5 pr-0.5 pl-0.5 text-sm text-foreground',
        !accent && 'bg-[var(--fill-2)]'
      )}
      style={
        accent ? { backgroundColor: `color-mix(in srgb, ${accent} 20%, transparent)` } : undefined
      }
    >
      <Mark participant={participant} serverId={serverId} size={18} marks={marks} />
      <span className="truncate">{participant.name}</span>
      {badge}
      <button
        type="button"
        aria-label={`Remove ${participant.name}`}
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

/** Shared chip-and-search input box used by `ParticipantPicker` and `SkillAttachPicker`. */
export function PickerFieldBox({
  boxRef,
  fieldRef,
  inputId,
  ariaLabel,
  placeholder,
  query,
  onQueryChange,
  open,
  onFocus,
  onKeyDown,
  autoFocus,
  disabled = false,
  busy,
  busyLabel,
  chips,
}: {
  boxRef?: RefObject<HTMLDivElement | null>;
  fieldRef: RefObject<HTMLInputElement | null>;
  inputId: string;
  ariaLabel: string;
  placeholder: string;
  query: string;
  onQueryChange: (next: string) => void;
  open: boolean;
  onFocus: () => void;
  onKeyDown: (event: KeyboardEvent<HTMLInputElement>) => void;
  autoFocus: boolean;
  disabled?: boolean;
  busy: boolean;
  busyLabel: string;
  chips: ReactNode;
}) {
  // React's `autoFocus` only runs on initial mount; focus once `disabled` clears (e.g. after loading).
  const autoFocusedRef = useRef(false);
  useEffect(() => {
    if (autoFocus && !disabled && !autoFocusedRef.current) {
      autoFocusedRef.current = true;
      fieldRef.current?.focus();
    }
  }, [autoFocus, disabled, fieldRef]);

  return (
    <div
      ref={boxRef}
      // The standard input's border, radius and focus ring, around chips that wrap.
      className={cn(
        'focus-within:ring-primary/30 dark:bg-input/30 flex min-h-8 w-full flex-wrap items-center gap-1 rounded-md border border-border bg-transparent px-1 py-0.5 transition-[color,box-shadow]',
        !disabled &&
          'cursor-text focus-within:border-border-primary focus-within:ring-2 hover:border-border-1',
        disabled && 'cursor-default opacity-55'
      )}
      onClick={() => {
        if (!disabled) fieldRef.current?.focus();
      }}
    >
      {chips}
      <input
        ref={fieldRef}
        id={inputId}
        autoFocus={autoFocus && !disabled}
        role="combobox"
        aria-expanded={open}
        aria-controls={`${inputId}-results`}
        aria-label={ariaLabel}
        placeholder={placeholder}
        className="h-6 min-w-32 flex-1 bg-transparent px-1.5 text-sm outline-none placeholder:text-foreground-passive disabled:cursor-default aria-disabled:opacity-50"
        disabled={disabled}
        // Read-only rather than disabled while busy, so focus stays for the next pick.
        readOnly={busy}
        aria-disabled={busy || disabled}
        value={query}
        onChange={(event) => onQueryChange(event.target.value)}
        onFocus={onFocus}
        onKeyDown={onKeyDown}
      />
      {busy && (
        <span
          role="status"
          className="flex items-center gap-1 px-1.5 text-xs text-foreground-muted"
        >
          <Loader2 className="size-3 animate-spin" />
          {busyLabel}
        </span>
      )}
    </div>
  );
}

/** A {@link FixedParticipant}: no remove button, and its detail beside the name. */
function FixedChip({ fixed }: { fixed: FixedParticipant }) {
  return (
    <span
      title={fixed.detail}
      className={cn(
        'flex h-6 max-w-full items-center gap-1.5 rounded-full py-0.5 pr-2 pl-0.5 text-sm text-foreground',
        fixed.warning ? 'bg-destructive/15' : 'bg-[var(--fill-2)]'
      )}
    >
      <Initials name={fixed.participant.name} seed={personSeed(fixed.participant)} size={18} />
      {/* On one baseline: centred separately, the smaller detail sits higher than the name. */}
      <span className="flex min-w-0 items-baseline gap-1.5">
        <span className="truncate">{fixed.participant.name}</span>
        <span
          className={cn(
            'truncate text-xs',
            fixed.warning ? 'text-destructive' : 'text-foreground-muted'
          )}
        >
          {fixed.detail}
        </span>
      </span>
    </span>
  );
}

/**
 * One field that finds agents and people together and keeps the picked ones
 * as chips inside it. Up and down move through the results, Enter adds,
 * Backspace on an empty field takes the last chip back, Escape closes the list.
 */
export function ParticipantPicker({
  candidates,
  picked,
  onChange,
  serverId,
  loading,
  inputId,
  autoFocus,
  busy,
  fixed = [],
  busyLabel = 'Adding…',
  marks,
}: {
  candidates: Participant[];
  picked: Participant[];
  onChange: (next: Participant[]) => void;
  serverId: string | null;
  loading: boolean;
  /** For the field's label. */
  inputId: string;
  autoFocus: boolean;
  /** A pick is being applied: the field takes no other until it is, and says so. */
  busy: boolean;
  /** Shown before the picks, and not removable: who is in the room regardless. */
  fixed?: FixedParticipant[];
  /** What the field says while `busy`. */
  busyLabel?: string;
  marks: ParticipantMarks;
}) {
  const [query, setQuery] = useState('');
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const container = useRef<HTMLDivElement>(null);
  const popup = useRef<HTMLDivElement>(null);
  const field = useRef<HTMLInputElement>(null);
  const box = useRef<HTMLDivElement>(null);
  const close = () => setOpen(false);
  usePickerOutsideClick(container, open, close, popup);
  const results = searchParticipants(candidates, picked, query);
  const current = Math.min(active, Math.max(results.length - 1, 0));

  const add = (participant: Participant) => {
    if (busy) return;
    onChange([...picked, participant]);
    setQuery('');
    setActive(0);
  };

  return (
    <div ref={container}>
      <PickerFieldBox
        boxRef={box}
        fieldRef={field}
        inputId={inputId}
        ariaLabel="Add agents or people"
        placeholder={picked.length === 0 ? 'Add agents or people…' : ''}
        query={query}
        onQueryChange={(next) => {
          setQuery(next);
          setActive(0);
          setOpen(true);
        }}
        open={open}
        onFocus={() => setOpen(true)}
        autoFocus={autoFocus}
        busy={busy}
        busyLabel={busyLabel}
        chips={
          <>
            {fixed.map((each) => (
              <FixedChip
                key={`fixed:${each.participant.kind}:${each.participant.id}`}
                fixed={each}
              />
            ))}
            {picked.map((participant) => (
              <ParticipantChip
                key={`${participant.kind}:${participant.id}`}
                participant={participant}
                serverId={serverId}
                onRemove={() => onChange(picked.filter((each) => each !== participant))}
                // The picks are being applied as they stand; changing them now would change nothing.
                disabled={busy}
                marks={marks}
              />
            ))}
          </>
        }
        onKeyDown={(event) => {
          // keyCode 229: a key the IME is handling, which some IMEs send with isComposing false.
          if (event.nativeEvent.isComposing || event.keyCode === 229) return;
          if (event.key === 'Tab') {
            setOpen(false);
            return;
          }
          // ⌘↩ / Ctrl+↩ confirms the form around the field; it is not a pick.
          if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) return;
          const action = pickerKey(event.key, {
            query,
            open,
            active: current,
            results: results.length,
            picked: picked.length,
          });
          if (!action) return;
          event.preventDefault();
          event.stopPropagation();
          if (action.type === 'move') {
            setOpen(true);
            setActive(action.active);
          } else if (action.type === 'add') add(results[current]);
          else if (action.type === 'removeLast') {
            if (!busy) onChange(picked.slice(0, -1));
          } else setOpen(false);
        }}
      />
      {/* In a layer of its own, so it floats over whatever follows the field, a dialog's edge included. */}
      <PopoverPrimitive.Root
        open={open}
        modal={false}
        // The field's focus decides when the list closes; only Escape is taken from the popover.
        onOpenChange={(next, details) => {
          if (!next && details.reason === 'escape-key') setOpen(false);
        }}
      >
        <PopoverPrimitive.Portal className={SHARED_UI_CLASS}>
          <PopoverPrimitive.Positioner
            anchor={box}
            side="bottom"
            align="start"
            sideOffset={4}
            className="isolate z-50"
          >
            <PopoverPrimitive.Popup
              ref={popup}
              id={`${inputId}-results`}
              role="listbox"
              initialFocus={false}
              finalFocus={false}
              className={cn(
                'max-h-60 w-(--anchor-width) overflow-y-auto p-1 outline-hidden',
                MENU_SURFACE_CLASS
              )}
            >
              {loading ? (
                <p className="px-2.5 py-2 text-sm text-foreground-muted">Loading…</p>
              ) : results.length === 0 ? (
                <p className="px-2.5 py-2 text-sm text-foreground-muted">
                  {query.trim() === ''
                    ? 'Everyone you can add is already in.'
                    : `No agent or person matches “${query.trim()}”.`}
                </p>
              ) : (
                results.map((participant, index) => (
                  <div
                    key={`${participant.kind}:${participant.id}`}
                    role="option"
                    aria-selected={index === current}
                    aria-disabled={busy}
                    // Keeps focus in the field, so the list stays open for the next pick.
                    onMouseDown={(event) => event.preventDefault()}
                    onMouseEnter={() => setActive(index)}
                    onClick={() => add(participant)}
                    className={cn(PICKER_OPTION_CLASS, index === current && 'bg-[var(--sel-soft)]')}
                  >
                    <Mark participant={participant} serverId={serverId} size={22} marks={marks} />
                    <span className="flex min-w-0 flex-1 flex-col">
                      <span className="truncate text-foreground">{participant.name}</span>
                      {participant.detail !== '' && (
                        <span className="truncate text-xs text-foreground-muted">
                          {participant.detail}
                        </span>
                      )}
                    </span>
                  </div>
                ))
              )}
            </PopoverPrimitive.Popup>
          </PopoverPrimitive.Positioner>
        </PopoverPrimitive.Portal>
      </PopoverPrimitive.Root>
    </div>
  );
}
