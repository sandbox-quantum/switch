import { z } from 'zod';

/**
 * A login to a model provider rather than to an account of the CLI's own: the
 * model provider, its key, and the model to use (`model-key`). It serves the
 * CLIs that sign in to whichever model provider they are pointed at: Goose,
 * and the bring-your-own-key paths of Pi, Qwen Code, Junie and Cline. It is the
 * `credential` of a provider login of kind `model-key`, as JSON:
 *
 *     {"v":1,"provider":"anthropic","key":"…","model":"…","baseUrl":"…","region":"…"}
 *
 * - `provider`: one of `MODEL_PROVIDERS`;
 * - `key`: the model provider's API key. For Amazon Bedrock, a Bedrock API key
 *   (the bearer token Bedrock's console makes), never IAM access keys;
 * - `model`: the model id as the model provider names it; optional, but some
 *   CLIs need one (`ModelKeySupport.model`);
 * - `baseUrl`: Anthropic and OpenAI only, an endpoint that speaks their API
 *   instead of theirs, as their own SDKs take it (`https://api.openai.com/v1`,
 *   `https://api.anthropic.com`): a proxy, a gateway, an OpenAI-compatible
 *   server. Only for CLIs that can be pointed at one (`ModelKeySupport.baseUrl`);
 * - `region`: Amazon Bedrock only, and required there.
 *
 * Each CLI's `loginEnvironment` turns it into the variables that CLI reads.
 * A Claude subscription is never one: this is a key.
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

/** The model providers whose API another endpoint can speak, given as `baseUrl`. */
export const BASE_URL_PROVIDERS: readonly ModelProvider[] = ['anthropic', 'openai'];

/** How a CLI takes a `model-key` login: which model providers, and what else it needs. */
export type ModelKeySupport = {
  /** The model providers it can use with a key, in the order offered. */
  providers: readonly ModelProvider[];
  /**
   * Whether the login names a model: `required` where the CLI will not start
   * without one (Goose), `optional` where it picks one itself, `none` where
   * the agent's own model setting chooses (Pi) and a model in the login would
   * be ignored, so the form asks for none.
   */
  model: 'required' | 'optional' | 'none';
  /** Whether it can be pointed at another endpoint for Anthropic or OpenAI (`baseUrl`). */
  baseUrl: boolean;
};

const PRINTABLE = /^[\x21-\x7e]+$/;
/** An AWS region: `eu-central-1`, `us-gov-west-1`. */
export const AWS_REGION_PATTERN = /^[a-z]{2}(-[a-z]+)+-\d$/;

export const modelKeyLoginSchema = z
  .strictObject({
    v: z.literal(1),
    provider: z.enum(MODEL_PROVIDERS),
    key: z.string().max(8192).regex(PRINTABLE, 'The key must be one line of printable characters.'),
    model: z
      .string()
      .max(256)
      .regex(PRINTABLE, 'The model must be one word of printable characters.')
      .optional(),
    baseUrl: z
      .url({ protocol: /^https?$/ })
      .max(2048)
      .optional(),
    region: z
      .string()
      .regex(AWS_REGION_PATTERN, 'The region must be an AWS region, such as eu-central-1.')
      .optional(),
  })
  .superRefine((login, context) => {
    if (login.baseUrl !== undefined && !BASE_URL_PROVIDERS.includes(login.provider))
      context.addIssue({
        code: 'custom',
        path: ['baseUrl'],
        message: 'Only an Anthropic or OpenAI key takes an endpoint.',
      });
    if ((login.provider === 'amazon-bedrock') !== (login.region !== undefined))
      context.addIssue({
        code: 'custom',
        path: ['region'],
        message:
          login.provider === 'amazon-bedrock'
            ? 'An Amazon Bedrock key needs the AWS region it was made in.'
            : 'Only an Amazon Bedrock key takes a region.',
      });
  });
export type ModelKeyLogin = z.infer<typeof modelKeyLoginSchema>;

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

function problems(error: z.ZodError): string {
  return error.issues.map((issue) => issue.message).join(' ');
}

/**
 * The credential of a `model-key` login, checked: blank fields left out,
 * the rest trimmed. Throws, saying what is wrong.
 */
export function modelKeyLoginCredential(input: {
  provider: string;
  key: string;
  model?: string | undefined;
  baseUrl?: string | undefined;
  region?: string | undefined;
}): string {
  const optional = (value: string | undefined) => {
    const trimmed = value?.trim();
    return trimmed ? trimmed : undefined;
  };
  const key = input.key.trim();
  if (!key) throw new Error('Enter the API key.');
  const model = optional(input.model);
  const baseUrl = optional(input.baseUrl);
  const region = optional(input.region);
  const parsed = modelKeyLoginSchema.safeParse({
    v: 1,
    provider: input.provider,
    key,
    ...(model ? { model } : {}),
    ...(baseUrl ? { baseUrl } : {}),
    ...(region ? { region } : {}),
  });
  if (!parsed.success) throw new Error(problems(parsed.error));
  return JSON.stringify(parsed.data);
}

/** A `model-key` login's credential, parsed; throws, saying what is wrong, never repeating the key. */
export function parseModelKeyLogin(credential: string): ModelKeyLogin {
  let value: unknown;
  try {
    value = JSON.parse(credential);
  } catch {
    throw new Error('The model provider login is not JSON.');
  }
  const parsed = modelKeyLoginSchema.safeParse(value);
  if (!parsed.success)
    throw new Error(`The model provider login is invalid: ${problems(parsed.error)}`);
  return parsed.data;
}

/**
 * Why `support` cannot take `login`, or null when it can: a model provider
 * the CLI does not use, a model it needs and was not given, or an endpoint it
 * cannot be pointed at.
 */
export function modelKeyRefusal(
  cli: string,
  support: ModelKeySupport | null,
  login: ModelKeyLogin
): string | null {
  if (!support) return `${cli} takes no model provider key.`;
  if (!support.providers.includes(login.provider))
    return `${cli} cannot use a ${modelProviderLabel(login.provider)} key.`;
  if (support.model === 'required' && !login.model)
    return `${cli} needs the model to use with the ${modelProviderLabel(login.provider)} key.`;
  if (login.baseUrl !== undefined && !support.baseUrl)
    return `${cli} cannot be pointed at another ${modelProviderLabel(login.provider)} endpoint.`;
  return null;
}
