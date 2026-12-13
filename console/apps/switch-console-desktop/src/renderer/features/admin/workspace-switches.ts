import type {
  ConnectionCatalogEntry,
  WorkspaceService,
} from '@shared/core/switch-servers/connection-catalog';

export type SwitchTile = {
  service: WorkspaceService;
  /** The catalog's category; null while the catalog is not read, or lists no such service. */
  category: string | null;
};

/**
 * The workspace's switches as tiles, narrowed by the search, in the server's
 * order. The order never follows the switches' state, so a tile stays where
 * it was when it is flipped. The category comes from the catalog, which the
 * switches' own list does not carry.
 */
export function switchTiles(
  services: WorkspaceService[],
  catalog: ConnectionCatalogEntry[] | undefined,
  query: string
): SwitchTile[] {
  const categories = new Map(catalog?.map((entry) => [entry.slug, entry.category]));
  const needle = query.trim().toLocaleLowerCase();
  return services
    .map((service) => ({ service, category: categories.get(service.slug) ?? null }))
    .filter(
      ({ service, category }) =>
        !needle ||
        [service.name, category ?? ''].some((text) => text.toLocaleLowerCase().includes(needle))
    );
}

/**
 * Who a switch reaches: the members who have connected the service, and the
 * agents using it; null when the server doesn't say, as for anyone but an admin.
 */
export function switchStanding(
  service: Pick<WorkspaceService, 'connected_members' | 'granted_agents'>
): string | null {
  const members = service.connected_members;
  const agents = service.granted_agents;
  if (members === null || agents === null) return null;
  if (members === 0 && agents === 0) return 'Nobody has connected it yet';
  const connected = `${members} ${members === 1 ? 'member' : 'members'} connected`;
  const using = `${agents} ${agents === 1 ? 'agent uses' : 'agents use'} it`;
  return `${connected} · ${using}`;
}

/**
 * What a service others replace says under its switch: the switch reaches
 * only the connections made to it before them, and each of them is turned on
 * or off by itself. Null for any other service.
 */
export function replacedNote(
  service: Pick<WorkspaceService, 'name' | 'replaced_by'>,
  services: Pick<WorkspaceService, 'slug' | 'name'>[]
): string | null {
  const names = service.replaced_by
    .map((slug) => services.find((entry) => entry.slug === slug)?.name)
    .filter((name): name is string => name !== undefined);
  if (names.length === 0) return null;
  // "Google Drive, Docs and Sheets": the vendor named once where every name starts with it.
  const vendor = `${names[0]!.split(' ')[0]} `;
  const short = names.every((name) => name.startsWith(vendor) && name.length > vendor.length)
    ? [names[0]!, ...names.slice(1).map((name) => name.slice(vendor.length))]
    : names;
  const listed =
    short.length === 1 ? short[0] : `${short.slice(0, -1).join(', ')} and ${short.at(-1)}`;
  return `Turning this off affects only existing ${service.name} connections. Turn ${listed} on or off separately.`;
}

/**
 * A service the server says can never work here: switched off on the server,
 * needs https the server lacks, a key that never expires, or coming soon.
 * Excludes operator-fixable codes (app_not_set_up, needs_public_url) where
 * the admin may turn it on before setup.
 */
export function cannotWorkOnThisServer(code: string | null): boolean {
  return (
    code === 'switched_off' ||
    code === 'needs_https' ||
    code === 'key_never_expires' ||
    code === 'coming_soon'
  );
}
