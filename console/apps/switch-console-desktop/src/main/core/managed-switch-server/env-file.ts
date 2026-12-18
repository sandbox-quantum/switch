import { CANARY_SWITCH_VERSION, COMPATIBLE_SWITCH_VERSION } from '@shared/app-identity';
import { BUILD_FEATURE_FLAGS } from '@shared/core/feature-flags/feature-flags';
import { CHECKOUT_IMAGE_TAG } from '@shared/core/managed-switch-server/managed-switch-server';
import type { TelemetryEnv } from '../telemetry/config';
import { LOCAL_SERVER_ADMIN_EMAIL, LOCAL_SERVER_BIND_ADDR } from './constants';
import { apiUrlFor, gatewayUrlFor, type LocalServerPorts } from './free-port';
import type { LocalServerSecrets } from './secret-values';

export type LocalServerEnvParams = {
  /** switch-core image tag (COMPATIBLE_SWITCH_VERSION). */
  version: string;
  /** Image registry host (ghcr.io). */
  registry: string;
  /** Image namespace / repo owner. */
  namespace: string;
  /** Free host ports chosen for this machine (published on 127.0.0.1). */
  ports: LocalServerPorts;
  secrets: LocalServerSecrets;
  /**
   * The user's "Share usage data" answer, applied to the server as well as to
   * the app. One consent decision covers both, so this is the toggle's value
   * and nothing else — not a separate server-side preference (CHOO-2890).
   */
  telemetryEnabled: boolean;
  /**
   * The Amplitude project the server's usage lands in: the Console build's
   * own, so a development build's server is as much `local` as the app.
   */
  telemetryEnvironment: TelemetryEnv;
  /** Whether the person this server runs for is staff, as Console tells it. */
  telemetryInternal: boolean;
  /** The relay the server sends its usage to: the one the app reports to. */
  telemetryEndpoint: string;
};

/**
 * The flags a server on the stable pin (`STABLE_SWITCH_VERSION`) is started
 * with, in a build with the new first run: what switch-buddy needs (agent
 * management, its chat and the buddy itself), addressing an agent without
 * tagging it, and connectors such as GitHub (service connections).
 */
export const STABLE_MANAGED_SERVER_FLAGS: readonly string[] = [
  'agent_management',
  'agent_chats',
  'switch_buddy',
  'follow_the_conversation',
  'service_connections',
  'group_chats',
  'buddy_slack_handoff',
];

/**
 * The flags a server on the canary pin (`CANARY_SWITCH_VERSION`, which dev
 * builds run too) is started with. As of the 0.32.0 stable pin these match the
 * stable set; a flag moves into `STABLE_MANAGED_SERVER_FLAGS` in the change
 * that moves the stable pin to a release that has it. Canary-only flags (for a
 * feature only the pre-release switch-core knows) go here, on top of the stable
 * ones: `additional_agent_providers`, so a canary or checkout server offers
 * the experimental agent providers a stable server does not — Muse among
 * them, on a core that has it.
 *
 * switch-core refuses to start when `FEATURE_FLAGS_ENABLED` names a flag it
 * does not know, so a flag only belongs here or in the stable list once the
 * matching pin has it. A dev build pointed at an older release with
 * `SWITCH_CONSOLE_SERVER_VERSION` still gets this list.
 */
export const CANARY_MANAGED_SERVER_FLAGS: readonly string[] = [
  ...STABLE_MANAGED_SERVER_FLAGS,
  'additional_agent_providers',
];

/** Flags this repo's switch-core has always on, so a stack run from a checkout is not sent them. */
const ALWAYS_ON_IN_CHECKOUT: readonly string[] = [
  'agent_management',
  'agent_chats',
  'group_chats',
  'switch_buddy',
  'follow_the_conversation',
  'service_connections',
  'buddy_slack_handoff',
];

/**
 * The feature flags a server Console runs is started with: the canary list
 * when this build runs the canary switch-core, else the stable one. A build
 * without the new first run still gets agent_management and agent_chats, which
 * the pinned switch-core needs to manage agents and offer in-Console chats.
 */
