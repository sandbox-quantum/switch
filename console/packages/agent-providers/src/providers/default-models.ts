import type { ModelProvider } from '../model-key-login';

/** The geography of a region's Bedrock inference profiles (`eu.anthropic.…`). */
function bedrockGeography(region: string | undefined): string {
  if (region?.startsWith('us-')) return 'us';
  if (region?.startsWith('eu-')) return 'eu';
  if (region?.startsWith('ap-')) return 'apac';
  return 'global';
}

/**
 * The model a CLI that must name one runs on when a login names none, and a
 * faster one beside it for a CLI that also takes that (Junie): each model
 * provider's usual coding model.
 */
export function defaultModel(provider: ModelProvider, region?: string, faster = false): string {
  const geo = bedrockGeography(region);
  const models: Record<ModelProvider, readonly [string, string]> = {
    anthropic: ['claude-sonnet-5', 'claude-haiku-4-5'],
    openai: ['gpt-5', 'gpt-5-mini'],
    google: ['gemini-2.5-pro', 'gemini-2.5-flash'],
    vertex: ['gemini-2.5-pro', 'gemini-2.5-flash'],
    openrouter: ['anthropic/claude-sonnet-5', 'anthropic/claude-haiku-4-5'],
    'amazon-bedrock': [
      `${geo}.anthropic.claude-sonnet-5`,
      `${geo}.anthropic.claude-haiku-4-5-20251001-v1:0`,
    ],
    xai: ['grok-4', 'grok-3-mini'],
    groq: ['llama-3.3-70b-versatile', 'llama-3.1-8b-instant'],
  };
  return models[provider][faster ? 1 : 0];
}
