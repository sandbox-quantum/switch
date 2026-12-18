/**
 * What the Admin page's Connector apps tab shows, decided here and only
 * displayed by the components: each app's state, the one sentence and button
 * that go with it, the order, which actions it offers, and the wording of
 * every dialog. Labels follow what Google and GitHub call things, so the
 * operator can copy values across. The gateway dashboard's Connectors page
 * keeps its own copy of the same rules (`gateway/src/pages/connector-apps/
 * connectorApps.ts`), so a change to one is made to the other.
 */
import {
  redirectUris,
  type ConnectorApp,
  type ConnectorAppField,
  type ConnectorAppImpact,
} from '@shared/core/switch-servers/connector-apps';

export type CardState = 'ready' | 'not_set_up' | 'configured' | 'attention';

export type AttentionCause =
  | 'setup_blocked'
  | 'check_failed'
  | 'unreadable'
  | 'load_error'
  | 'saved_ignored'
  | 'stale';

export type CardAction = 'set_up' | 'manage_here' | 'check' | 'update_secret' | 'enter_again';

export interface Attention {
  cause: AttentionCause;
  sentence: string;
  /** The one fix offered beside the sentence; null where there is nothing to press. */
  action: CardAction | null;
}

export type MenuAction = 'update_secret' | 'switch_app' | 'remove';

export type Audience = 'internal' | 'external';

export interface Instruction {
  text: string;
  /** Values to paste at the vendor, each offered with a copy button. */
  copy: string[];
  /** The vendor's page for this step, where it has one of its own. */
  link: { label: string; href: string } | null;
  /** Values to pick at the vendor, one per line. */
  items: string[];
  /** Fields to fill in at the vendor, as one table: a value to copy, or the values to pick. */
  fields: SetupField[];
  /** The step as an action, shown above its text; absent where the text says it all. */
  title?: string;
  /** Said after the step's link and values: what to do once they are in, or a limit to know. */
  after?: string;
}

export interface SetupField {
  label: string;
  /** One value to paste, offered with a copy button; or the choices to make there, one per line. */
  values: string[];
  copy: boolean;
}

export interface SecretField {
  name: Exclude<ConnectorAppField, 'client_id'>;
  label: string;
  /** A file the browser reads (the .pem), never shown. */
  file: boolean;
}

const GOOGLE = 'google-workspace';
const GMAIL = 'gmail';
const AIRTABLE = 'airtable';
const BIGQUERY = 'bigquery';
const GITLAB = 'gitlab';
const SALESFORCE = 'salesforce';
const ASANA = 'asana';
const SNOWFLAKE = 'snowflake';

export function vendorName(app: Pick<ConnectorApp, 'slug' | 'kind' | 'name'>): string {
  if (app.kind === 'github_app') return 'GitHub';
  if (app.slug === GOOGLE || app.slug === GMAIL || app.slug === BIGQUERY) return 'Google';
  return app.name;
}

/** "12 people in 3 workspaces", "1 person in 1 workspace". */
export function peopleIn(usage: ConnectorAppImpact): string {
  const people = usage.connected_members === 1 ? '1 person' : `${usage.connected_members} people`;
  const workspaces = usage.workspaces === 1 ? '1 workspace' : `${usage.workspaces} workspaces`;
  return `${people} in ${workspaces}`;
}

function variables(app: ConnectorApp): string {
  return app.configuration_variables.join(' and ');
}

/** Copied into Switch, and waiting for the configuration to be removed. */
export function waitingForRestart(app: ConnectorApp): boolean {
  return (
    app.source === 'configuration' &&
    app.saved_ignored &&
    app.saved_client_id !== null &&
    app.saved_client_id === app.client_id
  );
}

/** What needs the operator, most pressing first; null when nothing does. */
export function attention(app: ConnectorApp, checkFailure: string | null): Attention | null {
  // A configured app keeps working: only setting one up here is blocked.
  if (app.setup_blocked !== null && app.source !== 'configuration')
    return { cause: 'setup_blocked', sentence: app.setup_blocked, action: 'set_up' };
  if (checkFailure !== null)
    return { cause: 'check_failed', sentence: checkFailure, action: 'update_secret' };
  if (app.unreadable)
    return {
      cause: 'unreadable',
      sentence: "Switch can't read the saved secret any more.",
      action: 'enter_again',
    };
  if (app.load_error !== null)
    return { cause: 'load_error', sentence: app.load_error, action: 'enter_again' };
  if (app.saved_ignored && !waitingForRestart(app))
    return {
      cause: 'saved_ignored',
      sentence: `Saved here, but ${variables(app)} is still set, so Switch uses that. Remove it and restart Switch.`,
      action: 'manage_here',
    };
  if (app.stale_connections > 0)
    return {
      cause: 'stale',
      sentence:
        app.stale_connections === 1
          ? '1 person still needs to reconnect.'
          : `${app.stale_connections} people still need to reconnect.`,
      action: null,
    };
  return null;
}