export function managedServerFeatureFlags(
  newFirstRun: boolean,
  canarySwitchCore: boolean,
  fromCheckout: boolean
): readonly string[] {
  // shortcut: drop agent_management and agent_chats when the pin is a release where both are always on
  const flags = !newFirstRun
    ? ['agent_management', 'agent_chats']
    : canarySwitchCore
      ? CANARY_MANAGED_SERVER_FLAGS
      : STABLE_MANAGED_SERVER_FLAGS;
  return fromCheckout ? flags.filter((flag) => !ALWAYS_ON_IN_CHECKOUT.includes(flag)) : flags;
}

/** The feature flags a managed stack is started with, in this build. */
export function buildManagedServerFeatureFlags(fromCheckout: boolean): readonly string[] {
  return managedServerFeatureFlags(
    BUILD_FEATURE_FLAGS.onboarding,
    COMPATIBLE_SWITCH_VERSION === CANARY_SWITCH_VERSION,
    fromCheckout
  );
}

/** The variable the server reads its telemetry gate from. Named here because
 * reading the choice back off a host has to look for the same key. */
export const TELEMETRY_ENABLED_KEY = 'TELEMETRY_ENABLED';

/** The variable the server reads its relay address from, read back for the same reason. */
export const TELEMETRY_ENDPOINT_KEY = 'TELEMETRY_ENDPOINT';

/**
 * Render the `.env` docker compose interpolates for the local stack. Pure — the
 * host/user values are fixed by the compose contract, ports are chosen per
 * machine, secrets come from the encrypted bundle, and image coordinates are the
 * app's pin. Kept as a pure function so the exact output is unit-testable.
 */
export function buildEnvFile(params: LocalServerEnvParams): string {
  const {
    version,
    registry,
    namespace,
    ports,
    secrets,
    telemetryEnabled,
    telemetryEnvironment,
    telemetryInternal,
    telemetryEndpoint,
  } = params;
  return [
    '# Generated by Switch Console local-server mode — do not edit by hand.',
    '# Secrets originate in the app encrypted store; this file is derived.',
    `SWITCH_REGISTRY=${registry}`,
    `SWITCH_IMAGE_NAMESPACE=${namespace}`,
    `SWITCH_VERSION=${version}`,
    `SWITCH_BIND_ADDR=${LOCAL_SERVER_BIND_ADDR}`,
    `POSTGRES_BIND_ADDR=${LOCAL_SERVER_BIND_ADDR}`,
    `GATEWAY_HOST_PORT=${ports.gateway}`,
    `API_HOST_PORT=${ports.api}`,
    `POSTGRES_HOST_PORT=${ports.postgres}`,
    '',
    'DB_HOST=postgres',
    'DB_PORT=5432',
    // The runtime role switch-core actually serves requests as. It owns
    // nothing and is NOBYPASSRLS, so row-level security applies to it — see
    // the `postgres`/`init-db` services in the bundled compose. `postgres`
    // stays the schema owner, bootstrapped as POSTGRES_USER/POSTGRES_PASSWORD
    // below; switch-core migrates and grants as the owner, then serves
    // requests as this role.
    'DB_USER=switch_app',
    `DB_PASSWORD=${secrets.dbRuntimePassword}`,
    'DB_OWNER_USER=postgres',
    `DB_OWNER_PASSWORD=${secrets.dbPassword}`,
    'DB_NAME=switch',
    '',
    'MATRIX_SERVER_NAME=localhost',
    '',
    `AGENT_REGISTRATION_TOKEN=${secrets.agentRegistrationToken}`,
    `JWT_SECRET_KEY=${secrets.jwtSecretKey}`,
    `SECRET_KEYS=${secrets.secretKeys}`,
    `FEATURE_FLAGS_ENABLED=${buildManagedServerFeatureFlags(version === CHECKOUT_IMAGE_TAG).join(',')}`,
    `CONTROLLER_TOKEN_SECRET=${secrets.controllerTokenSecret}`,
    `GATEWAY_ADMIN_EMAIL=${LOCAL_SERVER_ADMIN_EMAIL}`,
    `GATEWAY_ADMIN_PASSWORD=${secrets.gatewayAdminPassword}`,
    `FRONTEND_BASE_URL=${gatewayUrlFor(ports)}`,
    // The operator UI is served over plain http on localhost, where a browser
    // never sends a Secure cookie back.
    'GATEWAY_COOKIE_SECURE=false',
    // Turns the "Open in Switch Console" link into an http(s) one. Discord (and any
    // other bridge that only linkifies http) renders a raw `switchdash://`
    // deeplink as dead text, so switch-core rewrites it to point at its own
    // `/deeplink/session`, which 302s back to the deeplink — but only when this
    // is set. It is the API origin, not the operator UI's: the redirect route is
    // served on the agent-bridge app, and this must match the `server` Switch Console
    // reports in the deeplink it is rewriting.
    `GATEWAY_PUBLIC_URL=${apiUrlFor(ports)}`,
    // Written on every start, in both directions. Omitting it when the answer
    // is no would leave a stack that was started under a yes still reporting,
    // because the compose file passes this key through only when the `.env`
    // carries it — so "off" has to be said, not left unsaid.
    `${TELEMETRY_ENABLED_KEY}=${telemetryEnabled ? 'true' : 'false'}`,
    `TELEMETRY_ENVIRONMENT=${telemetryEnvironment}`,
    `TELEMETRY_INTERNAL=${telemetryInternal ? 'true' : 'false'}`,
    // Not left to the server's default, which is whatever its version shipped with.
    `${TELEMETRY_ENDPOINT_KEY}=${telemetryEndpoint}`,
    // Tells the server's agents that Switch Console runs it, so switch-buddy
    // can tell this apart from Switch Cloud and a self-hosted server.
    'MANAGED_BY_CONSOLE=true',
    '',
  ].join('\n');
}

