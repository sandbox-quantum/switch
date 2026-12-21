import type { ZulipAccount } from '@switch-console/chat-ui/contracts/switch-servers';
import {
  GatewayError,
  restartBridge,
  setZulipAgentBotsOwner,
  updateBridge,
} from '@main/core/switch-servers/gateway-client';
import type {
  SwitchServer,
  UpdateBridgeParams,
  UpdateBridgeResult,
} from '@shared/core/switch-servers/switch-servers';

/**
 * Edit a bridge's operator-controlled switches on `server` and map recoverable
 * gateway failures onto a typed {@link UpdateBridgeResult}, mirroring
 * `createBridgeOnServer` — editing is admin-only for the same reason
 * registering is, so the same recoverable cases apply.
 *
 * Unmapped failures still throw: an unexpected 500 is a bug, not a form error.
 */
export async function updateBridgeOnServer(
  server: SwitchServer,
  params: Omit<UpdateBridgeParams, 'workspaceId'>
): Promise<UpdateBridgeResult> {
  try {
    const bridge = await updateBridge(server, params.bridgeId, {
      channelCreationEnabled: params.channelCreationEnabled,
      connectionConfig: params.connectionConfig,
    });
    return { kind: 'updated', bridge };
  } catch (cause) {
    return recoverable(cause);
  }
}

/**
 * Restart a bridge on `server` in every server process, mapping the same
 * recoverable failures as an edit: restarting is admin-only too, and a bridge
 * that cannot start again says why (`invalid`).
 */
export async function restartBridgeOnServer(
  server: SwitchServer,
  bridgeId: string
): Promise<UpdateBridgeResult> {
  try {
    return { kind: 'updated', bridge: await restartBridge(server, bridgeId) };
  } catch (cause) {
    return recoverable(cause);
  }
}

/**
 * Name the account that makes a Zulip connection's agent bots on `server`, or
 * with null turn agent bots off, mapping the same recoverable failures as an
 * edit: the server's refusal of the account (a bot, a guest, a wrong key, or
 * someone it does not accept as owner) is `invalid`, with its sentence.
 */
export async function setZulipAgentBotsOwnerOnServer(
  server: SwitchServer,
  bridgeId: string,
  owner: ZulipAccount | null
): Promise<UpdateBridgeResult> {
  try {
    return { kind: 'updated', bridge: await setZulipAgentBotsOwner(server, bridgeId, owner) };
  } catch (cause) {
    return recoverable(cause);
  }
}

function recoverable(cause: unknown): UpdateBridgeResult {
  if (cause instanceof GatewayError) {
    if (cause.kind === 'unauthorized') return { kind: 'unauthenticated' };
    if (cause.kind === 'http' && cause.status === 403) return { kind: 'forbidden' };
    // Also where turning channel creation on for a platform that cannot do
    // it lands (400, naming the platform) — a rejected argument, not its
    // own case.
    if (cause.kind === 'http' && (cause.status === 400 || cause.status === 422)) {
      return { kind: 'invalid', message: cause.detail ?? cause.message };
    }
    // A distributed Teams bridge editing its default team can also fail with
    // 503 (restarting right now) or 502 (Microsoft Graph itself refusing
    // the request) — both recoverable and both already written for a human
    // in `detail`, so they get the same treatment as 400/422 rather than
    // falling through to the generic throw below.
    if (cause.kind === 'http' && (cause.status === 503 || cause.status === 502)) {
      return { kind: 'error', message: cause.detail ?? cause.message };
    }
    if (cause.kind === 'network') return { kind: 'error', message: cause.message };
  }
  throw cause;
}