export function cardState(app: ConnectorApp, checkFailure: string | null): CardState {
  if (attention(app, checkFailure) !== null) return 'attention';
  if (app.source === 'configuration') return 'configured';
  if (app.source === 'saved') return 'ready';
  return 'not_set_up';
}

export function stateLabel(state: CardState): string {
  switch (state) {
    case 'ready':
      return 'Ready';
    case 'not_set_up':
      return 'Not set up';
    case 'configured':
      return 'Set on the server';
    case 'attention':
      return 'Needs attention';
  }
}

const ORDER: Record<CardState, number> = {
  attention: 0,
  not_set_up: 1,
  configured: 2,
  ready: 3,
};

/** Cards that need attention first, then not set up, then working. */
export function cardOrder(
  apps: ConnectorApp[],
  checkFailures: Record<string, string>
): ConnectorApp[] {
  return [...apps].sort(
    (a, b) =>
      ORDER[cardState(a, checkFailures[a.slug] ?? null)] -
        ORDER[cardState(b, checkFailures[b.slug] ?? null)] || a.name.localeCompare(b.name)
  );
}

export function notSetUpSentence(app: ConnectorApp): string {
  return app.kind === 'github_app'
    ? "People can't connect GitHub until you add Switch's GitHub App."
    : `People can't connect ${app.name} until you add Switch's ${vendorName(app)} client.`;
}

/** The card's one obvious button. */
export function primaryAction(app: ConnectorApp, checkFailure: string | null): CardAction | null {
  const state = cardState(app, checkFailure);
  if (state === 'not_set_up') return 'set_up';
  if (state === 'attention') {
    const fix = attention(app, checkFailure)?.action ?? null;
    return fix ?? (app.source === 'none' ? null : 'check');
  }
  if (state === 'configured')
    return app.deprecated || waitingForRestart(app) ? null : 'manage_here';
  return 'check';
}

export function actionLabel(app: ConnectorApp, action: CardAction): string {
  switch (action) {
    case 'set_up':
      return `Set up ${app.kind === 'github_app' ? 'GitHub' : app.name}`;
    case 'manage_here':
      return 'Move into Switch';
    case 'check':
      return 'Check it works';
    case 'update_secret':
      return 'Update secret';
    case 'enter_again':
      return 'Enter it again';
  }
}

/** The ⋯ menu: changes split by what they do to the people connected. */
export function menuActions(app: ConnectorApp): MenuAction[] {
  if (app.source === 'saved') return ['update_secret', 'switch_app', 'remove'];
  // Saved, but unusable: it can be entered again, or removed.
  if (app.source === 'none' && app.saved_client_id !== null) return ['remove'];
  return [];
}

export function menuLabel(app: ConnectorApp, action: MenuAction): string {
  switch (action) {
    case 'update_secret':
      return app.kind === 'github_app' ? 'Update secret or private key' : 'Update secret';
    case 'switch_app':
      return 'Use a different app';
    case 'remove':
      return 'Remove';
  }
}

export function configuredSentence(app: ConnectorApp): string {
  if (app.deprecated)
    return 'Using HOSTED_GITHUB_CONFIG_PATH, which names no private key, so GitHub can be connected but not granted. Set up the GitHub App here instead, after unsetting it.';
  const one = app.configuration_variables.length === 1;
  const from = `From ${variables(app)}. Change ${one ? 'it' : 'them'} there, or remove ${one ? 'it' : 'them'} to manage it here.`;
  if (waitingForRestart(app))
    return `${from} A copy is saved here, same client. Remove the ${one ? 'variable' : 'variables'} and restart Switch to use the copy.`;
  return from;
}

/** Whether `value` is one `field` takes, as Core checks it: its pattern, in full. */
export function fitsChoice(field: ConnectorApp['choice_fields'][number], value: string): boolean {
  try {
    return new RegExp(`^(?:${field.pattern})$`).test(value);
  } catch {
    // A pattern this renderer can't read: Core still checks the value.
    return value !== '';
  }
}

export function secretFields(app: Pick<ConnectorApp, 'kind'>): SecretField[] {
  const secret: SecretField = { name: 'client_secret', label: 'Client secret', file: false };
  return app.kind === 'github_app'
    ? [secret, { name: 'private_key', label: 'Private key', file: true }]
    : [secret];
}

/** "ends in ab12", or a key's fingerprint. */
export function secretSummary(app: ConnectorApp): string | null {
  const secret = app.secrets.client_secret;
  const parts = [];
  if (secret?.set) parts.push(secret.last4 ? `Secret ends in ${secret.last4}` : 'Secret set');
  const key = app.secrets.private_key;
  if (key?.set) parts.push(key.fingerprint ? `Key ${key.fingerprint}` : 'Key set');
  return parts.length ? parts.join(' · ') : null;
}

export function usedBy(app: ConnectorApp): string {
  return `Used by ${peopleIn(app)}`;
}

