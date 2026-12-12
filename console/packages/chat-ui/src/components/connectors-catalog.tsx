import { Check, ChevronRight, Compass, MessageSquarePlus, Plus } from 'lucide-react';
import { type ReactNode, useEffect, useState } from 'react';
import {
  type ConnectorCardView,
  type ConnectorsHost,
  type ConnectorsTab,
  FIX_LABEL,
  TONE_BADGE,
} from '../contracts/connectors';
import { cn } from '../model/cn';
import { Badge } from '../primitives/badge';
import { Button } from '../primitives/button';
import { SegmentedControl } from '../primitives/segmented-control';
import { Spinner } from '../primitives/spinner';
import { ConnectorTile } from './connector-tile';
import { ListToolbar } from './list-toolbar';

const TABS = [
  { value: 'yours', label: 'Yours' },
  { value: 'discover', label: 'Discover' },
] as const satisfies readonly { value: ConnectorsTab; label: string }[];

type ReleaseFilter = 'all' | 'stable' | 'beta';

const RELEASE_OPTIONS = [
  { value: 'all', label: 'All' },
  { value: 'stable', label: 'Stable' },
  { value: 'beta', label: 'Beta' },
] as const satisfies readonly { value: ReleaseFilter; label: string }[];

type CatalogGroupId =
  | 'all'
  | 'productivity'
  | 'devops'
  | 'projects'
  | 'data'
  | 'business'
  | 'meetings'
  | 'other';

const CATALOG_GROUPS: readonly { id: Exclude<CatalogGroupId, 'all'>; label: string }[] = [
  { id: 'productivity', label: 'Productivity & Files' },
  { id: 'devops', label: 'Code & DevOps' },
  { id: 'projects', label: 'Projects & Design' },
  { id: 'data', label: 'Data & Analytics' },
  { id: 'business', label: 'CRM, Support & Commerce' },
  { id: 'meetings', label: 'Meetings' },
  { id: 'other', label: 'Other' },
];

const CATEGORY_TO_GROUP: Record<string, Exclude<CatalogGroupId, 'all'>> = {
  productivity: 'productivity',
  'knowledge base': 'productivity',
  'file storage': 'productivity',
  'source control': 'devops',
  deployment: 'devops',
  observability: 'devops',
  'project management': 'projects',
  design: 'projects',
  data: 'data',
  analytics: 'data',
  crm: 'business',
  'customer support': 'business',
  marketing: 'business',
  payments: 'business',
  'e-commerce': 'business',
  meetings: 'meetings',
};

function groupOf(card: ConnectorCardView): Exclude<CatalogGroupId, 'all'> {
  const raw = (card.category ?? card.meta.split(' · ')[0] ?? '').trim().toLowerCase();
  return CATEGORY_TO_GROUP[raw] ?? 'other';
}

function matchesRelease(card: ConnectorCardView, filter: ReleaseFilter): boolean {
  if (filter === 'beta') return Boolean(card.beta);
  if (filter === 'stable') return !card.beta;
  return true;
}

/** The way from Yours to Discover, keeping the search. */
export function toDiscoverText(query: string): string {
  return query.trim() ? `Search Discover for “${query.trim()}”` : 'Browse all connectors';
}

/**
 * The connector catalog under its page's header: Yours or Discover and the
 * search, then the cards, or the reason there are none. `cards` are the
 * tab's, already narrowed by the search; undefined while the catalog is read,
 * when the tabs and search wait too, having nothing to narrow. `notices`
 * sit between the search and the cards; `failure` stands in for the cards
 * when the catalog could not be read.
 */
