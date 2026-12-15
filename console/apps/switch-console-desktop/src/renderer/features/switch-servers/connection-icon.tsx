import { coerceRawSvgContent } from '@renderer/utils/mcp-icon-data';
import { connectionMonogram } from './connections-filter';

// Brand logos for the connection catalog, keyed by the catalog slug. Provenance
// and licensing for each file is in `assets/images/connections/NOTICE.md`.
const svgs = import.meta.glob('../../../assets/images/connections/*.svg', {
  query: '?raw',
  eager: true,
});

const svgBySlug = new Map(
  Object.entries(svgs)
    .map(([path, data]) => [
      path
        .split('/')
        .pop()!
        .replace(/\.svg$/, ''),
      coerceRawSvgContent(data),
    ])
    .filter((entry): entry is [string, string] => typeof entry[1] === 'string')
);

// The single-colour marks draw in `currentColor`. Each takes its official brand
// colour, except on the theme where that colour would vanish into the tile: there
// it uses the one-colour black or white version the brand's guidelines provide.
// Canva, Google, Microsoft 365 and Salesforce ship their own full-colour marks, which
// read on both themes, and need no entry.
const MARK_COLOR: Record<string, string> = {
  github: 'text-foreground',
  notion: 'text-foreground',
  vercel: 'text-foreground',
  linear: 'text-[#5E6AD2]',
  asana: 'text-[#F06A6A]',
  gitlab: 'text-[#FC6D26]',
  atlassian: 'text-[#0052CC] emdark:text-foreground',
  bitbucket: 'text-[#0052CC] emdark:text-foreground',
  box: 'text-[#0061D5] emdark:text-foreground',
  datadog: 'text-[#632CA6] emdark:text-foreground',
  sentry: 'text-[#362D59] emdark:text-foreground',
  'new-relic': 'text-foreground emdark:text-[#1CE783]',
  airtable: 'text-foreground emdark:text-[#18BFFF]',
  pagerduty: 'text-[#06AC38]',
  grafana: 'text-[#F46800]',
  supabase: 'text-[#3FCF8E]',
  cloudflare: 'text-[#F38020]',
  stripe: 'text-[#635BFF]',
  shopify: 'text-[#7AB55C]',
  hubspot: 'text-[#FF7A59]',
  clickup: 'text-[#7B68EE]',
  trello: 'text-[#0052CC] emdark:text-foreground',
  dropbox: 'text-[#0061FF] emdark:text-foreground',
  snowflake: 'text-[#29B5E8]',
  bigquery: 'text-[#669DF6]',
  intercom: 'text-foreground emdark:text-[#6AFDEF]',
  zendesk: 'text-[#03363D] emdark:text-foreground',
  calendly: 'text-[#006BFF] emdark:text-foreground',
  zoom: 'text-[#0B5CFF] emdark:text-foreground',
  miro: 'text-[#050038] emdark:text-foreground',
};

export function hasConnectionIcon(slug: string): boolean {
  return svgBySlug.has(slug);
}

const TILE_SIZE = {
  sm: { tile: 'size-5 rounded text-[10px]', mark: 'size-3.5' },
  md: { tile: 'size-9 rounded-md text-sm', mark: 'size-6' },
  lg: { tile: 'size-11 rounded-lg text-base', mark: 'size-7' },
  xl: { tile: 'size-16 rounded-xl text-2xl', mark: 'size-10' },
} as const;

/** A connection's brand logo on a neutral tile (a custom connector's own), or its monogram for a slug this build has no logo for. */
export function ConnectionIcon({
  slug,
  name,
  size = 'md',
  iconUrl,
}: {
  slug: string;
  name: string;
  /** The tile's size: the catalog's lists use `md`. */
  size?: keyof typeof TILE_SIZE;
  /** Its own logo, a custom connector's `data:` URL, drawn in place of a bundled one. */
  iconUrl?: string | null;
}) {
  const svg = svgBySlug.get(slug);
  const { tile, mark } = TILE_SIZE[size];
  return (
    <span
      aria-hidden
      className={`flex shrink-0 items-center justify-center bg-background-2 font-semibold tracking-tight text-foreground/85 ${tile}`}
    >
      {iconUrl ? (
        <img src={iconUrl} alt="" className={mark} />
      ) : svg ? (
        <span
          className={`${mark} ${MARK_COLOR[slug] ?? ''}`}
          // Bundled brand assets, not user input.
          dangerouslySetInnerHTML={{ __html: svg.replace('<svg ', '<svg class="size-full" ') }}
        />
      ) : (
        connectionMonogram(name)
      )}
    </span>
  );
}
