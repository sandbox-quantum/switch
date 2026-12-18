import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { setGrokBuildEnabled } from '@switch-console/shared';
import { afterEach, beforeEach, describe, expect, it, onTestFinished } from 'vitest';
import { bedrockLoginCredential } from '../bedrock-login';
import { grokBuildKeyVariable } from '../providers/support';
import { SERVICE_ACCOUNT_KEY_FIXTURE, vertexCredentialFixture } from '../testing/vertex-fixtures';
import { applyHostedProvider } from './hosted-provider';
import { hostedCredentialSchema, providerLoginEnvironment } from './provider-login';
import { readProviderLogin, type SharedHostConfig } from './shared-config';

const login = {
  status: 'connected' as const,
  provider: 'claude' as const,
  revision: '1',
  kind: 'setup-token' as const,
  credential: 'sk-ant-oat-given',
};

let dir: string;
beforeEach(async () => {
  dir = await mkdtemp(join(tmpdir(), 'provider-login-'));
});
afterEach(async () => {
  await rm(dir, { recursive: true, force: true });
});

function config(provider: string): SharedHostConfig {
  return {
    start: { provider },
    session: { agentId: 'agent-1' },
    execution: { credentialsPath: join(dir, 'credentials.json') },
  } as unknown as SharedHostConfig;
}

