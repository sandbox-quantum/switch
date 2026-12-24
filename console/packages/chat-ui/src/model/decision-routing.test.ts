import { describe, expect, it } from 'vitest';
import type { DecisionSettings } from '../contracts/decision-routing';
import {
  appliesText,
  formFor,
  formProblem,
  formUnchanged,
  inputFor,
  refusalText,
  serverModelDetail,
  testInputFor,
  testOutcomeText,
} from './decision-routing';

const SELF_HOSTED: DecisionSettings = {
  backend: 'server_default',
  endpoint: null,
  hasKey: false,
  threshold: null,
  endpointAllowed: true,
  serverDefault: { label: 'Qwen3 235B (Bedrock)', model: 'qwen.example' },
};

const CLOUD: DecisionSettings = { ...SELF_HOSTED, endpointAllowed: false };

const OWN: DecisionSettings = {
  ...SELF_HOSTED,
  backend: 'endpoint',
  endpoint: 'https://decide.example.com',
  hasKey: true,
  threshold: 0.6,
};

describe('Message routing', () => {
  it('says which model applies, and on Switch Cloud that Switch chooses it', () => {
    expect(appliesText(SELF_HOSTED)).toBe(
      'Auto-route uses Qwen3 235B (Bedrock), the model this server runs.'
    );
    expect(appliesText(CLOUD)).toBe(
      'Auto-route uses Qwen3 235B (Bedrock). Switch chooses the model.'
    );
    expect(appliesText(OWN)).toBe(
      'Auto-route asks this workspace’s own endpoint (https://decide.example.com).'
    );
    expect(appliesText({ ...CLOUD, serverDefault: { label: null, model: null } })).toBe(
      'Auto-route uses this server’s model. Switch chooses the model.'
    );
    expect(serverModelDetail(SELF_HOSTED)).toBe('qwen.example');
  });

  it('starts the form from what is saved, and never on an endpoint the server refuses', () => {
    expect(formFor(OWN)).toEqual({
      choice: 'endpoint',
      endpoint: 'https://decide.example.com',
      apiKey: '',
      clearApiKey: false,
      threshold: '0.6',
    });
    expect(formFor({ ...OWN, endpointAllowed: false }).choice).toBe('server_default');
  });

  it('asks for what an own endpoint needs', () => {
    const form = { ...formFor(SELF_HOSTED), choice: 'endpoint' as const };
    expect(formProblem(form, SELF_HOSTED)).toBe('Enter the endpoint’s URL.');
    expect(
      formProblem({ ...form, endpoint: 'https://d.example', threshold: '2' }, SELF_HOSTED)
    ).toBe('The threshold must be between 0 and 1.');
    expect(formProblem({ ...formFor(OWN), endpoint: 'https://elsewhere.example' }, OWN)).toBe(
      'The endpoint changed: enter its key, or remove the stored key to call it without one.'
    );
    expect(formProblem({ ...form, endpoint: 'https://d.example' }, SELF_HOSTED)).toBeNull();
  });

  it('saves the server’s model as itself, and tests it as the default', () => {
    const form = formFor(OWN);
    expect(inputFor({ ...form, choice: 'server_default' })).toEqual({ backend: 'server_default' });
    expect(testInputFor({ ...form, choice: 'server_default' }, OWN)).toEqual({
      input: { backend: 'default' },
    });
    expect(inputFor(form)).toEqual({
      backend: 'endpoint',
      endpoint: 'https://decide.example.com',
      threshold: 0.6,
    });
    expect(formUnchanged(formFor(SELF_HOSTED), SELF_HOSTED)).toBe(true);
    expect(formUnchanged({ ...form, choice: 'server_default' }, OWN)).toBe(false);
  });

  it('words the server’s refusals plainly', () => {
    expect(refusalText({ code: 'endpoint_not_allowed', message: 'x' })).toBe(
      'This server doesn’t let a workspace use its own endpoint. Auto-route uses the server’s model.'
    );
    expect(refusalText({ code: 'backend_not_offered', message: 'x' })).toBe(
      'This server chooses the model, so it can’t be changed here.'
    );
    expect(refusalText({ code: null, message: 'bad URL' })).toBe('bad URL');
  });

  it('reads a test result as a sentence', () => {
    expect(
      testOutcomeText({
        ok: true,
        agent: null,
        modelChoice: 'N',
        confidence: 0.91,
        latencyMs: 330,
        backend: 'default',
        error: null,
      })
    ).toBe('Picked nobody · confidence 0.91 · 0.33 s');
  });
});
