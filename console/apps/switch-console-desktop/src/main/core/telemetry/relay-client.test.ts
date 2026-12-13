import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { TelemetryConfig } from './config';
import {
  buildOtlpPayload,
  postTelemetryEvent,
  TelemetrySendError,
  type TelemetryContext,
} from './relay-client';

const CONTEXT: TelemetryContext = {
  clientId: '11111111-2222-4333-8444-555555555555',
  appVersion: '1.2.3',
  osType: 'darwin',
  osVersion: '24.3.0',
  build: 'stable',
  telemetryEnv: 'prod',
  internal: 'false',
  timeMs: 1_700_000_000_000,
  sessionId: 1_699_999_000_000,
  userId: null,
};

const CONFIG: TelemetryConfig = {
  endpoint: 'https://telemetry.example/v1/logs',
  build: 'stable',
  telemetryEnv: 'prod',
};

type Attribute = { key: string; value: { stringValue: string } };

function resourceAttributes(payload: Record<string, unknown>): Record<string, string> {
  const resourceLogs = payload.resourceLogs as [{ resource: { attributes: Attribute[] } }];
  return Object.fromEntries(
    resourceLogs[0].resource.attributes.map((a) => [a.key, a.value.stringValue])
  );
}

function logRecord(payload: Record<string, unknown>): Record<string, unknown> {
  const resourceLogs = payload.resourceLogs as [
    { scopeLogs: [{ logRecords: [Record<string, unknown>] }] },
  ];
  return resourceLogs[0].scopeLogs[0].logRecords[0];
}

function logAttributes(payload: Record<string, unknown>): Record<string, string> {
  const attributes = logRecord(payload).attributes as Attribute[];
  return Object.fromEntries(attributes.map((a) => [a.key, a.value.stringValue]));
}

/** The attribute values as OTLP actually carries them, kind and all. */
function rawLogAttributes(payload: Record<string, unknown>): Record<string, unknown> {
  const attributes = logRecord(payload).attributes as { key: string; value: unknown }[];
  return Object.fromEntries(attributes.map((a) => [a.key, a.value]));
}

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

const SESSION_STARTED = {
  agent_type: 'codex',
  location: 'local',
  outcome: 'success',
  failure_reason: 'none',
  entry_point: 'sidebar',
  start_source: 'user',
  has_initial_prompt: false,
  connected_to_room: false,
  server_kind: 'cloud',
} as const;

