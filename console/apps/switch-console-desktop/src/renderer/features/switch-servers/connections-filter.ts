import type { ConnectionCatalogEntry } from '@shared/core/switch-servers/connection-catalog';

export function filterConnections(
  connections: ConnectionCatalogEntry[],
  query: string
): ConnectionCatalogEntry[] {
  const needle = query.trim().toLocaleLowerCase();
  // One others replace is listed only while the person still has a
  // connection to it, working or not.
  const offered = connections.filter(
    (connection) =>
      connection.replaced_by.length === 0 ||
      (connection.status !== 'not_connected' && connection.status !== 'coming_soon')
  );
  const matches = needle
    ? offered.filter(
        (connection) =>
          connection.name.toLocaleLowerCase().includes(needle) ||
          (connection.category ?? '').toLocaleLowerCase().includes(needle)
      )
    : offered;
  // Custom connectors lead the built-in ones, as the web dashboard lists them.
  return [...matches].sort(
    (a, b) =>
      Number(b.enabled) - Number(a.enabled) || Number(b.custom !== null) - Number(a.custom !== null)
  );
}

export function connectionMonogram(name: string): string {
  return name
    .split(/[\s-]+/)
    .filter((word) => /^\p{L}/u.test(word))
    .slice(0, 2)
    .map((word) => word[0]?.toLocaleUpperCase())
    .join('');
}
