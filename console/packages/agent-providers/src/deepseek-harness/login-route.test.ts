import { expect, it } from 'vitest';
import { parseDocument } from 'yaml';
import { dshGatewayEnvironment, dshRoutePatch, parseDshLoginRoute } from './login-route';

it('reads the route a login wrote, and nothing it did not', () => {
  expect(parseDshLoginRoute(undefined)).toBeNull();
  expect(parseDshLoginRoute('  ')).toBeNull();
  expect(parseDshLoginRoute('{"provider":"anthropic","model":"claude-sonnet-5"}')).toEqual({
    provider: 'anthropic',
    model: 'claude-sonnet-5',
  });
  expect(
    parseDshLoginRoute('{"provider":"openai","model":"m","baseUrl":"http://127.0.0.1:8080/v1"}')
  ).toEqual({ provider: 'openai', model: 'm', baseUrl: 'http://127.0.0.1:8080/v1' });
  // Bedrock at another endpoint: a Switch Cloud box's provider gateway.
  expect(
    parseDshLoginRoute(
      '{"provider":"amazon-bedrock","model":"m","baseUrl":"http://127.0.0.1:41000"}'
    )
  ).toEqual({ provider: 'amazon-bedrock', model: 'm', baseUrl: 'http://127.0.0.1:41000' });
  for (const text of [
    'not json',
    '"anthropic"',
    '{"provider":"google","model":"m"}',
    '{"provider":"anthropic"}',
    '{"provider":"anthropic","model":"two words"}',
    '{"provider":"amazon-bedrock","model":"m","baseUrl":"ftp://x.example"}',
    '{"provider":"openai","model":"m","baseUrl":"file:///etc/passwd"}',
  ])
    expect(parseDshLoginRoute(text), text).toBe('invalid');
});

it('routes the default model and the ACP server along it, naming where the key is but not the key', () => {
  const patch = dshRoutePatch({
    provider: 'openai',
    model: 'gpt-oss-120b',
    baseUrl: 'https://gw.example/v1',
  });
  expect(parseDocument(patch).toJS()).toEqual([
    {
      id: 'llm-pi-ai',
      config: {
        providers: {
          openai: {
            apiKeyEnv: 'OPENAI_API_KEY',
            api: 'openai-completions',
            baseURL: 'https://gw.example/v1',
            models: [{ id: 'gpt-oss-120b' }],
          },
        },
      },
    },
    { id: 'agent-default-model', config: { provider: 'openai', model: 'gpt-oss-120b' } },
    { id: 'acp', config: { provider: 'openai', model: 'gpt-oss-120b' } },
  ]);
  // OpenAI's own endpoint keeps pi-ai's protocol; Bedrock finds its key the AWS SDK's way.
  expect(dshRoutePatch({ provider: 'openai', model: 'gpt-5.6' })).not.toContain('api:');
  const bedrock = parseDocument(
    dshRoutePatch({ provider: 'amazon-bedrock', model: 'eu.anthropic.claude-sonnet-5' })
  ).toJS() as { config: { providers: Record<string, unknown> } }[];
  expect(bedrock[0]!.config.providers).toEqual({
    'amazon-bedrock': { models: [{ id: 'eu.anthropic.claude-sonnet-5' }] },
  });
});

it('points dsh at the gateway as DeepSeek, with the token as its key, no route left and no saved key read', () => {
  expect(dshGatewayEnvironment('http://127.0.0.1:41000', 'swpg_token')).toEqual({
    ANTHROPIC_API_KEY: '',
    OPENAI_API_KEY: '',
    AWS_BEARER_TOKEN_BEDROCK: '',
    DEEPSEEK_API_KEY: 'swpg_token',
    DEEPSEEK_BASE_URL: 'http://127.0.0.1:41000/anthropic',
    DEEPSEEK_SEARCH_BASE_URL: 'http://127.0.0.1:41000/anthropic/v1',
    SWITCH_DSH_LOGIN_ROUTE: '',
    SWITCH_DSH_GIVEN_LOGIN: '1',
  });
});