export function ConnectorsCatalog({
  cards,
  notices,
  failure,
  more,
  tab,
  onTabChange,
  query,
  onQueryChange,
  emptyCatalog,
  host,
}: {
  cards: ConnectorCardView[] | undefined;
  notices: ReactNode;
  failure: ReactNode;
  /** On Yours, whether Discover lists anything for the search that Yours does not. */
  more: boolean;
  tab: ConnectorsTab;
  onTabChange: (tab: ConnectorsTab) => void;
  query: string;
  onQueryChange: (query: string) => void;
  /** What an empty Discover with no search says. */
  emptyCatalog: string;
  host: ConnectorsHost;
}) {
  const { Search } = host;
  const [group, setGroup] = useState<CatalogGroupId>('all');
  const [release, setRelease] = useState<ReleaseFilter>('all');
  const [soonExpanded, setSoonExpanded] = useState(false);

  const builtPool = (cards ?? []).filter((view) => !view.comingSoon);
  const hasBeta = builtPool.some((view) => view.beta);

  useEffect(() => {
    setGroup('all');
    setRelease('all');
  }, [tab]);

  useEffect(() => {
    if (!hasBeta && release !== 'all') setRelease('all');
  }, [hasBeta, release]);

  const releaseFilteredBuilt = builtPool.filter((view) => matchesRelease(view, release));
  const populatedGroups = CATALOG_GROUPS.map((g) => ({
    ...g,
    count: releaseFilteredBuilt.filter((view) => groupOf(view) === g.id).length,
  })).filter((g) => g.count > 0);
  const distinctGroups = new Set(builtPool.map((view) => groupOf(view)));
  const showCategoryPills = distinctGroups.size >= 2;
  const showFilterRow = Boolean(cards && cards.length > 0 && (showCategoryPills || hasBeta));

  useEffect(() => {
    if (group !== 'all' && !populatedGroups.some((g) => g.id === group)) {
      setGroup('all');
    }
  }, [group, populatedGroups]);

  const activeGroup: CatalogGroupId =
    group !== 'all' && !populatedGroups.some((g) => g.id === group) ? 'all' : group;

  const filteredCards = (cards ?? []).filter((view) => {
    if (view.comingSoon) {
      if (release === 'beta') return false;
      return activeGroup === 'all' || groupOf(view) === activeGroup;
    }
    if (!matchesRelease(view, release)) return false;
    return activeGroup === 'all' || groupOf(view) === activeGroup;
  });

  const filtersActive = activeGroup !== 'all' || release !== 'all';
  const resetFilters = () => {
    setGroup('all');
    setRelease('all');
  };

  return (
    <>
      {cards && (
        <ListToolbar
          scope={
            <SegmentedControl
              ariaLabel="Connectors"
              value={tab}
              onChange={onTabChange}
              options={TABS}
            />
          }
          search={
            <Search
              containerClassName="w-full"
              aria-label="Search connectors"
              placeholder="Search by name, publisher, category or description"
              value={query}
              onChange={(event) => onQueryChange(event.target.value)}
            />
          }
        />
      )}
      {showFilterRow && (
        <div className="flex flex-wrap items-center justify-between gap-2">
          {showCategoryPills ? (
            <div
              role="group"
              aria-label="Connector categories"
              className="flex flex-wrap items-center gap-1.5"
            >
              <CategoryPill
                label="All"
                count={releaseFilteredBuilt.length}
                active={activeGroup === 'all'}
                onClick={() => setGroup('all')}
              />
              {populatedGroups.map((g) => (
                <CategoryPill
                  key={g.id}
                  label={g.label}
                  count={g.count}
                  active={activeGroup === g.id}
                  onClick={() => setGroup(g.id)}
                />
              ))}
            </div>
          ) : (
            <span />
          )}
          {hasBeta && (
            <SegmentedControl
              ariaLabel="Release tier"
              value={release}
              onChange={setRelease}
              options={RELEASE_OPTIONS}
            />
          )}
        </div>
      )}
      {notices}
      {failure ? (
        failure
      ) : !cards ? (
        <p className="flex items-center gap-2 text-sm">
          <Spinner /> Loading connectors…
        </p>
      ) : (
        <ConnectorGrid
          cards={filteredCards}
          unfilteredCount={cards.length}
          filtersActive={filtersActive}
          onResetFilters={resetFilters}
          more={more}
          tab={tab}
          query={query}
          emptyCatalog={emptyCatalog}
          soonExpanded={soonExpanded}
          onToggleSoon={() => setSoonExpanded((open) => !open)}
          onBrowse={() => onTabChange('discover')}
          host={host}
        />
      )}
    </>
  );
}

function CategoryPill({
  label,
  count,
  active,
  onClick,
}: {
  label: string;
  count: number;
  active: boolean;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      aria-pressed={active}
      onClick={onClick}
      className={cn(
        'focus-visible:ring-ring inline-flex cursor-pointer items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs font-medium transition-colors focus-visible:ring-2 focus-visible:outline-none',
        active
          ? 'border-primary-button-border bg-primary-button-background text-primary-button-foreground'
          : 'border-border bg-background text-foreground-muted hover:border-border-1 hover:text-foreground'
      )}
    >
      <span>{label}</span>
      <span className="text-[11px] opacity-75">{count}</span>
    </button>
  );
}

/** The way to ask for a service the catalog does not list. */
function RequestConnector({ onRequest }: { onRequest: () => void }) {
  return (
    <p className="flex flex-wrap items-center gap-2 text-sm text-foreground-muted">
      <MessageSquarePlus className="size-4 shrink-0" />
      Don’t see the service you need?
      <Button
        size="sm"
        variant="link"
        className="h-auto p-0 text-foreground underline underline-offset-2"
        onClick={onRequest}
      >
        Request a connector
      </Button>
    </p>
  );
}