/** Organizations that saved their own app in place of this one; null for none. */
export function ownAppsSentence(
  app: Pick<ConnectorApp, 'organizations_with_own_app'>
): string | null {
  const count = app.organizations_with_own_app ?? 0;
  if (count === 0) return null;
  return count === 1
    ? '1 organization uses its own App, so this one doesn’t apply there.'
    : `${count} organizations use their own App, so this one doesn’t apply there.`;
}

/** "Contents", "Contents and Pull requests", "A, B and C". */
function joined(names: string[]): string {
  if (names.length <= 1) return names.join('');
  return `${names.slice(0, -1).join(', ')} and ${names.at(-1)}`;
}

/** What a GitHub App short of the write permissions means; null for any other app. */
export function readOnlySentence(
  app: Pick<ConnectorApp, 'read_only' | 'lacks_write'>
): string | null {
  if (!app.read_only) return null;
  return `Agents can read only: the App lacks ${joined(app.lacks_write)} write. Write grants are refused.`;
}

/** Google's choice of who may connect; it changes only the instructions. */
export function asksWhoConnects(app: Pick<ConnectorApp, 'slug'>): boolean {
  return app.slug === GOOGLE || app.slug === GMAIL || app.slug === BIGQUERY;
}

/** Whether step 1 offers to turn its Setup steps into links to the person's own org. */
export function asksForOrgAddress(app: Pick<ConnectorApp, 'slug'>): boolean {
  return app.slug === SALESFORCE;
}

/** Whether a sign-in asks for all of Drive (`drive` or `drive.readonly`), which Google reviews more closely. */
export function readsAllOfDrive(app: Pick<ConnectorApp, 'scopes'>): boolean {
  return app.scopes.some(
    (scope) => scope.endsWith('/auth/drive') || scope.endsWith('/auth/drive.readonly')
  );
}

/**
 * What a sign-in reaches that Google reviews with a security assessment: all
 * of Drive (`drive` or `drive.readonly`), or Gmail. Null when nothing does.
 */
export function assessedData(app: Pick<ConnectorApp, 'scopes'>): string | null {
  if (app.scopes.some((scope) => scope.includes('/auth/gmail.'))) return 'Gmail';
  return readsAllOfDrive(app) ? 'all of Drive' : null;
}

/** Google's Audience step: Internal, or External with test users until Google verifies the app. */
export function audienceStep(audience: Audience, assessed: string | null): Instruction {
  const link = { label: 'Open Audience', href: `${GOOGLE_CLOUD}/auth/audience` };
  if (audience === 'internal')
    return {
      title: 'Set the audience',
      text: 'Select Internal. Google verification is not required for internal apps.',
      after:
        'Internal is only available for projects within a Google organization. Greyed out? Use a project in your organization, or choose Anyone with a Google account above.',
      copy: [],
      link,
      items: [],
      fields: [],
    };
  const review = assessed
    ? ` Because Switch reads ${assessed}, Google's review includes a security assessment renewed every year.`
    : " To let anyone connect, publish the app and submit it for Google's verification.";
  return {
    title: 'Set the audience',
    text: 'Select External, and add the people who will try it as test users.',
    after: `Until Google verifies the app, only test users can connect, they see a warning that it is unverified, and they reconnect every 7 days.${review}`,
    copy: [],
    link,
    items: [],
    fields: [],
  };
}

/** Step 1's heading: what is made at the vendor. */
export function createStepTitle(app: Pick<ConnectorApp, 'slug' | 'name' | 'kind'>): string {
  return app.slug === GOOGLE || app.slug === GMAIL || app.slug === BIGQUERY
    ? 'Create an OAuth app'
    : `Create the app at ${vendorName(app)}`;
}

const GOOGLE_CLOUD = 'https://console.cloud.google.com';

/** The addresses to register, in one step: a vendor that matches the port needs every one. */
function redirectStep(intro: string, redirects: string[]): Instruction {
  return { text: intro, copy: redirects, link: null, items: [], fields: [] };
}

/** Scopes one row per resource, its read and write side by side. */
function scopeRows(scopes: string[]): string[] {
  const rows = new Map<string, string[]>();
  for (const scope of scopes) {
    const resource = scope.slice(0, scope.lastIndexOf(':'));
    rows.set(resource, [...(rows.get(resource) ?? []), scope]);
  }
  return [...rows.values()].map((row) => row.join(', '));
}

function present(value: string | null): string[] {
  return value === null ? [] : [value];
}

// A Salesforce org's own name, as its URLs carry it: "acme", or
// "acme--uat.sandbox" and "acme-dev-ed.develop" for the other kinds of org.
const SALESFORCE_ORG = /^[a-z0-9-]+(?:\.(?:develop|sandbox|scratch|demo|patch|trailblaze))?$/;
const SALESFORCE_HOST =
  /^(.+?)\.(?:my\.salesforce\.com|lightning\.force\.com|my\.salesforce-setup\.com)$/;