/**
 * One variable's value out of a generated `.env`, unquoted, or null when the
 * file does not carry it (or carries it empty, which compose treats as unset).
 *
 * Lives beside the writer so reading a value back off a host cannot drift from
 * the format that wrote it.
 */
export function readEnvValue(env: string, key: string): string | null {
  const prefix = `${key}=`;
  for (const raw of env.split('\n')) {
    const line = raw.trim();
    if (!line.startsWith(prefix)) continue;
    const value = line
      .slice(prefix.length)
      .trim()
      .replace(/^["']|["']$/g, '');
    if (value.length > 0) return value;
  }
  return null;
}

/**
 * What another Console needs to run the same stack. `dbRuntimePassword` is
 * null for a `.env` from before switch-core split its database roles,
 * `secretKeys` for one from before `SECRET_KEYS`, and `controllerTokenSecret`
 * for one from before agent management; the caller fills them in
 * (see `withNewerSecrets` in `secret-values.ts`).
 */
export type StackEnv = {
  ports: LocalServerPorts;
  secrets: Omit<
    LocalServerSecrets,
    'dbRuntimePassword' | 'secretKeys' | 'controllerTokenSecret'
  > & {
    dbRuntimePassword: string | null;
    secretKeys: string | null;
    controllerTokenSecret: string | null;
  };
  version: string | null;
};

export type StackEnvReading =
  | { kind: 'complete'; env: StackEnv }
  /** Never guessed: minting a replacement for any of these would lock the
   * stack out of a volume the original created. */
  | { kind: 'incomplete'; missing: string[] };

const PORT_KEYS: [keyof LocalServerPorts, string][] = [
  ['gateway', 'GATEWAY_HOST_PORT'],
  ['api', 'API_HOST_PORT'],
  ['postgres', 'POSTGRES_HOST_PORT'],
];

type PlainSecret = 'agentRegistrationToken' | 'jwtSecretKey' | 'gatewayAdminPassword';

const SECRET_KEYS: [PlainSecret, string][] = [
  ['agentRegistrationToken', 'AGENT_REGISTRATION_TOKEN'],
  ['jwtSecretKey', 'JWT_SECRET_KEY'],
  ['gatewayAdminPassword', 'GATEWAY_ADMIN_PASSWORD'],
];

function readPort(env: string, key: string): number | null {
  const raw = readEnvValue(env, key);
  if (raw === null || !/^\d{1,5}$/.test(raw)) return null;
  const port = Number.parseInt(raw, 10);
  return port > 0 && port < 65536 ? port : null;
}

/** The two database passwords, from whichever layout wrote the file. */
function readDatabasePasswords(
  env: string,
  missing: string[]
): { dbPassword: string; dbRuntimePassword: string | null } | null {
  const ownerPassword = readEnvValue(env, 'DB_OWNER_PASSWORD');
  if (ownerPassword !== null) {
    const runtimePassword = readEnvValue(env, 'DB_PASSWORD');
    if (runtimePassword === null) {
      missing.push('DB_PASSWORD');
      return null;
    }
    return { dbPassword: ownerPassword, dbRuntimePassword: runtimePassword };
  }
  if (readEnvValue(env, 'DB_USER') === 'postgres') {
    const legacyOwnerPassword = readEnvValue(env, 'DB_PASSWORD');
    if (legacyOwnerPassword === null) {
      missing.push('DB_PASSWORD');
      return null;
    }
    return { dbPassword: legacyOwnerPassword, dbRuntimePassword: null };
  }
  missing.push('DB_OWNER_PASSWORD');
  return null;
}

/**
 * Keys whose values differ from `copy`, ignoring keys the file lacks. A
 * desktop's copy may fill an incomplete `.env` only when it agrees: a copy from
 * before someone else's reset would lock the stack out of its new database.
 */
export function keysDisagreeing(
  env: string,
  copy: { ports: LocalServerPorts; secrets: LocalServerSecrets }
): string[] {
  const expected = new Map<string, string>();
  for (const [field, key] of PORT_KEYS) expected.set(key, String(copy.ports[field]));
  for (const [field, key] of SECRET_KEYS) expected.set(key, copy.secrets[field]);
  expected.set('SECRET_KEYS', copy.secrets.secretKeys);
  expected.set('CONTROLLER_TOKEN_SECRET', copy.secrets.controllerTokenSecret);
  // Which password `DB_PASSWORD` is depends on the layout that wrote the file.
  if (readEnvValue(env, 'DB_OWNER_PASSWORD') !== null) {
    expected.set('DB_OWNER_PASSWORD', copy.secrets.dbPassword);
    expected.set('DB_PASSWORD', copy.secrets.dbRuntimePassword);
  } else if (readEnvValue(env, 'DB_USER') === 'postgres') {
    expected.set('DB_PASSWORD', copy.secrets.dbPassword);
  } else {
    expected.set('DB_PASSWORD', copy.secrets.dbRuntimePassword);
  }
  const disagreeing: string[] = [];
  for (const [key, value] of expected) {
    const found = readEnvValue(env, key);
    if (found !== null && found !== value) disagreeing.push(key);
  }
  return disagreeing;
}

/**
 * The inverse of {@link buildEnvFile}. Accepts the current layout
 * (`DB_OWNER_PASSWORD` the owner's, `DB_PASSWORD` the runtime role's) and the
 * one from before the role split (`DB_USER=postgres`, `DB_PASSWORD` the owner's).
 */
export function readStackEnv(env: string): StackEnvReading {
  const missing: string[] = [];

  const ports: Partial<LocalServerPorts> = {};
  for (const [field, key] of PORT_KEYS) {
    const port = readPort(env, key);
    if (port === null) missing.push(key);
    else ports[field] = port;
  }

  const plain: Partial<Record<PlainSecret, string>> = {};
  for (const [field, key] of SECRET_KEYS) {
    const value = readEnvValue(env, key);
    if (value === null) missing.push(key);
    else plain[field] = value;
  }

  const database = readDatabasePasswords(env, missing);

  if (missing.length > 0 || database === null) return { kind: 'incomplete', missing };
  return {
    kind: 'complete',
    env: {
      ports: ports as LocalServerPorts,
      secrets: {
        ...(plain as Record<PlainSecret, string>),
        ...database,
        secretKeys: readEnvValue(env, 'SECRET_KEYS'),
        controllerTokenSecret: readEnvValue(env, 'CONTROLLER_TOKEN_SECRET'),
      },
      version: readEnvValue(env, 'SWITCH_VERSION'),
    },
  };
}

/**
 * How pydantic-settings reads a boolean, narrowed to the forms that can reach
 * this variable.
 *
 * Absent means off, and that is a reading rather than a fallback: switch-core's
 * own default for the gate is off, so a stack started before this existed — or
 * by an operator who never set it — is genuinely not reporting.
 */
export function envFlag(value: string | null | undefined): boolean {
  if (value === null || value === undefined) return false;
  return ['1', 'true', 'yes', 'on'].includes(value.trim().toLowerCase());
}

/** Whether a stack's `.env` asks switch-core to share usage data. */
export function telemetryRequested(envText: string): boolean {
  return envFlag(readEnvValue(envText, TELEMETRY_ENABLED_KEY));
}