function ConnectorGrid({
  cards,
  unfilteredCount,
  filtersActive,
  onResetFilters,
  more,
  tab,
  query,
  emptyCatalog,
  soonExpanded,
  onToggleSoon,
  onBrowse,
  host,
}: {
  cards: ConnectorCardView[];
  unfilteredCount: number;
  filtersActive: boolean;
  onResetFilters: () => void;
  more: boolean;
  tab: ConnectorsTab;
  query: string;
  emptyCatalog: string;
  soonExpanded: boolean;
  onToggleSoon: () => void;
  /** Switches to Discover, keeping the search. */
  onBrowse: () => void;
  host: ConnectorsHost;
}) {
  if (cards.length === 0 && filtersActive && unfilteredCount > 0)
    return (
      <p className="flex flex-wrap items-center gap-2 text-sm text-foreground-muted">
        No connectors match these filters.
        <Button size="sm" variant="outline" onClick={onResetFilters}>
          Reset filters
        </Button>
      </p>
    );
  if (cards.length === 0 && more)
    return (
      <p className="flex flex-wrap items-center gap-2 text-sm text-foreground-muted">
        {query.trim()
          ? `None of your connectors match “${query.trim()}”.`
          : 'You have not connected anything yet.'}
        <Button size="sm" variant="outline" onClick={onBrowse}>
          {toDiscoverText(query)}
        </Button>
      </p>
    );
  if (cards.length === 0)
    return (
      <p className="text-sm text-foreground-muted">
        {query.trim()
          ? `No connector matches “${query.trim()}”.`
          : tab === 'yours'
            ? 'You have not connected anything yet. Find a service under Discover.'
            : emptyCatalog}
      </p>
    );
  const card = (view: ConnectorCardView) => (
    <ConnectorCard key={view.slug} card={view} host={host} />
  );
  // Entries nobody can connect yet sit in a collapsed disclosure below the
  // rest, so a long list never pushes usable connectors out of sight (while
  // searching auto-expands matches). Within the supported section, connected
  // cards lead, followed by ready cards, with blocked / needs-setup last.
  const built = cards
    .filter((view) => !view.comingSoon)
    .sort((a, b) => Number(a.blocked) - Number(b.blocked));
  const comingSoon = cards.filter((view) => view.comingSoon);
  const connected =
    tab === 'discover' && !query.trim()
      ? built.filter((view) => view.quick === 'connected')
      : [];
  const otherBuilt =
    connected.length > 0 && connected.length < built.length
      ? built.filter((view) => view.quick !== 'connected')
      : [];
  const splitConnected = connected.length > 0 && otherBuilt.length > 0;
  const showSoonGrid = soonExpanded || query.trim().length > 0 || built.length === 0;

  if (comingSoon.length === 0)
    return (
      <div className="flex flex-col gap-6">
        {splitConnected ? (
          <>
            <section aria-labelledby="connectors-connected" className="flex flex-col gap-3">
              <SectionTitle id="connectors-connected" title="Connected" count={connected.length} />
              <div role="group" aria-label="Connected connectors" className={GRID}>
                {connected.map(card)}
              </div>
            </section>
            <section aria-labelledby="connectors-built" className="flex flex-col gap-3">
              <SectionTitle id="connectors-built" title="Supported" count={otherBuilt.length} />
              <div role="group" aria-label="Connectors" className={GRID}>
                {otherBuilt.map(card)}
              </div>
            </section>
          </>
        ) : (
          <div role="group" aria-label="Connectors" className={GRID}>
            {built.map(card)}
            {more && (
              // Inside the grid, where the eye already is: the tabs alone did not
              // tell people that Yours is not the whole catalog.
              <button
                type="button"
                onClick={onBrowse}
                className="focus-visible:ring-ring flex cursor-pointer items-center gap-3 rounded-lg border border-dashed border-border p-4 text-left text-sm font-medium text-foreground transition-colors hover:bg-background-tertiary-2 focus-visible:ring-2 focus-visible:outline-none"
              >
                <Compass className="size-5 shrink-0 text-foreground-muted" />
                {toDiscoverText(query)}
              </button>
            )}
          </div>
        )}
        {tab === 'discover' && (
          <div className="border-t border-border pt-4">
            <RequestConnector onRequest={host.requestConnector} />
          </div>
        )}
      </div>
    );
  return (
    <div className="flex flex-col gap-6">
      {splitConnected ? (
        <>
          <section aria-labelledby="connectors-connected" className="flex flex-col gap-3">
            <SectionTitle id="connectors-connected" title="Connected" count={connected.length} />
            <div role="group" aria-label="Connected connectors" className={GRID}>
              {connected.map(card)}
            </div>
          </section>
          <section aria-labelledby="connectors-built" className="flex flex-col gap-3">
            <SectionTitle id="connectors-built" title="Supported" count={otherBuilt.length} />
            <div role="group" aria-label="Connectors" className={GRID}>
              {otherBuilt.map(card)}
            </div>
          </section>
        </>
      ) : (
        built.length > 0 && (
          <section aria-labelledby="connectors-built" className="flex flex-col gap-3">
            <SectionTitle id="connectors-built" title="Supported" count={built.length} />
            <div role="group" aria-label="Connectors" className={GRID}>
              {built.map(card)}
            </div>
          </section>
        )
      )}
      <section
        aria-labelledby="connectors-coming-soon"
        className="flex flex-col gap-3 border-t border-border pt-4"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <button
            type="button"
            aria-expanded={showSoonGrid}
            onClick={onToggleSoon}
            className="focus-visible:ring-ring inline-flex cursor-pointer items-center gap-1.5 rounded-sm text-left text-foreground transition-colors hover:text-foreground focus-visible:ring-2 focus-visible:outline-none"
          >
            <ChevronRight
              className={cn(
                'size-4 shrink-0 text-foreground-muted transition-transform',
                showSoonGrid && 'rotate-90'
              )}
              aria-hidden
            />
            <SectionTitle id="connectors-coming-soon" title="Coming soon" count={comingSoon.length} />
          </button>
          {tab === 'discover' && <RequestConnector onRequest={host.requestConnector} />}
        </div>
        {showSoonGrid && (
          <>
            <p className="text-sm text-foreground-muted">
              Not available yet. They appear above once they can be connected.
            </p>
            <div role="group" aria-label="Coming soon connectors" className={GRID}>
              {comingSoon.map(card)}
            </div>
          </>
        )}
      </section>
    </div>
  );
}

