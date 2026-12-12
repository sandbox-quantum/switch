import { checkAwsRegion } from './model-key-login';

/**
 * Claude Code on Amazon Bedrock with a Bedrock API key, as a machine takes
 * it: the credential of a provider login of kind `bedrock`, the JSON
 * `@switch-console/agent-providers`' `bedrockLoginCredential` makes in
 * Console, checked here before it is sealed so a mistake is said at once
 * rather than by the machine. A test holds the two to the same shape.
 */

const PRINTABLE = /^[\x21-\x7e]+$/;

/** The credential of a `bedrock` login; throws, saying what is wrong. A blank model is left out. */
export function bedrockLoginCredential(input: {
  key: string;
  region: string;
  model: string;
}): string {
  const key = input.key.trim();
  const region = input.region.trim();
  const model = input.model.trim();
  if (!key) throw new Error('Enter the Bedrock API key.');
  if (!PRINTABLE.test(key) || key.length > 8192)
    throw new Error('The key must be one line of printable characters.');
  checkAwsRegion(region, 'A Bedrock API key');
  if (model && (!PRINTABLE.test(model) || model.length > 256))
    throw new Error('The model must be one word of printable characters.');
  return JSON.stringify({ v: 1, key, region, ...(model ? { model } : {}) });
}
