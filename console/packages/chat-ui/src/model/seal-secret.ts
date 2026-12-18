import type { SecretDelivery } from '../contracts/agent-secrets';
import { type SealedLogin, sealEnvelope } from './seal-login';

/**
 * Seals a person's own secret to one machine's key in the browser, as
 * `sealAgentSecret` in `@switch-console/agent-providers`' `sealed-secret.ts`
 * does in Console's main process: the provider-login envelope with an HKDF
 * info of its own, and an AAD of `switch-agent-secret-v1` then each scope
 * field in `AAD_FIELDS` order, joined by `\n`, an absent one as an empty
 * string. Switch checks the rest of the scope when the grant is put, and the
 * machine all of it when it opens the secret.
 */
const INFO = new TextEncoder().encode('switch agent secret v1');
const AAD_LABEL = 'switch-agent-secret-v1';
const AAD_FIELDS = [
  'controllerId',
  'agentId',
  'secretId',
  'name',
  'delivery',
  'expiresAt',
] as const;

/** The most UTF-8 bytes a secret's value may hold, as `MAX_SECRET_VALUE_BYTES` in `sealed-secret.ts`. */
export const MAX_SECRET_VALUE_BYTES = 16384;

export type SecretScope = {
  controllerId: string;
  agentId: string;
  secretId: string;
  name: string;
  delivery: SecretDelivery;
  /** When the stored secret expires, exactly as Switch wrote it, or null. */
  expiresAt: string | null;
};

export async function sealAgentSecret(input: {
  /** The machine's X25519 public key, its raw 32 bytes in base64. */
  publicKey: string;
  scope: SecretScope;
  value: string;
}): Promise<SealedLogin> {
  const fields = AAD_FIELDS.map((field) => input.scope[field] ?? '');
  // A line break in a field would make the joined AAD ambiguous.
  const broken = AAD_FIELDS.find((_, index) => /[\r\n]/.test(fields[index]));
  if (broken) throw new Error(`The secret's ${broken} holds a line break.`);
  const size = new TextEncoder().encode(input.value).length;
  if (size === 0 || size > MAX_SECRET_VALUE_BYTES)
    throw new Error(`A secret's value must be 1 to ${MAX_SECRET_VALUE_BYTES} bytes of UTF-8.`);
  return sealEnvelope({
    publicKey: input.publicKey,
    info: INFO,
    aad: new TextEncoder().encode([AAD_LABEL, ...fields].join('\n')),
    plaintext: new TextEncoder().encode(JSON.stringify({ value: input.value })),
  });
}