const GRID = 'grid grid-cols-[repeat(auto-fill,minmax(280px,1fr))] gap-3';

function SectionTitle({ id, title, count }: { id: string; title: string; count: number }) {
  return (
    <h2 id={id} className="flex items-baseline gap-2 text-sm font-semibold">
      {title}
      <span className="font-normal text-foreground-muted">{count}</span>
    </h2>
  );
}

/**
 * One catalog card, showing one state with its reason. The whole card opens
 * the connector's page; the control at its top right is the fix the person
 * looking can make (set the app up, turn it on for the workspace), connects
 * in one click, or marks a connection that is there and usable.
 * Disconnecting is only on the connector's page.
 */
function ConnectorCard({ card, host }: { card: ConnectorCardView; host: ConnectorsHost }) {
  const { quick } = card;
  return (
    <ConnectorTile
      Icon={host.Icon}
      slug={card.slug}
      name={card.name}
      badge={
        card.beta && !card.comingSoon ? (
          <Badge
            variant="outline"
            className="shrink-0 border-border-warning text-foreground-warning"
          >
            Beta
          </Badge>
        ) : undefined
      }
      inert={card.comingSoon}
      onOpen={() => host.open(card.slug)}
      control={
        quick === 'set_up' || quick === 'turn_on' ? (
          <Button
            size="sm"
            aria-label={`${FIX_LABEL[quick]} ${card.name}`}
            disabled={card.busy}
            onClick={() => (quick === 'set_up' ? host.setUp(card.slug) : host.turnOn(card.slug))}
          >
            {card.busy && <Spinner />}
            {FIX_LABEL[quick]}
          </Button>
        ) : quick === 'connect' ? (
          <Button
            variant="outline"
            size="icon"
            aria-label={`Connect ${card.name}`}
            title={`Connect ${card.name}`}
            disabled={card.busy}
            onClick={() => host.connect(card.slug)}
          >
            {card.busy ? <Spinner /> : <Plus className="size-4" />}
          </Button>
        ) : quick === 'connected' ? (
          <span
            role="img"
            aria-label={`${card.name} connected`}
            title="Connected"
            className="flex size-8 items-center justify-center rounded-md border border-border-success bg-background-success text-foreground-success"
          >
            <Check className="size-4" />
          </span>
        ) : null
      }
    >
      <span className="mt-1 line-clamp-2 block text-sm text-foreground-muted">
        {card.description}
      </span>
      <span className="mt-2 flex flex-wrap items-center gap-2 text-xs text-foreground-muted">
        {card.meta}
        {card.badge && <Badge variant={TONE_BADGE[card.badge.tone]}>{card.badge.label}</Badge>}
      </span>
      {card.detail && (
        <span className="mt-1 block text-xs text-foreground-muted">{card.detail}</span>
      )}
    </ConnectorTile>
  );
}
