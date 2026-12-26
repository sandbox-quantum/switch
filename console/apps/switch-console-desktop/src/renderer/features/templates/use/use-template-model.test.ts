import type { ParamSpec } from '@switch-console/switch-client/model/template-params';
import { describe, expect, it } from 'vitest';
import { agentCreateSteps, roomOnlyParams, unsaidMessage } from './use-template-model';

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

describe('roomOnlyParams', () => {
  const room = 'name: "Ask {agent}"\nbridge: "{bridge}"\nusers: ["{repo}"]\n';
  it('keeps the params the room reads and no agent entry does', () => {
    const agents = [{ placeholders: ['name'] }];
    const params = [param({ name: 'name' }), param({ name: 'bridge' }), param({ name: 'repo' })];
    expect([...roomOnlyParams(params, agents, room)]).toEqual(['bridge', 'repo']);
  });

  it("reads an agent entry whole, so a param used only in its instructions is the agent's too", () => {
    const agents = [{ placeholders: ['repo'] }, { placeholders: [] }];
    const params = [param({ name: 'bridge' }), param({ name: 'repo' })];
    expect([...roomOnlyParams(params, agents, room)]).toEqual(['bridge']);
  });
});

describe('unsaidMessage', () => {
  it('names the agent and the setting the template leaves out', () => {
    expect(unsaidMessage({ index: 0, label: '{team}-fixer', field: 'provider' })).toBe(
      'The template never says which coding agent runs {team}-fixer. Give it a `provider:` or declare a `provider` param.'
    );
  });
});

describe('agentCreateSteps', () => {
  const base = {
    name: 'a',
    clones: false,
    setsPolicy: true,
    cloneWarning: null,
    managed: null,
    error: null,
  } as const;

  it('marks the rows before the call in progress done, the one at it running', () => {
    const steps = agentCreateSteps(0, { ...base, status: 'creating', step: 'create' });
    expect(steps.map((s) => s.status)).toEqual(['done', 'running', 'waiting']);
  });

  it('marks every row done for a created agent, whatever step it stopped on', () => {
    const steps = agentCreateSteps(0, { ...base, status: 'created', step: 'policy' });
    expect(steps.map((s) => s.status)).toEqual(['done', 'done', 'done']);
  });

  it('marks the failed call failed and leaves the rest waiting', () => {
    const steps = agentCreateSteps(0, { ...base, status: 'failed', step: 'policy' });
    expect(steps.map((s) => s.status)).toEqual(['done', 'done', 'failed']);
  });

  it('shows a managed agent as one call, with the reason it was refused', () => {
    const steps = agentCreateSteps(0, {
      ...base,
      managed: { machine: 'laptop' },
      status: 'failed',
      step: 'create',
      error: "an agent named 'a' already exists",
    });
    expect(steps).toEqual([
      {
        key: '0:create',
        label: 'Create a on laptop',
        status: 'failed',
        error: "an agent named 'a' already exists",
      },
    ]);
  });

  it('has no policy row when the template sets no addressing', () => {
    expect(
      agentCreateSteps(0, { ...base, setsPolicy: false, status: 'idle', step: null })
    ).toHaveLength(2);
  });
});
