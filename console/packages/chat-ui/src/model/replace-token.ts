import type { BridgeConfigField } from '../contracts/switch-servers';

/** Secret fields that are not a connection's token: Zulip's agent bots owner
 * is optional, and its key means nothing without the owner's email. */
const NOT_TOKENS: Readonly<Record<string, readonly string[]>> = {
  zulip: ['owner_api_key'],
};

/** What a connection says of itself that rules a token replacement out. */
export type TokenReplacementBridge = {
  /** On the distributed Teams app, which holds the deployment's credential. */
  teamPlacementSupported: boolean;
  /** Set on the Switch Telegram app's connection, which holds the deployment's bot. */
  channelIdsRefused: string | null;
};

/** Whether Switch's own app is installed behind a connection, as far as is known. */
export type TokenReplacementInstallState = 'installed' | 'not-installed' | 'unknown';

/** The credentials a connection on someone's own app holds, all asked for
 * again: the platform's secret fields, as its schema marks them. */
export function tokenFields(
  platform: string,
  fields: readonly BridgeConfigField[]
): BridgeConfigField[] {
  const notTokens = NOT_TOKENS[platform] ?? [];
  return fields
    .filter((field) => field.secret && field.kind === 'string' && !notTokens.includes(field.key))
    .map((field) => ({ ...field, required: true }));
}

/** Whether this connection may be worth asking about its install at all. A
 * connection on Switch's own app (the distributed Teams app, the Switch
 * Telegram app) says so on the bridge itself, and needs no further question. */
export function mayReplaceToken(
  bridge: TokenReplacementBridge,
  fields: readonly BridgeConfigField[]
): boolean {
  return fields.length > 0 && !bridge.teamPlacementSupported && bridge.channelIdsRefused === null;
}

/**
 * Whether to offer replacing a connection's token.
 *
 * Only on a connection to the workspace's own bot. One that came from
 * installing Switch's app holds the deployment's credential, or none at all,
 * and the server refuses a token pasted onto it. An install is what marks that
 * kind of connection, so a connection is offered the action only once the
 * server has said it has none; not knowing is not offering.
 */
export function offersTokenReplacement(
  bridge: TokenReplacementBridge,
  fields: readonly BridgeConfigField[],
  installState: TokenReplacementInstallState | undefined
): boolean {
  return mayReplaceToken(bridge, fields) && installState === 'not-installed';
}
