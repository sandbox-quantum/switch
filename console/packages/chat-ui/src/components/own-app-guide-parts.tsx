import { CircleCheck, CircleX } from 'lucide-react';
import { type ReactNode, useEffect, useState } from 'react';
import { cn } from '../model/cn';

/** How long to wait after typing stops before checking what was typed. */
const CHECK_DELAY_MS = 600;

/** `value`, once it has stopped changing for a moment. */
export function useSettled<T>(value: T): T {
  const [settled, setSettled] = useState(value);
  useEffect(() => {
    const timer = setTimeout(() => setSettled(value), CHECK_DELAY_MS);
    return () => clearTimeout(timer);
  }, [value]);
  return settled;
}

/** A text field of the connect form, trimmed; empty when it holds none. */
export function configText(config: Record<string, string | boolean>, key: string): string {
  const value = config[key];
  return typeof value === 'string' ? value.trim() : '';
}

/** One numbered step of an own-app guide, ticked once what it asks for is done. */
export function GuideStep({
  n,
  title,
  done,
  children,
}: {
  n: number;
  title: string;
  done: boolean;
  children: ReactNode;
}) {
  return (
    <li className="flex gap-3 border-b border-border py-4 first:pt-0 last:border-b-0 last:pb-0">
      <span
        className={cn(
          'mt-px flex size-6 shrink-0 items-center justify-center rounded-full text-xs font-medium',
          done ? 'bg-foreground-success text-background' : 'bg-foreground text-background'
        )}
        role="img"
        aria-label={done ? `Step ${n}, done` : `Step ${n}`}
      >
        {done ? '✓' : n}
      </span>
      <div className="min-w-0 flex-1 space-y-2 text-sm text-foreground">
        <p className="font-semibold">{title}</p>
        {children}
      </div>
    </li>
  );
}

/** A check's outcome under a step: a tick and what worked, or a cross and what did not. */
export function GuideStatus({ ok, children }: { ok: boolean; children: ReactNode }) {
  return (
    <p
      role={ok ? 'status' : 'alert'}
      className={cn(
        'flex items-start gap-1.5 text-xs',
        ok ? 'text-foreground' : 'text-destructive'
      )}
    >
      {ok ? (
        <CircleCheck className="mt-px size-3.5 shrink-0 text-foreground-success" />
      ) : (
        <CircleX className="mt-px size-3.5 shrink-0" />
      )}
      <span>{children}</span>
    </p>
  );
}
