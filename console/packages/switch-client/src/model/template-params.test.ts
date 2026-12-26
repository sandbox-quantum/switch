import { describe, expect, it } from 'vitest';
import {
  bridgeCandidates,
  defaultsFor,
  extractParams,
  formOptions,
  holds,
  isChain,
  missingParams,
  PARAM_PATTERN_VALUE_MAX_LENGTH,
  type ParamSpec,
  paramLabel,
  resolveChain,
  serverInputs,
  valueProblem,
} from './template-params';

function param(overrides: Partial<ParamSpec>): ParamSpec {
  return {
    name: 'p',
    type: 'string',
    description: null,
    label: null,
    default: null,
    required: true,
    input: 'ask',
    enum: null,
    multiline: false,
    pattern: null,
    min: null,
    max: null,
    condition: null,
    multiple: false,
    ...overrides,
  };
}

describe('bridgeCandidates', () => {
  it('puts the default app first, then the rest by name, and leaves out stopped ones', () => {
    expect(
      bridgeCandidates(
        [
          { displayName: 'Teams', status: 'active', isDefault: false },
          { displayName: 'Slack', status: 'active', isDefault: true },
          { displayName: 'Discord', status: 'stopped', isDefault: false },
          { displayName: 'Mattermost', status: 'active', isDefault: false },
        ],
        false
      )
    ).toEqual(['Slack', 'Mattermost', 'Teams']);
  });

  it('adds Switch Console last when the server offers it', () => {
    const slack = { displayName: 'Slack', status: 'active', isDefault: true };
    expect(bridgeCandidates([slack], true)).toEqual(['Slack', 'Switch Console']);
    expect(bridgeCandidates([], true)).toEqual(['Switch Console']);
    expect(bridgeCandidates([slack], false)).toEqual(['Slack']);
  });

  it('leaves out an enabled app whose connection is down while another is up', () => {
    expect(
      bridgeCandidates(
        [
          { displayName: 'Mattermost', status: 'active', isDefault: true, connected: false },
          { displayName: 'Discord', status: 'active', isDefault: false, connected: true },
        ],
        true
      )
    ).toEqual(['Discord', 'Switch Console']);
  });

  it('keeps every enabled app when none is connected where the server answered', () => {
    const apps = [
      { displayName: 'Mattermost', status: 'active', isDefault: true, connected: false },
      { displayName: 'Discord', status: 'active', isDefault: false, connected: false },
    ];
    expect(bridgeCandidates(apps, false)).toEqual(['Mattermost', 'Discord']);
    // A server predating the field says nothing either way.
    expect(
      bridgeCandidates(
        apps.map(({ connected: _, ...app }) => app),
        false
      )
    ).toEqual(['Mattermost', 'Discord']);
  });
});

describe('resolveChain', () => {
  it('takes the first candidate the server has, in the order the template wrote', () => {
    const p = param({ type: 'bridge', default: ['Teams', 'Mattermost', '$first'] });
    expect(resolveChain(p, ['Slack', 'Mattermost'])).toBe('Mattermost');
    expect(resolveChain(p, ['Slack'])).toBe('Slack');
    expect(resolveChain(p, [])).toBeNull();
  });

  it('never resolves $first to Switch Console, only a chain that names it', () => {
    const first = param({ type: 'bridge', default: ['$first'] });
    expect(resolveChain(first, ['Slack', 'Switch Console'])).toBe('Slack');
    expect(resolveChain(first, ['Switch Console'])).toBeNull();
    const named = param({ type: 'bridge', default: ['Switch Console', '$first'] });
    expect(resolveChain(named, ['Slack', 'Switch Console'])).toBe('Switch Console');
    expect(resolveChain(named, ['Slack'])).toBe('Slack');
  });

  it('resolves $new only for a room param when the template describes a room', () => {
    const p = param({ type: 'room', default: ['$new'] });
    expect(resolveChain(p, ['lobby'], true)).toBe('$new');
    expect(resolveChain(p, ['lobby'], false)).toBeNull();
    expect(resolveChain(param({ type: 'bridge', default: ['$new'] }), ['Slack'])).toBeNull();
  });

  it('is null for a plain default', () => {
    expect(resolveChain(param({ type: 'bridge', default: 'Slack' }), ['Slack'])).toBeNull();
  });
});

describe('valueProblem', () => {
  it('checks a string against its pattern as a whole', () => {
    const p = param({ pattern: '[a-z]+' });
    expect(valueProblem(p, 'alpha')).toBeNull();
    expect(valueProblem(p, 'Alpha1')).toMatch(/Must match/);
    expect(valueProblem(p, '')).toBeNull();
  });

  it('refuses a value too long to check against its pattern, as core does at use', () => {
    const p = param({ pattern: '(a+)+' });
    expect(valueProblem(p, 'a'.repeat(PARAM_PATTERN_VALUE_MAX_LENGTH))).toBeNull();
    expect(valueProblem(p, 'a'.repeat(PARAM_PATTERN_VALUE_MAX_LENGTH + 1))).toMatch(
      /at most 10000 characters/
    );
  });

  it('still checks a long pattern, which core holds only when a template is saved', () => {
    const p = param({ pattern: 'a'.repeat(501) });
    expect(valueProblem(p, 'a'.repeat(501))).toBeNull();
    expect(valueProblem(p, 'a')).toMatch(/Must match/);
  });

  it('checks a number against its bounds', () => {
    const p = param({ type: 'number', min: 1, max: 5 });
    expect(valueProblem(p, 3)).toBeNull();
    expect(valueProblem(p, 0)).toBe('Must be at least 1');
    expect(valueProblem(p, 9)).toBe('Must be at most 5');
  });
});

