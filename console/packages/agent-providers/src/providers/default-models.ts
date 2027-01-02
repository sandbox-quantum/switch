import type { ModelProvider } from '../model-key-login';

/** The Asia-Pacific regions with a geography of their own for current Claude models: Tokyo, then Sydney and Melbourne. */
const BEDROCK_AP_GEOGRAPHIES: Readonly<Record<string, string>> = {
  'ap-northeast-1': 'jp',
  'ap-southeast-2': 'au',
  'ap-southeast-4': 'au',
};

/**
 * The geography of a region's Bedrock inference profiles (`eu.anthropic.…`)
 * for current Claude models, as Pi's and Cline's catalogues name them: no
 * `apac.` profile there, so Tokyo is `jp.`, Sydney and Melbourne `au.`, and
 * every other region outside the US and the EU takes the `global.` profile.
 */
export function bedrockGeography(region: string | undefined): string {
  if (region?.startsWith('us-')) return 'us';
  if (region?.startsWith('eu-')) return 'eu';
  return (region && BEDROCK_AP_GEOGRAPHIES[region]) ?? 'global';
}

/**
 * The model a CLI that must name one runs on when a login names none, and a
 * faster one beside it for a CLI that also takes that (Junie): each model
 * provider's best coding model.
 */
export function defaultModel(provider: ModelProvider, region?: string, faster = false): string {
  const geo = bedrockGeography(region);
  const models: Record<ModelProvider, readonly [string, string]> = {
    anthropic: ['claude-opus-5-5', 'claude-haiku-5-5'],
    openai: ['gpt-5', 'gpt-5-mini'],
    google: ['gemini-2.5-pro', 'gemini-2.5-flash'],
    vertex: ['gemini-2.5-pro', 'gemini-2.5-flash'],
    openrouter: ['anthropic/claude-opus-5.5', 'anthropic/claude-haiku-5.5'],
    'amazon-bedrock': [`${geo}.anthropic.claude-opus-5-5`, `${geo}.anthropic.claude-haiku-5-5`],
    xai: ['grok-4', 'grok-3-mini'],
    groq: ['llama-3.3-70b-versatile', 'llama-3.1-8b-instant'],
  };
  return models[provider][faster ? 1 : 0];
}
