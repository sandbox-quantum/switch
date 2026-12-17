import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  countdown,
  deviceLinkCopy,
  linkedAccountName,
  rereadWhileStarting,
  secondsUntil,
  STARTING_REREAD_GAP_MS,
  STARTING_REREADS,
  svgImageSource,
} from './device-link';

describe('rereadWhileStarting', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it('reads every few seconds for about a minute, then stops', () => {
    const read = vi.fn();
    rereadWhileStarting(read);

    expect(read).not.toHaveBeenCalled();
    vi.advanceTimersByTime(STARTING_REREAD_GAP_MS);
    expect(read).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(STARTING_REREAD_GAP_MS * (STARTING_REREADS - 1));
    expect(read).toHaveBeenCalledTimes(STARTING_REREADS);
    expect(STARTING_REREAD_GAP_MS * STARTING_REREADS).toBe(60_000);

    vi.advanceTimersByTime(STARTING_REREAD_GAP_MS * 10);
    expect(read).toHaveBeenCalledTimes(STARTING_REREADS);
  });

  it('stops when told to', () => {
    const read = vi.fn();
    const stop = rereadWhileStarting(read);
    vi.advanceTimersByTime(STARTING_REREAD_GAP_MS * 2);

    stop();

    vi.advanceTimersByTime(STARTING_REREAD_GAP_MS * 10);
    expect(read).toHaveBeenCalledTimes(2);
  });
});

describe('countdown', () => {
  it('reads minutes and padded seconds', () => {
    expect(countdown(90)).toBe('1:30');
    expect(countdown(9)).toBe('0:09');
    expect(countdown(0)).toBe('0:00');
    expect(countdown(-3)).toBe('0:00');
  });
});

describe('secondsUntil', () => {
  const now = Date.parse('2026-12-14T12:00:00Z');

  it('rounds up, so a code with any time left never shows as gone', () => {
    expect(secondsUntil('2026-12-14T12:01:29.200Z', now)).toBe(90);
  });

  it('never goes below zero, and reads a time it cannot parse as passed', () => {
    expect(secondsUntil('2026-12-14T11:59:00Z', now)).toBe(0);
    expect(secondsUntil('not a time', now)).toBe(0);
  });
});

describe('svgImageSource', () => {
  it('carries the markup as an image, whatever its characters', () => {
    const svg = '<svg xmlns="http://www.w3.org/2000/svg"><title>Café ✓</title></svg>';
    const source = svgImageSource(svg);

    expect(source.startsWith('data:image/svg+xml;base64,')).toBe(true);
    const bytes = Uint8Array.from(atob(source.split(',')[1]!), (c) => c.charCodeAt(0));
    expect(new TextDecoder().decode(bytes)).toBe(svg);
  });
});

describe('linkedAccountName', () => {
  it('names an account by its number, or by the start of its ACI where it has none', () => {
    expect(linkedAccountName({ number: '+15550100', aci: 'aci-1' }, 'Signal')).toBe('+15550100');
    expect(
      linkedAccountName({ number: null, aci: '3f2a9c1e-7b40-4d2a-9e1f-0a1b2c3d4e5f' }, 'Signal')
    ).toBe('Signal account 3f2a9c1e');
  });
});

describe('deviceLinkCopy', () => {
  it('names Signal’s own menus', () => {
    expect(deviceLinkCopy('signal', 'Signal').scanSteps).toContain(
      'Settings → Linked devices → Link new device'
    );
  });

  it('describes a platform it has no words for under its own name', () => {
    const copy = deviceLinkCopy('example', 'Example');
    expect(copy.scanSteps).toContain('Example');
    expect(copy.confirmSteps).toContain('Example');
  });
});