describe('provider logins handed to an agent host', () => {
  it('reads the login its controller hands over with its credentials', async () => {
    await writeFile(
      join(dir, 'credentials.json'),
      JSON.stringify({ env: {}, providerLogin: login })
    );
    expect(await readProviderLogin(config('claude'))).toEqual(login);
    await expect(readProviderLogin(config('codex'))).rejects.toThrow(/another provider/);
    await writeFile(join(dir, 'credentials.json'), JSON.stringify({ env: {} }));
    expect(await readProviderLogin(config('claude'))).toBeNull();
  });

  it('gives sessions the token, or the directory the login file is written in', () => {
    expect(providerLoginEnvironment('/root', login)).toEqual({
      CLAUDE_CODE_OAUTH_TOKEN: 'sk-ant-oat-given',
      ANTHROPIC_API_KEY: '',
      ANTHROPIC_AUTH_TOKEN: '',
      ANTHROPIC_BASE_URL: '',
      CLAUDE_CODE_USE_VERTEX: '',
      CLAUDE_CODE_USE_BEDROCK: '',
      AWS_BEARER_TOKEN_BEDROCK: '',
    });
    expect(providerLoginEnvironment('/root', { ...login, kind: 'api-key' })).toEqual({
      ANTHROPIC_API_KEY: 'sk-ant-oat-given',
      ANTHROPIC_AUTH_TOKEN: '',
      ANTHROPIC_BASE_URL: '',
      CLAUDE_CODE_OAUTH_TOKEN: '',
      CLAUDE_CODE_USE_VERTEX: '',
      CLAUDE_CODE_USE_BEDROCK: '',
      AWS_BEARER_TOKEN_BEDROCK: '',
    });
    expect(
      providerLoginEnvironment('/root', { ...login, provider: 'codex', kind: 'auth-json' })
    ).toEqual({ CODEX_HOME: join('/root', 'provider-home') });
    expect(
      providerLoginEnvironment('/root', { ...login, provider: 'opencode', kind: 'auth-json' })
    ).toEqual({ XDG_DATA_HOME: join('/root', 'provider-data'), OPENCODE_API_KEY: '' });
  });

  it("gives every key to Cursor's variable while grok_build is off, as before", () => {
    const cursor = { ...login, provider: 'cursor' as const, kind: 'api-key' as const };
    expect(providerLoginEnvironment('/root', { ...cursor, credential: 'xai-synthetic' })).toEqual({
      CURSOR_API_KEY: 'xai-synthetic',
    });
    expect(grokBuildKeyVariable('xai-synthetic')).toBe('CURSOR_API_KEY');
  });

  it("gives Grok Build an xAI key in XAI_API_KEY, and a Cursor key in Cursor's variable", () => {
    setGrokBuildEnabled(true);
    onTestFinished(() => {
      setGrokBuildEnabled(false);
    });
    const cursor = { ...login, provider: 'cursor' as const, kind: 'api-key' as const };
    expect(providerLoginEnvironment('/root', { ...cursor, credential: 'xai-synthetic' })).toEqual({
      XAI_API_KEY: 'xai-synthetic',
    });
    // A Cursor API key given before the rename keeps working as it did.
    expect(providerLoginEnvironment('/root', { ...cursor, credential: 'key_synthetic' })).toEqual({
      CURSOR_API_KEY: 'key_synthetic',
    });
    expect(grokBuildKeyVariable(' xai-synthetic')).toBe('XAI_API_KEY');
    expect(grokBuildKeyVariable('crsr_xai-synthetic')).toBe('CURSOR_API_KEY');
  });

  it('signs Claude in through Vertex AI with the credential file under the root', () => {
    const vertex = { ...login, kind: 'vertex' as const, credential: vertexCredentialFixture() };
    expect(providerLoginEnvironment('/root', vertex)).toEqual({
      CLAUDE_CODE_USE_VERTEX: '1',
      ANTHROPIC_VERTEX_PROJECT_ID: 'acme-ai',
      CLOUD_ML_REGION: 'global',
      GOOGLE_APPLICATION_CREDENTIALS: join('/root', 'provider-home', 'google-credentials.json'),
      ANTHROPIC_API_KEY: '',
      ANTHROPIC_AUTH_TOKEN: '',
      ANTHROPIC_BASE_URL: '',
      CLAUDE_CODE_OAUTH_TOKEN: '',
      CLAUDE_CODE_USE_BEDROCK: '',
      AWS_BEARER_TOKEN_BEDROCK: '',
    });
    expect(() => providerLoginEnvironment('/root', { ...vertex, provider: 'codex' })).toThrow(
      /Only Claude/
    );
    expect(() => providerLoginEnvironment('/root', { ...vertex, credential: '{}' })).toThrow(
      /Vertex AI login/
    );
  });

  it('signs Antigravity in through Vertex AI with the credential file, and blanks a Gemini API key', () => {
    const vertex = {
      ...login,
      provider: 'antigravity' as const,
      kind: 'vertex' as const,
      credential: vertexCredentialFixture(),
    };
    expect(providerLoginEnvironment('/root', vertex)).toEqual({
      AGY_ADC_AUTH: 'true',
      GOOGLE_CLOUD_PROJECT: 'acme-ai',
      GOOGLE_CLOUD_QUOTA_PROJECT: 'acme-ai',
      GOOGLE_CLOUD_LOCATION: 'global',
      GOOGLE_APPLICATION_CREDENTIALS: join('/root', 'provider-home', 'google-credentials.json'),
      GEMINI_API_KEY: '',
    });
  });

  it('takes a Vertex AI login handed over only for Claude or Antigravity, and only a valid one', () => {
    const vertex = { ...login, kind: 'vertex' as const, credential: vertexCredentialFixture() };
    expect(hostedCredentialSchema.parse(vertex)).toEqual(vertex);
    expect(hostedCredentialSchema.parse({ ...vertex, provider: 'antigravity' })).toEqual({
      ...vertex,
      provider: 'antigravity',
    });
    expect(hostedCredentialSchema.safeParse({ ...vertex, provider: 'codex' }).success).toBe(false);
    expect(
      hostedCredentialSchema.safeParse({
        ...vertex,
        credential: vertexCredentialFixture({
          ...SERVICE_ACCOUNT_KEY_FIXTURE,
          type: 'external_account',
        }),
      }).success
    ).toBe(false);
  });

  it('takes Antigravity’s Vertex AI login only at global, us or eu, saying why', () => {
    const at = (provider: 'claude' | 'antigravity', region: string) => ({
      ...login,
      provider,
      kind: 'vertex' as const,
      credential: JSON.stringify({
        ...JSON.parse(vertexCredentialFixture()),
        region,
      }),
    });
    for (const region of ['global', 'us', 'eu'])
      expect(hostedCredentialSchema.safeParse(at('antigravity', region)).success, region).toBe(
        true
      );
    for (const region of ['europe-west1', 'us-central1', 'asia']) {
      const parsed = hostedCredentialSchema.safeParse(at('antigravity', region));
      expect(parsed.success, region).toBe(false);
      expect(parsed.error?.issues[0]?.message).toMatch(
        new RegExp(`only at location global, us or eu.*not at ${region}`)
      );
      // Claude Code takes any region.
      expect(hostedCredentialSchema.safeParse(at('claude', region)).success, region).toBe(true);
    }
  });
});