/**
 * The base of an org's Setup pages, read from any address of that org a
 * person pastes (or its My Domain name alone), or null when it isn't one.
 * Only `https://<org>.lightning.force.com` is ever built, so a pasted address
 * never decides where a link goes beyond naming the org.
 */
export function salesforceSetupBase(address: string): string | null {
  let host = address.trim().toLowerCase();
  if (host === '') return null;
  if (host.includes('/')) {
    try {
      host = new URL(host.includes('://') ? host : `https://${host}`).hostname;
    } catch {
      return null;
    }
  }
  const org = SALESFORCE_HOST.exec(host)?.[1] ?? host;
  return SALESFORCE_ORG.test(org) ? `https://${org}.lightning.force.com` : null;
}

function salesforceLink(base: string | null, label: string, page: string): Instruction['link'] {
  return base === null ? null : { label, href: `${base}/lightning/setup/${page}` };
}

const SNOWFLAKE_MCP_DOCS =
  'https://docs.snowflake.com/en/user-guide/snowflake-cortex/cortex-agents-mcp';

/** The security integration Snowflake's administrator creates for Switch. */
export function snowflakeIntegration(redirect: string | null): string {
  return [
    'CREATE SECURITY INTEGRATION SWITCH',
    '  TYPE = OAUTH ENABLED = TRUE',
    `  OAUTH_CLIENT = CUSTOM OAUTH_CLIENT_TYPE = 'CONFIDENTIAL'`,
    `  OAUTH_REDIRECT_URI = '${redirect ?? `<Switch's callback URL>`}'`,
    // Snowflake refuses an http redirect unless the integration allows it,
    // as a local server's is.
    ...(redirect?.startsWith('http://') ? ['  OAUTH_ALLOW_NON_TLS_REDIRECT_URI = TRUE'] : []),
    '  OAUTH_ISSUE_REFRESH_TOKENS = TRUE',
    '  OAUTH_USE_SECONDARY_ROLES = NONE',
    `  ALLOWED_ROLES_LIST = ('<role>');`,
  ].join('\n');
}

/** Step 1 of setting up: creating the app at the vendor, one page at a time. */
export function setupInstructions(
  app: ConnectorApp,
  audience: Audience,
  publicUrl: string | null,
  salesforceAddress = ''
): Instruction[] {
  const redirect = app.redirect_uri;
  if (app.kind === 'github_app')
    return [
      {
        text: "Create a new GitHub App on GitHub. For an App your organization owns, start from the organization's settings instead.",
        copy: [],
        link: { label: 'Open GitHub', href: 'https://github.com/settings/apps/new' },
        items: [],
        fields: [],
      },
      {
        text: 'Fill in these fields:',
        copy: [],
        link: null,
        items: [],
        fields: [
          { label: 'Homepage URL', values: present(publicUrl), copy: true },
          { label: 'Callback URL', values: present(redirect), copy: true },
          { label: 'Expire user authorization tokens', values: ['Leave on'], copy: false },
          { label: 'Webhook', values: ['Untick Active'], copy: false },
          {
            label: 'Repository permissions',
            values: ['Contents: Read and write', 'Pull requests: Read and write'],
            copy: false,
          },
          { label: 'Where can it be installed', values: ['Any account'], copy: false },
        ],
      },
      {
        text: 'Create the GitHub App. On its page, generate a client secret and a private key, and keep the downloaded .pem file.',
        copy: [],
        link: null,
        items: [],
        fields: [],
      },
    ];
  if (app.slug === SALESFORCE) {
    const setup = salesforceSetupBase(salesforceAddress);
    return [
      {
        text: 'This needs a Developer Edition or paid org: a trial has no SObject Mutations. In Setup, type MCP in Quick Find, open the MCP page it finds, and activate SObject Mutations. Leave SObject All and SObject Deletes off: they delete records.',
        copy: [],
        link: salesforceLink(setup, 'Open the MCP page', 'McpServer/home'),
        items: [],
        fields: [],
      },
      {
        text: "In Setup, type external client in Quick Find, open External Client App Manager, and choose New External Client App. Connected Apps don't work with Salesforce's hosted MCP.",
        copy: [],
        link: salesforceLink(
          setup,
          'Open New External Client App',
          'ManageExternalClientApplication/create'
        ),
        items: [],
        fields: [],
      },
      {
        text: 'Under API (Enable OAuth Settings), tick Enable OAuth.',
        copy: [],
        link: null,
        items: [],
        fields: [],
      },
      redirectStep('In Callback URL, enter this:', redirectUris(app)),
      {
        text: 'Under OAuth Scopes, add exactly these:',
        copy: [],
        link: null,
        items: scopeRows(app.scopes),
        fields: [],
      },
      {
        text: 'Under Security, tick Require Secret for Web Server Flow and Issue JSON Web Token (JWT)-based access tokens for named users. PKCE is already on. Fill in Contact Email and create the app.',
        copy: [],
        link: null,
        items: [],
        fields: [],
      },
      {
        text: "On the app's Policies tab, choose Edit. Under OAuth Policies, App Authorization, Named User JWT-Based Access Token Settings, choose Set app-specific token timeout and pick 2 Hours. Switch never hands an agent a Salesforce token that lasts longer, so a longer org default would stop agents from reaching Salesforce.",
        copy: [],
        link: null,
        items: [],
        fields: [],
      },
      {
        text: "Copy the Consumer Key and Consumer Secret from the app's Settings. A new app can take a few minutes to start working: if the check fails right after you create it, wait and check again.",
        copy: [],
        link: salesforceLink(
          setup,
          'Open External Client App Manager',
          'ManageExternalClientApplication/home'
        ),
        items: [],
        fields: [],
      },
    ];
  }
  if (app.slug === BIGQUERY)
    return [
      {
        title: 'Select a Google Cloud project',
        text:
          audience === 'internal'
            ? 'Create or select a project under your organization. The BigQuery API is on in a new project.'
            : 'Create or select a project. The BigQuery API is on in a new project.',
        copy: [],
        link: { label: 'Open Google Cloud', href: `${GOOGLE_CLOUD}/home/dashboard` },
        items: [],
        fields: [],
      },
      {
        title: 'Configure branding',
        text: 'Enter an app name and support email.',
        copy: [],
        link: { label: 'Open Branding', href: `${GOOGLE_CLOUD}/auth/branding` },
        items: [],
        fields: [],
      },
      audienceStep(audience, null),
      {
        title: 'Create an OAuth client',
        text: 'Select Web application as the application type.',
        copy: [],
        link: { label: 'Open Clients', href: `${GOOGLE_CLOUD}/auth/clients` },
        items: [],
        fields: [],
      },
      {
        title: 'Add the redirect URIs',
        text: 'Paste each of these under Authorized redirect URIs.',
        after: 'Create the client and save its Client ID and Client secret.',
        copy: redirectUris(app),
        link: null,
        items: [],
        fields: [],
      },
      {
        title: 'Give people BigQuery roles',
        text: 'Give each person who connects the roles BigQuery MCP Tool User, BigQuery Job User and BigQuery Data Viewer on the project, or more where agents should change data.',
        copy: [],
        link: null,
        items: [],
        fields: [],
      },
    ];
  if (app.slug === AIRTABLE)
    return [
      {
        text: "In Airtable's Builder Hub, under OAuth integrations, register a new OAuth integration. Use an Airtable account your organization owns: whoever owns the integration can delete it, and that stops every connection.",
        copy: [],
        link: { label: 'Open Builder Hub', href: 'https://airtable.com/create/oauth' },
        items: [],
        fields: [],
      },
      {
        text: "Name it as people should see it on Airtable's consent page, for example Switch.",
        copy: [],
        link: null,
        items: [],
        fields: [],
      },
      redirectStep('Under OAuth redirect URLs, add this one:', redirectUris(app)),
      {
        text: 'Under Scopes, tick exactly these:',
        copy: [],
        link: null,
        items: scopeRows(app.scopes),
        fields: [],
      },
      {
        text: 'Register the integration. On its page, generate a client secret, and copy the Client ID and the secret.',
        copy: [],
        link: null,
        items: [],
        fields: [],
      },
      {
        text: 'Fill in its support email, privacy policy URL and terms of service URL. Until all three are set, Airtable lets only the owner connect.',
        copy: [],
        link: null,
        items: [],
        fields: [],
      },
    ];
  if (app.slug === SNOWFLAKE)
    return [
      {
        text: 'In Snowflake, as an account administrator, create the MCP server (CREATE MCP SERVER) and a role with USAGE on it, on a warehouse and on only the objects its tools need. Make it the default role of the people who will connect.',
        copy: [],
        link: { label: `Open Snowflake's guide`, href: SNOWFLAKE_MCP_DOCS },
        items: [],
        fields: [],
      },
      {
        text: 'Create a security integration for Switch, putting that role in ALLOWED_ROLES_LIST:',
        copy: [snowflakeIntegration(app.redirect_uri)],
        link: null,
        items: [],
        fields: [],
      },
      {
        text: 'Copy its client ID and client secret (OAUTH_CLIENT_ID and OAUTH_CLIENT_SECRET) from:',
        copy: ["SELECT SYSTEM$SHOW_OAUTH_CLIENT_SECRETS('SWITCH');"],
        link: null,
        items: [],
        fields: [],
      },
      {
        text: 'Next, enter them with the account identifier from your account URL, and the database, schema and name of the MCP server.',
        copy: [],
        link: null,
        items: [],
        fields: [],
      },
    ];
  if (app.slug === ASANA)
    return [
      {
        text: "In Asana's developer console, create a new app and choose MCP app as its type. Asana refuses sign-ins through an API app. Use an Asana account your organization owns: deleting the app disconnects everyone.",
        copy: [],
        link: { label: 'Open the developer console', href: 'https://app.asana.com/0/my-apps' },
        items: [],
        fields: [],
      },
      redirectStep('Under Redirect URLs, add each of these, exactly:', redirectUris(app)),
      {
        text: 'Under Manage distribution, choose the workspaces whose members will connect, or Any workspace. A person outside them is refused at sign-in.',
        copy: [],
        link: null,
        items: [],
        fields: [],
      },
      {
        text: "MCP apps have no scopes to choose. Copy the app's Client ID and Client secret.",
        copy: [],
        link: null,
        items: [],
        fields: [],
      },
    ];
  if (app.slug === GOOGLE || app.slug === GMAIL)
    return [
      {
        title: 'Select a Google Cloud project',
        text:
          audience === 'internal'
            ? 'Create or select a project under your organization.'
            : 'Create or select a project.',
        copy: [],
        link: { label: 'Open Google Cloud', href: `${GOOGLE_CLOUD}/home/dashboard` },
        items: [],
        fields: [],
      },
      {
        title: 'Configure branding',
        text: 'Enter an app name and support email.',
        copy: [],
        link: { label: 'Open Branding', href: `${GOOGLE_CLOUD}/auth/branding` },
        items: [],
        fields: [],
      },
      audienceStep(audience, assessedData(app)),
      {
        title: 'Create an OAuth client',
        text: 'Select Web application as the application type.',
        copy: [],
        link: { label: 'Open Clients', href: `${GOOGLE_CLOUD}/auth/clients` },
        items: [],
        fields: [],
      },
      {
        title: 'Add the redirect URI',
        text: 'Paste this under Authorized redirect URIs.',
        after: 'Create the client and save its Client ID and Client secret.',
        copy: present(redirect),
        link: null,
        items: [],
        fields: [],
      },
      {
        title: 'Enable the APIs',
        text:
          app.slug === GMAIL
            ? 'Enable the Gmail API for the project.'
            : 'Enable the Google Drive, Docs, Sheets, Slides and Calendar APIs for the project.',
        copy: [],
        link: { label: 'Open the API Library', href: `${GOOGLE_CLOUD}/apis/library` },
        items: [],
        fields: [],
      },
      {
        title: 'Add the scopes',
        text: 'Under Data Access, add each of these scopes.',
        copy: app.scopes,
        link: { label: 'Open Data Access', href: `${GOOGLE_CLOUD}/auth/scopes` },
        items: [],
        fields: [],
      },
    ];
  const redirects = redirectUris(app);
  const steps = [
    redirectStep(
      `Register an OAuth client for Switch at ${app.name}, with ${redirects.length > 1 ? 'these redirect URIs' : 'this redirect URI'}:`,
      redirects
    ),
  ];
  // A vendor refuses a sign-in that asks for a scope its app lacks.
  if (app.scopes.length > 0)
    steps.push({
      text: 'Give it exactly these scopes:',
      copy: [],
      link: null,
      items: app.scopes,
      fields: [],
    });
  return steps;
}

