import {
  MODEL_PROVIDERS,
  type ModelProvider,
} from '@switch-console/switch-client/contracts/providers';
import { checkGcpProject, googleCredentialsOf } from './vertex-login';

/**
 * A login to a model provider rather than to an account of the CLI's own:
 * the model provider, its key, and maybe the model, an endpoint that speaks
 * Anthropic's or OpenAI's API, and the region (Amazon Bedrock, Vertex AI).
 * A Vertex AI login is a Google service account key, its project and region
 * instead of an API key. It is the credential of a provider login of kind
 * `model-key`, the JSON `@switch-console/agent-providers`'
 * `modelKeyLoginCredential` makes in Console, checked here before it is
 * sealed in a browser so a mistake is said at once rather than by the
 * machine. A test holds the two to the same shape.
 */

export { MODEL_PROVIDERS, type ModelProvider };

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
  xai: 'xAI',
  groq: 'Groq',
  vertex: 'Vertex AI',
};

export function modelProviderLabel(provider: ModelProvider): string {
  return LABELS[provider];
}

/** Whether `value` names a model provider a `model-key` login can be for. */
export function isModelProvider(value: string): value is ModelProvider {
  return (MODEL_PROVIDERS as readonly string[]).includes(value);
}

/** Whether another endpoint can stand in for `provider`'s own API. */
export function takesBaseUrl(provider: ModelProvider): boolean {
  return provider === 'anthropic' || provider === 'openai';
}

/** What the region field asks for, by model provider: none for those whose login names no region. */
export function regionKind(provider: ModelProvider): 'aws' | 'gcp' | null {
  if (provider === 'amazon-bedrock') return 'aws';
  if (provider === 'vertex') return 'gcp';
  return null;
}

/**
 * What the key form says to paste, and where it comes from, by model
 * provider. `endpoint`: the form also takes an endpoint for it
 * (`ModelKeySupport.baseUrl`), which a Switch Cloud box never does, so only
 * then is one mentioned.
 */
export function modelKeyHint(provider: ModelProvider, endpoint = false): string {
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
    case 'xai':
      return 'An xAI API key, made in the xAI Console (console.x.ai).';
    case 'groq':
      return 'A Groq API key, made in the GroqCloud console (console.groq.com).';
    case 'vertex':
      return 'A key for a Google Cloud service account that can use Vertex AI (roles/aiplatform.user): paste its JSON or pick its file. Then the project it is in, the Vertex AI region to call, such as global or europe-west1, and a model available there.';
  }
}

const PRINTABLE = /^[\x21-\x7e]+$/;
/** An AWS region: `eu-central-1`, `us-gov-west-1`. */
export const AWS_REGION = /^[a-z]{2}(-[a-z]+)+-\d$/;
/** The Asia-Pacific regions with a Bedrock geography of their own for current Claude models. */
const BEDROCK_AP_GEOGRAPHIES: Readonly<Record<string, string>> = {
  'ap-northeast-1': 'jp',
  'ap-southeast-2': 'au',
  'ap-southeast-4': 'au',
};

/**
 * The model a Bedrock login that names none runs on, by the login's region:
 * the region's Claude inference profile (`us.`, `eu.`, `jp.` for Tokyo, `au.`
 * for Sydney and Melbourne, `global.` everywhere else), as
 * `@switch-console/agent-providers`' `defaultModel` gives it, or for Qwen
 * Code (`cli`), which reaches Bedrock only through its Mantle API, the Claude
 * model Mantle serves that `qwenMantleModel` gives it (tests hold each pair
 * equal). Null until `region` is an AWS region.
 */
export function bedrockDefaultModel(region: string, cli?: string): string | null {
  const trimmed = region.trim();
  if (!AWS_REGION.test(trimmed)) return null;
  if (cli === 'qwen') return 'anthropic.claude-sonnet-5';
  const geography = trimmed.startsWith('us-')
    ? 'us'
    : trimmed.startsWith('eu-')
      ? 'eu'
      : (BEDROCK_AP_GEOGRAPHIES[trimmed] ?? 'global');
  return `${geography}.anthropic.claude-opus-5-5`;
}
/** A Google Cloud region Vertex AI is called in: `global`, the `us` and `eu` multi-regions, `europe-west1`. */
export const GCP_REGION = /^(global|us|eu|[a-z]+-[a-z]+\d+)$/;

/** Throws, saying so, unless `region` is an AWS region. */
export function checkAwsRegion(region: string, what = 'An Amazon Bedrock key'): void {
  if (!AWS_REGION.test(region))
    throw new Error(`${what} needs the AWS region it was made in, such as eu-central-1.`);
}

/**
 * The credential of a `model-key` login; throws, saying what is wrong. Blank
 * fields are left out. For Vertex AI, `key` is the service account key's
 * JSON, which the login holds as `serviceAccount`.
 */
export function modelKeyLoginCredential(input: {
  provider: ModelProvider;
  key: string;
  model: string;
  baseUrl: string;
  region: string;
  /** Vertex AI only: the Google Cloud project. */
  project?: string;
}): string {
  const key = input.key.trim();
  const model = input.model.trim();
  const baseUrl = input.baseUrl.trim();
  const region = input.region.trim();
  const project = (input.project ?? '').trim();
  const vertex = input.provider === 'vertex';
  if (!key) throw new Error(vertex ? 'Paste the service account key.' : 'Enter the API key.');
  if (!vertex && (!PRINTABLE.test(key) || key.length > 8192))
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
  if (input.provider === 'amazon-bedrock') checkAwsRegion(region);
  if (vertex) {
    const serviceAccount = googleCredentialsOf(key, true);
    checkGcpProject(project);
    if (!GCP_REGION.test(region))
      throw new Error(
        `'${region}' is not a Google Cloud region for Vertex AI, such as global or europe-west1.`
      );
    return JSON.stringify({
      v: 1,
      provider: input.provider,
      serviceAccount,
      ...(model ? { model } : {}),
      region,
      project,
    });
  }
  return JSON.stringify({
    v: 1,
    provider: input.provider,
    key,
    ...(model ? { model } : {}),
    ...(baseUrl ? { baseUrl } : {}),
    ...(input.provider === 'amazon-bedrock' ? { region } : {}),
  });
}