describe("Claude Code's Amazon Bedrock login on a machine of the person's own", () => {
  const bedrock = (credential: string, provider = 'claude') => ({
    status: 'connected' as const,
    provider,
    revision: '1',
    kind: 'bedrock' as const,
    credential,
  });

  it('signs Claude Code in with its Bedrock mode, the key as AWS_BEARER_TOKEN_BEDROCK', () => {
    const credential = bedrockLoginCredential({
      key: 'ABSK-given',
      region: 'eu-central-1',
      model: 'eu.anthropic.claude-sonnet-5',
    });
    expect(hostedCredentialSchema.safeParse(bedrock(credential)).success).toBe(true);
    expect(providerLoginEnvironment('/root', bedrock(credential) as never)).toEqual({
      ANTHROPIC_API_KEY: '',
      ANTHROPIC_AUTH_TOKEN: '',
      ANTHROPIC_BASE_URL: '',
      CLAUDE_CODE_OAUTH_TOKEN: '',
      CLAUDE_CODE_USE_VERTEX: '',
      CLAUDE_CODE_USE_BEDROCK: '1',
      AWS_BEARER_TOKEN_BEDROCK: 'ABSK-given',
      AWS_REGION: 'eu-central-1',
      ANTHROPIC_MODEL: 'eu.anthropic.claude-sonnet-5',
      ANTHROPIC_BEDROCK_REGION_PREFIX: 'eu',
    });
    const env: Record<string, string> = { ANTHROPIC_API_KEY: 'inherited' };
    applyHostedProvider(env, bedrock(credential) as never, '/root');
    expect(env).toMatchObject({ CLAUDE_CODE_USE_BEDROCK: '1', AWS_REGION: 'eu-central-1' });
    expect(env.ANTHROPIC_API_KEY).toBeUndefined();
  });

  it('takes Claude Code out of Bedrock mode for any other login', () => {
    const inherited = { CLAUDE_CODE_USE_BEDROCK: '1', AWS_BEARER_TOKEN_BEDROCK: 'ABSK-host' };
    const env: Record<string, string> = { ...inherited };
    applyHostedProvider(env, { ...login, kind: 'api-key' }, '/root');
    expect(env).toEqual({ ANTHROPIC_API_KEY: 'sk-ant-oat-given' });
    expect(providerLoginEnvironment('/root', login)).toMatchObject({
      CLAUDE_CODE_USE_BEDROCK: '',
      AWS_BEARER_TOKEN_BEDROCK: '',
    });
    const vertex = { ...login, kind: 'vertex' as const, credential: vertexCredentialFixture() };
    expect(providerLoginEnvironment('/root', vertex)).toMatchObject({
      CLAUDE_CODE_USE_BEDROCK: '',
      AWS_BEARER_TOKEN_BEDROCK: '',
      CLAUDE_CODE_USE_VERTEX: '1',
    });
    const other: Record<string, string> = { ...inherited };
    applyHostedProvider(other, { ...login, provider: 'codex', kind: 'api-key' }, '/root');
    expect(other).toMatchObject(inherited);
  });

  it('takes one only for Claude Code, and only a valid one', () => {
    const credential = bedrockLoginCredential({ key: 'ABSK-given', region: 'us-east-1' });
    expect(hostedCredentialSchema.safeParse(bedrock(credential, 'codex')).success).toBe(false);
    expect(hostedCredentialSchema.safeParse(bedrock('not json')).success).toBe(false);
  });
});