export const UPDATE_SECRET_NOTE = 'Nobody is disconnected.';

/** The warning before switching to another app. */
export function switchWarning(app: ConnectorApp, impact: ConnectorAppImpact): string[] {
  const lines = [
    `Everyone connected through the current app (${peopleIn(impact)}) will need to reconnect, and their agents lose ${app.name} until they do.`,
  ];
  if (app.kind === 'github_app')
    lines.push('They will also need to choose their repositories again.');
  lines.push(
    `If the old app's secret leaked, also delete it at ${vendorName(app)}: tokens already handed to agents stay valid until they expire.`
  );
  return lines;
}

export function removeWarning(app: ConnectorApp): string {
  const name = app.name;
  if (app.connected_members === 0) return `Nobody will be able to connect ${name}.`;
  const people =
    app.connected_members === 1 ? 'the 1 person' : `the ${app.connected_members} people`;
  return `Nobody will be able to connect ${name}, and ${people} connected now lose it. They can still disconnect.`;
}

export interface ChecklistItem {
  title: string;
  text: string;
  /** Done where Switch is deployed, not on this page. */
  onServer: boolean;
  done: boolean;
}

const HELM_VALUES: Record<string, string> = {
  github: 'switchCore.githubConnectionsSecret and switchCore.githubAppPrivateKeyPath',
  [GOOGLE]: 'switchCore.googleWorkspaceClientSecret',
  [AIRTABLE]: 'switchCore.airtableClientSecret',
  [BIGQUERY]: 'switchCore.bigqueryClientSecret',
  [GITLAB]: 'switchCore.gitlabClientSecret',
  [SALESFORCE]: 'switchCore.salesforceClientSecret',
  [ASANA]: 'switchCore.asanaClientSecret',
};

