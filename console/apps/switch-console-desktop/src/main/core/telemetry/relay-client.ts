import { randomUUID } from 'node:crypto';
import type { TelemetryConfig, TelemetryEnv } from './config';
import {
  TELEMETRY_EVENT_PROPERTIES,
  type TelemetryEventMap,
  type TelemetryEventName,
} from './events';
import type { TelemetryInternal } from './internal-account';

const SEND_TIMEOUT_MS = 10_000;

/**
 * Events from every product share one Amplitude project, so a bare
 * `session_started` would sit next to another product's and nobody could tell
 * whose it was.
 */
const EVENT_NAME_PREFIX = 'switch_console';

/** What the app calls itself to the relay, and to Datadog beyond it. */
const SERVICE_NAME = 'switch-console';

/**
 * Sent in place of whatever the HTTP client would otherwise volunteer, so that
 * everything leaving the machine is chosen here — and so the relay's operators
 * can see which client their traffic is coming from.
 */
const USER_AGENT = SERVICE_NAME;

/**
 * The name is sent twice, in both of the places the relay looks.
 *
 * `eventName` is the OTLP log record's own field and the first thing the
 * relay's exporter reads — it is what the reference client sends, and the only
 * form older builds of that exporter understand at all. The attribute is its
 * documented fallback, and is separately what the relay's "drop records with no
 * name" filter tests.
 *
 * Sending one was not enough: a record naming itself only in the attribute
 * survives the filter and reaches the exporter with an empty name field, which
 * an exporter without the fallback discards. Every step of that answers 200, so
 * nothing here would ever have seen it happen.
 */
const EVENT_NAME_ATTRIBUTE = 'event.name';

/**
 * A random id for each record, fresh every time one is built.
 *
 * The relay derives Amplitude's `insert_id`, which Amplitude uses to drop a
 * repeat, from a hash of the record's attributes and its millisecond. Two real
 * events alike in every property and made in the same millisecond — the rooms
 * of one template run, the sessions of an agent deleted at once — would hash
 * the same and arrive as one. This keeps them apart. It is random, kept
 * nowhere, and names the record and nothing else.
 */
const INSERT_ID_ATTRIBUTE = 'flint.insert_id';

/**
 * The session the event belongs to, for the relay to put where Amplitude reads
 * a session: the time its first event happened in epoch milliseconds, or -1
 * for an event nobody caused (`./session`).
 */
const SESSION_ID_ATTRIBUTE = 'flint.session_id';

/**
 * The person an event about one server is about, as that server reports them
 * (`./server-user-ids`): a pseudonym the server makes from their account, which
 * the relay sends as Amplitude's user id. Only on an event about a server whose
 * session gave one; never on any other. Reserved: no event may declare it.
 */
export const USER_ID_ATTRIBUTE = 'user_id';

export type TelemetrySendErrorCode =
  | 'timeout'
  | 'network'
  | 'http_status'
  | 'rejected'
  | 'unexpected';

export class TelemetrySendError extends Error {
  constructor(
    readonly code: TelemetrySendErrorCode,
    message: string
  ) {
    super(message);
    this.name = 'TelemetrySendError';
  }
}

/** The ambient facts every event carries, resolved once per send. */
export type TelemetryContext = {
  /**
   * The relay's guard: a canonical UUID identifying this installation, which it
   * requires on every payload and forwards as Amplitude's device id. A payload
   * without one is dropped in silence.
   */
  clientId: string;
  appVersion: string;
  osType: string;
  osVersion: string;
  build: TelemetryConfig['build'];
  /** The Amplitude project the event belongs in, which the relay routes on. */
  telemetryEnv: TelemetryEnv;
  /** Whether the person is staff, from their account's email domain. */
  internal: TelemetryInternal;
  timeMs: number;
  /** When the session began, in epoch milliseconds; -1 for an event nobody caused. */
  sessionId: number;
  /** The server's pseudonym for the person, for an event about that server; else null. */
  userId: string | null;
};

/**
 * What a catalogued property may be, once it is data rather than a type.
 *
 * The three kinds the catalogue allows: an enumerated string, a count, and a
 * yes/no. Not an object, not an array, not null — anything else is a bug in a
 * call site rather than a value to find an encoding for.
 */
type TelemetryValue = string | number | boolean;

type OtlpValue = { stringValue: string } | { boolValue: boolean } | { doubleValue: number };

type OtlpAttribute = { key: string; value: OtlpValue };

/**
 * A property in the shape OTLP carries it.
 *
 * Numbers go as `doubleValue` rather than `intValue`: OTLP's int64 is a string
 * in JSON, which invites a receiver to treat a count as text and makes it
 * useless to average. Every count in the catalogue is small and exact as a
 * double, so nothing is lost by not distinguishing the two.
 */
function otlpValue(value: TelemetryValue): OtlpValue {
  if (typeof value === 'boolean') return { boolValue: value };
  if (typeof value === 'number') return { doubleValue: value };
  return { stringValue: value };
}

function attributes(values: Record<string, TelemetryValue>): OtlpAttribute[] {
  return Object.entries(values).map(([key, value]) => ({ key, value: otlpValue(value) }));
}

/**
 * Keep only the properties the catalogue names for this event.
 *
 * The types make an unexpected property a compile error at every call site that
 * passes an object literal — but not through a spread, which is how a field
 * added to some internal shape for an unrelated reason could otherwise arrive
 * in a payload. This is where that stops being a convention.
 */
