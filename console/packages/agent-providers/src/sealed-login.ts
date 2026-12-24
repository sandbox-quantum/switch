import {
  createCipheriv,
  createDecipheriv,
  createHash,
  createPrivateKey,
  createPublicKey,
  diffieHellman,
  generateKeyPairSync,
  hkdfSync,
  type KeyObject,
  randomBytes,
} from 'node:crypto';
import { z } from 'zod';
import { parseBedrockLogin } from './bedrock-login';
import { parseModelKeyLogin } from './model-key-login';
import { parseVertexLogin } from './vertex-login';

/**
 * Provider logins sealed to an agent controller's own key, so Switch stores
 * and relays only ciphertext. The controller makes an X25519 keypair and
 * gives Switch the public half; Console seals a login to it; only the
 * controller can open it. Switch Core checks the envelope's shape and the key
 * it names (`core/switch_core/sealed_envelope.py`).
 *
 * - an ephemeral X25519 keypair, and its shared secret with the controller's key;
 * - `HKDF-SHA256(shared, salt = ephemeral public || controller public,
 *   info = "switch provider login v1")`, a 32-byte key;
 * - `AES-256-GCM` with a random 12-byte nonce, the tag appended to the
 *   ciphertext, and `aad = "switch-provider-login-v1\n<controller id>\n<provider>"`,
 *   so a login opens only for the controller and provider it was sealed for.
 */
export const SEALED_LOGIN_ALG = 'X25519-HKDF-SHA256-A256GCM';
const INFO = Buffer.from('switch provider login v1');
const TAG_BYTES = 16;

const base64 = z.string().regex(/^[A-Za-z0-9+/]*={0,2}$/);

export const sealedLoginSchema = z.strictObject({
  alg: z.literal(SEALED_LOGIN_ALG),
  key_id: z.string().min(1),
  ephemeral_key: base64,
  nonce: base64,
  ciphertext: base64,
});
export type SealedLogin = z.infer<typeof sealedLoginSchema>;

/**
 * What is sealed: a login as Switch's provider connections hold one. A
 * `vertex` login (Claude or Antigravity) holds a `VertexLogin` as JSON, a
 * `model-key` login a `ModelKeyLogin`, and a `bedrock` login (Claude) a
 * `BedrockLogin`.
 */
export const providerLoginSchema = z
  .strictObject({
    kind: z.enum(['api-key', 'setup-token', 'auth-json', 'vertex', 'model-key', 'bedrock']),
    credential: z.string().min(1).max(16384),
  })
  .superRefine((login, context) => {
    refineVertexCredential(login, context);
    refineModelKeyCredential(login, context);
    refineBedrockCredential(login, context);
  });
export type ProviderLogin = z.infer<typeof providerLoginSchema>;

/** A controller's keypair, each half the raw 32 bytes in base64. */
export type SealingKeyPair = { publicKey: string; privateKey: string };

export function generateSealingKeyPair(): SealingKeyPair {
  const { publicKey, privateKey } = generateKeyPairSync('x25519');
  return {
    publicKey: rawPublic(publicKey).toString('base64'),
    privateKey: Buffer.from(privateKey.export({ format: 'jwk' }).d!, 'base64url').toString(
      'base64'
    ),
  };
}

/** The id a sealed login names its controller's key by: the first 16 hex digits of its SHA-256. */
export function sealingKeyId(publicKey: string): string {
  return createHash('sha256').update(rawKey(publicKey, 'public key')).digest('hex').slice(0, 16);
}

/**
 * A key's fingerprint as people compare it: the first 128 bits of its SHA-256,
 * in eight groups of four hex digits. Console shows it where a login is given,
 * and the controller's `status` and `sealing-key` print the same.
 */
export function sealingKeyFingerprint(publicKey: string): string {
  const hex = createHash('sha256').update(rawKey(publicKey, 'public key')).digest('hex');
  return (hex.slice(0, 32).match(/.{4}/g) ?? []).join(' ');
}

export function sealProviderLogin(input: {
  publicKey: string;
  controllerId: string;
  provider: string;
  login: ProviderLogin;
}): SealedLogin {
  return sealEnvelope({
    publicKey: input.publicKey,
    info: INFO,
    aad: aad(input.controllerId, input.provider),
    plaintext: Buffer.from(JSON.stringify(providerLoginSchema.parse(input.login))),
  });
}

/** Opens a login sealed to `keys`; a wrong key, controller, provider or a tampered envelope throws. */
export function openProviderLogin(input: {
  keys: SealingKeyPair;
  controllerId: string;
  provider: string;
  sealed: SealedLogin;
}): ProviderLogin {
  const plaintext = openEnvelope({
    keys: input.keys,
    sealed: input.sealed,
    info: INFO,
    aad: aad(input.controllerId, input.provider),
    refusals: {
      otherKey:
        'The login was sealed to another key than this controller’s; give the machine the login again.',
      empty: 'The sealed login holds no ciphertext.',
      unopened:
        'The sealed login does not open with this controller’s key for this provider; it was tampered with or sealed for another.',
    },
  });
  return providerLoginSchema.parse(JSON.parse(plaintext.toString('utf8')));
}

/**
 * Seals `plaintext` to `publicKey` under the envelope above, with the HKDF
 * `info` and the GCM `aad` the kind of payload names. Each kind has an `info`
 * of its own, so one kind never opens as another.
 */
