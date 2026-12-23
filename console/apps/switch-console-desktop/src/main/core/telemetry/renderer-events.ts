import { z } from 'zod';
import { serverKindById } from '@main/core/switch-servers/server-kind';
import { log } from '@main/lib/logger';
import { ALL_COMMAND_DEFS, type CommandId } from '@shared/commands';
import { ADD_SERVER_CHOICES, ADD_SERVER_STEPS } from '@shared/core/switch-servers/add-server-steps';
import type { RendererTelemetryEvents } from '@shared/core/telemetry/renderer-events';
import { VIEW_IDS } from '@shared/core/views/view-ids';
import type { TelemetryEventMap, TelemetryEventName } from './events';
import { trackEvent, trackEventAt } from './telemetry-service';

/**
 * The command ids that exist, as a set to check a received value against.
 *
 * Derived from the definitions rather than listed again: the ids are already
 * written down once, and a second copy is a second thing to forget.
 */
const COMMAND_IDS = new Set<string>(ALL_COMMAND_DEFS.map((c) => c.id));

const commandId = z.custom<CommandId>(
  (value) => typeof value === 'string' && COMMAND_IDS.has(value)
);

/**
 * The events the user interface may ask for, and the only values it may supply.
 *
 * Most of what the app reports happens in the main process, where a call site is
 * type-checked against the catalogue and reviewed. These are the exceptions:
 * moments that exist only in the interface — which screen was opened, which
 * command was run, where someone stopped in the first run — and there is no way
 * to observe them from the other side.
 *
 * This is a gate, not a second emitter. Nothing here builds or sends a payload:
 * a validated call goes to the same `trackEvent`, the same consent check and the
 * same property filter as every other event. What it adds is the one thing the
 * main process cannot take on trust — that a value which crossed a process
 * boundary is still one of the values the catalogue allows. A type does not
 * survive that crossing; these schemas are what replaces it.
 *
 * Adding an event here is therefore a wider decision than adding one in the main
 * process, and the list is meant to stay short. If a moment can be observed from
 * the main process, observe it there.
 */
const RENDERER_TELEMETRY_SCHEMAS = {
  view_opened: z.object({ view_id: z.enum(VIEW_IDS) }),
  command_executed: z.object({
    command_id: commandId,
    invoked_by: z.enum(['palette', 'shortcut']),
  }),
  deeplink_opened: z.object({ resolved: z.boolean(), cold_start: z.boolean() }),
  add_server_step: z.object({
    step: z.enum(ADD_SERVER_STEPS),
    choice: z.enum(ADD_SERVER_CHOICES),
    first_run: z.boolean(),
    rehearsal: z.boolean(),
  }),
  onboarding_page: z.object({
    page: z.enum([
      'welcome',
      'how_to_run',
      'local_setup',
      'server_address',
      'sign_in',
      'choose_workspace',
      'create_workspace',
      'meet_buddy',
      'provider_setup',
      'license',
      'team_survey',
    ]),
    path: z.enum(['none', 'cloud', 'local', 'external']),
    rehearsal: z.boolean(),
  }),
  onboarding_action: z.object({
    action: z.enum([
      'intro_played',
      'intro_skipped',
      'intro_failed',
      'finished',
      'finished_with_buddy',
      'finished_without_buddy',
      'finished_buddy_not_offered',
      'finish_later',
      'back_to_app',
      'buddy_open_failed',
      'sign_in_chosen',
      'sign_up_chosen',
      'workspaces_load_failed',
      'workspaces_retry',
      'workspace_opened',
      'workspace_opened_automatically',
      'sent_to_create_workspace',
      'connections_skipped',
      'agent_step_closed',
      'license_accepted',
      'survey_answered',
    ]),
    outcome: z.enum(['success', 'failure']),
    rehearsal: z.boolean(),
  }),
  buddy_step: z.object({
    action: z.enum([
      'start',
      'start_queued',
      'start_dropped',
      'skip',
      'back',
      'setup_opened',
      'install',
      'sign_in',
      'sign_in_succeeded',
      'sign_in_failed',
      'sign_in_cancelled',
      'sign_in_code_sent',
      'check_again',
      'check_again_found',
      'check_again_none',
      'check_again_failed',
      'create_failed',
      'opened_existing',
      'intro_opened',
      'intro_dismissed',
      'flags_failed',
      'flags_retry',
      'not_offered',
      'computer_consent_shown',
      'computer_turned_on',
      'computer_cancelled',
      'computer_retry',
      'computer_failed',
      'providers_gave_up',
      'no_provider_ready',
    ]),
    provider: z.enum([
      'claude',
      'codex',
      'opencode',
      'cursor',
      'antigravity',
      'deepseek-harness',
      'pi',
      'copilot',
      'kiro',
      'mistral-vibe',
      'goose',
      'qwen',
      'droid',
      'cline',
      'junie',
      'hermes',
      'muse',
      'none',
    ]),
    rehearsal: z.boolean(),
  }),
  home_action: z.object({
    action: z.enum(['chip', 'connect_ai', 'start_buddy', 'message']),
    chip: z.enum([
      'connect_chat_app',
      'first_agent',
      'team_room',
      'new_room',
      'new_agent',
      'room_instructions',
      'none',
    ]),
  }),
  renderer_crashed: z.object({}),
} as const satisfies {
  [K in RendererTelemetryEvent]: z.ZodType<RendererTelemetryEvents[K]>;
};

/**
 * The events about one server, which carry its kind: read here from the
 * server the interface named, never supplied by the interface.
 */