describe('the record that gets built', () => {
  it('carries the client id the relay requires, as a resource attribute', () => {
    // Without it the relay drops the whole payload — and still answers 200.
    const payload = buildOtlpPayload(
      'app_launched',
      { install_kind: 'same', from_version: 'none', update_trigger: 'none' },
      CONTEXT
    );

    expect(resourceAttributes(payload)['switch_trust.client_id']).toBe(CONTEXT.clientId);
  });

  it('says which app and version it is, for both destinations', () => {
    const payload = buildOtlpPayload(
      'app_launched',
      { install_kind: 'same', from_version: 'none', update_trigger: 'none' },
      CONTEXT
    );

    expect(resourceAttributes(payload)).toEqual({
      'service.name': 'switch-console',
      'service.version': '1.2.3',
      'switch_trust.client_id': CONTEXT.clientId,
      'switch_trust.env': 'prod',
      'switch_trust.internal': 'false',
      'os.type': 'darwin',
      'os.version': '24.3.0',
    });
  });

  it('carries no person unless the event is about a server that reports one', () => {
    const payload = buildOtlpPayload('session_started', SESSION_STARTED, CONTEXT);

    expect(logAttributes(payload)).not.toHaveProperty('user_id');
  });

  it("carries the person a server reports, as the relay's user id", () => {
    const payload = buildOtlpPayload('session_started', SESSION_STARTED, {
      ...CONTEXT,
      userId: '0123456789abcdef0123456789abcdef',
    });

    expect(logAttributes(payload).user_id).toBe('0123456789abcdef0123456789abcdef');
    // On the record, never the resource: the install is still the device.
    expect(resourceAttributes(payload)).not.toHaveProperty('user_id');
  });

  it('names the event under this product, since one project holds them all', () => {
    const payload = buildOtlpPayload('session_started', SESSION_STARTED, CONTEXT);

    expect(logAttributes(payload)['event.name']).toBe('switch_console.session_started');
  });

  it('names it in the record field too, which is what the relay reads first', () => {
    // The attribute alone gets a record past the relay's "is it named?" filter
    // and then dropped by an exporter that only reads the field — silently, and
    // with a 200 at every step. Both, or nothing arrives and nothing says so.
    const payload = buildOtlpPayload(
      'app_launched',
      { install_kind: 'same', from_version: 'none', update_trigger: 'none' },
      CONTEXT
    );

    expect(logRecord(payload).eventName).toBe('switch_console.app_launched');
  });

  it('carries the catalogued properties, plus which build sent it', () => {
    const payload = buildOtlpPayload(
      'session_ended',
      { agent_type: 'codex', location: 'remote', outcome: 'normal', server_kind: 'external' },
      CONTEXT
    );

    expect(logAttributes(payload)).toEqual({
      'event.name': 'switch_console.session_ended',
      agent_type: 'codex',
      location: 'remote',
      outcome: 'normal',
      server_kind: 'external',
      build: 'stable',
      'flint.insert_id': expect.stringMatching(UUID),
    });
  });

  it('carries the session as a number, for the relay to hand Amplitude as one', () => {
    const payload = buildOtlpPayload(
      'session_ended',
      { agent_type: 'codex', location: 'remote', outcome: 'normal', server_kind: 'external' },
      CONTEXT
    );
    const background = buildOtlpPayload(
      'session_reopened',
      { agent_type: 'codex', location: 'remote', outcome: 'success' },
      { ...CONTEXT, sessionId: -1 }
    );

    expect(rawLogAttributes(payload)['flint.session_id']).toEqual({
      doubleValue: 1_699_999_000_000,
    });
    expect(rawLogAttributes(background)['flint.session_id']).toEqual({ doubleValue: -1 });
  });

  it('gives every record an id of its own, so two alike in the same millisecond stay two', () => {
    // The relay's de-duplication key is a hash of the record's attributes and
    // its millisecond. Without this, the rooms one template run made, or the
    // sessions of an agent deleted at once, would arrive as one event.
    const build = () =>
      logAttributes(
        buildOtlpPayload(
          'session_ended',
          { agent_type: 'codex', location: 'remote', outcome: 'normal', server_kind: 'external' },
          CONTEXT
        )
      )['flint.insert_id'];

    const first = build();
    const second = build();

    expect(first).toMatch(UUID);
    expect(second).toMatch(UUID);
    expect(first).not.toBe(second);
  });

  it('drops a property the catalogue does not name', () => {
    // Excess-property checking does not apply through a spread, so a field
    // added to some internal shape for an unrelated reason can reach a call
    // site without the compiler objecting. This is where it stops.
    const smuggled = {
      agent_type: 'codex',
      location: 'remote',
      outcome: 'normal',
      server_kind: 'external',
      working_dir: '/Users/someone/secret-project',
    } as never;

    const payload = buildOtlpPayload('session_ended', smuggled, CONTEXT);

    expect(logAttributes(payload)).not.toHaveProperty('working_dir');
    expect(JSON.stringify(payload)).not.toContain('secret-project');
  });

  it('sends an event as its name, its build and its own properties, and nothing else', () => {
    const payload = buildOtlpPayload(
      'app_launched',
      { install_kind: 'new', from_version: 'none', update_trigger: 'none' },
      CONTEXT
    );

    expect(logAttributes(payload)).toEqual({
      'event.name': 'switch_console.app_launched',
      build: 'stable',
      install_kind: 'new',
      from_version: 'none',
      update_trigger: 'none',
      'flint.insert_id': expect.stringMatching(UUID),
    });
  });

  it('carries a body, so the event is not a blank line in the log sink', () => {
    // The relay forwards the same record to Datadog, which reads the body as
    // the message. It repeats the name rather than adding anything new.
    const payload = buildOtlpPayload(
      'app_launched',
      { install_kind: 'same', from_version: 'none', update_trigger: 'none' },
      CONTEXT
    );

    expect(logRecord(payload).body).toEqual({ stringValue: 'switch_console.app_launched' });
  });

  it('refuses to invent a property the catalogue promised', () => {
    // Coercing a missing value would put the string "undefined" into the data
    // as though it were an answer. Better to lose the event and say so.
    const incomplete = { agent_type: 'codex' } as never;

    expect(() => buildOtlpPayload('session_ended', incomplete, CONTEXT)).toThrow(
      /missing the catalogued property/
    );
  });

  it('carries a yes/no as a boolean, not as the word "false"', () => {
    // A string "false" is truthy everywhere it lands, so a flag sent that way
    // reads as always-true in the one place anybody looks at it.
    const payload = buildOtlpPayload('session_started', SESSION_STARTED, CONTEXT);

    expect(rawLogAttributes(payload).has_initial_prompt).toEqual({ boolValue: false });
    expect(rawLogAttributes(payload).connected_to_room).toEqual({ boolValue: false });
  });

  it.each(['true', 'false', 'unknown'] as const)(
    'says whether the person is staff (%s), and nothing about who',
    (internal) => {
      const payload = buildOtlpPayload(
        'app_launched',
        { install_kind: 'same', from_version: 'none', update_trigger: 'none' },
        { ...CONTEXT, internal }
      );

      expect(resourceAttributes(payload)['switch_trust.internal']).toBe(internal);
      expect(JSON.stringify(payload)).not.toContain('@');
    }
  );

  it.each(['prod', 'staging', 'dev', 'local'] as const)(
    'says the event belongs in the %s Amplitude project',
    (telemetryEnv) => {
      // The relay picks the project from this, beside the client id it already
      // requires on the resource.
      const payload = buildOtlpPayload(
        'app_launched',
        { install_kind: 'same', from_version: 'none', update_trigger: 'none' },
        { ...CONTEXT, telemetryEnv }
      );

      expect(resourceAttributes(payload)['switch_trust.env']).toBe(telemetryEnv);
    }
  );

  it('carries a yes as a boolean, not as the word', () => {
    const payload = buildOtlpPayload(
      'session_started',
      { ...SESSION_STARTED, has_initial_prompt: true },
      CONTEXT
    );

    expect(rawLogAttributes(payload).has_initial_prompt).toEqual({ boolValue: true });
  });

  it('carries a count as a number, so it can be summed at the far end', () => {
    // A count sent as text arrives as a category: it can be grouped by, never
    // summed or averaged.
    const payload = buildOtlpPayload(
      'search_performed',
      { status: 'ok', result_count: 3 },
      CONTEXT
    );

    expect(rawLogAttributes(payload).result_count).toEqual({ doubleValue: 3 });
  });

  it('carries a count of zero as a number, not as a property that was never sent', () => {
    const payload = buildOtlpPayload(
      'search_performed',
      { status: 'ok', result_count: 0 },
      CONTEXT
    );

    expect(rawLogAttributes(payload).result_count).toEqual({ doubleValue: 0 });
  });

  it.each([Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY])(
    'refuses a count of %s rather than sending null',
    (count) => {
      // NaN and Infinity both serialise to `null` in JSON, which at the far end
      // is indistinguishable from a property that was never sent.
      const broken = { status: 'ok', result_count: count } as const;

      expect(() => buildOtlpPayload('search_performed', broken, CONTEXT)).toThrow(/non-finite/);
    }
  );

  it('stamps the time in nanoseconds, which is what OTLP counts in', () => {
    const payload = buildOtlpPayload(
      'app_launched',
      { install_kind: 'same', from_version: 'none', update_trigger: 'none' },
      CONTEXT
    );

    const record = logRecord(payload);
    expect(record.timeUnixNano).toBe('1700000000000000000');
    expect(record.observedTimeUnixNano).toBe('1700000000000000000');
  });
});

