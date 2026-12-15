import type { ReactNode } from 'react';
import type { ConnectorIcon } from '../contracts/connectors';
import { cn } from '../model/cn';

/**
 * One connector as a tile: its icon, its name and the lines under it, with
 * its one control at the top right. Every list of connectors draws its tiles
 * with this, so Discover and the Admin page read as the same thing.
 *
 * A tile that opens something is a button over its whole area, the control
 * keeping its own target above it. One that opens nothing is plain content,
 * so it never invites a click it would ignore. The lines are phrasing
 * content (spans), since they may sit inside that button.
 */
export function ConnectorTile({
  Icon,
  slug,
  name,
  ariaLabel,
  badge,
  iconUrl,
  inert,
  muted,
  onOpen,
  control,
  children,
}: {
  Icon: ConnectorIcon;
  slug: string;
  name: string;
  /** Accessible name for the stretched card button when `onOpen` is set. */
  ariaLabel?: string;
  /** Optional inline badge beside the title (e.g. Beta). */
  badge?: ReactNode;
  /** Its own logo (a custom connector's); null to draw the app's mark. */
  iconUrl?: string | null;
  /** Opening nothing: a service not built yet. Its section and badge say so. */
  inert: boolean;
  /** Subtle muted surface for connectors that are blocked or waiting on setup. */
  muted?: boolean;
  /** What the whole tile opens; null for a tile whose control is all it offers. */
  onOpen: (() => void) | null;
  control: ReactNode;
  children: ReactNode;
}) {
  const lines = (
    <>
      <span className="flex min-w-0 items-center gap-1.5">
        <span className="truncate text-sm font-medium text-foreground">{name}</span>
        {badge}
      </span>
      {children}
    </>
  );
  return (
    <div
      className={cn(
        'relative isolate flex h-full flex-wrap items-start gap-3 rounded-xl border border-border p-4 transition-colors sm:flex-nowrap sm:gap-3.5',
        muted ? 'bg-background-1' : 'bg-background',
        !inert && onOpen && 'hover:border-border-1 hover:bg-background-tertiary-2'
      )}
    >
      <Icon slug={slug} name={name} size="lg" iconUrl={iconUrl} />
      {onOpen ? (
        <button
          type="button"
          aria-label={ariaLabel}
          disabled={inert}
          onClick={onOpen}
          className="focus-visible:ring-ring min-w-[140px] flex-1 rounded-sm text-left focus-visible:ring-2 focus-visible:outline-none enabled:cursor-pointer disabled:cursor-not-allowed sm:min-w-0"
        >
          {/* Stretched over the tile, so the whole tile opens it while the
              control beside it keeps its own target. */}
          <span aria-hidden className="absolute inset-0 rounded-lg" />
          {lines}
        </button>
      ) : (
        <div className="min-w-0 flex-1">{lines}</div>
      )}
      {control && <div className="relative z-10 flex shrink-0 items-center gap-2">{control}</div>}
    </div>
  );
}
