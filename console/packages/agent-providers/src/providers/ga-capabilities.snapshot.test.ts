import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import { hostedCredentialSchema, providerLoginEnvironment } from '../host/provider-login';
import { vertexCredentialFixture } from '../testing/vertex-fixtures';
import { providerRuntimeIds } from './registry';

/**
 * What the five GA providers' logins do on a machine, as it was before the
 * per-provider lists became capability fields on the runtime registry. The
 * expected values are the old ones: the refactor must leave each as it was.
 */

const connected = (provider: string, kind: string, credential = 'given-credential') => ({
  status: 'connected' as const,
  revision: '1',
  provider,
  kind,
  credential,
});

describe('the GA five, as before provider capabilities became data', () => {
  it('takes a login handed to an agent host for the GA five, and the providers opted in since', () => {
    const taken = providerRuntimeIds().filter(
      (provider) => hostedCredentialSchema.safeParse(connected(provider, 'api-key')).success
    );
    // Flagged providers that take a key since (the key form, Give login).
    const optedIn = [
      'cline',
      'copilot',
      'deepseek-harness',
      'droid',
      'goose',
      'hermes',
      'junie',
      'kiro',
      'mistral-vibe',
      'muse',
      'pi',
      'qwen',
    ];
    expect(taken.filter((provider) => !optedIn.includes(provider)).sort()).toEqual([
      'antigravity',
      'claude',
      'codex',
      'cursor',
      'opencode',
    ]);
  });

  it('takes the same four kinds of login, and Vertex AI only for Claude and Antigravity', () => {
    const kinds = ['api-key', 'setup-token', 'auth-json', 'vertex', 'model-key', 'browser'];
    const taken = (provider: string) =>
      kinds.filter(
        (kind) =>
          hostedCredentialSchema.safeParse(
            connected(provider, kind, kind === 'vertex' ? vertexCredentialFixture() : 'x')
          ).success
      );
    expect(taken('claude')).toEqual(['api-key', 'setup-token', 'auth-json', 'vertex']);
    expect(taken('antigravity')).toEqual(['api-key', 'setup-token', 'auth-json', 'vertex']);
    for (const provider of ['codex', 'cursor', 'opencode'])
      expect(taken(provider)).toEqual(['api-key', 'setup-token', 'auth-json']);
  });

  it('hands each login to the sessions in the same variables', () => {
    const env = (provider: string, kind: string, credential?: string) =>
      providerLoginEnvironment(
        '/root',
        connected(provider, kind, credential) as Parameters<typeof providerLoginEnvironment>[1]
      );
    const vertex = vertexCredentialFixture();
    const vertexFile = join('/root', 'provider-home', 'google-credentials.json');
    expect(env('claude', 'setup-token')).toEqual({
      ANTHROPIC_API_KEY: '',
      ANTHROPIC_AUTH_TOKEN: '',
      ANTHROPIC_BASE_URL: '',
      CLAUDE_CODE_OAUTH_TOKEN: 'given-credential',
      CLAUDE_CODE_USE_VERTEX: '',
      CLAUDE_CODE_USE_BEDROCK: '',
      AWS_BEARER_TOKEN_BEDROCK: '',
    });
    expect(env('claude', 'api-key')).toEqual({
      ANTHROPIC_API_KEY: 'given-credential',
      ANTHROPIC_AUTH_TOKEN: '',
      ANTHROPIC_BASE_URL: '',
      CLAUDE_CODE_OAUTH_TOKEN: '',
      CLAUDE_CODE_USE_VERTEX: '',
      CLAUDE_CODE_USE_BEDROCK: '',
      AWS_BEARER_TOKEN_BEDROCK: '',
    });
    expect(env('claude', 'vertex', vertex)).toEqual({
      ANTHROPIC_API_KEY: '',
      ANTHROPIC_AUTH_TOKEN: '',
      ANTHROPIC_BASE_URL: '',
      CLAUDE_CODE_OAUTH_TOKEN: '',
      CLAUDE_CODE_USE_BEDROCK: '',
      AWS_BEARER_TOKEN_BEDROCK: '',
      CLAUDE_CODE_USE_VERTEX: '1',
      ANTHROPIC_VERTEX_PROJECT_ID: 'acme-ai',
      CLOUD_ML_REGION: 'global',
      GOOGLE_APPLICATION_CREDENTIALS: vertexFile,
    });
    for (const kind of ['api-key', 'setup-token', 'auth-json'])
      expect(env('cursor', kind)).toEqual({ CURSOR_API_KEY: 'given-credential' });
    for (const kind of ['api-key', 'setup-token', 'auth-json']) {
      expect(env('codex', kind)).toEqual({ CODEX_HOME: join('/root', 'provider-home') });
      expect(env('opencode', kind)).toEqual({
        XDG_DATA_HOME: join('/root', 'provider-data'),
        OPENCODE_API_KEY: '',
      });
    }
    for (const kind of ['setup-token', 'auth-json'])
      expect(env('antigravity', kind)).toEqual({ GEMINI_HOME: join('/root', 'provider-home') });
    // New since, offered only with `additional_agent_providers` on: a Gemini API key.
    expect(env('antigravity', 'api-key')).toEqual({
      AGY_ADC_AUTH: '',
      GOOGLE_CLOUD_PROJECT: '',
      GOOGLE_CLOUD_QUOTA_PROJECT: '',
      GOOGLE_CLOUD_LOCATION: '',
      GOOGLE_APPLICATION_CREDENTIALS: '',
      AGY_LLM_GATEWAY_URL: '',
      AGY_LLM_GATEWAY_API_KEY: '',
      GEMINI_API_KEY: 'given-credential',
    });
    expect(env('antigravity', 'vertex', vertex)).toEqual({
      GEMINI_API_KEY: '',
      AGY_ADC_AUTH: 'true',
      GOOGLE_CLOUD_PROJECT: 'acme-ai',
      GOOGLE_CLOUD_QUOTA_PROJECT: 'acme-ai',
      GOOGLE_CLOUD_LOCATION: 'global',
      GOOGLE_APPLICATION_CREDENTIALS: vertexFile,
    });
    for (const provider of ['codex', 'cursor', 'opencode'])
      expect(() => env(provider, 'vertex', vertex)).toThrow(/Only Claude and Antigravity/);
  });
});
