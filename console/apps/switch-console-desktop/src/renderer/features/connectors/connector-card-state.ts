import {
  type ConnectorCardView,
  type ConnectorFix,
  type ConnectorTone,
  customCardView,
} from '@switch-console/chat-ui/contracts/connectors';
import type { ConnectionCatalogEntry } from '@shared/core/switch-servers/connection-catalog';
import type { ConnectorAppsPage } from '@shared/core/switch-servers/dashboard-pages';
import { cardQuickAction } from './connectors-catalog';

export type ConnectorCardKind =
  | 'coming_soon'
  | 'needs_setup'
  | 'unavailable'
  | 'workspace_off'
  | 'reconnect'
  | 'connected'
  | 'connect';

/**
 * What the person looking may fix: whoever {@link connectorAppSetUp} names
 * sets up the apps connectors sign in through; a workspace admin, or the
 * operator, turns a service on for the workspace.
 */
export type ConnectorViewer = {
  operator: boolean;
  administers: boolean;
  /** The server runs on this computer, so its own GitHub sign-in is at hand. */
  onThisComputer: boolean;
  appSetUp: ConnectorAppSetUp;
};

/**
 * Who sets up a connector's app. `viewer`: the person looking, in Console's
 * Admin › Apps or on a dashboard page. `organization-admin`: an admin of
 * their organization, on that dashboard page, because the server said the
 * person looking may not and its one organization's admins set the apps up.
 * `operator`: whoever runs the server. `command`: whoever runs the server,
 * with its command, because the server said the person looking may not and
 * the apps are not set up in its dashboard.
 */
export type ConnectorAppSetUp =
  | { by: 'viewer'; at: 'settings' | ConnectorAppsPage }
  | { by: 'organization-admin' }
  | { by: 'operator' }
  | { by: 'command' };

/**
 * {@link ConnectorAppSetUp} for the person looking. A server with a
 * dashboard says who may (`canManage`): its operator, or the admin of its one
 * organization, in the dashboard. To anyone else it says whether its
 * organization's admins set the apps up in the dashboard
 * (`inDashboard`) or the operator does with the command. Where it does not
 * say, or there is no dashboard (which leaves Admin › Apps), only the
 * operator may, and anyone else is told what they were before the server
 * could say.
 */
export function connectorAppSetUp({
  operator,
  servesDashboard,
  canManage,
  inDashboard,
}: {
  operator: boolean;
  servesDashboard: boolean;
  /** The server's `can_manage_connector_apps`; null where it does not say. */
  canManage: boolean | null;
  /** The server's `connector_apps_in_dashboard`; null where it does not say. */
  inDashboard: boolean | null;
}): ConnectorAppSetUp {
  const operatorOnly = (at: 'settings' | ConnectorAppsPage): ConnectorAppSetUp =>
    operator ? { by: 'viewer', at } : { by: 'operator' };
  if (!servesDashboard) return operatorOnly('settings');
  if (canManage === null) return operatorOnly('platform');
  if (canManage) return { by: 'viewer', at: 'organization-settings' };
  if (inDashboard === true) return { by: 'organization-admin' };
  return { by: 'command' };
}

export type ConnectorCardState = {
  kind: ConnectorCardKind;
  /** The card's badge. */
  label: string;
  /** Why, under the badge; null when the badge says it all. */
  detail: string | null;
  tone: ConnectorTone;
  /** What the person looking can do about it themselves; null when nothing. */
  fix: ConnectorFix | null;
};

/** A service whose app is not set up, as {@link ConnectorAppSetUp} says who sets it up. */
function appNotSetUpState(
  entry: ConnectionCatalogEntry,
  setUp: ConnectorAppSetUp
): ConnectorCardState {
  // Named where it is another connector's app (Google Docs signs in through
  // Google Workspace's), so the person knows which one to set up.
  const app = entry.app === null || entry.app.slug === entry.slug ? null : entry.app.name;
  const its = app === null ? 'its app' : `the ${app} app`;
  switch (setUp.by) {
    case 'viewer':
      return {
        kind: 'needs_setup',
        label: 'Needs setup',
        detail: `Set up ${its} once, and everyone on this server can connect ${entry.name}.`,
        tone: 'muted',
        fix: 'set_up',
      };
    case 'organization-admin':
      return {
        kind: 'unavailable',
        label: 'Unavailable',
        detail:
          app === null
            ? 'An admin of your organization sets it up in Organization settings › Connector apps.'
            : `An admin of your organization sets up ${its} in Organization settings › Connector apps.`,
        tone: 'muted',
        fix: null,
      };
    case 'command':
      return {
        kind: 'unavailable',
        label: 'Unavailable',
        detail: `Whoever runs your Switch server sets up ${its} with the switch-connector-apps command, where Switch runs.`,
        tone: 'muted',
        fix: null,
      };
    case 'operator':
      return {
        kind: 'unavailable',
        label: 'Unavailable',
        detail:
          app === null
            ? 'Ask whoever runs your Switch server to set it up.'
            : `Ask whoever runs your Switch server to set up ${its}.`,
        tone: 'muted',
        fix: null,
      };
  }
}

/**
 * Why a service can't be used here, as the person looking acts on it. The
 * server's code decides it, never its wording: a server that sends no code
 * (one from before the codes) has its reason shown as it is.
 */