describe('serverInputs', () => {
  it('sends only the params the server document declares, never a Console type', () => {
    const params = [
      param({ name: 'bridge', type: 'bridge' }),
      param({ name: 'provider', type: 'provider' }),
      param({ name: 'name' }),
      param({ name: 'size', type: 'number' }),
    ];
    const values = { bridge: 'Slack', provider: 'claude', name: 'Expert', size: '3' };
    expect(serverInputs(params, values, new Set(['bridge', 'size', 'provider']))).toEqual({
      bridge: 'Slack',
      size: 3,
    });
  });
});

describe('paramLabel', () => {
  it('prefers the template label, then a readable name for the common types', () => {
    expect(paramLabel(param({ name: 'bridge', type: 'bridge', label: 'Chat app' }))).toBe(
      'Chat app'
    );
    expect(paramLabel(param({ name: 'bridge', type: 'bridge' }))).toBe('Messaging app');
    expect(paramLabel(param({ name: 'team' }))).toBe('team');
  });
});

describe('holds', () => {
  it('reads a param, or compares it', () => {
    expect(holds(null, {})).toBe(true);
    expect(holds('{on}', { on: true })).toBe(true);
    expect(holds('{on}', { on: false })).toBe(false);
    expect(holds('{start} == new_room', { start: 'new_room' })).toBe(true);
    expect(holds('{start} != new_room', { start: 'nowhere' })).toBe(true);
    expect(holds('{start} == new_room', {})).toBe(false);
    expect(holds('not a condition', {})).toBe(false);
  });
});

describe('extractParams', () => {
  it('reads each param as core does: defaults, chains, choices, the fold and conditions', () => {
    const params = extractParams({
      partner: { type: 'string', label: ' Partner name ' },
      app: { type: 'bridge', default: ['$first'] },
      tier: { type: 'enum', enum: ['gold', 'silver'], default: 'gold', input: 'advanced' },
      channel: { type: 'string', if: '{app}', required: false },
      odd: { type: 'shape' },
      bare: null,
    });
    expect(params.map((p) => [p.name, p.type, p.default, p.required, p.input])).toEqual([
      ['partner', 'string', null, true, 'ask'],
      ['app', 'bridge', ['$first'], true, 'ask'],
      ['tier', 'enum', 'gold', false, 'advanced'],
      ['channel', 'string', null, false, 'ask'],
      ['odd', 'string', null, true, 'ask'],
      ['bare', 'string', null, true, 'ask'],
    ]);
    expect(params[0]!.label).toBe('Partner name');
    expect(params[2]!.enum).toEqual(['gold', 'silver']);
    expect(params[3]!.condition).toBe('{app}');
  });

  it('reads a person param, and a multiple one whose default is its list, not a chain', () => {
    const [lead, team, helpers] = extractParams({
      lead: { type: 'person' },
      team: { type: 'person', multiple: true, default: ['u1', 'u2'] },
      helpers: { type: 'agent', multiple: true },
    });
    expect([lead!.type, lead!.multiple, lead!.required]).toEqual(['person', false, true]);
    expect([team!.default, team!.multiple, team!.required, isChain(team!)]).toEqual([
      ['u1', 'u2'],
      true,
      false,
      false,
    ]);
    expect([helpers!.multiple, helpers!.required]).toEqual([true, true]);
  });

  it('reads nothing from a document without params', () => {
    expect(extractParams(undefined)).toEqual([]);
    expect(extractParams('params')).toEqual([]);
  });
});

describe('defaultsFor and missingParams', () => {
  it('starts each input at its default, a boolean at no, a chain empty until resolved', () => {
    const params = [
      param({ name: 'name', default: 'Ada', required: false }),
      param({ name: 'on', type: 'boolean' }),
      param({ name: 'app', type: 'bridge', default: ['$first'] }),
    ];
    const values = defaultsFor(params);
    expect(values).toEqual({ name: 'Ada', on: false, app: '' });
    expect(missingParams(params, values).map((p) => p.name)).toEqual(['app']);
  });
});

describe('formOptions', () => {
  it('reads the advanced fold settings and falls back to a folded "Advanced"', () => {
    expect(
      formOptions('form:\n  advanced:\n    label: More\n    open: true\nroom:\n  name: r\n')
    ).toEqual({ advanced: { label: 'More', open: true } });
    expect(formOptions('room:\n  name: r\n')).toEqual({
      advanced: { label: 'Advanced', open: false },
    });
  });

  it('says why a document that is not a YAML mapping cannot be read', () => {
    expect(() => formOptions('- a\n- b\n')).toThrow('Template must be a YAML mapping');
    expect(() => formOptions('a: [\n')).toThrow(/Invalid YAML/);
  });
});
