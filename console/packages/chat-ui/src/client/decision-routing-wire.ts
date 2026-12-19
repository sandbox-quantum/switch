import type { DefaultRoutingMode } from '@switch-console/switch-client/contracts/room-settings';
import type {
  DecisionRefusal,
  DecisionSettings,
  DecisionSettingsInput,
  DecisionTestInput,
  DecisionTestOutcome,
  DefaultRouting,
} from '../contracts/decision-routing';

/**
 * The gateway's `GET /decision-settings` answer. The fields after the first
 * group are an older server's, which predates the server choosing the model:
 * read so its page still loads, with only what it can still mean.
 */
export type DecisionSettingsJson = {
  backend?: string;
  endpoint?: string | null;
  has_key?: boolean;
  threshold?: number | null;
  endpoint_allowed?: boolean;
  server_default?: {
    label?: string | null;
    model?: string | null;
    /** An older server's description of its default. */
    info?: { label?: string | null; model?: string | null } | null;
  } | null;
  /** An older server's saved choice. */
  workspace?: {
    backend?: string;
    endpoint?: string | null;
    threshold?: number | null;
    has_api_key?: boolean;
  } | null;
};

/** The gateway's `POST /decision-settings/test` answer. */
export type DecisionTestJson = {
  ok: boolean;
  agent: string | null;
  model_choice: string | null;
  confidence: number | null;
  latency_ms: number | null;
  backend: string | null;
  error: { code: string; message: string } | null;
};

/** The gateway's `GET/PUT /decision-settings/default-routing` answer. */
export type DefaultRoutingJson = {
  mode: DefaultRoutingMode | null;
  server_default?: DefaultRoutingMode | null;
};

/** A workspace's decision settings as the gateway answers for them. */
export function decisionSettingsFromJson(json: DecisionSettingsJson): DecisionSettings {
  const older = json.workspace ?? null;
  const backend = json.backend ?? (older?.backend === 'endpoint' ? 'endpoint' : 'server_default');
  const info = json.server_default?.info ?? null;
  return {
    // Any other saved value is one the server no longer offers, and the server's model applies.
    backend: backend === 'endpoint' ? 'endpoint' : 'server_default',
    endpoint: json.endpoint ?? older?.endpoint ?? null,
    hasKey: json.has_key ?? older?.has_api_key ?? false,
    threshold: json.threshold ?? older?.threshold ?? null,
    // An older server took an own endpoint wherever it ran.
    endpointAllowed: json.endpoint_allowed ?? true,
    serverDefault: {
      label: json.server_default?.label ?? info?.label ?? null,
      model: json.server_default?.model ?? info?.model ?? null,
    },
  };
}

/** The wire body a save or a test sends; a field left out is left alone. */
export function decisionSettingsBody(
  input: DecisionSettingsInput | DecisionTestInput
): Record<string, unknown> {
  if (input.backend !== 'endpoint') return { backend: input.backend };
  return {
    backend: 'endpoint',
    endpoint: input.endpoint,
    ...(input.apiKey !== undefined ? { api_key: input.apiKey } : {}),
    ...(input.clearApiKey ? { clear_api_key: true } : {}),
    threshold: input.threshold,
  };
}

export function decisionTestOutcomeFromJson(json: DecisionTestJson): DecisionTestOutcome {
  return {
    ok: json.ok,
    agent: json.agent,
    modelChoice: json.model_choice,
    confidence: json.confidence,
    latencyMs: json.latency_ms,
    backend: json.backend,
    error: json.error,
  };
}

export function defaultRoutingFromJson(json: DefaultRoutingJson): DefaultRouting {
  return { mode: json.mode ?? null, serverDefault: json.server_default ?? null };
}

/**
 * A refused save's reason, from a 422 body in either of the gateway's shapes:
 * `{"detail": {"code", "message"}}` or `{"detail": "…", "code": "…"}`. A
 * validation list is joined into one sentence. Null for a body that says
 * nothing readable.
 */
export function decisionRefusalFromBody(body: unknown): DecisionRefusal | null {
  if (typeof body !== 'object' || body === null) return null;
  const { detail, code } = body as { detail?: unknown; code?: unknown };
  const topCode = typeof code === 'string' ? code : null;
  if (typeof detail === 'string') return { code: topCode, message: detail };
  if (Array.isArray(detail)) {
    const messages = detail
      .map((item: unknown) =>
        typeof item === 'object' &&
        item !== null &&
        typeof (item as { msg?: unknown }).msg === 'string'
          ? (item as { msg: string }).msg
          : null
      )
      .filter((message): message is string => message !== null);
    return messages.length > 0 ? { code: topCode, message: messages.join('; ') } : null;
  }
  if (typeof detail === 'object' && detail !== null) {
    const record = detail as { code?: unknown; message?: unknown; error?: unknown };
    const message =
      typeof record.message === 'string'
        ? record.message
        : typeof record.error === 'string'
          ? record.error
          : null;
    const detailCode = typeof record.code === 'string' ? record.code : topCode;
    if (message !== null || detailCode !== null) {
      return { code: detailCode, message: message ?? 'The server refused this.' };
    }
  }
  return null;
}
