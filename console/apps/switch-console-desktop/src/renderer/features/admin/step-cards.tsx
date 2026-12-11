import { Check } from 'lucide-react';
import type { ReactNode } from 'react';
import { cn } from '@renderer/utils/utils';

/**
 * Where a step stands: done, the one to do now, one still to do, or one that
 * waits on the steps before it (drawn faded).
 */
export type StepState = 'done' | 'current' | 'todo' | 'later';

/** One numbered step, in a card of its own, with what is done in it inside. */
export function StepCard({
  number,
  title,
  state,
  tag,
  children,
}: {
  number: number;
  /** A short name for the step; a step that is one sentence has none. */
  title: string | null;
  state: StepState;
  /** A word beside the title, such as where the step is done. */
  tag: string | null;
  children: ReactNode;
}) {
  const current = state === 'current';
  const done = state === 'done';
  return (
    <li
      className={cn(
        'flex gap-3 rounded-xl border p-3.5',
        current ? 'border-foreground' : 'border-border',
        state === 'later' && 'opacity-60'
      )}
    >
      <span
        role="img"
        aria-label={done ? 'Done' : 'To do'}
        className={cn(
          'flex size-6 shrink-0 items-center justify-center rounded-full border-[1.5px] text-xs font-semibold',
          current && 'border-foreground bg-foreground text-background',
          done && 'border-border-success text-foreground-success',
          !current && !done && 'border-border text-foreground-muted'
        )}
      >
        {done ? <Check aria-hidden className="size-3.5" /> : number}
      </span>
      <div className="min-w-0 flex-1 space-y-1.5 text-sm break-words">
        {title !== null && (
          <div className="flex items-center gap-2">
            <p className="font-semibold">{title}</p>
            {tag !== null && (
              <span className="rounded bg-background-2 px-1.5 text-xs text-foreground-muted">
                {tag}
              </span>
            )}
          </div>
        )}
        {children}
      </div>
    </li>
  );
}

/** The cards of a numbered list of steps. */
export function StepCards({ children }: { children: ReactNode }) {
  return <ol className="space-y-2.5">{children}</ol>;
}

/** A thin bar split into the flow's stages, the ones reached filled in, each named under it. */
export function StageBar({ stages, current }: { stages: string[]; current: number }) {
  return (
    <div
      role="progressbar"
      aria-label="Setup progress"
      aria-valuemin={1}
      aria-valuemax={stages.length}
      aria-valuenow={current}
      aria-valuetext={`Step ${current} of ${stages.length}: ${stages[current - 1]}`}
      className="flex gap-1.5"
    >
      {stages.map((stage, index) => (
        <div key={stage} className="min-w-0 flex-1">
          <div
            className={cn(
              'h-1 rounded-full',
              index < current ? 'bg-foreground' : 'bg-background-2'
            )}
          />
          <p
            className={cn(
              'mt-1 truncate text-xs',
              index === current - 1 ? 'font-medium text-foreground' : 'text-foreground-muted'
            )}
          >
            {index + 1} · {stage}
          </p>
        </div>
      ))}
    </div>
  );
}
