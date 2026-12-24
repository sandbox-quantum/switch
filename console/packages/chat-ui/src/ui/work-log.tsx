import type { ToolKind } from '@switch-console/switch-client/model/tool-presentation';
import {
  Bot,
  Brain,
  Check,
  ChevronRightIcon,
  CircleAlert,
  FileText,
  Globe,
  Hammer,
  ListTodo,
  LoaderCircle,
  MessagesSquare,
  Plug,
  Search,
  SquarePen,
  Terminal,
  Wrench,
} from 'lucide-react';
import { motion, useReducedMotion } from 'motion/react';
import { type ReactNode, useEffect, useState } from 'react';
import { cn } from '../model/cn';

/**
 * A turn's work as a quiet log: one compact line per step, an icon for what
 * kind of step it was and a muted label, with no cards or status badges. A
 * line that has more to show opens in place; one that has nothing does not
 * pretend to. The layout follows the work log in T3 Code (MIT, T3 Tools Inc.),
 * re-implemented on this app's tokens.
 */

const ICONS: Record<ToolKind, typeof Terminal> = {
  shell: Terminal,
  read: FileText,
  edit: SquarePen,
  search: Search,
  web: Globe,
  agent: Bot,
  todo: ListTodo,
  switch: MessagesSquare,
  mcp: Plug,
  other: Wrench,
};

export function ToolKindIcon({ kind }: { kind: ToolKind | null }) {
  const Icon = kind ? ICONS[kind] : Hammer;
  return <Icon aria-hidden className="size-3.5" />;
}

/** The thinking mark; `active` while the agent is at it, when it breathes. */
export function ThinkingIcon({ active }: { active: boolean }) {
  const reduced = useReducedMotion() ?? false;
  const brain = <Brain aria-hidden className="size-3.5" />;
  if (!active || reduced) return brain;
  return (
    <motion.span
      data-slot="thinking-pulse"
      className="flex"
      animate={{ scale: [0.9, 1.12, 0.9], opacity: [0.5, 1, 0.5] }}
      transition={{ duration: 1.6, repeat: Infinity, ease: 'easeInOut' }}
    >
      {brain}
    </motion.span>
  );
}

export const FailedIcon = () => <CircleAlert aria-hidden className="size-3.5" />;

/** In place of a step's icon while the step runs. */
export const RunningIcon = () => (
  <LoaderCircle
    aria-hidden
    data-slot="running-icon"
    className="size-3.5 animate-spin motion-reduce:animate-none"
  />
);

/** "4s", "2m 05s", "1h 03m". */
export function formatElapsed(ms: number): string {
  const seconds = Math.floor(ms / 1000);
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ${String(seconds % 60).padStart(2, '0')}s`;
  return `${Math.floor(minutes / 60)}h ${String(minutes % 60).padStart(2, '0')}m`;
}

/** How long a live counter waits before it shows, so a quick step does not flash one. */
export const LIVE_ELAPSED_FROM_MS = 2000;

function useNow(ticking: boolean): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!ticking) return;
    setNow(Date.now());
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [ticking]);
  return now;
}

const elapsedClass = 'shrink-0 text-xs text-foreground-passive tabular-nums';

/** Time since `since` (ms), ticking each second, once {@link LIVE_ELAPSED_FROM_MS} have passed. */
export function LiveElapsed({ since }: { since: number | null }) {
  const now = useNow(since !== null);
  if (since === null || now - since < LIVE_ELAPSED_FROM_MS) return null;
  return (
    <span data-slot="live-elapsed" className={elapsedClass}>
      {formatElapsed(now - since)}
    </span>
  );
}

/** A finished step's mark, with how long it took when that was a second or more. */
export function DoneMark({ duration }: { duration: number | null }) {
  return (
    <span data-slot="done-mark" className="flex shrink-0 items-center gap-1">
      {duration !== null && duration >= 1000 && (
        <span className={elapsedClass}>{formatElapsed(duration)}</span>
      )}
      <Check role="img" aria-label="Done" className="size-3 text-foreground-success" />
    </span>
  );
}

export function WorkLogRow({
  icon,
  label,
  trailing,
  tone = 'default',
  active = false,
  open,
  onToggle,
  title,
  children,
}: {
  icon: ReactNode;
  label: ReactNode;
  trailing?: ReactNode;
  /** `failed` tints the icon red; `passive` mutes the label further. */
  tone?: 'default' | 'failed' | 'passive';
  /** Work still under way: the label shimmers and the icon stands out. */
  active?: boolean;
  /** Present with `onToggle` only: whether the details are showing. */
  open?: boolean;
  onToggle?: () => void;
  title?: string;
  children?: ReactNode;
}) {
  const line = (
    <>
      <span
        className={cn(
          'flex size-5 shrink-0 items-center justify-center',
          tone === 'failed'
            ? 'text-foreground-destructive'
            : active
              ? 'text-foreground-muted'
              : 'text-foreground-passive'
        )}
      >
        {icon}
      </span>
      <span
        className={cn('min-w-0 flex-1 truncate', tone === 'passive' && 'text-foreground-passive')}
      >
        {active ? <span className="text-shimmer">{label}</span> : label}
      </span>
      {trailing}
      {onToggle ? (
        <ChevronRightIcon
          aria-hidden
          className={cn(
            'size-3 shrink-0 text-foreground-passive opacity-0 transition-[transform,opacity] group-hover/work-row:opacity-100 group-focus-visible/work-row:opacity-100 motion-reduce:transition-none',
            open && 'rotate-90 opacity-100'
          )}
        />
      ) : (
        trailing && <span aria-hidden className="size-3 shrink-0" />
      )}
    </>
  );
  const lineClass =
    'flex min-h-6 w-full min-w-0 items-center gap-1.5 rounded-md px-0.5 text-left text-sm leading-relaxed text-foreground-muted';
  return (
    <div data-slot="work-log-row" className="min-w-0">
      {onToggle ? (
        <button
          type="button"
          onClick={onToggle}
          aria-expanded={open}
          title={title}
          className={cn(
            lineClass,
            'group/work-row cursor-pointer outline-none hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring/70 focus-visible:ring-inset'
          )}
        >
          {line}
        </button>
      ) : (
        <div className={lineClass} title={title}>
          {line}
        </div>
      )}
      {children}
    </div>
  );
}

/** What an opened line shows, indented under its label. */
export function WorkLogDetails({ children }: { children: ReactNode }) {
  return <div className="ms-6 mt-0.5 mb-1.5 flex min-w-0 flex-col gap-1.5">{children}</div>;
}

export function WorkLogPre({ children, className }: { children: ReactNode; className?: string }) {
  return (
    <pre
      className={cn(
        'max-h-64 overflow-auto rounded-md border border-border bg-background-1 px-2.5 py-1.5 font-mono text-xs leading-relaxed break-words whitespace-pre-wrap text-foreground-muted select-text',
        className
      )}
    >
      {children}
    </pre>
  );
}

export function WorkLogNote({
  children,
  tone = 'passive',
}: {
  children: ReactNode;
  tone?: 'passive' | 'failed';
}) {
  return (
    <p
      className={cn(
        'text-xs',
        tone === 'failed' ? 'text-foreground-destructive' : 'text-foreground-passive'
      )}
    >
      {children}
    </p>
  );
}
