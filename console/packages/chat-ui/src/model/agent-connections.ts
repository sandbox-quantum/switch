import type { GrantableService, ServiceGrant, ServiceGrants } from '../contracts/service-grants';
import { ownerOnlyPolicy } from './owner-policy';
import {
  accountChangedNote,
  grantCardNote,
  grantStands,
  serviceBlockedReason,
} from './service-grants';

/**
 * One card on an agent's Connectors tab. GitHub's grant names repositories;
 * an on/off service hands the agent the owner's own token; `other` is a grant
 * on a service this page has nothing to change on, which can only be removed.
 */
export type AgentConnectionCard = {
  slug: string;
  name: string;
  kind: 'github' | 'on-off' | 'other';
  /** Its catalog entry; null for a grant whose service the catalog no longer lists. */
  service: GrantableService | null;
  grant: ServiceGrant | null;
};

const GITHUB = 'github';

/** A service this page can grant: GitHub, or one whose agents use the owner's own token. */
function grantable(service: GrantableService): boolean {
  return (
    service.enabled &&
    service.status !== 'coming_soon' &&
    (service.slug === GITHUB || service.pass_through)
  );
}

/**
 * Whether connecting the service from Connectors would let it be turned on
 * here: the server can connect it and hand it to agents, and the workspace
 * has it on. Connectors says why any other can't be.
 */
function connectableHere(service: GrantableService): boolean {
  return service.connectable && serviceBlockedReason(service) === null;
}

/**
 * The cards on an agent's Connectors tab, in catalog order: every service
 * the owner has connected that a grant can be made on, and every grant the
 * agent holds, whatever its connection's state, so a grant is never hidden.
 * `unconnected` lists the grantable services the owner has not connected and
 * could connect to turn on here; one the server or the workspace stops, or
 * one other services replace, is left out, as it is not offered to connect.
 */
export function agentConnectionCards(
  services: readonly GrantableService[],
  grants: readonly ServiceGrant[]
): { cards: AgentConnectionCard[]; unconnected: UnconnectedService[] } {
  const grantOf = (slug: string) => grants.find((grant) => grant.service === slug) ?? null;
  const cards: AgentConnectionCard[] = [];
  const unconnected: UnconnectedService[] = [];
  for (const service of services) {
    const grant = grantOf(service.slug);
    const offered = grantable(service);
    if (grant === null && !offered) continue;
    if (grant === null && service.status === 'not_connected') {
      if (connectableHere(service) && service.replaced_by.length === 0)
        unconnected.push({ slug: service.slug, name: service.name });
      continue;
    }
    cards.push({
      slug: service.slug,
      name: service.name,
      kind: !offered
        ? 'other'
        : service.slug === GITHUB && !service.pass_through
          ? 'github'
          : 'on-off',
      service,
      grant,
    });
  }
  for (const grant of grants) {
    if (services.some((service) => service.slug === grant.service)) continue;
    cards.push({ slug: grant.service, name: grant.name, kind: 'other', service: null, grant });
  }
  return { cards, unconnected };
}

/** A leveled on/off grant's level, as its badge and picker name it. */
export function levelLabel(access: 'read' | 'write'): string {
  return access === 'write' ? 'Read and write' : 'Read';
}

/**
 * What is wrong with the card's grant, where something is: the badge's words,
 * and for a GitHub grant short of its repositories, which the app fixes, a
 * sentence for its drawer (`short`). A grant made as another account is
 * changed or removed from its grant card, which says so: its `short` is null.
 */
export function connectionCardTrouble(
  card: AgentConnectionCard
): { label: string; short: string | null } | null {
  if (card.service?.status === 'needs_reauthorization')
    return { label: 'Reconnect needed', short: null };
  const { grant } = card;
  if (grant === null) return null;
  if (!grantStands(grant)) return { label: 'No access', short: null };
  if (card.kind !== 'github' || !grant.reach) return null;
  const { state, repositories } = grant.reach;
  const reached = repositories.filter((repository) => repository.state === 'ok').length;
  if (state === 'partial')
    return {
      label: 'Partial access',
      short: `It reaches ${reached} of its ${repositories.length} repositories.`,
    };
  if (state === 'no_access')
    return { label: 'No access', short: "It can't reach any of its repositories now." };
  return null;
}

