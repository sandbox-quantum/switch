/**
 * A login to a model provider rather than to an account of the CLI's own:
 * the model provider, its key, and maybe the model, an endpoint that speaks
 * Anthropic's or OpenAI's API, and (Amazon Bedrock) the region. It is the
 * credential of a provider login of kind `model-key`, the JSON
 * `@switch-console/agent-providers`' `modelKeyLoginCredential` makes in
 * Console, checked here before it is sealed in a browser so a mistake is said
 * at once rather than by the machine. A test holds the two to the same shape.
 */

/** The model providers a `model-key` login can be for. */
export const MODEL_PROVIDERS = [
  'anthropic',
  'openai',
  'google',
  'openrouter',
  'amazon-bedrock',
] as const;
export type ModelProvider = (typeof MODEL_PROVIDERS)[number];

/** How a provider's CLI takes a `model-key` login, as the server and Console's registry say. */
export type ModelKeySupport = {
  providers: readonly ModelProvider[];
  /** `required`: the CLI will not start without a model; `none`: the agent's own setting chooses. */
  model: 'required' | 'optional' | 'none';
  /** Whether it can be pointed at another Anthropic- or OpenAI-compatible endpoint. */
  baseUrl: boolean;
};

const LABELS: Record<ModelProvider, string> = {
  anthropic: 'Anthropic',
  openai: 'OpenAI',
  google: 'Google Gemini',
  openrouter: 'OpenRouter',
  'amazon-bedrock': 'Amazon Bedrock',
};

export function modelProviderLabel(provider: ModelProvider): string {
  return LABELS[provider];
}

/** Whether another endpoint can stand in for `provider`'s own API. */
export function takesBaseUrl(provider: ModelProvider): boolean {
  return provider === 'anthropic' || provider === 'openai';
}

/**
 * What the key form says to paste, and where it comes from, by model provider;
 * `endpoint`: whether the form shows an endpoint for it (none on Switch Cloud).
 */
export function modelKeyHint(provider: ModelProvider, endpoint: boolean): string {
  switch (provider) {
    case 'anthropic':
      return 'An Anthropic API key, made in the Claude Console (platform.claude.com). A Claude Free, Pro or Max subscription cannot be used.';
    case 'openai':
      return endpoint
        ? 'An OpenAI API key, or the key of a service that speaks OpenAI’s API at the endpoint below.'
        : 'An OpenAI API key, made at platform.openai.com.';
    case 'google':
      return 'A Gemini API key, made in Google AI Studio.';
    case 'openrouter':
      return 'An OpenRouter API key.';
    case 'amazon-bedrock':
      return 'An Amazon Bedrock API key, made in the Bedrock console, and the AWS region it was made in. The model is a Bedrock model or inference profile id available there.';
  }
}

const PRINTABLE = /^[\x21-\x7e]+$/;
const AWS_REGION = /^[a-z]{2}(-[a-z]+)+-\d$/;

/** The credential of a `model-key` login; throws, saying what is wrong. Blank fields are left out. */
export function modelKeyLoginCredential(input: {
  provider: ModelProvider;
  key: string;
  model: string;
  baseUrl: string;
  region: string;
}): string {
  const key = input.key.trim();
  const model = input.model.trim();
  const baseUrl = input.baseUrl.trim();
  const region = input.region.trim();
  if (!key) throw new Error('Enter the API key.');
  if (!PRINTABLE.test(key) || key.length > 8192)
    throw new Error('The key must be one line of printable characters.');
  if (model && (!PRINTABLE.test(model) || model.length > 256))
    throw new Error('The model must be one word of printable characters.');
  if (baseUrl) {
    if (!takesBaseUrl(input.provider))
      throw new Error('Only an Anthropic or OpenAI key takes an endpoint.');
    let url: URL;
    try {
      url = new URL(baseUrl);
    } catch {
      throw new Error(`'${baseUrl}' is not an address.`);
    }
    if (url.protocol !== 'https:' && url.protocol !== 'http:')
      throw new Error('The endpoint must be an http or https address.');
  }
  if (input.provider === 'amazon-bedrock' && !AWS_REGION.test(region))
    throw new Error(
      'An Amazon Bedrock key needs the AWS region it was made in, such as eu-central-1.'
    );
  return JSON.stringify({
    v: 1,
    provider: input.provider,
    key,
    ...(model ? { model } : {}),
    ...(baseUrl ? { baseUrl } : {}),
    ...(input.provider === 'amazon-bedrock' ? { region } : {}),
  });
}
