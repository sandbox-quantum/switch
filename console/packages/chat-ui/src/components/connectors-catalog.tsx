import { Check, Compass, FlaskConical, MessageSquarePlus, Plus } from 'lucide-react';
import type { ReactNode } from 'react';
import {
  type ConnectorCardView,
  type ConnectorsHost,
  type ConnectorsTab,
  FIX_LABEL,
  TONE_BADGE,
} from '../contracts/connectors';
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
      {notices}
      {cards && tab === 'discover' && <RequestConnector onRequest={host.requestConnector} />}
      {failure ? (
        failure
      ) : !cards ? (
        <p className="flex items-center gap-2 text-sm">
          <Spinner /> Loading connectors…
        </p>
      ) : (
        <ConnectorGrid
          cards={cards}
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
  more,
  tab,
  query,
  emptyCatalog,
  onBrowse,
  host,
}: {
  cards: ConnectorCardView[];
  more: boolean;
  tab: ConnectorsTab;
  query: string;
  emptyCatalog: string;
  /** Switches to Discover, keeping the search. */
  onBrowse: () => void;
  host: ConnectorsHost;
}) {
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
  // Entries nobody can connect yet get a section of their own under the
  // rest, so a long list of them never pushes the usable ones out of sight.
  // Ones that can't be used here as things stand (off in the workspace, not
  // set up, unavailable) go last in their section, so the usable ones lead.
  const built = cards
    .filter((view) => !view.comingSoon)
    .sort((a, b) => Number(a.blocked) - Number(b.blocked));
  const comingSoon = cards.filter((view) => view.comingSoon);
  if (comingSoon.length === 0)
    return (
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
    );
  return (
    <div className="flex flex-col gap-8">
      {built.length > 0 && (
        <section aria-labelledby="connectors-built" className="flex flex-col gap-3">
          <SectionTitle id="connectors-built" title="Supported" count={built.length} />
          <div role="group" aria-label="Connectors" className={GRID}>
            {built.map(card)}
          </div>
        </section>
      )}
      <section aria-labelledby="connectors-coming-soon" className="flex flex-col gap-3">
        <div>
          <SectionTitle id="connectors-coming-soon" title="Coming soon" count={comingSoon.length} />
          <p className="mt-1 text-sm text-foreground-muted">
            Not available yet. They appear above once they can be connected.
          </p>
        </div>
        <div role="group" aria-label="Coming soon connectors" className={GRID}>
          {comingSoon.map(card)}
        </div>
      </section>
    </div>
  );
}

const GRID = 'grid grid-cols-[repeat(auto-fill,minmax(320px,1fr))] gap-3';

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
        card.experimental && !card.comingSoon ? (
          <Badge
            variant="outline"
            className="shrink-0 gap-1 border-border-warning text-foreground-warning"
          >
            <FlaskConical className="size-3" aria-hidden />
            Experimental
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