export function sealEnvelope(input: {
  publicKey: string;
  info: Buffer;
  aad: Buffer;
  plaintext: Buffer;
}): SealedLogin {
  const controller = importPublic(input.publicKey);
  const ephemeral = generateKeyPairSync('x25519');
  const ephemeralPublic = rawPublic(ephemeral.publicKey);
  const key = derive(
    diffieHellman({ privateKey: ephemeral.privateKey, publicKey: controller }),
    ephemeralPublic,
    rawKey(input.publicKey, 'public key'),
    input.info
  );
  const nonce = randomBytes(12);
  const cipher = createCipheriv('aes-256-gcm', key, nonce, { authTagLength: TAG_BYTES });
  cipher.setAAD(input.aad);
  const ciphertext = Buffer.concat([
    cipher.update(input.plaintext),
    cipher.final(),
    cipher.getAuthTag(),
  ]);
  return {
    alg: SEALED_LOGIN_ALG,
    key_id: sealingKeyId(input.publicKey),
    ephemeral_key: ephemeralPublic.toString('base64'),
    nonce: nonce.toString('base64'),
    ciphertext: ciphertext.toString('base64'),
  };
}

/** Opens an envelope `sealEnvelope` made, throwing the matching refusal when it does not open. */
export function openEnvelope(input: {
  keys: SealingKeyPair;
  sealed: SealedLogin;
  info: Buffer;
  aad: Buffer;
  refusals: { otherKey: string; empty: string; unopened: string };
}): Buffer {
  const sealed = sealedLoginSchema.parse(input.sealed);
  if (sealed.key_id !== sealingKeyId(input.keys.publicKey))
    throw new Error(input.refusals.otherKey);
  const ephemeralPublic = rawKey(sealed.ephemeral_key, 'ephemeral key');
  const key = derive(
    diffieHellman({
      privateKey: importPrivate(input.keys),
      publicKey: importPublic(sealed.ephemeral_key),
    }),
    ephemeralPublic,
    rawKey(input.keys.publicKey, 'public key'),
    input.info
  );
  const body = Buffer.from(sealed.ciphertext, 'base64');
  if (body.length <= TAG_BYTES) throw new Error(input.refusals.empty);
  const decipher = createDecipheriv('aes-256-gcm', key, Buffer.from(sealed.nonce, 'base64'), {
    authTagLength: TAG_BYTES,
  });
  decipher.setAAD(input.aad);
  decipher.setAuthTag(body.subarray(body.length - TAG_BYTES));
  try {
    return Buffer.concat([
      decipher.update(body.subarray(0, body.length - TAG_BYTES)),
      decipher.final(),
    ]);
  } catch {
    throw new Error(input.refusals.unopened);
  }
}

/** Adds why a `vertex` login's credential is not one, as an issue on `credential`. */
export function refineVertexCredential(
  login: { kind: string; credential: string },
  context: z.core.$RefinementCtx
): void {
  if (login.kind !== 'vertex') return;
  try {
    parseVertexLogin(login.credential);
  } catch (error) {
    context.addIssue({
      code: 'custom',
      path: ['credential'],
      message: error instanceof Error ? error.message : String(error),
    });
  }
}

/** Refuses a `model-key` login whose credential is not a model provider login. */
export function refineModelKeyCredential(
  login: { kind: string; credential: string },
  context: z.core.$RefinementCtx
): void {
  if (login.kind !== 'model-key') return;
  try {
    parseModelKeyLogin(login.credential);
  } catch (error) {
    context.addIssue({
      code: 'custom',
      path: ['credential'],
      message: error instanceof Error ? error.message : String(error),
    });
  }
}

/** Refuses a `bedrock` login whose credential is not a Bedrock API key login. */
export function refineBedrockCredential(
  login: { kind: string; credential: string },
  context: z.core.$RefinementCtx
): void {
  if (login.kind !== 'bedrock') return;
  try {
    parseBedrockLogin(login.credential);
  } catch (error) {
    context.addIssue({
      code: 'custom',
      path: ['credential'],
      message: error instanceof Error ? error.message : String(error),
    });
  }
}

function aad(controllerId: string, provider: string): Buffer {
  return Buffer.from(`switch-provider-login-v1\n${controllerId}\n${provider}`);
}

function derive(
  shared: Buffer,
  ephemeralPublic: Buffer,
  controllerPublic: Buffer,
  info: Buffer
): Buffer {
  return Buffer.from(
    hkdfSync('sha256', shared, Buffer.concat([ephemeralPublic, controllerPublic]), info, 32)
  );
}

function rawKey(value: string, what: string): Buffer {
  const raw = Buffer.from(value, 'base64');
  if (raw.length !== 32 || raw.toString('base64') !== value)
    throw new Error(`The ${what} is not 32 bytes of base64.`);
  return raw;
}

function rawPublic(key: KeyObject): Buffer {
  return Buffer.from(key.export({ format: 'jwk' }).x!, 'base64url');
}

function importPublic(value: string): KeyObject {
  return createPublicKey({
    key: { kty: 'OKP', crv: 'X25519', x: rawKey(value, 'public key').toString('base64url') },
    format: 'jwk',
  });
}

function importPrivate(keys: SealingKeyPair): KeyObject {
  return createPrivateKey({
    key: {
      kty: 'OKP',
      crv: 'X25519',
      d: rawKey(keys.privateKey, 'private key').toString('base64url'),
      x: rawKey(keys.publicKey, 'public key').toString('base64url'),
    },
    format: 'jwk',
  });
}
