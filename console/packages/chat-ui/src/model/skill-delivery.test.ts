import { describe, expect, it } from 'vitest';
import { skillDeliveryLine, skillDeliveryNote } from './skill-delivery';

describe('what an agent’s Skills list says about a skill that didn’t reach its machine', () => {
  it('has a line for every code a machine reports, in the machine’s word', () => {
    const codes = [
      ['device_needs_update', 'launcher_outdated'],
      ['device_needs_update', 'host_outdated'],
      ['device_problem', 'too_large'],
      ['device_problem', 'unreadable'],
      ['device_problem', 'fetch_failed'],
      ['device_problem', 'write_failed'],
      ['device_previous_version', 'fetch_failed'],
    ];
    const lines = codes.map(([status, device_code]) =>
      skillDeliveryLine({ status, device_code }, 'device')
    );
    expect(new Set(lines).size).toBe(codes.length);
    for (const line of lines) expect(line).toMatch(/this device/i);
    expect(skillDeliveryLine({ status: 'over_count' }, 'machine')).toMatch(/^Not sent/);
    for (const note of [
      'config_too_large',
      'skills_retrying',
      'config_too_large_instructions',
      'config_too_large_rooms',
      'config_too_large_skills',
      'built_in_not_loaded',
      'built_in_previous_version',
      'built_in_needs_update',
      'built_in_after_restart',
      'controller_outdated',
    ])
      expect(skillDeliveryNote(note, 'machine')).toMatch(/this machine/i);
  });

  it('says nothing for a skill that arrived, or a value it doesn’t know', () => {
    expect(skillDeliveryLine({ status: 'sent' }, 'device')).toBeNull();
    expect(skillDeliveryLine({}, 'device')).toBeNull();
    expect(skillDeliveryLine({ status: 'index_only' }, 'device')).toBeNull();
    expect(skillDeliveryNote('something_newer', 'device')).toBeNull();
    expect(skillDeliveryNote(null, 'device')).toBeNull();
  });
});
