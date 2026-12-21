import { describe, expect, it } from 'vitest';
import {
  decisionRefusalFromBody,
  decisionSettingsBody,
  decisionSettingsFromJson,
} from './decision-routing-wire';

describe('decisionSettingsFromJson', () => {
  it('reads the settings a server that chooses the model answers with', () => {
    expect(
      decisionSettingsFromJson({
        backend: 'endpoint',
        endpoint: 'https://decide.example.com',
        has_key: true,
        threshold: 0.7,
        endpoint_allowed: true,
        server_default: { label: 'Qwen3 235B (Bedrock)', model: 'qwen.example' },
      })
    ).toEqual({
      backend: 'endpoint',
      endpoint: 'https://decide.example.com',
      hasKey: true,
      threshold: 0.7,
      endpointAllowed: true,
      serverDefault: { label: 'Qwen3 235B (Bedrock)', model: 'qwen.example' },
    });
  });

  it('reads a model choice the server no longer offers as the server default', () => {
    expect(decisionSettingsFromJson({ backend: 'gemini' }).backend).toBe('server_default');
  });

  it('still loads an older server’s answer, with what it can still mean', () => {
    expect(
      decisionSettingsFromJson({
        workspace: {
          backend: 'endpoint',
          endpoint: 'https://decide.example.com',
          threshold: null,
          has_api_key: true,
        },
        server_default: { info: { label: 'Self-hosted model', model: 'd3-mini' } },
      })
    ).toEqual({
      backend: 'endpoint',
      endpoint: 'https://decide.example.com',
      hasKey: true,
      threshold: null,
      endpointAllowed: true,
      serverDefault: { label: 'Self-hosted model', model: 'd3-mini' },
    });
    expect(decisionSettingsFromJson({ workspace: { backend: 'haiku_bedrock' } }).backend).toBe(
      'server_default'
    );
  });
});

describe('decisionSettingsBody', () => {
  it('sends only the backend for the server’s model and a test of it', () => {
    expect(decisionSettingsBody({ backend: 'server_default' })).toEqual({
      backend: 'server_default',
    });
    expect(decisionSettingsBody({ backend: 'default' })).toEqual({ backend: 'default' });
  });

  it('sends an own endpoint with its key only when one was typed', () => {
    expect(
      decisionSettingsBody({ backend: 'endpoint', endpoint: 'https://d.example', threshold: null })
    ).toEqual({ backend: 'endpoint', endpoint: 'https://d.example', threshold: null });
    expect(
      decisionSettingsBody({
        backend: 'endpoint',
        endpoint: 'https://d.example',
        apiKey: 'placeholder',
        threshold: 0.5,
      })
    ).toEqual({
      backend: 'endpoint',
      endpoint: 'https://d.example',
      api_key: 'placeholder',
      threshold: 0.5,
    });
    expect(
      decisionSettingsBody({
        backend: 'endpoint',
        endpoint: 'https://d.example',
        clearApiKey: true,
        threshold: null,
      })
    ).toEqual({
      backend: 'endpoint',
      endpoint: 'https://d.example',
      clear_api_key: true,
      threshold: null,
    });
  });
});

describe('decisionRefusalFromBody', () => {
  it('reads a coded refusal in either of the gateway’s shapes', () => {
    expect(
      decisionRefusalFromBody({
        detail: { code: 'endpoint_not_allowed', message: 'Not on this server.' },
      })
    ).toEqual({ code: 'endpoint_not_allowed', message: 'Not on this server.' });
    expect(
      decisionRefusalFromBody({
        detail: 'The model is chosen by the server.',
        code: 'backend_not_offered',
      })
    ).toEqual({ code: 'backend_not_offered', message: 'The model is chosen by the server.' });
  });

  it('joins a validation list into one sentence', () => {
    expect(
      decisionRefusalFromBody({
        detail: [{ msg: 'Input should be less than or equal to 1' }, { msg: 'bad URL' }],
      })
    ).toEqual({ code: null, message: 'Input should be less than or equal to 1; bad URL' });
  });

  it('says nothing for a body with nothing readable', () => {
    expect(decisionRefusalFromBody(null)).toBeNull();
    expect(decisionRefusalFromBody({ detail: [] })).toBeNull();
    expect(decisionRefusalFromBody('<html>')).toBeNull();
  });
});
