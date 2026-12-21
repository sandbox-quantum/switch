import { failureText } from '@switch-console/switch-client/model/failures';
import { useMutation } from '@tanstack/react-query';
import { ArrowRight, ChevronRight, TriangleAlert, X } from 'lucide-react';
import { type ReactNode, useEffect, useRef, useState } from 'react';
import { type ConnectorIcon, TONE_BADGE, customTags } from '../contracts/connectors';
import type {
  DestructiveMode,
  GrantGitHub,
  GrantableService,
  ServiceGrant,
  ServiceGrants,
  ToolLevels,
} from '../contracts/service-grants';
import {
  type AgentConnectionCard,
  agentConnectionCards,
  connectionCardBlockedReason,
  connectionCardDetail,
  connectionCardStatus,
  connectionCardTrouble,
  noConnectorsSetUp,
  ownerOnlyWarningText,
  showsOwnerOnlyWarning,
  unconnectedNote,
} from '../model/agent-connections';
import { cn } from '../model/cn';
import {
  CLOUD_GITHUB_GRANT_NOTES,
  GITHUB_GRANT_NOTES,
  REMOVED_GRANT_NOTE,
} from '../model/service-grants';
import { Alert, AlertAction, AlertDescription, AlertTitle } from '../primitives/alert';
import { Badge } from '../primitives/badge';
import { Button } from '../primitives/button';
import { Spinner } from '../primitives/spinner';
import { canReconnectForWrite } from './connect-level-choice';
import { ServerPage } from './server-page';
import { GrantCard, OnOffGrant, isReconnectError } from './service-grants';

type Access = 'read' | 'write';

const DRAWER_WIDTH = 480;

/**
 * The service followed out of an agent's tab, by its chip or the link to
 * its page: back on that tab, its drawer opens once the service
 * is a card there, so turning it on is the next step. Kept for the browser
 * tab, since a web sign-in leaves the page and loads it again. It is taken
 * when it opens the drawer, and forgotten after `FOLLOWED_FOR_MS`, so a visit
 * long after opens nothing.
 */
const FOLLOWED_CHIP = 'switch.agent-connections.followed-chip';
const FOLLOWED_FOR_MS = 10 * 60 * 1000;

type Followed = { agent: string; slug: string; at: number };

/** Notes that `slug` was followed out of the tab of the agent `agentId`. */
function keepFollowedConnector(agentId: string, slug: string): void {
  const followed: Followed = { agent: agentId, slug, at: Date.now() };
  sessionStorage.setItem(FOLLOWED_CHIP, JSON.stringify(followed));
}

function readFollowed(): Followed | null {
  const raw = sessionStorage.getItem(FOLLOWED_CHIP);
  if (raw === null) return null;
  try {
    const followed = JSON.parse(raw) as Followed;
    if (typeof followed.at === 'number' && Date.now() - followed.at <= FOLLOWED_FOR_MS)
      return followed;
  } catch {
    // Not one this page wrote: dropped below.
  }
  sessionStorage.removeItem(FOLLOWED_CHIP);
  return null;
}

/** A read the page waits on, as the app's query gives it. */
export type AgentConnectionsRead<T> = {
  data: T | undefined;
  isPending: boolean;
  isError: boolean;
  error: unknown;
};

/** What the app's own GitHub repository form is handed, to change or make a GitHub grant. */
export type GitHubGrantFormProps = {
  current: ServiceGrant | null;
  /** Why the server's App lets agents read only; null where pushing can be granted. */
  readOnlyReason: string | null;
  busy: boolean;
  onCancel: (() => void) | null;
  onSave: (access: Access, resources: Record<string, unknown>) => void;
};

/**
 * An agent's Connectors tab: one card per service its owner has connected,
 * and a drawer to grant or change one. The drawer sits over the page rather
 * than replacing it: picking a service is a look, not a move. `cloud` is for
 * a cloud agent, whose sessions have no GitHub sign-in of their own and run
 * on no machine of the owner's.
 *
 * The app reads the grants, its services and GitHub, and makes each change;
 * a change resolves once the grants it shows are read again, with the warning
 * the server left, if any. GitHub's repository form is the app's own, and
 * so is fixing a GitHub grant short of its repositories (`fixAccess`, null
 * where the app has no way to).
 */
