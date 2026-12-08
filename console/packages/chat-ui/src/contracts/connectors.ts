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

/**
 * Said before someone signs in through the server's own app while the
 * vendor is still reviewing it, so its consent page warns that it is
 * unverified (`app_in_review`).
 */
export function appInReviewNote(vendor: string): string {
  return `${vendor} is still verifying Switch's app, so its sign-in page will say ${vendor} hasn't verified this app. Choose Advanced, then the "Go to …" link under it to continue.`;
}

export type ConnectorTone = 'muted' | 'problem' | 'good';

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

/** One connector's card in the catalog, its state worded by the app. */
export type ConnectorCardView = {
  slug: string;
  name: string;
  description: string;
  /** The muted line beside its badge: its category, or more. */
  meta: string;
  /** Not built yet: listed in a section of its own, and opening nothing. */
  comingSoon: boolean;
  /** Can't be used here as things stand: listed after the usable ones in its section. */
  blocked: boolean;
  /** Its state, where the control does not already say it. */
  badge: { label: string; tone: ConnectorTone } | null;
  /** Why, under the badge; null when the badge says it all. */
  detail: string | null;
  quick: ConnectorQuickAction;
  /** Its control's action is under way. */
  busy: boolean;
};

export type ConnectorIconSize = 'md' | 'lg' | 'xl';

/** A connector's logo on its tile, drawn by the app from its own marks. */
export type ConnectorIcon = ComponentType<{ slug: string; name: string; size: ConnectorIconSize }>;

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
