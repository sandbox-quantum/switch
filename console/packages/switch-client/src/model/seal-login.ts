/**
 * Seals a provider login to a machine's own key in the browser, as Console
 * does in its main process (`@switch-console/agent-providers`'
 * `sealProviderLogin`), so Switch stores and relays only ciphertext and only
 * that machine's controller can open it:
 *
 * - an ephemeral X25519 keypair, and its shared secret with the machine's key;
 * - `HKDF-SHA256(shared, salt = ephemeral public || machine public,
 *   info = "switch provider login v1")`, a 32-byte key;
 * - `AES-256-GCM` with a random 12-byte nonce, the tag after the ciphertext,
 *   and `aad = "switch-provider-login-v1\n<controller id>\n<provider>"`, so a
 *   login opens only for the controller and provider it was sealed for.
 *
 * Uses Web Crypto only, which every current browser has, X25519 included.
 */

export const SEALED_LOGIN_ALG = 'X25519-HKDF-SHA256-A256GCM';

export type SealedLogin = {
  alg: typeof SEALED_LOGIN_ALG;
  key_id: string;
  ephemeral_key: string;
  nonce: string;
  ciphertext: string;
};

/**
 * What a login is, as the machine's provider takes it; a `vertex` credential
 * is `vertexLoginCredential`'s JSON, a `model-key` one `modelKeyLoginCredential`'s, a
 * `bedrock` one `bedrockLoginCredential`'s, and an `auth-json` one the provider's own
 * sign-in file (Codex's `auth.json`), checked by `signInFileCredential`.
 */
export type ProviderLogin = {
  kind: 'api-key' | 'setup-token' | 'auth-json' | 'vertex' | 'model-key' | 'bedrock';
  credential: string;
};

/** The most a sealed login's credential may hold, as the machine's controller takes it. */
const CREDENTIAL_LIMIT = 16384;

/** A provider's sign-in file as a login holds it: its JSON object, refused here rather than by the machine. */
export function signInFileCredential(text: string): string {
  const credential = text.trim();
  if (credential.length > CREDENTIAL_LIMIT)
    throw new Error('That file is too large to be a sign-in file.');
  let value: unknown;
  try {
    value = JSON.parse(credential);
  } catch {
    throw new Error('That file is not a sign-in file: it does not hold JSON.');
  }
  if (!value || typeof value !== 'object' || Array.isArray(value))
    throw new Error('That file is not a sign-in file: it does not hold a JSON object.');
  return credential;
}

const INFO = new TextEncoder().encode('switch provider login v1');

// Not `CryptoKey`: Node's types, which this module is also compiled under in a test, declare no such type.
type WebCryptoKey = Parameters<typeof crypto.subtle.deriveBits>[1];

function bytesOf(base64: string, what: string): Uint8Array<ArrayBuffer> {
  let raw: Uint8Array<ArrayBuffer>;
  try {
    raw = Uint8Array.from(atob(base64), (char) => char.charCodeAt(0));
  } catch {
    throw new Error(`The ${what} is not base64.`);
  }
  if (raw.length !== 32) throw new Error(`The ${what} is not 32 bytes.`);
  return raw;
}

function base64Of(bytes: Uint8Array): string {
  let binary = '';
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary);
}

/** The id a sealed login names its machine's key by: the first 16 hex digits of its SHA-256. */
export async function sealingKeyId(publicKey: string): Promise<string> {
  const digest = new Uint8Array(
    await crypto.subtle.digest('SHA-256', bytesOf(publicKey, 'machine key'))
  );
  return [...digest]
    .map((byte) => byte.toString(16).padStart(2, '0'))
    .join('')
    .slice(0, 16);
}

export async function sealProviderLogin(input: {
  /** The machine's X25519 public key, its raw 32 bytes in base64. */
  publicKey: string;
  controllerId: string;
  provider: string;
  login: ProviderLogin;
}): Promise<SealedLogin> {
  const credential = input.login.credential.trim();
  if (!credential) throw new Error('There is no key or token to give the machine.');
  if (input.login.kind === 'auth-json') signInFileCredential(credential);
  return sealEnvelope({
    publicKey: input.publicKey,
    info: INFO,
    aad: new TextEncoder().encode(
      `switch-provider-login-v1\n${input.controllerId}\n${input.provider}`
    ),
    plaintext: new TextEncoder().encode(JSON.stringify({ kind: input.login.kind, credential })),
  });
}

/**
 * Seals `plaintext` to `publicKey` under the envelope above, with the HKDF
 * `info` and the GCM `aad` the kind of payload names, as `sealEnvelope` in
 * `@switch-console/agent-providers`' `sealed-login.ts` does.
 */
export async function sealEnvelope(input: {
  publicKey: string;
  info: Uint8Array<ArrayBuffer>;
  aad: Uint8Array<ArrayBuffer>;
  plaintext: Uint8Array<ArrayBuffer>;
}): Promise<SealedLogin> {
  const subtle = crypto.subtle;
  const machinePublic = bytesOf(input.publicKey, 'machine key');
  const machine = await subtle.importKey('raw', machinePublic, { name: 'X25519' }, false, []);
  const ephemeral = (await subtle.generateKey('X25519', true, ['deriveBits'])) as {
    publicKey: WebCryptoKey;
    privateKey: WebCryptoKey;
  };
  const ephemeralPublic = new Uint8Array(await subtle.exportKey('raw', ephemeral.publicKey));
  const shared = await subtle.deriveBits(
    { name: 'X25519', public: machine },
    ephemeral.privateKey,
    256
  );
  const salt = new Uint8Array(64);
  salt.set(ephemeralPublic, 0);
  salt.set(machinePublic, 32);
  const hkdf = await subtle.importKey('raw', shared, 'HKDF', false, ['deriveKey']);
  const key = await subtle.deriveKey(
    { name: 'HKDF', hash: 'SHA-256', salt, info: input.info },
    hkdf,
    { name: 'AES-GCM', length: 256 },
    false,
    ['encrypt']
  );
  const nonce = crypto.getRandomValues(new Uint8Array(12));
  const ciphertext = new Uint8Array(
    await subtle.encrypt(
      { name: 'AES-GCM', iv: nonce, additionalData: input.aad, tagLength: 128 },
      key,
      input.plaintext
    )
  );
  return {
    alg: SEALED_LOGIN_ALG,
    key_id: await sealingKeyId(input.publicKey),
    ephemeral_key: base64Of(ephemeralPublic),
    nonce: base64Of(nonce),
    ciphertext: base64Of(ciphertext),
  };
}