/** Moving off configuration: copy in, remove the configuration, restart. */
export function moveChecklist(app: ConnectorApp): ChecklistItem[] {
  const helm = HELM_VALUES[app.slug];
  return [
    {
      title: 'Copy the app into Switch',
      text: 'Switch saves the client and secret it uses now. Nothing is retyped.',
      onServer: false,
      done: waitingForRestart(app),
    },
    {
      title: 'Remove it from the configuration',
      text: `Remove ${variables(app)} from the server's configuration.${helm ? ` For Helm, that is ${helm}.` : ''}`,
      onServer: true,
      done: false,
    },
    {
      title: 'Restart Switch',
      text: 'After the restart, Switch uses the copy and this page manages the app.',
      onServer: true,
      done: false,
    },
  ];
}

export const sentBackTo = (publicUrl: string): string => `People are sent back to ${publicUrl}.`;

/** Something the operator confirms is so, and what goes wrong when it isn't. */
export interface Confirmation {
  label: string;
  /** What goes wrong when it isn't so. */
  why: string;
}

/** What the operator confirms before the check, because asking the vendor cannot show it. */
export function confirmBeforeCheck(app: Pick<ConnectorApp, 'slug'>): Confirmation | null {
  if (app.slug === ASANA)
    return {
      label: 'I chose MCP app as its type, and its distribution includes our workspaces.',
      why: "Asana refuses a sign-in through an API app, or from a workspace the app isn't distributed to, and no check can see either.",
    };
  if (app.slug !== AIRTABLE) return null;
  return {
    label: "I've filled in its support details in Builder Hub.",
    why: "Support email, privacy policy URL and terms of service URL. Until all three are set, only the integration's owner can connect.",
  };
}

