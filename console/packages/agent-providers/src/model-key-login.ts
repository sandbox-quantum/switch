import { z } from 'zod';
import { serviceAccountSchema, VERTEX_PROJECT_PATTERN } from './vertex-login';

/**
 * A login to a model provider rather than to an account of the CLI's own: the
 * model provider, its key, and the model to use (`model-key`). It serves the
 * CLIs that sign in to whichever model provider they are pointed at: Goose,
 * and the bring-your-own-key paths of Pi, Qwen Code, Junie and Cline. It is the
 * `credential` of a provider login of kind `model-key`, as JSON:
 *
 *     {"v":1,"provider":"anthropic","key":"…","model":"…","baseUrl":"…","region":"…"}
 *     {"v":1,"provider":"vertex","serviceAccount":{…},"project":"…","region":"…","model":"…"}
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
 * - `region`: Amazon Bedrock (an AWS region) and Vertex AI (a Google Cloud
 *   region, or `global`) only, and required there;
 * - `project` and `serviceAccount`: Vertex AI only, and required there: the
 *   Google Cloud project, and a service account key (its JSON, as an object)
 *   the Vertex AI token is minted from. A Vertex AI login has no `key`.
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
  'xai',
  'groq',
  'vertex',
] as const;
export type ModelProvider = (typeof MODEL_PROVIDERS)[number];

/** The model providers whose login names a region: an AWS one for Bedrock, a Google Cloud one for Vertex AI. */
export const REGION_PROVIDERS: readonly ModelProvider[] = ['amazon-bedrock', 'vertex'];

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
/** A Google Cloud region Vertex AI is called in: `global`, the `us` and `eu` multi-regions, `europe-west1`. */
export const GCP_REGION_PATTERN = /^(global|us|eu|[a-z]+-[a-z]+\d+)$/;

const flatModelKeyLoginSchema = z
  .strictObject({
    v: z.literal(1),
    provider: z.enum(MODEL_PROVIDERS),
    key: z
      .string()
      .max(8192)
      .regex(PRINTABLE, 'The key must be one line of printable characters.')
      .optional(),
    model: z
      .string()
      .max(256)
      .regex(PRINTABLE, 'The model must be one word of printable characters.')
      .optional(),
    baseUrl: z
      .url({ protocol: /^https?$/ })
      .max(2048)
      .optional(),
    region: z.string().max(64).optional(),
    project: z
      .string()
      .regex(
        VERTEX_PROJECT_PATTERN,
        'The project must be a Google Cloud project id: 6 to 30 lowercase letters, digits and hyphens, starting with a letter.'
      )
      .optional(),
    serviceAccount: z.unknown().optional(),
  })
  .superRefine((login, context) => {
    const vertex = login.provider === 'vertex';
    if (!vertex && login.key === undefined)
      context.addIssue({ code: 'custom', path: ['key'], message: 'Enter the API key.' });
    if (vertex && login.key !== undefined)
      context.addIssue({
        code: 'custom',
        path: ['key'],
        message: 'A Vertex AI login takes a service account key, not an API key.',
      });
    if (vertex !== (login.project !== undefined))
      context.addIssue({
        code: 'custom',
        path: ['project'],
        message: vertex
          ? 'A Vertex AI login needs its Google Cloud project.'
          : 'Only a Vertex AI login takes a project.',
      });
    // A service account key only, which the gateway mints Vertex AI tokens from.
    if (vertex) {
      if (!serviceAccountSchema.safeParse(login.serviceAccount).success)
        context.addIssue({
          code: 'custom',
          path: ['serviceAccount'],
          message:
            'A Vertex AI login needs a service account key with its client_email and private_key.',
        });
    } else if (login.serviceAccount !== undefined)
      context.addIssue({
        code: 'custom',
        path: ['serviceAccount'],
        message: 'Only a Vertex AI login takes a service account key.',
      });
    if (login.region !== undefined) {
      if (login.provider === 'amazon-bedrock' && !AWS_REGION_PATTERN.test(login.region))
        context.addIssue({
          code: 'custom',
          path: ['region'],
          message: 'The region must be an AWS region, such as eu-central-1.',
        });
      if (vertex && !GCP_REGION_PATTERN.test(login.region))
        context.addIssue({
          code: 'custom',
          path: ['region'],
          message: 'The region must be a Google Cloud region, such as global or europe-west1.',
        });
    }
    if (login.baseUrl !== undefined && !BASE_URL_PROVIDERS.includes(login.provider))
      context.addIssue({
        code: 'custom',
        path: ['baseUrl'],
        message: 'Only an Anthropic or OpenAI key takes an endpoint.',
      });
    if (REGION_PROVIDERS.includes(login.provider) !== (login.region !== undefined))
      context.addIssue({
        code: 'custom',
        path: ['region'],
        message:
          login.provider === 'amazon-bedrock'
            ? 'An Amazon Bedrock key needs the AWS region it was made in.'
            : vertex
              ? 'A Vertex AI login needs the region to call it in.'
              : 'Only an Amazon Bedrock or Vertex AI login takes a region.',
      });
  });

