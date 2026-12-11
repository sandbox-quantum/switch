/**
 * What a connector others replace says under its switch: its switch reaches
 * only the connections made to it before them, and each of them is turned on
 * or off by itself. Null for any other connector.
 */
export function replacedNote(
  service: { name: string; replaced_by?: string[] },
  services: { slug: string; name: string }[],
): string | null {
  const replacements = (service.replaced_by ?? [])
    .map((slug) => services.find((entry) => entry.slug === slug)?.name)
    .filter((name): name is string => name !== undefined);
  if (replacements.length === 0) return null;
  return `Turning this off affects only people already connected to ${service.name}. Turn ${listed(replacements)} on or off separately.`;
}

/** "Google Drive, Docs and Sheets": the vendor named once where every name starts with it. */
function listed(names: string[]): string {
  const vendor = `${names[0].split(" ")[0]} `;
  const short = names.every((name) => name.startsWith(vendor) && name.length > vendor.length)
    ? [names[0], ...names.slice(1).map((name) => name.slice(vendor.length))]
    : names;
  return short.length === 1 ? short[0] : `${short.slice(0, -1).join(", ")} and ${short[short.length - 1]}`;
}