/**
 * Whether the app can't be set up or changed here now: a vendor that sends
 * people back to the server needs the public URL first, and the server may
 * say why it can't have the app at all (`setup_blocked`).
 */
export function changeBlocked(app: ConnectorApp, publicUrl: string | null): boolean {
  return (publicUrl === null && app.needs_public_url) || app.setup_blocked !== null;
}

/** Whether the page warns that GATEWAY_PUBLIC_URL is unset: only an app that needs it is held up. */
export function missingPublicUrl(apps: ConnectorApp[], publicUrl: string | null): boolean {
  return publicUrl === null && apps.some((app) => app.needs_public_url);
}

export const PUBLIC_URL_BANNER =
  'Set GATEWAY_PUBLIC_URL first: Google and GitHub need to know where to send people back to Switch.';

export const ONLY_THE_OPERATOR =
  'Only the person who runs this Switch server can set up connectors.';

/** The badge variant for a state: attention reads as a problem, working as done. */
export const STATE_BADGE = {
  attention: 'destructive',
  not_set_up: 'secondary',
  configured: 'outline',
  ready: 'outline',
} as const satisfies Record<CardState, string>;

/**
 * The tile's one line: what needs doing, that agents can only read through
 * it, or who it serves. The long account of where a configured app comes
 * from is the profile's.
 */
export function tileStanding(app: ConnectorApp, checkFailure: string | null): string {
  const needs = attention(app, checkFailure);
  if (needs !== null) return needs.sentence;
  if (cardState(app, checkFailure) === 'not_set_up') return notSetUpSentence(app);
  return readOnlySentence(app) ?? usedBy(app);
}

/**
 * The button a tile carries beside its badge: setting up, or the one fix
 * for what needs attention. Checking and moving off configuration are not
 * urgent, so they are the profile's.
 */
export function tileAction(
  app: ConnectorApp,
  checkFailure: string | null
): Exclude<CardAction, 'check' | 'manage_here'> | null {
  const action = primaryAction(app, checkFailure);
  return action === 'check' || action === 'manage_here' ? null : action;
}

export interface DetailRow {
  label: string;
  value: string;
  /** An identifier, shown in a fixed-width face with a copy button. */
  code: boolean;
  href: string | null;
}

export interface DetailSection {
  title: string;
  rows: DetailRow[];
}

/** What GitHub and Google call each value; anything newer is named from its key. */
const DETAIL_LABELS: Record<string, string> = {
  client_secret: 'Client secret',
  private_key: 'Private key',
  slug: 'GitHub App',
};

function detailLabel(name: string): string {
  const known = DETAIL_LABELS[name];
  if (known) return known;
  const words = name.replace(/_/g, ' ');
  return words.charAt(0).toUpperCase() + words.slice(1);
}

function row(label: string, value: string, code = false, href: string | null = null): DetailRow {
  return { label, value, code, href };
}

/**
 * An app's details in the same three sections for every app, so the
 * operator finds a value in the same place whichever app it is: what
 * identifies it at the vendor, how Switch holds it, and what it means for
 * the people who connect. The values an app has are read from what the
 * server sends (its fields and its secrets), so an app added later shows
 * its own with no change here; a section with nothing to say is left out.
 */