export function AgentConnectionsTab({
  agentId,
  agentName: label,
  cloud,
  Icon,
  grants,
  services,
  github,
  setGrant,
  removeGrant,
  makeOwnerOnly,
  openConnectors,
  openConnector,
  renderGitHubForm,
  fixAccess,
  readToolLevels,
}: {
  /** The agent's id in Switch. */
  agentId: string;
  agentName: string;
  cloud: boolean;
  Icon: ConnectorIcon;
  /** Null when they are not the viewer's: only an agent's owner sees its grants. */
  grants: AgentConnectionsRead<ServiceGrants | null>;
  services: AgentConnectionsRead<GrantableService[]>;
  github: GrantGitHub | undefined;
  setGrant: (
    service: string,
    access: Access | null,
    resources: Record<string, unknown>,
    destructive?: { mode: DestructiveMode; allowedTools: string[] }
  ) => Promise<string | null>;
  removeGrant: (service: string) => Promise<string | null>;
  makeOwnerOnly: () => Promise<void>;
  openConnectors: () => void;
  /** Opens one service's page in Connectors, to connect it or change its connection. */
  openConnector: (slug: string) => void;
  renderGitHubForm: (form: GitHubGrantFormProps) => ReactNode;
  fixAccess: ((grant: ServiceGrant) => void) | null;
  /** What each level of a service offers, read from its vendor. */
  readToolLevels: (service: string) => Promise<ToolLevels>;
}) {
  const [openSlug, setOpenSlug] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [editing, setEditing] = useState(false);

  const change = useMutation({
    mutationFn: async (run: () => Promise<string | null | void>) => run(),
    onSuccess: (warning) => {
      setNotice(warning ?? null);
      setEditing(false);
    },
  });
  const set = (
    service: string,
    access: Access | null,
    resources: Record<string, unknown>,
    destructive?: { mode: DestructiveMode; allowedTools: string[] }
  ) => change.mutate(() => setGrant(service, access, resources, destructive));
  const remove = (service: string) =>
    change.mutate(async () => {
      const warning = await removeGrant(service);
      return [warning, cloud ? null : REMOVED_GRANT_NOTE].filter(Boolean).join(' ') || null;
    });
  const open = (slug: string | null) => {
    change.reset();
    setNotice(null);
    setEditing(false);
    setOpenSlug(slug);
  };
  const follow = (slug: string) => {
    keepFollowedConnector(agentId, slug);
    openConnector(slug);
  };
  // Taken only once it is a card: a list read before it was connected leaves
  // it for the list read after.
  useEffect(() => {
    if (!grants.data || services.isPending || services.isError) return;
    const followed = readFollowed();
    if (followed === null || followed.agent !== agentId) return;
    const { cards } = agentConnectionCards(services.data ?? [], grants.data.grants);
    if (!cards.some((card) => card.slug === followed.slug)) return;
    sessionStorage.removeItem(FOLLOWED_CHIP);
    setOpenSlug(followed.slug);
  }, [agentId, grants.data, services.data, services.isPending, services.isError]);

  const page = (children: ReactNode) => (
    <ServerPage
      width={900}
      title="Connectors"
      description={`What ${label} may use of your own connectors.`}
    >
      {children}
    </ServerPage>
  );
  if (grants.isPending)
    return page(
      <p className="flex items-center gap-2 text-sm">
        <Spinner /> Loading service access…
      </p>
    );
  if (grants.isError)
    return page(
      <p role="alert" className="text-sm text-destructive">
        {failureText(grants.error, 'Could not load service access.')}
      </p>
    );
  if (!grants.data) return page(null);
  const current = grants.data;
  const servicesLoaded = !services.isPending && !services.isError;
  const { cards, unconnected } = agentConnectionCards(services.data ?? [], current.grants);
  const note = unconnectedNote(unconnected);
  // Only worth pointing at Connectors when connecting there would offer something here.
  const noneSetUp = servicesLoaded && note !== null && noConnectorsSetUp(services.data ?? []);
  const opened = cards.find((card) => card.slug === openSlug) ?? null;
  const blocked = opened === null ? null : connectionCardBlockedReason(opened);
  const trouble = opened === null ? null : connectionCardTrouble(opened);

  return (
    <div className="relative flex min-h-0 flex-1 flex-col">
      {page(
        <>
          {showsOwnerOnlyWarning(current) && (
            <Alert variant="warning">
              <AlertDescription>{ownerOnlyWarningText(label)}</AlertDescription>
              <AlertAction>
                <Button
                  size="sm"
                  variant="outline"
                  disabled={change.isPending}
                  onClick={() => change.mutate(makeOwnerOnly)}
                >
                  Make owner-only
                </Button>
              </AlertAction>
            </Alert>
          )}
          {change.isError && opened === null && (
            <p role="alert" className="text-sm text-destructive">
              {failureText(change.error, 'Could not make the agent owner-only.')}
            </p>
          )}
          {services.isError && (
            <p role="alert" className="text-sm text-destructive">
              {failureText(services.error, 'Could not load your connectors.')}
            </p>
          )}
          {services.isPending ? (
            <p className="flex items-center gap-2 text-sm">
              <Spinner /> Loading your connectors…
            </p>
          ) : (
            cards.length > 0 && (
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                {cards.map((card) => (
                  <ConnectionCard
                    key={card.slug}
                    Icon={Icon}
                    card={card}
                    selected={card.slug === openSlug}
                    onOpen={() => open(card.slug)}
                  />
                ))}
              </div>
            )
          )}
          {servicesLoaded && cards.length === 0 && note === null && (
            <p className="text-sm text-foreground-muted">
              No service here can be turned on for {label} yet.
            </p>
          )}
          {noneSetUp ? (
            <div className="flex items-center gap-3 rounded-lg border border-dashed border-border p-4">
              <p className="min-w-0 flex-1 text-sm text-foreground-muted">
                You have no connectors set up yet. Connect a service to turn it on for {label}.
              </p>
              <Button variant="outline" size="sm" onClick={openConnectors}>
                Set up connectors
                <ArrowRight className="size-3.5" />
              </Button>
            </div>
          ) : (
            note && (
              <div className="flex flex-col gap-2">
                <p className="text-sm text-foreground-muted">{note}</p>
                <ul aria-label="Not connected" className="flex flex-wrap gap-2">
                  {unconnected.map((service) => (
                    <li key={service.slug}>
                      <button
                        type="button"
                        onClick={() => follow(service.slug)}
                        className="focus-visible:ring-ring inline-flex items-center gap-1.5 rounded-full border border-border py-1 pr-2.5 pl-1 text-xs text-foreground hover:bg-background-2 focus-visible:ring-2 focus-visible:outline-none"
                      >
                        <Icon slug={service.slug} name={service.name} size="sm" />
                        {service.name}
                        <ChevronRight className="size-3 text-foreground-muted" aria-hidden />
                      </button>
                    </li>
                  ))}
                </ul>
              </div>
            )
          )}
        </>
      )}
      {opened && (
        <ConnectionDrawer key={opened.slug} Icon={Icon} card={opened} onClose={() => open(null)}>
          {change.isError && !(opened.kind === 'on-off' && isReconnectError(change.error)) && (
            <p role="alert" className="text-xs text-destructive">
              {failureText(change.error, `Could not change its ${opened.name} access.`)}
            </p>
          )}
          {notice && <p className="text-xs text-foreground-muted">{notice}</p>}
          {/* An on/off service says it under its switch. */}
          {blocked !== null && opened.kind !== 'on-off' && (
            <p className="text-sm text-foreground-muted">{blocked}</p>
          )}
          {opened.kind === 'on-off' && opened.service && (
            <OnOffGrant
              service={opened.service}
              grant={opened.grant}
              agentName={label}
              busy={change.isPending}
              hideTitle
              onTurnOn={(access) => set(opened.slug, access, {})}
              onTurnOff={() => remove(opened.slug)}
              onSetDestructive={(mode, allowedTools) =>
                set(opened.slug, 'write', {}, { mode, allowedTools })
              }
              onReconnect={() => follow(opened.slug)}
              reconnectRequired={change.isError && isReconnectError(change.error)}
              readToolLevels={() => readToolLevels(opened.slug)}
            />
          )}
          {opened.kind === 'on-off' &&
            opened.service &&
            opened.service.status !== 'needs_reauthorization' &&
            !(change.isError && isReconnectError(change.error)) &&
            canReconnectForWrite(opened.service) && (
              <ReadOnlyConnection name={opened.name} onOpen={() => follow(opened.slug)} />
            )}
          {opened.kind === 'github' && (
            <>
              {opened.grant && trouble?.short && (
                <Alert className="border-border *:[svg]:text-foreground-warning">
                  <TriangleAlert aria-hidden />
                  <AlertTitle>{trouble.label}</AlertTitle>
                  <AlertDescription>
                    {fixAccess
                      ? trouble.short
                      : `${trouble.short} Fix it from GitHub's page under Connectors on the web dashboard.`}
                  </AlertDescription>
                  {fixAccess && (
                    <AlertAction>
                      <Button
                        size="sm"
                        variant="outline"
                        disabled={change.isPending}
                        onClick={() => opened.grant && fixAccess(opened.grant)}
                      >
                        Fix access
                      </Button>
                    </AlertAction>
                  )}
                </Alert>
              )}
              {opened.grant && (
                <GrantCard
                  grant={opened.grant}
                  github={github}
                  busy={change.isPending}
                  onChange={blocked !== null ? null : () => setEditing(true)}
                  removeNote={cloud ? null : REMOVED_GRANT_NOTE}
                  onRemove={() => remove('github')}
                />
              )}
              {blocked === null &&
                (editing || !opened.grant) &&
                renderGitHubForm({
                  current: opened.grant,
                  readOnlyReason: opened.service?.read_only_reason ?? null,
                  busy: change.isPending,
                  onCancel: opened.grant ? () => setEditing(false) : null,
                  onSave: (access, resources) => set('github', access, resources),
                })}
              <ul className="list-disc space-y-1 pl-5 text-xs text-foreground-muted">
                {(cloud ? CLOUD_GITHUB_GRANT_NOTES : GITHUB_GRANT_NOTES).map((line) => (
                  <li key={line}>{line}</li>
                ))}
              </ul>
            </>
          )}
          {opened.kind === 'other' && opened.grant && (
            <GrantCard
              grant={opened.grant}
              github={github}
              busy={change.isPending}
              onChange={null}
              removeNote={cloud ? null : REMOVED_GRANT_NOTE}
              onRemove={() => remove(opened.slug)}
            />
          )}
        </ConnectionDrawer>
      )}
    </div>
  );
}