/**
 * What a standing on/off grant of `service` reaches. A leveled grant reaches
 * its own level; any other hands the agent the connection's own token, at the
 * level the owner connected at, or at no level Switch knows (a pasted key):
 * On. Either is Read where the server lets agents read only, or the owner
 * connected at Read. The card and its drawer both say it.
 */
export function onOffGrantLabel(service: GrantableService | null, grant: ServiceGrant): string {
  const level = service?.grant_levels ? grant.access : (service?.consent ?? null);
  if (level === null) return 'On';
  return levelLabel(service?.read_only_reason || service?.consent === 'read' ? 'read' : level);
}

/** The card's badge: what the agent has of the service now. */
export function connectionCardStatus(card: AgentConnectionCard): string {
  if (card.grant === null || !grantStands(card.grant)) return 'Off';
  if (card.kind === 'on-off') return onOffGrantLabel(card.service, card.grant);
  return card.grant.access === 'write' ? 'Read and push' : 'Read';
}

/**
 * Why the server or the workspace stops the card's service, whatever its
 * grant; null when neither does, or when the catalog no longer lists it.
 * The card and its drawer both say it.
 */
export function connectionCardBlockedReason(card: AgentConnectionCard): string | null {
  return card.service === null ? null : serviceBlockedReason(card.service);
}

/**
 * The card's one line: why the server or the workspace stops the service,
 * even for a grant that is on, which does nothing until that changes; that a
 * grant made for another account gives no access now; why a write grant
 * gets no token where the server lets agents read only; else what the grant
 * lets the agent do; else why it cannot be turned on; else what the service
 * is.
 */
export function connectionCardDetail(card: AgentConnectionCard): string {
  const { grant, service } = card;
  const blocked = connectionCardBlockedReason(card);
  if (blocked !== null) return blocked;
  if (grant) {
    if (!grantStands(grant))
      return card.kind === 'on-off'
        ? accountChangedNote(card.name)
        : grantCardNote(grant, card.kind === 'github');
    if (service?.status === 'needs_reauthorization')
      return `Your ${service.name} sign-in expired. Reconnect it to restore access.`;
    if (grant.access === 'write' && service?.read_only_reason) return service.read_only_reason;
    return grant.summary;
  }
  if (service === null) return '';
  if (service.status === 'needs_reauthorization')
    return `Your ${service.name} connection needs reconnecting. Reconnect it from Connectors.`;
  return service.description;
}

/** Whether the owner has not connected anything yet, working or not. */
export function noConnectorsSetUp(services: readonly GrantableService[]): boolean {
  return services.every(
    (service) => service.status === 'not_connected' || service.status === 'coming_soon'
  );
}

/** A service the owner could connect to turn on here, shown as a chip that opens it in Connectors. */
export type UnconnectedService = { slug: string; name: string };

/** The line over the chips of the services not connected yet; null when there are none. */
export function unconnectedNote(services: readonly UnconnectedService[]): string | null {
  if (services.length === 0) return null;
  return services.length === 1
    ? 'Not connected yet. Connect it in Connectors to turn it on here.'
    : 'Not connected yet. Connect one in Connectors to turn it on here.';
}

/** Whether to warn that anyone who can address the agent can use its grants. */
export function showsOwnerOnlyWarning(grants: ServiceGrants): boolean {
  return grants.addressing_open && grants.grants.length > 0;
}

/** The warning shown with {@link showsOwnerOnlyWarning}. */
export function ownerOnlyWarningText(label: string): string {
  return `Anyone who can address ${label} can have it use these grants. Owner-only stops that: only you can address it. It still reads what others write in shared rooms and posts results there.`;
}

/** What "Make owner-only" asks the server for: its owner alone, none of the owner's agents. */
export function ownerOnlyRequest(workspaceId: string, agentId: string) {
  return { workspaceId, agentId, policy: ownerOnlyPolicy() };
}
