import { beforeEach, describe, expect, it, vi } from 'vitest';

const report = vi.hoisted(() => vi.fn());
vi.mock('@renderer/lib/telemetry/report', () => ({ report }));
const onboardingStore = vi.hoisted(() => ({ rehearsal: false }));
vi.mock('@renderer/features/onboarding/onboarding-store', () => ({ onboardingStore }));

const { reportBuddyStep } = await import('./buddy-telemetry');

beforeEach(() => {
  vi.clearAllMocks();
});

describe('reportBuddyStep', () => {
  it('reports a known provider as itself and anything else as none', () => {
    reportBuddyStep('start', 'codex', 'server-1');
    reportBuddyStep('skip', null, 'server-1');
    reportBuddyStep('start', 'unheard-of', null);
    expect(report.mock.calls).toEqual([
      ['buddy_step', { action: 'start', provider: 'codex', rehearsal: false }, 'server-1'],
      ['buddy_step', { action: 'skip', provider: 'none', rehearsal: false }, 'server-1'],
      ['buddy_step', { action: 'start', provider: 'none', rehearsal: false }, null],
    ]);
  });

  it('says when the first run is a rehearsal, so it is not counted as a real one', () => {
    onboardingStore.rehearsal = true;
    reportBuddyStep('back', null, 'server-1');
    onboardingStore.rehearsal = false;
    expect(report.mock.calls).toEqual([
      ['buddy_step', { action: 'back', provider: 'none', rehearsal: true }, 'server-1'],
    ]);
  });
});