type ModelKeyLoginFields = {
  v: 1;
  model?: string | undefined;
  baseUrl?: string | undefined;
  region?: string | undefined;
};

/**
 * A `model-key` login, checked: an API key for every model provider but
 * Vertex AI, whose login is a service account key with its project and region.
 */
export type ModelKeyLogin =
  | (ModelKeyLoginFields & { provider: Exclude<ModelProvider, 'vertex'>; key: string })
  | (ModelKeyLoginFields & {
      provider: 'vertex';
      project: string;
      region: string;
      serviceAccount: z.infer<typeof serviceAccountSchema>;
    });

export const modelKeyLoginSchema = flatModelKeyLoginSchema.transform(
  (login) => login as ModelKeyLogin
);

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

function problems(error: z.ZodError): string {
  return error.issues.map((issue) => issue.message).join(' ');
}

/**
 * The credential of a `model-key` login, checked: blank fields left out,
 * the rest trimmed. For Vertex AI, `key` is the service account key's JSON.
 * Throws, saying what is wrong.
 */
export function modelKeyLoginCredential(input: {
  provider: string;
  key: string;
  model?: string | undefined;
  baseUrl?: string | undefined;
  region?: string | undefined;
  project?: string | undefined;
}): string {
  const optional = (value: string | undefined) => {
    const trimmed = value?.trim();
    return trimmed ? trimmed : undefined;
  };
  const key = input.key.trim();
  const vertex = input.provider === 'vertex';
  if (!key) throw new Error(vertex ? 'Paste the service account key.' : 'Enter the API key.');
  const model = optional(input.model);
  const baseUrl = optional(input.baseUrl);
  const region = optional(input.region);
  const project = optional(input.project);
  const parsed = modelKeyLoginSchema.safeParse({
    v: 1,
    provider: input.provider,
    ...(vertex ? { serviceAccount: serviceAccountOf(key) } : { key }),
    ...(model ? { model } : {}),
    ...(baseUrl ? { baseUrl } : {}),
    ...(region ? { region } : {}),
    ...(project ? { project } : {}),
  });
  if (!parsed.success) throw new Error(problems(parsed.error));
  return JSON.stringify(parsed.data);
}

/** A service account key's JSON as a Vertex AI login holds it; throws, saying what is wrong. */
function serviceAccountOf(text: string): unknown {
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch {
    throw new Error('The service account key is not JSON.');
  }
  if (!value || typeof value !== 'object' || Array.isArray(value))
    throw new Error('The service account key is not a JSON object.');
  if ((value as { type?: unknown }).type !== 'service_account')
    throw new Error(
      'A Vertex AI login takes a service account key: its JSON has "type": "service_account".'
    );
  return value;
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
