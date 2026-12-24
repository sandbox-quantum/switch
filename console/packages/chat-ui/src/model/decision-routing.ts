import type { DefaultRoutingMode } from '@switch-console/switch-client/contracts/room-settings';
import type {
  DecisionBackend,
  DecisionRefusal,
  DecisionSettings,
  DecisionSettingsInput,
  DecisionTestInput,
  DecisionTestOutcome,
} from '../contracts/decision-routing';
import { ROUTING_MODE_HINTS, ROUTING_MODE_LABELS } from './room-routing';

/** The Message routing form's values: where decisions come from, and the own endpoint's fields. */
export type DecisionForm = {
  choice: DecisionBackend;
  endpoint: string;
  /** A new key; blank keeps whatever key is stored. */
  apiKey: string;
  /** Remove the stored key on save. */
  clearApiKey: boolean;
  /** As typed; blank leaves it to the endpoint's own. */
  threshold: string;
};

/** The workspace default's choices: a mode, or the server's default (`null`). */
export type DefaultRoutingChoice = DefaultRoutingMode | 'server_default';

/** A workspace default choice's name; the server's default names its mode when known. */
export function defaultRoutingLabel(
  choice: DefaultRoutingChoice,
  serverDefault: DefaultRoutingMode | null
): string {
  if (choice !== 'server_default') return ROUTING_MODE_LABELS[choice];
  return serverDefault === null
    ? 'Server default'
    : `Server default (${ROUTING_MODE_LABELS[serverDefault]})`;
}

/** The line under a workspace default choice. */
export function defaultRoutingHint(choice: DefaultRoutingChoice): string {
  return choice === 'server_default'
    ? 'Whatever this server uses for workspaces that haven’t chosen.'
    : ROUTING_MODE_HINTS[choice];
}

/** The server's model in a few words: its label, else its model id, else a plain name. */
export function serverModelName(settings: DecisionSettings): string {
  return settings.serverDefault.label ?? settings.serverDefault.model ?? 'this server’s model';
}

/** The model id beside the label, when the server gives both; null otherwise. */
export function serverModelDetail(settings: DecisionSettings): string | null {
  const { label, model } = settings.serverDefault;
  return label !== null && model !== null && model !== label ? model : null;
}

/** Where the workspace's Auto-route decisions come from, in a sentence. */
export function appliesText(settings: DecisionSettings): string {
  if (settings.backend === 'endpoint' && settings.endpointAllowed) {
    return settings.endpoint
      ? `Auto-route asks this workspace’s own endpoint (${settings.endpoint}).`
      : 'Auto-route asks this workspace’s own endpoint.';
  }
  return settings.endpointAllowed
    ? `Auto-route uses ${serverModelName(settings)}, the model this server runs.`
    : `Auto-route uses ${serverModelName(settings)}. Switch chooses the model.`;
}

export function formFor(settings: DecisionSettings): DecisionForm {
  const own = settings.backend === 'endpoint' && settings.endpointAllowed;
  return {
    choice: own ? 'endpoint' : 'server_default',
    endpoint: own ? (settings.endpoint ?? '') : '',
    apiKey: '',
    clearApiKey: false,
    threshold: own && settings.threshold !== null ? String(settings.threshold) : '',
  };
}

/** The threshold as typed: null when blank, NaN when it isn't a number. */
function parsedThreshold(text: string): number | null {
  const trimmed = text.trim();
  if (trimmed === '') return null;
  return Number(trimmed);
}

/**
 * Whether the form moves the saved endpoint to another URL with its key left
 * blank. The server never sends the stored key to a URL other than the one it
 * was saved for, so the form asks for a key, or for the stored one to go.
 */
function endpointMovedWithoutKey(form: DecisionForm, settings: DecisionSettings): boolean {
  return (
    form.choice === 'endpoint' &&
    settings.backend === 'endpoint' &&
    settings.hasKey &&
    settings.endpoint !== form.endpoint.trim() &&
    form.apiKey.trim() === '' &&
    !form.clearApiKey
  );
}

/** What stops the form being saved or tested, in a sentence; null when nothing does. */
export function formProblem(form: DecisionForm, settings: DecisionSettings): string | null {
  if (form.choice !== 'endpoint') return null;
  if (form.endpoint.trim() === '') return 'Enter the endpoint’s URL.';
  if (endpointMovedWithoutKey(form, settings)) {
    return 'The endpoint changed: enter its key, or remove the stored key to call it without one.';
  }
  const threshold = parsedThreshold(form.threshold);
  if (threshold !== null && !(threshold >= 0 && threshold <= 1)) {
    return 'The threshold must be between 0 and 1.';
  }
  return null;
}

/** Whether saving the form would change nothing: the server's model, already in use. */
export function formUnchanged(form: DecisionForm, settings: DecisionSettings): boolean {
  return form.choice === 'server_default' && settings.backend === 'server_default';
}

/** The body a save sends for the form. A blank key is left out, so the stored one is kept. */
export function inputFor(form: DecisionForm): DecisionSettingsInput {
  if (form.choice === 'server_default') return { backend: 'server_default' };
  const apiKey = form.apiKey.trim();
  return {
    backend: 'endpoint',
    endpoint: form.endpoint.trim(),
    ...(apiKey !== '' ? { apiKey } : {}),
    ...(apiKey === '' && form.clearApiKey ? { clearApiKey: true } : {}),
    threshold: parsedThreshold(form.threshold),
  };
}

/**
 * What Test sends for the form, or why it can't run. The server's model is
 * tested as `default`, with the server's own settings.
 */
export function testInputFor(
  form: DecisionForm,
  settings: DecisionSettings
): { input: DecisionTestInput } | { blocked: string } {
  if (form.choice === 'server_default') return { input: { backend: 'default' } };
  const problem = formProblem(form, settings);
  if (problem !== null) return { blocked: problem };
  return { input: inputFor(form) as Extract<DecisionTestInput, { backend: 'endpoint' }> };
}

/** A refused save in words: the known reasons in plain terms, anything else in the server's. */
export function refusalText(refusal: DecisionRefusal): string {
  switch (refusal.code) {
    case 'endpoint_not_allowed':
      return 'This server doesn’t let a workspace use its own endpoint. Auto-route uses the server’s model.';
    case 'backend_not_offered':
      return 'This server chooses the model, so it can’t be changed here.';
    default:
      return refusal.message;
  }
}

/** "0.42 s" */
export function latencyText(ms: number): string {
  return `${(ms / 1000).toFixed(2)} s`;
}

/** A test's result in a sentence: the pick, confidence and latency, or why it failed. */
export function testOutcomeText(outcome: DecisionTestOutcome): string {
  if (!outcome.ok) {
    return outcome.error?.message ?? 'The test failed without saying why.';
  }
  const pick = outcome.agent === null ? 'Picked nobody' : `Picked ${outcome.agent}`;
  const parts = [pick];
  if (outcome.confidence !== null) parts.push(`confidence ${outcome.confidence.toFixed(2)}`);
  if (outcome.latencyMs !== null) parts.push(latencyText(outcome.latencyMs));
  return parts.join(' · ');
}
