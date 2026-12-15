import { z } from 'zod';
import { AWS_REGION_PATTERN } from './model-key-login';

/**
 * Claude Code on Amazon Bedrock with a Bedrock API key (`bedrock`): the key
 * Bedrock's console makes, the AWS region it was made in, and maybe the
 * model, a Claude model or inference profile id there. It is the
 * `credential` of a provider login of kind `bedrock`, as JSON:
 *
 *     {"v":1,"key":"…","region":"eu-central-1","model":"eu.anthropic.claude-sonnet-5"}
 *
 * On a Switch Cloud box the provider gateway holds the key; anywhere else
 * Claude Code reads it as `AWS_BEARER_TOKEN_BEDROCK` with `AWS_REGION`.
 */
const PRINTABLE = /^[\x21-\x7e]+$/;

export const bedrockLoginSchema = z.strictObject({
  v: z.literal(1),
  key: z
    .string()
    .min(1)
    .max(8192)
    .regex(PRINTABLE, 'The key must be one line of printable characters.'),
  region: z
    .string()
    .regex(AWS_REGION_PATTERN, 'The region must be an AWS region, such as eu-central-1.'),
  model: z
    .string()
    .max(256)
    .regex(PRINTABLE, 'The model must be one word of printable characters.')
    .optional(),
});
export type BedrockLogin = z.infer<typeof bedrockLoginSchema>;

function problems(error: z.ZodError): string {
  return error.issues.map((issue) => issue.message).join(' ');
}

/** The credential of a `bedrock` login, checked: trimmed, a blank model left out. Throws, saying what is wrong. */
export function bedrockLoginCredential(input: {
  key: string;
  region: string;
  model?: string | undefined;
}): string {
  const key = input.key.trim();
  if (!key) throw new Error('Enter the Bedrock API key.');
  const region = input.region.trim();
  if (!region) throw new Error('A Bedrock API key needs the AWS region it was made in.');
  const model = input.model?.trim();
  const parsed = bedrockLoginSchema.safeParse({ v: 1, key, region, ...(model ? { model } : {}) });
  if (!parsed.success) throw new Error(problems(parsed.error));
  return JSON.stringify(parsed.data);
}

/** A `bedrock` login's credential, parsed; throws, saying what is wrong, never repeating the key. */
export function parseBedrockLogin(credential: string): BedrockLogin {
  let value: unknown;
  try {
    value = JSON.parse(credential);
  } catch {
    throw new Error('The Amazon Bedrock login is not JSON.');
  }
  const parsed = bedrockLoginSchema.safeParse(value);
  if (!parsed.success)
    throw new Error(`The Amazon Bedrock login is invalid: ${problems(parsed.error)}`);
  return parsed.data;
}
