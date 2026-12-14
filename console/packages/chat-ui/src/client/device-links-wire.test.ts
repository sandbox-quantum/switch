import { describe, expect, it } from 'vitest';
import {
  deviceLinkBody,
  deviceLinkFromJson,
  deviceLinkRefusal,
  deviceLinkStartedFromJson,
} from './device-links-wire';

describe('deviceLinkBody', () => {
  it('is empty for the server’s own app and names a workspace’s own daemon', () => {
    expect(deviceLinkBody({ kind: 'official' })).toEqual({});
    expect(
      deviceLinkBody({
        kind: 'own-daemon',
        daemon: { daemonUrl: 'https://signal.example.com', daemonSecret: null },
      })
    ).toEqual({
      own_daemon: { daemon_url: 'https://signal.example.com', daemon_secret: null },
    });
  });

  it('names an own connection linked again by its id alone, never its daemon', () => {
    expect(deviceLinkBody({ kind: 'own-connection', bridgeId: 'b-own' })).toEqual({
      own_bridge_id: 'b-own',
    });
  });
});

describe('deviceLinkStartedFromJson', () => {
  it('refuses a start with no code to show', () => {
    expect(() =>
      deviceLinkStartedFromJson({ id: 'l-1', qr_svg: '', expires_at: '2026-12-14T12:00:00Z' })
    ).toThrow();
  });
});

describe('deviceLinkFromJson', () => {
  it('refuses a status it does not know', () => {
    expect(() =>
      deviceLinkFromJson({
        id: 'l-1',
        status: 'paused',
        expires_at: '2026-12-14T12:00:00Z',
        error: null,
        account: null,
        bridge_id: null,
        confirmation: null,
      })
    ).toThrow();
  });
});

describe('deviceLinkRefusal', () => {
  it('reads the wait beside the sentence or inside a structured one', () => {
    expect(deviceLinkRefusal(409, { detail: 'Busy.', retry_after_seconds: 5 })).toEqual({
      kind: 'busy',
      message: 'Busy.',
      retryAfterSeconds: 5,
    });
    expect(
      deviceLinkRefusal(429, { detail: { message: 'Slow down.', retry_after_seconds: 1.5 } })
    ).toEqual({ kind: 'rate-limited', message: 'Slow down.', retryAfterSeconds: 2 });
  });

  it('still says what happened where the body says nothing', () => {
    expect(deviceLinkRefusal(422, null)).toEqual({
      kind: 'refused',
      message: 'The server could not start a link (422).',
    });
  });

  it('leaves any other failure to be raised', () => {
    expect(deviceLinkRefusal(403, { detail: 'Forbidden' })).toBeNull();
    expect(deviceLinkRefusal(500, null)).toBeNull();
  });
});
