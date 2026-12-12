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
  badge,
  inert,
  onOpen,
  control,
  children,
}: {
  Icon: ConnectorIcon;
  slug: string;
  name: string;
  /** Optional inline badge beside the title (e.g. Beta). */
  badge?: ReactNode;
  /** Opening nothing: a service not built yet. Its section and badge say so. */
  inert: boolean;
  /** What the whole tile opens; null for a tile whose control is all it offers. */
  onOpen: (() => void) | null;
  control: ReactNode;
  children: ReactNode;
}) {
  const title = (
    <span className="flex min-w-0 items-center gap-1.5">
      <span className="truncate text-sm font-medium text-foreground">{name}</span>
      {badge}
    </span>
  );
  return (
    <div
      className={cn(
        'relative isolate flex flex-col gap-2 rounded-lg border border-border p-3.5 transition-colors',
        !inert && onOpen && 'hover:bg-background-tertiary-2'
      )}
    >
      <div className="flex items-center gap-2.5">
        <Icon slug={slug} name={name} size="md" />
        {onOpen ? (
          <button
            type="button"
            disabled={inert}
            onClick={onOpen}
            className="focus-visible:ring-ring min-w-0 flex-1 rounded-sm text-left focus-visible:ring-2 focus-visible:outline-none enabled:cursor-pointer disabled:cursor-not-allowed"
          >
            {/* Stretched over the tile, so the whole tile opens it while the
                control beside it keeps its own target. */}
            <span aria-hidden className="absolute inset-0 rounded-lg" />
            {title}
          </button>
        ) : (
          <div className="min-w-0 flex-1">{title}</div>
        )}
        {control && <div className="relative z-10 flex shrink-0 items-center gap-2">{control}</div>}
      </div>
      {children && <div className="flex min-w-0 flex-col gap-1.5">{children}</div>}
    </div>
  );
}