function allowedProperties<K extends TelemetryEventName>(
  name: K,
  properties: TelemetryEventMap[K]
): Record<string, TelemetryValue> {
  const allowed: Record<string, TelemetryValue> = {};
  for (const key of TELEMETRY_EVENT_PROPERTIES[name]) {
    const value = (properties as Record<string, unknown>)[key];
    // Coercing a missing property would send the string "undefined" as though
    // it were data. Refusing means the event is dropped and the mismatch is
    // logged, which is the lesser of the two. `null` and `undefined` both fail
    // here, as does anything structured — an object reaching a payload is how a
    // field nobody catalogued gets sent.
    if (typeof value !== 'string' && typeof value !== 'number' && typeof value !== 'boolean') {
      throw new TelemetrySendError(
        'unexpected',
        `Event ${name} is missing the catalogued property ${key}`
      );
    }
    // A number that is not a real number has no meaning at the far end and
    // would serialise to `null`, silently turning a count into an absence.
    if (typeof value === 'number' && !Number.isFinite(value)) {
      throw new TelemetrySendError('unexpected', `Event ${name} has a non-finite value for ${key}`);
    }
    allowed[key] = value;
  }
  return allowed;
}

/**
 * One event, as a single OTLP log record.
 *
 * The relay turns this into an Amplitude event — the name becomes `event_type`,
 * the client id becomes `device_id`, and the log attributes become
 * `event_properties` — and forwards the same record to Datadog. Both
 * destinations see exactly what is built here and nothing else.
 */
export function buildOtlpPayload<K extends TelemetryEventName>(
  name: K,
  properties: TelemetryEventMap[K],
  context: TelemetryContext
): Record<string, unknown> {
  const timeNano = String(BigInt(context.timeMs) * 1_000_000n);
  const eventName = `${EVENT_NAME_PREFIX}.${name}`;

  return {
    resourceLogs: [
      {
        resource: {
          attributes: attributes({
            'service.name': SERVICE_NAME,
            'service.version': context.appVersion,
            'switch_trust.client_id': context.clientId,
            'switch_trust.env': context.telemetryEnv,
            'switch_trust.internal': context.internal,
            'os.type': context.osType,
            'os.version': context.osVersion,
          }),
        },
        scopeLogs: [
          {
            scope: { name: SERVICE_NAME, version: context.appVersion },
            logRecords: [
              {
                timeUnixNano: timeNano,
                observedTimeUnixNano: timeNano,
                eventName,
                severityNumber: 9,
                severityText: 'INFO',
                // The relay forwards the same record to Datadog, which reads
                // the body as the log message. Without one every event is a
                // blank line there. The name is already leaving the machine as
                // an attribute, so repeating it here discloses nothing new.
                body: { stringValue: eventName },
                attributes: attributes({
                  [EVENT_NAME_ATTRIBUTE]: eventName,
                  ...allowedProperties(name, properties),
                  build: context.build,
                  [INSERT_ID_ATTRIBUTE]: randomUUID(),
                  [SESSION_ID_ATTRIBUTE]: context.sessionId,
                  ...(context.userId !== null ? { [USER_ID_ATTRIBUTE]: context.userId } : {}),
                }),
              },
            ],
          },
        ],
      },
    ],
  };
}

/**
 * Post one event to the relay.
 *
 * A direct `fetch` of hand-built OTLP rather than the OpenTelemetry SDK,
 * deliberately: what leaves the machine, and when, is the promise being made to
 * the user, and an SDK brings its own batching, retry and identity behaviour.
 * Everything sent is visible in this file. The cost is that the wire format is
 * ours to keep correct, which is what the tests are for.
 *
 * Throws {@link TelemetrySendError} on any failure. There is no retry — an event
 * lost to a flaky network is lost, which is the right trade for something the
 * user never sees and must never wait on.
 *
 * A 200 does not prove the event arrived. The relay drops a payload it cannot
 * name or whose client id fails its guard, and answers 200 either way — so the
 * partial-success body is read for the cases where it does say something.
 */
export async function postTelemetryEvent(
  payload: Record<string, unknown>,
  config: TelemetryConfig
): Promise<void> {
  let response: Response;
  try {
    response = await fetch(config.endpoint, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'User-Agent': USER_AGENT },
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(SEND_TIMEOUT_MS),
    });
  } catch (error) {
    const timedOut = error instanceof Error && error.name === 'TimeoutError';
    throw new TelemetrySendError(timedOut ? 'timeout' : 'network', String(error));
  }

  if (!response.ok) {
    throw new TelemetrySendError('http_status', `Relay responded ${response.status}`);
  }

  await reportRejection(response);
}

/**
 * OTLP allows a 200 to carry a count of records the receiver would not take.
 *
 * Today's relay drops on a failed guard without reporting one, so this will
 * usually be empty — but it is the only channel through which a rejection can
 * ever become visible from here, and reading it costs one parse of a very small
 * body. A response that is not JSON at all is not worth a second failure.
 */
async function reportRejection(response: Response): Promise<void> {
  const body = (await response.json().catch(() => null)) as {
    partialSuccess?: { rejectedLogRecords?: string | number; errorMessage?: string };
  } | null;

  const rejected = Number(body?.partialSuccess?.rejectedLogRecords ?? 0);
  if (!rejected) return;

  throw new TelemetrySendError(
    'rejected',
    `Relay rejected ${rejected} record(s): ${body?.partialSuccess?.errorMessage ?? 'no reason given'}`
  );
}