describe('sending it', () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    vi.stubGlobal('fetch', fetchMock);
    fetchMock.mockReset();
    // What the relay actually answers: a 200 whose body reports nothing
    // rejected. A double without `json` would not be a Response.
    fetchMock.mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ partialSuccess: {} }),
    } as unknown as Response);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('posts OTLP JSON to the configured endpoint', async () => {
    await postTelemetryEvent({ resourceLogs: [] }, CONFIG);

    const [url, init] = fetchMock.mock.calls[0] as [
      string,
      { body: string; method: string; headers: Record<string, string> },
    ];
    expect(url).toBe(CONFIG.endpoint);
    expect(init.method).toBe('POST');
    expect(init.headers['Content-Type']).toBe('application/json');
    expect(JSON.parse(init.body)).toEqual({ resourceLogs: [] });
  });

  it('carries no credential, because the relay holds them instead', async () => {
    await postTelemetryEvent({ resourceLogs: [] }, CONFIG);

    const [, init] = fetchMock.mock.calls[0] as [string, { headers: Record<string, string> }];
    expect(Object.keys(init.headers).sort()).toEqual(['Content-Type', 'User-Agent']);
    expect(init.headers['User-Agent']).toBe('switch-console');
  });

  it('reports records the relay says it would not take', async () => {
    // A 200 is the answer to a dropped payload as well as an accepted one, so
    // the only rejection this end can ever see is the one it is told about.
    fetchMock.mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({
        partialSuccess: { rejectedLogRecords: '1', errorMessage: 'nope' },
      }),
    } as unknown as Response);

    await expect(postTelemetryEvent({}, CONFIG)).rejects.toMatchObject({ code: 'rejected' });
  });

  it('treats the ordinary empty partial success as success', async () => {
    fetchMock.mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ partialSuccess: {} }),
    } as unknown as Response);

    await expect(postTelemetryEvent({}, CONFIG)).resolves.toBeUndefined();
  });

  it('does not fail an accepted send over a body it cannot parse', async () => {
    fetchMock.mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => {
        throw new Error('not json');
      },
    } as unknown as Response);

    await expect(postTelemetryEvent({}, CONFIG)).resolves.toBeUndefined();
  });

  it('gives up rather than retrying when the relay refuses', async () => {
    fetchMock.mockResolvedValue({ ok: false, status: 503 } as Response);

    await expect(postTelemetryEvent({}, CONFIG)).rejects.toMatchObject({ code: 'http_status' });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('tells a network failure apart from a refusal', async () => {
    fetchMock.mockRejectedValue(new Error('getaddrinfo ENOTFOUND'));

    await expect(postTelemetryEvent({}, CONFIG)).rejects.toMatchObject({ code: 'network' });
  });

  it('tells a timeout apart from both', async () => {
    const timeout = new Error('The operation was aborted due to timeout');
    timeout.name = 'TimeoutError';
    fetchMock.mockRejectedValue(timeout);

    await expect(postTelemetryEvent({}, CONFIG)).rejects.toMatchObject({ code: 'timeout' });
  });

  it('is written against what this runtime actually names a timeout', async () => {
    // The test above hands the branch an error it made up. This one checks the
    // name it made up is the one Node really produces — otherwise both agree
    // with each other and neither agrees with production.
    const signal = AbortSignal.timeout(1);
    const aborted = new Promise<Error>((resolve) =>
      signal.addEventListener('abort', () => resolve(signal.reason as Error))
    );

    await expect(aborted).resolves.toMatchObject({ name: 'TimeoutError' });
  });

  it('throws something a caller can classify without parsing a message', async () => {
    fetchMock.mockResolvedValue({ ok: false, status: 400 } as Response);

    await expect(postTelemetryEvent({}, CONFIG)).rejects.toBeInstanceOf(TelemetrySendError);
  });
});
