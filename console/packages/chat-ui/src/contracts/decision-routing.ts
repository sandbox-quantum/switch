/**
 * A workspace's message routing as Settings → Message routing shows it: the
 * routing its rooms follow by default, and where Auto-route's decisions come
 * from. The model is the server's choice, never the workspace's; a
 * self-hosted server may let a workspace use its own decision endpoint
 * instead.
 */
import type { DefaultRoutingMode } from '@switch-console/switch-client/contracts/room-settings';

/** Where Auto-route's decisions come from: the server's model, or the workspace's own endpoint. */
export type DecisionBackend = 'server_default' | 'endpoint';

/**
 * A workspace's decision settings (`GET /decision-settings`). The key is
 * never returned, only whether one is stored. `endpointAllowed` is false on
 * Switch Cloud, where only the server's model is used.
 */
export type DecisionSettings = {
  backend: DecisionBackend;
  endpoint: string | null;
  hasKey: boolean;
  threshold: number | null;
  endpointAllowed: boolean;
  /** The server's model as people read it; either is null where the server does not say. */
  serverDefault: { label: string | null; model: string | null };
};

/**
 * What a save sends (`PUT /decision-settings`). A blank key is left out, so
 * the stored one is kept; `clearApiKey` removes it.
 */
export type DecisionSettingsInput =
  | { backend: 'server_default' }
  | {
      backend: 'endpoint';
      endpoint: string;
      apiKey?: string;
      clearApiKey?: boolean;
      threshold: number | null;
    };

/** What a test runs against: the endpoint as entered, or the server's own model. */
export type DecisionTestInput =
  | { backend: 'default' }
  | Extract<DecisionSettingsInput, { backend: 'endpoint' }>;

/** One sample decision: the pick (null for nobody), its confidence and latency, or why it failed. */
export type DecisionTestOutcome = {
  ok: boolean;
  agent: string | null;
  modelChoice: string | null;
  confidence: number | null;
  latencyMs: number | null;
  backend: string | null;
  error: { code: string; message: string } | null;
};

/**
 * A save the server refused for its values, with its machine-readable reason
 * where it gave one: `endpoint_not_allowed` (this server does not take an own
 * endpoint) or `backend_not_offered` (a model was named; the server chooses).
 */
export type DecisionRefusal = { code: string | null; message: string };

/** The answer to a save: the settings as they now stand, or why they were refused. */
export type DecisionSaveResult =
  | { kind: 'saved'; settings: DecisionSettings }
  | { kind: 'refused'; refusal: DecisionRefusal };

/**
 * A workspace's default routing (`GET/PUT /decision-settings/default-routing`):
 * a mode, or null to follow the server's default. `serverDefault` is the mode
 * the server's default is, null when an older server does not say.
 */
export type DefaultRouting = {
  mode: DefaultRoutingMode | null;
  serverDefault: DefaultRoutingMode | null;
};
