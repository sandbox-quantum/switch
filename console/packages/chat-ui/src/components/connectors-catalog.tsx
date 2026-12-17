import {
  Check,
  ChevronDown,
  ChevronRight,
  Compass,
  MessageSquarePlus,
  Plus,
  Users,
  X,
} from 'lucide-react';
import { type ReactNode, useEffect, useState } from 'react';
import {
  type CatalogCategory,
  type ConnectorCardView,
  type ConnectorsHost,
  type ConnectorsTab,
  FIX_LABEL,
  TONE_BADGE,
} from '../contracts/connectors';
import { cn } from '../model/cn';
import { Badge } from '../primitives/badge';
import { Button } from '../primitives/button';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '../primitives/dropdown-menu';
import { SegmentedControl } from '../primitives/segmented-control';
import { Spinner } from '../primitives/spinner';
import { ConnectorTile } from './connector-tile';
import { ListToolbar } from './list-toolbar';

const TABS = [
  { value: 'yours', label: 'Yours' },
  { value: 'discover', label: 'Discover' },
] as const satisfies readonly { value: ConnectorsTab; label: string }[];

type ReleaseFilter = 'all' | 'stable' | 'beta';

const OTHER_CATEGORY: CatalogCategory = { id: 'other', label: 'Other' };

/**
 * Legacy fallback taxonomy used only when talking to an older server that
 * predates `categories` on `GET /service-connections`.
 */
const LEGACY_CATEGORIES: readonly CatalogCategory[] = [
  { id: 'docs_files', label: 'Docs & Files' },
  { id: 'engineering', label: 'Engineering' },
  { id: 'observability', label: 'Observability' },
  { id: 'projects', label: 'Projects' },
  { id: 'data', label: 'Data' },
  { id: 'business', label: 'Business' },
  { id: 'meetings', label: 'Meetings' },
  { id: 'design', label: 'Design' },
];

const LEGACY_CATEGORY_BY_ID = new Map<string, CatalogCategory>(
  LEGACY_CATEGORIES.map((category) => [category.id, category])
);

const LEGACY_LABEL_TO_ID: Record<string, string> = {
  'docs & files': 'docs_files',
  productivity: 'docs_files',
  'knowledge base': 'docs_files',
  'file storage': 'docs_files',
  engineering: 'engineering',
  'source control': 'engineering',
  deployment: 'engineering',
  observability: 'observability',
  projects: 'projects',
  'project management': 'projects',
  data: 'data',
  analytics: 'data',
  business: 'business',
  crm: 'business',
  'customer support': 'business',
  marketing: 'business',
  payments: 'business',
  'e-commerce': 'business',
  meetings: 'meetings',
  design: 'design',
};

function categoriesOf(card: ConnectorCardView): readonly CatalogCategory[] {
  if (card.categories !== undefined) {
    return card.categories.length > 0 ? card.categories : [OTHER_CATEGORY];
  }
  const raw = (card.category ?? card.meta.split(' · ')[0] ?? '').trim().toLowerCase();
  const legacyId = LEGACY_LABEL_TO_ID[raw];
  const resolved = legacyId ? LEGACY_CATEGORY_BY_ID.get(legacyId) : undefined;
  return [resolved ?? OTHER_CATEGORY];
}

function primaryCategoryOf(card: ConnectorCardView): CatalogCategory {
  return categoriesOf(card)[0] ?? OTHER_CATEGORY;
}

/**
 * Ordered taxonomy for the filter bar: starts from the server's `categories`
 * list (or legacy order on older servers), adds any extra category present on a
 * card so new backend categories appear without a frontend release, and appends
 * `Other` only when uncategorized cards exist.
 */
