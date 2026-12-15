import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { expect, it } from 'vitest';
import { cloudMachineSchema } from './cloud-agents';

const CORE_FIXTURES = join(
  dirname(fileURLToPath(import.meta.url)),
  '../../../../../../../core/tests/switch_core/fixtures/hosted_machines'
);

function coreFixture(name: string): unknown {
  return JSON.parse(readFileSync(join(CORE_FIXTURES, name), 'utf8')) as unknown;
}

const idleSleeping = coreFixture('machine_summary_sleeping.json');

it('parses the idle-sleeping machine summary Core serves', () => {
  expect(cloudMachineSchema.parse(idleSleeping)).toEqual(idleSleeping);
});

it('reads a machine from a server without the administrator stop as not stopped by one', () => {
  const { stopped_by_admin: _omitted, ...older } = idleSleeping as Record<string, unknown>;
  expect(cloudMachineSchema.parse(older).stopped_by_admin).toBe(false);
});

it('refuses a machine in a state it does not know', () => {
  expect(() =>
    cloudMachineSchema.parse({ ...(idleSleeping as object), state: 'hibernating' })
  ).toThrow();
});

it('reads when a starting box began its start, and whether it waits for room', () => {
  const starting = {
    ...(idleSleeping as object),
    state: 'provisioning',
    desired_state: 'running',
    stop_reason: null,
    sleeping: false,
    backend: 'box',
    start: { kind: 'wake', since: '2026-01-01T00:00:00+00:00', waiting_for_room: false },
  };
  expect(cloudMachineSchema.parse(starting).start).toEqual(starting.start);
  expect(cloudMachineSchema.parse({ ...starting, start: null }).start).toBeNull();
  expect(cloudMachineSchema.parse(idleSleeping).start).toBeUndefined();
});