function unavailableState(
  entry: ConnectionCatalogEntry,
  reason: string,
  viewer: ConnectorViewer
): ConnectorCardState {
  const unavailable = { kind: 'unavailable', label: 'Unavailable', tone: 'muted' } as const;
  switch (entry.unavailable_code) {
    case 'app_not_set_up':
      return appNotSetUpState(entry, viewer.appSetUp);
    case 'needs_https':
      return {
        ...unavailable,
        detail:
          entry.slug === 'github' && viewer.onThisComputer
            ? "GitHub needs this server's address to be https, or http at localhost or 127.0.0.1, so it can't work on this one. Agents can use this computer's own GitHub sign-in (gh or git) instead."
            : `${entry.name} needs a server with an https address, or one on this computer, so it can't work on this one.`,
        fix: null,
      };
    case 'key_never_expires':
      return { ...unavailable, label: 'Disabled by policy', detail: reason, fix: null };
    case 'needs_public_url':
      return {
        ...unavailable,
        detail: viewer.operator
          ? `${entry.name} sends people back to this server's public address. Set GATEWAY_PUBLIC_URL, then restart Switch.`
          : `${entry.name} needs the server's public address. Ask whoever runs your Switch server to set it.`,
        fix: null,
      };
    default:
      return { ...unavailable, detail: reason, fix: null };
  }
}

/**
 * The one state a connector's card shows. When several apply, the first of
 * these wins: not built yet, not usable on this server (except an app that is
 * not set up yet waits on the workspace's switch first), switched off in this
 * workspace, needing a fresh sign-in, connected, and otherwise ready to
 * connect. A server without the workspace switch sends no
 * `workspace_enabled`, which reads as on. Where the person looking can fix
 * it themselves, the state names the fix. A connection to reconnect says why
 * in the server's words, where it gives them.
 */
export function connectorCardState(
  entry: ConnectionCatalogEntry,
  viewer: ConnectorViewer
): ConnectorCardState {
  if (entry.status === 'coming_soon')
    return { kind: 'coming_soon', label: 'Coming soon', detail: null, tone: 'muted', fix: null };
  const setUpLater =
    entry.unavailable_code === 'app_not_set_up' && entry.workspace_enabled === false;
  if (entry.unavailable_reason !== null && !setUpLater)
    return unavailableState(entry, entry.unavailable_reason, viewer);
  if (entry.workspace_enabled === false)
    return entry.organization_locked
      ? {
          kind: 'workspace_off',
          label: 'Off in this workspace',
          detail: 'Set by your organization.',
          tone: 'muted',
          fix: null,
        }
      : viewer.administers
        ? {
            kind: 'workspace_off',
            label: 'Off in this workspace',
            detail: 'Turn it on so people in this workspace can connect it.',
            tone: 'muted',
            fix: 'turn_on',
          }
        : {
            kind: 'workspace_off',
            label: 'Off in this workspace',
            detail: 'Ask a workspace admin to turn it on.',
            tone: 'muted',
            fix: null,
          };
  if (entry.status === 'needs_reauthorization')
    return {
      kind: 'reconnect',
      label: 'Reconnect needed',
      detail:
        entry.reconnect_reason ??
        `Switch can no longer use your ${entry.name} connection. Connect again.`,
      tone: 'problem',
      fix: null,
    };
  if (entry.status === 'connected')
    return { kind: 'connected', label: 'Connected', detail: null, tone: 'good', fix: null };
  // Connectable without its app (GitHub by pasted token): the operator is
  // offered to set the app up, so people can sign in too.
  if (viewer.operator && entry.server_setup_needed)
    return {
      kind: 'connect',
      label: 'Not connected',
      detail: `Set up its app so people can sign in to ${entry.name}, not only paste a token.`,
      tone: 'muted',
      fix: 'set_up',
    };
  return { kind: 'connect', label: 'Not connected', detail: null, tone: 'muted', fix: null };
}

const BLOCKED: ReadonlySet<ConnectorCardKind> = new Set([
  'needs_setup',
  'unavailable',
  'workspace_off',
]);

/**
 * A catalog entry as the shared catalog draws its card: its one state, with
 * the badge only where its control does not already say it, and the control
 * {@link cardQuickAction} picks. A custom connector's says whose it is.
 */
export function connectorCardView(
  entry: ConnectionCatalogEntry,
  viewer: ConnectorViewer,
  busy: boolean
): ConnectorCardView {
  const state = connectorCardState(entry, viewer);
  // Listed only while connected, and not connected anew: it says so in
  // place of its state.
  const replaced = entry.replaced_by.length > 0;
  const usable = state.kind === 'connect' || state.kind === 'connected';
  // Reaches less than the service as a whole (an access profile's limit):
  // said before connecting and after.
  const limit = usable && !replaced ? entry.access_limit : null;
  const card: ConnectorCardView = {
    slug: entry.slug,
    name: entry.name,
    description: entry.description,
    meta: entry.category ?? '',
    category: entry.category,
    categories: entry.categories,
    comingSoon: state.kind === 'coming_soon',
    beta: Boolean(entry.beta),
    blocked: BLOCKED.has(state.kind),
    badge: replaced
      ? { label: 'Legacy', tone: 'muted' }
      : !usable
        ? { label: state.label, tone: state.tone }
        : limit !== null
          ? { label: 'Limited', tone: 'muted' }
          : null,
    detail: replaced
      ? state.kind === 'connected'
        ? 'Now separate connectors. Yours keeps working.'
        : state.kind === 'reconnect'
          ? 'Now separate connectors. Yours stopped working; connect them instead.'
          : 'Now separate connectors.'
      : (state.detail ?? limit),
    quick: cardQuickAction(entry, state),
    busy,
    iconUrl: null,
    tags: [],
  };
  return entry.custom ? customCardView(card, entry.custom) : card;
}