function resolveCatalogTaxonomy(
  serverCategories: readonly CatalogCategory[] | undefined,
  cards: readonly ConnectorCardView[]
): CatalogCategory[] {
  const ordered: CatalogCategory[] = [];
  const indexById = new Map<string, number>();
  const hasServerCategories = Boolean(serverCategories && serverCategories.length > 0);
  const seed = hasServerCategories ? serverCategories! : LEGACY_CATEGORIES;
  for (const category of seed) {
    if (!indexById.has(category.id)) {
      indexById.set(category.id, ordered.length);
      ordered.push(category);
    }
  }
  let hasOther = false;
  for (const card of cards) {
    for (const category of categoriesOf(card)) {
      if (category.id === OTHER_CATEGORY.id) {
        hasOther = true;
        continue;
      }
      const existingIndex = indexById.get(category.id);
      if (existingIndex === undefined) {
        indexById.set(category.id, ordered.length);
        ordered.push(category);
      } else if (!hasServerCategories && card.categories !== undefined) {
        // When root categories were not supplied, prefer the server's card-carried
        // label over the static fallback so backend renames still show up.
        ordered[existingIndex] = category;
      }
    }
  }
  if (hasOther) ordered.push(OTHER_CATEGORY);
  return ordered;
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
 * search, then unified multi-select toggle filters (categories + Stable/Beta),
 * then the cards, or the reason there are none. `cards` are the tab's, already
 * narrowed by the search; undefined while the catalog is read, when the tabs
 * and search wait too, having nothing to narrow.
 */
export function ConnectorsCatalog({
  cards,
  categories,
  hasBetaInTab,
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
  /** Ordered browse taxonomy from `GET /service-connections`; falls back on older servers. */
  categories?: readonly CatalogCategory[];
  /** Whether the unsearched tab contains any Beta connectors (keeps the stability filter visible while searching). */
  hasBetaInTab?: boolean;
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
  // Empty set === All; toggling off the last selected category reverts to All.
  const [selectedGroups, setSelectedGroups] = useState<ReadonlySet<string>>(() => new Set());
  const [release, setRelease] = useState<ReleaseFilter>('all');

  const builtPool = (cards ?? []).filter((view) => !view.comingSoon);
  const hasBeta = builtPool.some((view) => view.beta);
  const showStabilityFilter = hasBetaInTab ?? hasBeta;

  useEffect(() => {
    setSelectedGroups(new Set());
    setRelease('all');
  }, [tab]);

  useEffect(() => {
    if (!showStabilityFilter && query.trim() === '' && release !== 'all') setRelease('all');
  }, [showStabilityFilter, query, release]);

  const toggleGroup = (id: string) => {
    setSelectedGroups((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const resetFilters = () => {
    setSelectedGroups(new Set());
    setRelease('all');
  };

  const matchesGroups = (view: ConnectorCardView) =>
    selectedGroups.size === 0 ||
    categoriesOf(view).some((category) => selectedGroups.has(category.id));

  const taxonomy = resolveCatalogTaxonomy(categories, cards ?? []);
  const releaseFilteredBuilt = builtPool.filter((view) => matchesRelease(view, release));
  const populatedGroups = taxonomy
    .map((g) => ({
      ...g,
      count: releaseFilteredBuilt.filter((view) =>
        categoriesOf(view).some((category) => category.id === g.id)
      ).length,
      active: selectedGroups.has(g.id),
    }))
    .filter((g) => g.count > 0 || g.active);

  const distinctGroups = new Set(builtPool.flatMap((view) => categoriesOf(view).map((c) => c.id)));
  const showCategoryPills = Boolean(
    cards && ((builtPool.length >= 2 && distinctGroups.size >= 2) || selectedGroups.size > 0)
  );

  const stableCount = builtPool.filter((view) => !view.beta && matchesGroups(view)).length;
  const betaCount = builtPool.filter((view) => view.beta && matchesGroups(view)).length;

  const filteredBuilt = builtPool.filter(
    (view) => matchesRelease(view, release) && matchesGroups(view)
  );
  const hiddenByRelease =
    release === 'all'
      ? []
      : builtPool.filter((view) => !matchesRelease(view, release) && matchesGroups(view));
  const filteredSoon = (cards ?? []).filter((view) => {
    if (!view.comingSoon) return false;
    if (release === 'beta') return false;
    return matchesGroups(view);
  });

  const filtersActive = selectedGroups.size > 0 || release !== 'all';
  const releaseLabel =
    release === 'stable' ? 'Stable only' : release === 'beta' ? 'Beta only' : 'Stable & Beta';

  return (
    <>
      {cards && (
        <ListToolbar
          scope={
            <SegmentedControl
              ariaLabel="Connector view"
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
          filters={
            showStabilityFilter ? (
              <DropdownMenu>
                <DropdownMenuTrigger
                  render={
                    <button
                      type="button"
                      aria-label="Stability filter"
                      className={cn(
                        'focus-visible:ring-ring inline-flex h-8 cursor-pointer items-center gap-1.5 rounded-lg border px-2.5 text-xs font-medium transition-colors focus-visible:ring-2 focus-visible:outline-none',
                        release === 'stable'
                          ? 'border-border-info bg-background-info text-foreground-info'
                          : release === 'beta'
                            ? 'border-border-warning bg-background-warning text-foreground-warning'
                            : 'border-border bg-background text-foreground hover:border-border-1'
                      )}
                    >
                      <span>{releaseLabel}</span>
                      <ChevronDown className="size-3.5 opacity-70" aria-hidden />
                    </button>
                  }
                />
                <DropdownMenuContent align="end" className="min-w-44">
                  <DropdownMenuItem onClick={() => setRelease('all')}>
                    <span className="flex w-full items-center justify-between gap-3">
                      <span className="inline-flex items-center gap-2">
                        <Check
                          className={cn(
                            'size-3.5',
                            release === 'all' ? 'opacity-100' : 'opacity-0'
                          )}
                          aria-hidden
                        />
                        Stable &amp; Beta
                      </span>
                      <span className="text-xs text-foreground-muted">
                        {stableCount + betaCount}
                      </span>
                    </span>
                  </DropdownMenuItem>
                  <DropdownMenuItem onClick={() => setRelease('stable')}>
                    <span className="flex w-full items-center justify-between gap-3">
                      <span className="inline-flex items-center gap-2">
                        <Check
                          className={cn(
                            'size-3.5',
                            release === 'stable' ? 'opacity-100' : 'opacity-0'
                          )}
                          aria-hidden
                        />
                        Stable only
                      </span>
                      <span className="text-xs text-foreground-muted">{stableCount}</span>
                    </span>
                  </DropdownMenuItem>
                  <DropdownMenuItem onClick={() => setRelease('beta')}>
                    <span className="flex w-full items-center justify-between gap-3">
                      <span className="inline-flex items-center gap-2">
                        <Check
                          className={cn(
                            'size-3.5',
                            release === 'beta' ? 'opacity-100' : 'opacity-0'
                          )}
                          aria-hidden
                        />
                        Beta only
                      </span>
                      <span className="text-xs text-foreground-muted">{betaCount}</span>
                    </span>
                  </DropdownMenuItem>
                </DropdownMenuContent>
              </DropdownMenu>
            ) : undefined
          }
        />
      )}
      {showCategoryPills && (
        <div
          role="group"
          aria-label="Connector categories"
          className="flex flex-nowrap items-center gap-1.5 overflow-x-auto pb-1 sm:flex-wrap sm:overflow-visible sm:pb-0"
        >
          <FilterTogglePill
            label="All"
            count={releaseFilteredBuilt.length}
            active={selectedGroups.size === 0}
            removable={false}
            onClick={() => setSelectedGroups(new Set())}
          />
          {populatedGroups.map((g) => (
            <FilterTogglePill
              key={g.id}
              label={g.label}
              count={g.count}
              active={g.active}
              removable={g.active}
              onClick={() => toggleGroup(g.id)}
            />
          ))}
        </div>
      )}
      {cards && filtersActive && filteredBuilt.length > 0 && (
        <div className="flex items-center justify-between gap-2 text-xs text-foreground-muted">
          <span>
            <strong className="font-medium text-foreground">{filteredBuilt.length}</strong> of{' '}
            {builtPool.length}
          </span>
          <button
            type="button"
            onClick={resetFilters}
            className="cursor-pointer text-xs text-foreground-muted transition-colors hover:text-foreground hover:underline"
          >
            Clear
          </button>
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
          built={filteredBuilt}
          comingSoon={filteredSoon}
          hiddenByRelease={hiddenByRelease}
          release={release}
          onShowAllRelease={() => setRelease('all')}
          unfilteredCount={cards.length}
          filtersActive={filtersActive}
          selectedGroups={selectedGroups}
          onResetFilters={resetFilters}
          more={more}
          tab={tab}
          query={query}
          emptyCatalog={emptyCatalog}
          onBrowse={() => onTabChange('discover')}
          host={host}
        />
      )}
    </>
  );
}

function FilterTogglePill({
  label,
  count,
  active,
  removable,
  onClick,
}: {
  label: string;
  count: number;
  active: boolean;
  removable: boolean;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      aria-pressed={active}
      onClick={onClick}
      className={cn(
        'focus-visible:ring-ring inline-flex shrink-0 cursor-pointer items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs font-medium transition-colors focus-visible:ring-2 focus-visible:outline-none',
        active
          ? 'border-primary-button-border bg-primary-button-background text-primary-button-foreground'
          : 'border-border bg-background text-foreground-muted hover:border-border-1 hover:text-foreground'
      )}
    >
      <span>{label}</span>
      <span className="text-[11px] opacity-75">{count}</span>
      {removable && <X className="size-3 shrink-0 opacity-75" aria-hidden />}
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
  built,
  comingSoon,
  hiddenByRelease,
  release,
  onShowAllRelease,
  unfilteredCount,
  filtersActive,
  selectedGroups,
  onResetFilters,
  more,
  tab,
  query,
  emptyCatalog,
  onBrowse,
  host,
}: {
  built: ConnectorCardView[];
  comingSoon: ConnectorCardView[];
  hiddenByRelease: ConnectorCardView[];
  release: ReleaseFilter;
  onShowAllRelease: () => void;
  unfilteredCount: number;
  filtersActive: boolean;
  selectedGroups: ReadonlySet<string>;
  onResetFilters: () => void;
  more: boolean;
  tab: ConnectorsTab;
  query: string;
  emptyCatalog: string;
  /** Switches to Discover, keeping the search. */
  onBrowse: () => void;
  host: ConnectorsHost;
}) {
  const [setupCollapsed, setSetupCollapsed] = useState(false);
  const totalShown = built.length + comingSoon.length;

  if (totalShown === 0 && hiddenByRelease.length > 0 && release !== 'all') {
    const currentLabel = release === 'stable' ? 'stable' : 'beta';
    const otherLabel = release === 'stable' ? 'beta' : 'stable';
    const sample = hiddenByRelease
      .slice(0, 4)
      .map((view) => view.name)
      .join(', ');
    const suffix = hiddenByRelease.length > 4 ? '…' : '';
    return (
      <div className="flex flex-col items-start gap-2.5 rounded-xl border border-dashed border-border-1 bg-background-1 p-5 text-sm">
        <p className="font-medium text-foreground">
          No {currentLabel} matches
          {query.trim() ? ` for “${query.trim()}”` : ''}.
        </p>
        <p className="text-foreground-muted">
          {hiddenByRelease.length} {otherLabel} {hiddenByRelease.length === 1 ? 'matches' : 'match'}{' '}
          ({sample}
          {suffix}), hidden by your {release === 'stable' ? 'Stable' : 'Beta'} filter.
        </p>
        <div className="flex flex-wrap items-center gap-2">
          <Button size="sm" onClick={onShowAllRelease}>
            Show {otherLabel} {hiddenByRelease.length === 1 ? 'result' : 'results'}
          </Button>
          <Button size="sm" variant="outline" onClick={onResetFilters}>
            Clear all
          </Button>
        </div>
      </div>
    );
  }
  if (totalShown === 0 && filtersActive && unfilteredCount > 0)
    return (
      <p className="flex flex-wrap items-center gap-2 text-sm text-foreground-muted">
        No matches for these filters.
        <Button size="sm" variant="outline" onClick={onResetFilters}>
          Clear all
        </Button>
      </p>
    );
  if (totalShown === 0 && more)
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
  if (totalShown === 0)
    return (
      <p className="text-sm text-foreground-muted">
        {query.trim()
          ? `No connector matches “${query.trim()}”.`
          : tab === 'yours'
            ? 'You have not connected anything yet. Find a service under Discover.'
            : emptyCatalog}
      </p>
    );

  const readyBuilt = built.filter((view) => !view.blocked);
  const blockedBuilt = built.filter((view) => view.blocked);
  const allNeedsSetup =
    blockedBuilt.length > 0 &&
    blockedBuilt.every((view) => view.quick === 'set_up' || view.badge?.label === 'Needs setup');
  const googleSetup = blockedBuilt.filter(
    (view) => view.quick === 'set_up' && view.slug.startsWith('google-')
  );
  const renderCard = (view: ConnectorCardView) => (
    <ConnectorCard key={view.slug} card={view} selectedGroups={selectedGroups} host={host} />
  );

  const browseDiscoverTile = comingSoon.length === 0 &&
    more && (
      // Inside the grid, where the eye already is: the tabs alone did not
      // tell people that Yours is not the whole catalog.
      <button
        type="button"
        onClick={onBrowse}
        className="focus-visible:ring-ring flex cursor-pointer items-center gap-3 rounded-xl border border-dashed border-border p-4 text-left text-sm font-medium text-foreground transition-colors hover:bg-background-tertiary-2 focus-visible:ring-2 focus-visible:outline-none"
      >
        <Compass className="size-5 shrink-0 text-foreground-muted" />
        {toDiscoverText(query)}
      </button>
    );

  return (
    <div className="flex flex-col gap-6">
      {readyBuilt.length > 0 && (
        <div role="group" aria-label="Connectors" className={GRID}>
          {readyBuilt.map(renderCard)}
          {blockedBuilt.length === 0 && browseDiscoverTile}
        </div>
      )}
      {blockedBuilt.length > 0 &&
        (readyBuilt.length > 0 ? (
          <section
            aria-labelledby="connectors-needs-setup"
            className="flex flex-col gap-3 border-t border-border pt-5"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <button
                type="button"
                aria-expanded={!setupCollapsed}
                onClick={() => setSetupCollapsed((was) => !was)}
                className="focus-visible:ring-ring inline-flex cursor-pointer items-center gap-1.5 rounded-md text-left focus-visible:ring-2 focus-visible:outline-none"
              >
                {setupCollapsed ? (
                  <ChevronRight className="size-4 text-foreground-muted" aria-hidden />
                ) : (
                  <ChevronDown className="size-4 text-foreground-muted" aria-hidden />
                )}
                <SectionTitle
                  id="connectors-needs-setup"
                  title={allNeedsSetup ? 'Needs one-time app setup' : 'Needs setup or unavailable'}
                  count={blockedBuilt.length}
                />
              </button>
              {googleSetup.length >= 2 && (
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => host.setUp(googleSetup[0]!.slug)}
                >
                  Set up Google app once (unlocks {googleSetup.length})
                  <ChevronRight className="size-3.5 opacity-60" aria-hidden />
                </Button>
              )}
            </div>
            {!setupCollapsed && (
              <div role="group" aria-label="Connectors needing setup" className={GRID}>
                {blockedBuilt.map(renderCard)}
                {browseDiscoverTile}
              </div>
            )}
          </section>
        ) : (
          <div role="group" aria-label="Connectors" className={GRID}>
            {blockedBuilt.map(renderCard)}
            {browseDiscoverTile}
          </div>
        ))}
      {comingSoon.length > 0 ? (
        <section
          aria-labelledby="connectors-coming-soon"
          className="flex flex-col gap-3 border-t border-border pt-4"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <SectionTitle
              id="connectors-coming-soon"
              title="Coming soon"
              count={comingSoon.length}
            />
            {tab === 'discover' && <RequestConnector onRequest={host.requestConnector} />}
          </div>
          <div role="group" aria-label="Coming soon connectors" className="flex flex-wrap gap-2">
            {comingSoon.map((view) => (
              <span
                key={view.slug}
                title={view.description}
                className="inline-flex items-center gap-2 rounded-lg border border-border bg-background px-2.5 py-1.5 text-xs text-foreground-muted"
              >
                <host.Icon slug={view.slug} name={view.name} size="sm" />
                <span className="font-medium text-foreground">{view.name}</span>
                <span aria-hidden>·</span>
                <span>{primaryCategoryOf(view).label}</span>
              </span>
            ))}
          </div>
        </section>
      ) : (
        tab === 'discover' && (
          <div className="border-t border-border pt-4">
            <RequestConnector onRequest={host.requestConnector} />
          </div>
        )
      )}
    </div>
  );
}

const GRID = 'grid grid-cols-1 gap-3 md:grid-cols-2';

function SectionTitle({ id, title, count }: { id: string; title: string; count: number }) {
  return (
    <h2 id={id} className="flex items-baseline gap-2 text-sm font-semibold">
      {title}
      <span className="font-normal text-foreground-muted">{count}</span>
    </h2>
  );
}

function parsePeopleMeta(meta: string): {
  peopleCount: number | null;
  peopleLabel: string | null;
} {
  const parts = meta
    .split(' · ')
    .map((part) => part.trim())
    .filter(Boolean);
  const peoplePart = parts.find((part) => /\b(person|people)\s+connected\b/i.test(part)) ?? null;
  const match = peoplePart?.match(/(\d+)/);
  const peopleCount = match ? Number(match[1]) : null;
  return {
    peopleCount: peopleCount !== null && peopleCount > 0 ? peopleCount : null,
    peopleLabel: peoplePart,
  };
}

/**
 * One catalog card, showing one state with its reason. The whole card opens
 * the connector's page; the control at its top right is the fix the person
 * looking can make (set the app up, turn it on for the workspace), connects
 * in one click, or marks a connection that is there and usable.
 * Disconnecting is only on the connector's page.
 */
function ConnectorCard({
  card,
  selectedGroups,
  host,
}: {
  card: ConnectorCardView;
  selectedGroups: ReadonlySet<string>;
  host: ConnectorsHost;
}) {
  const { quick } = card;
  const cardCategories = categoriesOf(card);
  const { peopleCount, peopleLabel } = parsePeopleMeta(card.meta);
  // Skip the repetitive "Set up its app once..." sentence on cards that already
  // show the Set up button; the full note remains on hover and the detail page.
  const showDetail = Boolean(
    card.detail && !(quick === 'set_up' && card.badge?.label === 'Needs setup')
  );
  return (
    <ConnectorTile
      Icon={host.Icon}
      slug={card.slug}
      name={card.name}
      ariaLabel={card.name}
      badge={
        card.beta && !card.comingSoon ? (
          <Badge
            variant="outline"
            className="shrink-0 border-border-warning bg-background-warning/60 px-1.5 py-0 text-[11px] text-foreground-warning"
          >
            Beta
          </Badge>
        ) : undefined
      }
      iconUrl={card.iconUrl}
      inert={card.comingSoon}
      muted={card.blocked}
      onOpen={() => host.open(card.slug)}
      control={
        quick === 'set_up' || quick === 'turn_on' ? (
          <Button
            size="sm"
            variant="outline"
            aria-label={`${FIX_LABEL[quick]} ${card.name}`}
            disabled={card.busy}
            onClick={() => (quick === 'set_up' ? host.setUp(card.slug) : host.turnOn(card.slug))}
          >
            {card.busy && <Spinner />}
            {FIX_LABEL[quick]}
            <ChevronRight className="size-3.5 opacity-60" aria-hidden />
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
      <span className="mt-1 line-clamp-2 text-sm text-foreground-muted" title={card.description}>
        {card.description}
      </span>
      <span className="mt-2.5 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-foreground-muted">
        <span className="inline-flex flex-wrap items-center">
          {cardCategories.map((category, index) => (
            <span key={category.id} className="inline-flex items-center">
              {index > 0 && <span aria-hidden>,&nbsp;</span>}
              <span
                className={cn(
                  selectedGroups.has(category.id) && 'font-medium text-foreground-info'
                )}
              >
                {category.label}
              </span>
            </span>
          ))}
        </span>
        {peopleCount !== null && peopleLabel && (
          <>
            <span aria-hidden>·</span>
            <span
              aria-label={peopleLabel}
              title={peopleLabel}
              className="inline-flex items-center gap-1"
            >
              <Users className="size-3 shrink-0" aria-hidden />
              {peopleCount}
            </span>
          </>
        )}
        {[card.badge, ...card.tags].map(
          (tag) =>
            tag && (
              <Badge
                key={tag.label}
                variant={TONE_BADGE[tag.tone]}
                title={tag === card.badge ? (card.detail ?? undefined) : undefined}
              >
                {tag.label}
              </Badge>
            )
        )}
      </span>
      {showDetail && (
        <span
          className="mt-1.5 block truncate text-xs text-foreground-muted"
          title={card.detail ?? undefined}
        >
          {card.detail}
        </span>
      )}
    </ConnectorTile>
  );
}
