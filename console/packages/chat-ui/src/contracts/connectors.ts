import type { ComponentProps, ComponentType } from 'react';

/** The one fix a card or profile offers: set the app up, or turn it on for the workspace. */
export type ConnectorFix = 'set_up' | 'turn_on';

export const FIX_LABEL = {
  set_up: 'Set up',
  turn_on: 'Turn on',
} as const satisfies Record<ConnectorFix, string>;

/** Whose registered app a sign-in goes through: the organization's own, or the server's. */
export type SignInApp = 'organization' | 'server';

/** "through Switch's app", "through your organization's app": said after how a connector signs in. */
export function throughApp(app: SignInApp): string {
  return app === 'organization' ? "through your organization's app" : "through Switch's app";
}

export type ConnectorTone = 'muted' | 'problem' | 'good';

export type ConnectorTag = { label: string; tone: ConnectorTone };

/** The badge variant for a card's tone. */
export const TONE_BADGE = {
  problem: 'destructive',
  good: 'outline',
  muted: 'secondary',
} as const satisfies Record<ConnectorTone, string>;

/**
 * A card's own control: the fix the person looking can make, a way to
 * connect in one click, a mark for a connection that is there and usable,
 * or nothing.
 */
export type ConnectorQuickAction = 'connect' | 'connected' | ConnectorFix | null;

/** One browse category from the server's connector taxonomy (`GET /service-connections`). */
export type CatalogCategory = { id: string; label: string };

/** One connector's card in the catalog, its state worded by the app. */
export type ConnectorCardView = {
  slug: string;
  name: string;
  description: string;
  /** The muted line beside its badge: its category, or more. */
  meta: string;
  /** Raw catalog category kept as a fallback when talking to an older server without `categories`. */
  category?: string | null;
  /** Server-resolved browse categories (primary first); drives filter pills and card chips. */
  categories?: readonly CatalogCategory[];
  /** Not built yet: listed in a section of its own, and opening nothing. */
  comingSoon: boolean;
  /** Active behind `beta_connectors`: shows a subtle Beta badge. */
  beta?: boolean;
  /** Can't be used here as things stand: listed after the usable ones in its section. */
  blocked: boolean;
  /** Its state, where the control does not already say it. */
  badge: ConnectorTag | null;
  /** Small tags after the badge: a custom connector's, saying so and who can use it. */
  tags: ConnectorTag[];
  /** Why, under the badge; null when the badge says it all. */
  detail: string | null;
  quick: ConnectorQuickAction;
  /** Its control's action is under way. */
  busy: boolean;
  /** A logo to draw in place of the app's own marks (a custom connector's); null for none. */
  iconUrl: string | null;
};

/**
 * A remote MCP server someone added to the workspace themselves, as
 * `GET /service-connections` describes it on its entry (`custom`, null on a
 * catalogue connector). Its icon is inline, so no app needs an authenticated
 * image request to draw it.
 */
export type CustomConnectorFacts = {
  /** `personal`: the one who added it alone; `workspace`: everyone in it. */
  audience: 'personal' | 'workspace';
  added_by: { id: string; name: string };
  added_at: string;
  url: string;
  header_name: string | null;
  header_prefix: string | null;
  icon_data_url: string | null;
  /** The person looking added it or administers the workspace. */
  can_edit: boolean;
  /** The person looking administers the workspace. */
  can_change_audience: boolean;
};

/** "Custom", then who can use it: "Only you" for one person's own, "Shared" for everyone's. */
export function customTags(custom: Pick<CustomConnectorFacts, 'audience'>): ConnectorTag[] {
  return [
    { label: 'Custom', tone: 'muted' },
    { label: custom.audience === 'workspace' ? 'Shared' : 'Only you', tone: 'good' },
  ];
}

/** How a custom connector signs in, as its page's facts say it. */
export function customSignInLabel(
  authType: 'oauth' | 'api_key' | 'none',
  custom: Pick<CustomConnectorFacts, 'url' | 'header_name'>
): string {
  if (authType === 'oauth') return `Sign in at ${new URL(custom.url).hostname}`;
  if (authType === 'api_key')
    return `API key in the ${custom.header_name ?? 'Authorization'} header`;
  return 'None';
}

/** Who can use a custom connector: only its adder sees a personal one, so that is the viewer. */
export function audienceLabel(
  custom: Pick<CustomConnectorFacts, 'audience'>,
  workspaceName: string
): string {
  return custom.audience === 'workspace' ? `Everyone in ${workspaceName}` : 'Only you';
}

/**
 * A custom connector's card: its own icon, its server's host where it has no
 * description, its tags in place of the state's badge unless that state is
 * a problem, and who added it where nothing more pressing is said.
 */
export function customCardView(
  card: ConnectorCardView,
  custom: CustomConnectorFacts
): ConnectorCardView {
  return {
    ...card,
    description: card.description || new URL(custom.url).hostname,
    iconUrl: custom.icon_data_url,
    badge: card.badge?.tone === 'problem' ? card.badge : null,
    tags: customTags(custom),
    detail: card.detail ?? `Added by ${custom.added_by.name}`,
  };
}

export type ConnectorIconSize = 'sm' | 'md' | 'lg' | 'xl';

/** A connector's logo on its tile, drawn by the app from its own marks, or from `iconUrl` where given. */
export type ConnectorIcon = ComponentType<{
  slug: string;
  name: string;
  size: ConnectorIconSize;
  iconUrl?: string | null;
}>;

/** The app's search box. */
export type ConnectorSearch = ComponentType<
  ComponentProps<'input'> & { containerClassName?: string }
>;

export type ConnectorsTab = 'yours' | 'discover';

/**
 * What the connector catalog asks of the app: its logos and search box,
 * opening a connector's page, the card controls' actions, and the way to ask
 * for a connector it does not list.
 */
export type ConnectorsHost = {
  Icon: ConnectorIcon;
  Search: ConnectorSearch;
  open: (slug: string) => void;
  setUp: (slug: string) => void;
  turnOn: (slug: string) => void;
  connect: (slug: string) => void;
  requestConnector: () => void;
};