/**
 * A connection made at Read holds every agent with the service on to Read.
 * Its level is the connection's, changed on its page, where the change is
 * said to reach every such agent: never from one agent's tab.
 */
function ReadOnlyConnection({ name, onOpen }: { name: string; onOpen: () => void }) {
  return (
    <p className="text-sm text-foreground-muted">
      Your {name} connection allows only Read.{' '}
      <button
        type="button"
        onClick={onOpen}
        className="text-foreground underline underline-offset-2"
      >
        Change it on the {name} page
      </button>
    </p>
  );
}

/** What the agent has of the service now, or what is wrong with its grant, with a warning mark. */
function CardBadge({ card }: { card: AgentConnectionCard }) {
  const trouble = connectionCardTrouble(card);
  if (trouble === null) return <Badge variant="outline">{connectionCardStatus(card)}</Badge>;
  return (
    <Badge variant="outline" className="gap-1">
      <TriangleAlert aria-hidden className="size-3 text-foreground-warning" />
      {trouble.label}
    </Badge>
  );
}

function ConnectionCard({
  Icon,
  card,
  selected,
  onOpen,
}: {
  Icon: ConnectorIcon;
  card: AgentConnectionCard;
  selected: boolean;
  onOpen: () => void;
}) {
  const custom = card.service?.custom;
  return (
    <button
      type="button"
      onClick={onOpen}
      aria-expanded={selected}
      className={cn(
        'flex w-full items-start gap-3 rounded-lg border p-4 text-left transition-colors',
        'focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none',
        selected ? 'border-foreground/30 bg-background-2' : 'border-border hover:bg-background-2'
      )}
    >
      <Icon slug={card.slug} name={card.name} size="md" iconUrl={custom?.icon_data_url} />
      <span className="flex min-w-0 flex-1 flex-col items-start gap-1.5">
        <span className="flex w-full min-w-0 items-center gap-2">
          <span className="min-w-0 flex-1 truncate text-sm font-medium">{card.name}</span>
          {custom &&
            customTags(custom).map((tag) => (
              <Badge key={tag.label} variant={TONE_BADGE[tag.tone]}>
                {tag.label}
              </Badge>
            ))}
          <CardBadge card={card} />
          <ChevronRight className="size-4 shrink-0 text-foreground-muted" aria-hidden />
        </span>
        <span className="text-sm text-foreground-muted">{connectionCardDetail(card)}</span>
      </span>
    </button>
  );
}

