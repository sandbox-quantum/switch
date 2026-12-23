import { decisionRefusalFromBody } from '@switch-console/chat-ui/client/decision-routing-wire';
import type {
  DecisionRefusal,
  DecisionSettingsInput,
  DecisionTestInput,
} from '@switch-console/chat-ui/contracts/decision-routing';
import type { DefaultRoutingMode } from '@switch-console/switch-client/contracts/room-settings';
import {
  fetchDecisionSettings,
  fetchDefaultRouting,
  GatewayError,
  testDecisionSettings,
  updateDecisionSettings,
  updateDefaultRouting,
} from '@main/core/switch-servers/gateway-client';
import type {
  FetchDecisionSettingsResult,
  FetchDefaultRoutingResult,
  SwitchServer,
  TestDecisionSettingsResult,
  UpdateDecisionSettingsResult,
  UpdateDefaultRoutingResult,
} from '@shared/core/switch-servers/switch-servers';

/**
 * Load the decision routing settings of the workspace the session selects,
 * mapping recoverable gateway failures the way Switch Trust's settings do: a
 * member who isn't the workspace's admin gets `forbidden` rather than a
 * thrown error, so the section can say why.
 *
 * The caller selects the workspace (`withReachableWorkspaceSession`); these
 * routes answer for whichever workspace the session names.
 */
export async function fetchDecisionSettingsFromServer(
  server: SwitchServer
): Promise<FetchDecisionSettingsResult> {
  try {
    return { kind: 'loaded', settings: await fetchDecisionSettings(server) };
  } catch (cause) {
    if (cause instanceof GatewayError && cause.kind === 'http' && cause.status === 404) {
      return { kind: 'unsupported' };
    }
    const result = recoverableResult(cause);
    if (result) return result;
    throw cause;
  }
}

/**
 * Save the selected workspace's decision settings. A refusal of the values (an
 * own endpoint on a server that takes none, a model named, a threshold out of
 * range, a URL that isn't http(s)) is `refused` with the server's reason and,
 * where it gave one, its code; an unexpected 500 still throws, since it is a
 * bug rather than a form error.
 */
export async function updateDecisionSettingsOnServer(
  server: SwitchServer,
  input: DecisionSettingsInput
): Promise<UpdateDecisionSettingsResult> {
  try {
    return { kind: 'saved', settings: await updateDecisionSettings(server, input) };
  } catch (cause) {
    const refusal = refusalOf(cause);
    if (refusal) return { kind: 'refused', refusal };
    const result = recoverableResult(cause);
    if (result) return result;
    throw cause;
  }
}

/** Load the selected workspace's default routing; `unsupported` from a server that predates it. */
export async function fetchDefaultRoutingFromServer(
  server: SwitchServer
): Promise<FetchDefaultRoutingResult> {
  try {
    return { kind: 'loaded', routing: await fetchDefaultRouting(server) };
  } catch (cause) {
    if (cause instanceof GatewayError && cause.kind === 'http' && cause.status === 404) {
      return { kind: 'unsupported' };
    }
    const result = recoverableResult(cause);
    if (result) return result;
    throw cause;
  }
}

/** Set the selected workspace's default routing, or return it to the server's. */
export async function updateDefaultRoutingOnServer(
  server: SwitchServer,
  mode: DefaultRoutingMode | null
): Promise<UpdateDefaultRoutingResult> {
  try {
    return { kind: 'saved', routing: await updateDefaultRouting(server, mode) };
  } catch (cause) {
    const invalid = invalidResult(cause);
    if (invalid) return invalid;
    const result = recoverableResult(cause);
    if (result) return result;
    throw cause;
  }
}

/** Run one sample decision against unsaved values, or the server default. A
 * decision that failed is `tested` with the reason in its outcome; only a
 * refused request is not. */
export async function testDecisionSettingsOnServer(
  server: SwitchServer,
  input: DecisionTestInput
): Promise<TestDecisionSettingsResult> {
  try {
    return { kind: 'tested', outcome: await testDecisionSettings(server, input) };
  } catch (cause) {
    const invalid = invalidResult(cause);
    if (invalid) return invalid;
    const result = recoverableResult(cause);
    if (result) return result;
    throw cause;
  }
}

/** A 400 or 422 refusing a save, with the gateway's reason and code. */
function refusalOf(cause: unknown): DecisionRefusal | null {
  if (!(cause instanceof GatewayError) || cause.kind !== 'http') return null;
  if (cause.status !== 400 && cause.status !== 422) return null;
  const fromBody = decisionRefusalFromBody(parsedBody(cause.body));
  return {
    code: cause.code ?? fromBody?.code ?? null,
    message: cause.detail ?? fromBody?.message ?? cause.message,
  };
}

function parsedBody(body: string | undefined): unknown {
  if (!body) return null;
  try {
    return JSON.parse(body);
  } catch {
    return null;
  }
}

/**
 * A 400 or 422, with the gateway's explanation. FastAPI's own validation
 * answers with a list of `{loc, msg}` rather than a sentence, so those are
 * joined: "Input should be less than or equal to 1" reads better in a form
 * than the status line and raw JSON.
 */
function invalidResult(cause: unknown): { kind: 'invalid'; message: string } | null {
  if (!(cause instanceof GatewayError) || cause.kind !== 'http') return null;
  if (cause.status !== 400 && cause.status !== 422) return null;
  return {
    kind: 'invalid',
    message: cause.detail ?? validationMessages(cause.body) ?? cause.message,
  };
}

function validationMessages(body: string | undefined): string | null {
  if (!body) return null;
  try {
    const parsed = JSON.parse(body) as { detail?: unknown };
    if (!Array.isArray(parsed.detail)) return null;
    const messages = parsed.detail
      .map((item: unknown) => fieldMessage(item))
      .filter((message): message is string => message !== null);
    return messages.length > 0 ? messages.join('; ') : null;
  } catch {
    return null;
  }
}

function fieldMessage(item: unknown): string | null {
  if (typeof item !== 'object' || item === null) return null;
  const { loc, msg } = item as { loc?: unknown; msg?: unknown };
  if (typeof msg !== 'string') return null;
  const field = Array.isArray(loc) ? loc.filter((part) => part !== 'body').at(-1) : undefined;
  return typeof field === 'string' ? `${field}: ${msg}` : msg;
}

/** The failure cases every decision settings call can produce, all behind the
 * same workspace-admin gate. */
function recoverableResult(
  cause: unknown
): { kind: 'unauthenticated' } | { kind: 'forbidden' } | { kind: 'error'; message: string } | null {
  if (!(cause instanceof GatewayError)) return null;
  if (cause.kind === 'unauthorized') return { kind: 'unauthenticated' };
  if (cause.kind === 'network') return { kind: 'error', message: cause.message };
  if (cause.kind === 'http' && cause.status === 403) return { kind: 'forbidden' };
  return null;
}