const SERVER_KIND_EVENTS = new Set<RendererTelemetryEvent>([
  'onboarding_action',
  'buddy_step',
  'home_action',
]);

/**
 * What the main process adds to an event the interface reported, so the
 * catalogue's shape is the interface's plus these. Asserted below.
 */
type AddedHere = { server_kind: TelemetryEventMap['buddy_step']['server_kind'] };

/**
 * What this gate lets through is exactly what the catalogue declares.
 *
 * Comparing `RendererTelemetryEvents` to `TelemetryEventMap` would prove
 * nothing — the catalogue *defines* those events as the shared shapes
 * (see `./events`), so the two sides are the same type by construction and any
 * such assertion is a tautology. The pair that can genuinely disagree is the
 * schema and the shape: a schema is hand-written, and one that forgets a
 * property parses a payload without it, strips it, and reports an event missing
 * a dimension.
 *
 * So the check is on the schemas' *output*. The `satisfies` above already
 * refuses a schema that omits a required property; this refuses the other
 * direction, a schema that admits one the catalogue does not declare.
 *
 * Written as `[X] extends [never]` rather than indexing the map by the union:
 * an indexed access distributes and then collapses, so `true | never` is `true`
 * and only an *every* event mismatch would fail. That is how the assertion this
 * replaces passed while being wrong.
 *
 * Read off `shape` rather than `z.infer`, which widens the two property-less
 * schemas to a `keyof` of `string` — a check whose failure mode is "every event
 * looks wrong" is no more use than one that never fails.
 */
type SchemaExtra = {
  [K in RendererTelemetryEvent]: Exclude<
    keyof (typeof RENDERER_TELEMETRY_SCHEMAS)[K]['shape'],
    keyof RendererTelemetryEvents[K]
  >;
}[RendererTelemetryEvent];

/**
 * The catalogue declares nothing for an interface event beyond what the
 * interface supplies and what is added here: a property it declared and
 * neither side filled would be dropped at the emitter, the event sent minus
 * a dimension.
 */
type CatalogueExtra = {
  [K in RendererTelemetryEvent]: Exclude<
    keyof TelemetryEventMap[K],
    keyof RendererTelemetryEvents[K] | keyof AddedHere
  >;
}[RendererTelemetryEvent];

const _catalogueAddsOnlyServerKind: [CatalogueExtra] extends [never] ? true : never = true;
void _catalogueAddsOnlyServerKind;

const _schemasAddNothing: [SchemaExtra] extends [never] ? true : never = true;
void _schemasAddNothing;

/** Every event the interface may report is one the catalogue knows about. */
const _rendererEventsAreCatalogued: [Exclude<RendererTelemetryEvent, TelemetryEventName>] extends [
  never,
]
  ? true
  : never = true;
void _rendererEventsAreCatalogued;

/**
 * The events the interface is allowed to report.
 *
 * Named as a union rather than derived from the schema map, so that widening the
 * map is a deliberate edit in two places rather than a side effect of adding a
 * schema.
 */
export type RendererTelemetryEvent =
  | 'view_opened'
  | 'command_executed'
  | 'deeplink_opened'
  | 'add_server_step'
  | 'onboarding_page'
  | 'onboarding_action'
  | 'buddy_step'
  | 'home_action'
  | 'renderer_crashed';

export type RendererTelemetryRequest = {
  name: RendererTelemetryEvent;
  properties: Record<string, unknown>;
  /**
   * The server the moment is about, when it is about one. Used here to read
   * that server's kind and the person it reports, and never sent: an id the
   * app does not hold reads as no server.
   */
  serverId?: unknown;
};

/** The server a request named, as an id to look up, or null for none worth looking up. */
function namedServer(serverId: unknown): string | null {
  return typeof serverId === 'string' && serverId.length > 0 && serverId.length <= 128
    ? serverId
    : null;
}

/**
 * Report an event the interface observed, if it is one it may report.
 *
 * A request naming an event that is not on the list, or carrying a value that is
 * not one the catalogue allows, is dropped rather than sent — and said out loud,
 * because it means a call site and this list disagree, which is a bug in the app
 * and not something a user should be transmitting on behalf of.
 */
export function trackFromRenderer(request: RendererTelemetryRequest): void {
  const schema = RENDERER_TELEMETRY_SCHEMAS[request.name];
  if (!schema) {
    log.warn('telemetry: renderer asked for an event it may not send', {
      event: 'telemetry_renderer_rejected',
      telemetryEvent: request.name,
      reason: 'not_permitted',
    });
    return;
  }

  const parsed = schema.safeParse(request.properties);
  if (!parsed.success) {
    // The values are deliberately not logged: a value that failed this check is
    // exactly the kind of thing that must not be written down either.
    log.warn('telemetry: renderer sent a value the catalogue does not allow', {
      event: 'telemetry_renderer_rejected',
      telemetryEvent: request.name,
      reason: 'invalid_properties',
    });
    return;
  }

  if (!SERVER_KIND_EVENTS.has(request.name)) {
    // Not about one server, so sent under no person's id whatever server the
    // interface named.
    trackEvent(request.name, parsed.data as TelemetryEventMap[RendererTelemetryEvent]);
    return;
  }
  const serverId = namedServer(request.serverId);
  // Timed now, not once the server is read: the event happened when it was reported.
  const at = Date.now();
  void serverKindById(serverId).then((server_kind) =>
    trackEventAt(
      request.name,
      { ...parsed.data, server_kind } as TelemetryEventMap[RendererTelemetryEvent],
      at,
      { serverId }
    )
  );
}