export function appDetails(
  app: ConnectorApp,
  publicUrl: string | null,
  formatDate: (iso: string) => string
): DetailSection[] {
  const credentials: DetailRow[] = [];
  const clientId = app.client_id ?? app.saved_client_id;
  if (clientId !== null) credentials.push(row('Client ID', clientId, true));
  for (const [name, value] of Object.entries(app.fields)) {
    if (!value) continue;
    credentials.push(
      name === 'slug' && app.kind === 'github_app'
        ? row(detailLabel(name), value, false, `https://github.com/apps/${value}`)
        : row(detailLabel(name), value)
    );
  }
  for (const field of app.choice_fields) {
    const value = app.choices[field.name];
    if (value) credentials.push(row(field.label, value, true));
  }
  for (const [name, secret] of Object.entries(app.secrets)) {
    const label = detailLabel(name);
    if (!secret.set) credentials.push(row(label, 'Not set'));
    else if (secret.fingerprint) credentials.push(row(label, secret.fingerprint, true));
    else if (secret.last4) credentials.push(row(label, `•••• ${secret.last4}`));
    else credentials.push(row(label, 'Set'));
  }

  const setup: DetailRow[] = [
    row(
      'Source',
      app.source === 'configuration'
        ? `Server configuration (${variables(app)})`
        : app.source === 'saved'
          ? 'Saved in Switch'
          : 'Not set up'
    ),
  ];
  const redirects = redirectUris(app);
  redirects.forEach((redirect, index) =>
    setup.push(
      row(
        app.kind === 'github_app'
          ? 'Callback URL'
          : redirects.length > 1
            ? `Redirect URI ${index + 1}`
            : 'Redirect URI',
        redirect,
        true
      )
    )
  );
  if (app.updated_at !== null)
    setup.push(
      row(
        'Last changed',
        `${app.updated_by_name ?? 'A deleted account'} · ${formatDate(app.updated_at)}`
      )
    );

  const people: DetailRow[] = [];
  if (!app.needs_public_url) people.push(row('Sent back to', 'Switch Console, on their computer'));
  else if (publicUrl !== null) people.push(row('Sent back to', publicUrl));
  if (app.install_url !== null)
    people.push(row('Install page', app.install_url, false, app.install_url));
  if (app.stale_connections > 0)
    people.push(
      row(
        'Need to reconnect',
        app.stale_connections === 1 ? '1 person' : `${app.stale_connections} people`
      )
    );

  return [
    { title: 'Credentials', rows: credentials },
    { title: 'Setup', rows: setup },
    { title: 'For people who connect', rows: people },
  ].filter((section) => section.rows.length > 0);
}

// GitHub's limit on an App's name; the person can change it on GitHub's form.
const GITHUB_APP_NAME_LIMIT = 34;

/** The name Switch asks GitHub for, as the server builds it: the server it
 * belongs to, so two Switch servers' Apps on one account can be told apart. */
export function githubAppName(publicUrl: string): string {
  const host = publicUrl.replace(/^[a-z]+:\/\//i, '').replace(/\/.*$/, '');
  const name = `Switch (${host})`;
  return name.length <= GITHUB_APP_NAME_LIMIT
    ? name
    : `${name.slice(0, GITHUB_APP_NAME_LIMIT - 1)}…`;
}

/** Who may install the App: "Only acme", "Only my account", or anyone. */
export function onlyOwnerName(owner: 'account' | 'organization', organization: string): string {
  if (owner === 'account') return 'Only my account';
  return isGitHubLogin(organization) ? `Only ${organization}` : 'Only this organization';
}

/** What one-click setup asks GitHub for, listed before the person leaves for GitHub. */
export function manifestSummary(
  publicUrl: string,
  installableBy: string
): { label: string; value: string }[] {
  return [
    { label: 'Name', value: githubAppName(publicUrl) },
    { label: 'Permissions', value: 'Contents, Pull requests: read and write' },
    { label: 'Who can install it', value: installableBy },
    { label: 'Webhook', value: 'Off' },
  ];
}

/** Whether `name` could be a GitHub organization's login. */
export function isGitHubLogin(name: string): boolean {
  return /^[A-Za-z0-9][A-Za-z0-9-]{0,38}$/.test(name);
}

/** Under the organization field: what to type, or why what's typed won't do. */
export function organizationHint(name: string): string {
  return name !== '' && !isGitHubLogin(name)
    ? 'Use the name from its GitHub address: letters, numbers and hyphens only.'
    : 'You must be an owner. If GitHub can’t find it, the App goes on your own account.';
}

/** Shown when GitHub put the App somewhere other than the organization asked for. */
export function ownerMismatch(asked: string | null, owner: string): string | null {
  if (asked === null || asked.toLowerCase() === owner.toLowerCase()) return null;
  return `You asked for ${asked}, but GitHub created the App on ${owner}. To move it, transfer it in the App’s settings on GitHub.`;
}

/** Whether a set-up can go through GitHub's manifest: a GitHub App set up
 * for the first time. Switching apps first shows who reconnects, which needs
 * the client ID. */
export function offersOneClick(
  app: ConnectorApp,
  mode: 'set_up' | 'switch' | 'enter_again'
): boolean {
  return app.kind === 'github_app' && mode === 'set_up';
}