/**
 * The drawer over the page's right edge. It is not modal: the cards stay in
 * view, focus moves in when it opens and back to its card when it closes, and
 * Escape closes it wherever focus is.
 */
function ConnectionDrawer({
  Icon,
  card,
  onClose,
  children,
}: {
  Icon: ConnectorIcon;
  card: AgentConnectionCard;
  onClose: () => void;
  children: ReactNode;
}) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const opener = document.activeElement;
    ref.current?.focus();
    return () => {
      if (opener instanceof HTMLElement) opener.focus();
    };
  }, []);
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose]);

  return (
    <div
      ref={ref}
      role="dialog"
      aria-label={card.name}
      tabIndex={-1}
      style={{ width: DRAWER_WIDTH, maxWidth: '100%' }}
      className="absolute inset-y-0 right-0 z-20 flex flex-col border-l border-border bg-background shadow-lg focus:outline-none"
    >
      <div className="flex shrink-0 items-center gap-2 border-b border-border p-3 pl-4">
        <Icon
          slug={card.slug}
          name={card.name}
          size="md"
          iconUrl={card.service?.custom?.icon_data_url}
        />
        <div className="flex min-w-0 flex-1 items-center gap-2">
          <h3 className="truncate text-sm font-semibold">{card.name}</h3>
          {card.service?.beta && (
            <Badge
              variant="outline"
              className="shrink-0 border-border-warning text-foreground-warning"
            >
              Beta
            </Badge>
          )}
        </div>
        <Button
          variant="ghost"
          size="sm"
          className="size-7 p-0"
          aria-label={`Close ${card.name}`}
          onClick={onClose}
        >
          <X className="size-4" />
        </Button>
      </div>
      <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto p-4">{children}</div>
    </div>
  );
}
