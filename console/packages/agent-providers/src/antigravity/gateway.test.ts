import { describe, expect, it } from 'vitest';
import { antigravityAcp, verifyAntigravitySignIn } from './antigravity-adapter';
import {
  ANTIGRAVITY_GATEWAY_MODELS,
  ANTIGRAVITY_GATEWAY_TIERS,
  antigravityGatewayEnvironment,
  onAntigravityGateway,
} from './gateway';
import { antigravityLaunch } from './runtime';

const ENDPOINT = 'http://127.0.0.1:41000';
const TOKEN = `swpg_${'a'.repeat(43)}`;

describe('agy on the provider gateway', () => {
  it('is pointed at the gateway with the agent’s token, Switch’s models, and nothing else to sign in with', () => {
    const env = antigravityGatewayEnvironment(ENDPOINT, TOKEN);
    expect(env).toEqual({
      GEMINI_API_KEY: '',
      AGY_ADC_AUTH: '',
      GOOGLE_APPLICATION_CREDENTIALS: '',
      AGY_LLM_GATEWAY_URL: ENDPOINT,
      AGY_LLM_GATEWAY_API_KEY: TOKEN,
      AGY_LLM_GATEWAY_WIRE_PROTOCOL: 'genai',
      AGY_LLM_GATEWAY_MODELS: ANTIGRAVITY_GATEWAY_MODELS.join(','),
      AGY_LLM_GATEWAY_TIER_FLASH_LITE: ANTIGRAVITY_GATEWAY_TIERS.flashLite,
      AGY_LLM_GATEWAY_TIER_FLASH: ANTIGRAVITY_GATEWAY_TIERS.flash,
      AGY_LLM_GATEWAY_TIER_PRO: ANTIGRAVITY_GATEWAY_TIERS.pro,
    });
    expect(onAntigravityGateway(env)).toBe(true);
    expect(onAntigravityGateway({})).toBe(false);
    expect(onAntigravityGateway({ AGY_LLM_GATEWAY_URL: '' })).toBe(false);
  });

  it('names every model a tier uses among the models it offers, each once', () => {
    for (const [tier, model] of Object.entries(ANTIGRAVITY_GATEWAY_TIERS))
      expect(ANTIGRAVITY_GATEWAY_MODELS, tier).toContain(model);
    expect(new Set(ANTIGRAVITY_GATEWAY_MODELS).size).toBe(ANTIGRAVITY_GATEWAY_MODELS.length);
    for (const model of ANTIGRAVITY_GATEWAY_MODELS)
      expect(model).toMatch(/^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/);
  });

  it('lists only the models it gives agy, as agy then names them in every session', () => {
    const env = antigravityGatewayEnvironment(ENDPOINT, TOKEN);
    expect(antigravityAcp.listsItsModels!('agy', env)).toBe(true);
    expect(antigravityAcp.listsItsModels!('agy', {})).toBe(false);
    expect(antigravityAcp.listsItsModels!('/home/u/.local/bin/antigravity-acp', env)).toBe(false);
  });

  it('starts agy with no model catalog relay, and leaves its sign-in check to agy', async () => {
    const env = antigravityGatewayEnvironment(ENDPOINT, TOKEN);
    const launch = await antigravityLaunch({
      binaryPath: 'agy',
      cwd: '/work',
      env,
      mcpServers: {},
    });
    expect(launch).toEqual({ command: 'agy', args: ['acp'], env: { ...env, BROWSER: 'false' } });
    expect(await verifyAntigravitySignIn({ binaryPath: 'agy', cwd: '/work', env })).toBeNull();
    expect(antigravityAcp.authMethodId!(env, 'agy')).toBeUndefined();
  });
});
