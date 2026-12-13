import { z } from 'zod';
import { EXECUTION_INHERIT_ENV } from './host/agent-env';
import { openEnvelope, type SealedLogin, type SealingKeyPair, sealEnvelope } from './sealed-login';

/**
 * A person's own secret sealed to one machine's key, under the same envelope
 * as a provider login (`sealed-login.ts`) with an HKDF info of its own, so a
 * login never opens as a secret nor a secret as a login. The AAD binds every
 * field of the grant's scope, so Core, which relays the scope in the clear,
 * cannot change the agent, delivery or expiry a value opens for.
 *
 * The AAD is `switch-agent-secret-v1` and then each scope field in
 * `AAD_FIELDS` order, joined by `\n`, an absent field as an empty string. No
 * field may hold a line break, so the join is unambiguous and Core can
 * rebuild it byte for byte.
 */
const INFO = Buffer.from('switch agent secret v1');
const AAD_LABEL = 'switch-agent-secret-v1';
const AAD_FIELDS = [
  'controllerId',
  'agentId',
  'secretId',
  'name',
  'delivery',
  'expiresAt',
] as const;

/** How long a machine that cannot reach Core goes on using a secret after its last confirmed check. */
export const SECRET_OFFLINE_GRACE_MS = 60 * 60 * 1000;
/** The most UTF-8 bytes a secret's value may hold. */
export const MAX_SECRET_VALUE_BYTES = 16384;
/**
 * The most bytes a sealed secret's ciphertext can hold: the value as JSON,
 * where escaping writes a control character in 6 bytes, inside
 * `{"value":""}`, then the 16-byte tag. Must match `MAX_SECRET_CIPHERTEXT_BYTES`
 * in core/switch_core/agent_secrets/schemas.py.
 */
export const MAX_SECRET_CIPHERTEXT_BYTES = MAX_SECRET_VALUE_BYTES * 6 + 12 + 16;

export type SecretDelivery = 'env' | 'file';

export type SecretScope = {
  controllerId: string;
  agentId: string;
  secretId: string;
  /** The variable or file name the secret is delivered as. */
  name: string;
  delivery: SecretDelivery;
  /** When the stored secret expires, ISO-8601, or null when it does not. */
  expiresAt: string | null;
};

const ID = /^[A-Za-z0-9][A-Za-z0-9._:@-]{0,199}$/;
const NAME = /^[A-Za-z_][A-Za-z0-9_]*$/;
const ISO_8601 = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$/;
const RESERVED_PREFIXES = ['SWITCH_', 'SWITCHDASH_', 'ELECTRON_', 'LD_', 'DYLD_'];
const CODE_LOADING_NAMES = [
  'NODE_OPTIONS',
  'NODE_PATH',
  'PYTHONPATH',
  'PYTHONSTARTUP',
  'PYTHONHOME',
  'BASH_ENV',
  'ENV',
  'PERL5OPT',
  'PERL5LIB',
  'RUBYOPT',
];
const RESERVED_NAMES = new Set(
  [...EXECUTION_INHERIT_ENV, ...CODE_LOADING_NAMES].map((name) => name.toUpperCase())
);

const plaintextSchema = z.strictObject({
  value: z
    .string()
    .min(1)
    .refine((value) => Buffer.byteLength(value, 'utf8') <= MAX_SECRET_VALUE_BYTES),
});

/**
 * Why `name` cannot carry a secret, or null when it can. Matched without
 * regard to case, as Windows reads its environment.
 */
export function secretNameProblem(name: string): string | null {
  if (name.length > 128) return 'is longer than 128 characters';
  if (!NAME.test(name))
    return 'is not a variable name (letters, digits and _, not starting with a digit)';
  const upper = name.toUpperCase();
  if (RESERVED_PREFIXES.some((prefix) => upper.startsWith(prefix)) || RESERVED_NAMES.has(upper))
    return 'is reserved for Switch, the coding tool or the programs it runs';
  return null;
}

/** Throws, saying what is wrong, unless `scope` is one a secret can be sealed or opened for. */
export function validateSecretScope(scope: SecretScope): void {
  for (const field of AAD_FIELDS) {
    const value = scope[field];
    if (typeof value === 'string' && /[\r\n]/.test(value))
      throw new Error(`The secret's ${field} holds a line break.`);
  }
  for (const field of ['controllerId', 'agentId', 'secretId'] as const)
    if (typeof scope[field] !== 'string' || !ID.test(scope[field]))
      throw new Error(`The secret's ${field} is not an id.`);
  const nameProblem = secretNameProblem(scope.name);
  if (nameProblem) throw new Error(`The secret's name '${scope.name}' ${nameProblem}.`);
  if (
    scope.expiresAt !== null &&
    !(ISO_8601.test(scope.expiresAt) && !isNaN(Date.parse(scope.expiresAt)))
  )
    throw new Error(`The secret's expiry '${scope.expiresAt}' is not an ISO-8601 time.`);
  if (scope.delivery !== 'env' && scope.delivery !== 'file')
    throw new Error(`The secret's delivery '${String(scope.delivery)}' is not env or file.`);
}

export function sealAgentSecret(input: {
  publicKey: string;
  scope: SecretScope;
  value: string;
}): SealedLogin {
  validateSecretScope(input.scope);
  const plaintext = plaintextSchema.safeParse({ value: input.value });
  if (!plaintext.success)
    throw new Error(`A secret's value must be 1 to ${MAX_SECRET_VALUE_BYTES} bytes of UTF-8.`);
  return sealEnvelope({
    publicKey: input.publicKey,
    info: INFO,
    aad: secretAad(input.scope),
    plaintext: Buffer.from(JSON.stringify(plaintext.data)),
  });
}

/**
 * Opens a secret sealed to `keys` for `scope`. `expected` is the controller
 * and agent this machine's own session runs as, never what Core says: a scope
 * for another is refused before anything is decrypted. Any field of `scope`
 * changed since sealing fails authentication.
 */
export function openAgentSecret(input: {
  keys: SealingKeyPair;
  expected: { controllerId: string; agentId: string };
  scope: SecretScope;
  sealed: SealedLogin;
  now: Date;
}): string {
  const { scope } = input;
  if (scope.controllerId !== input.expected.controllerId)
    throw new Error(
      `The secret was granted to another machine (${scope.controllerId}), not this one (${input.expected.controllerId}).`
    );
  if (scope.agentId !== input.expected.agentId)
    throw new Error(
      `The secret was granted to another agent (${scope.agentId}), not this one (${input.expected.agentId}).`
    );
  validateSecretScope(scope);
  if (scope.expiresAt !== null && Date.parse(scope.expiresAt) <= input.now.getTime())
    throw new Error(`The secret ${scope.name} expired at ${scope.expiresAt}.`);
  const plaintext = openEnvelope({
    keys: input.keys,
    sealed: input.sealed,
    info: INFO,
    aad: secretAad(scope),
    refusals: {
      otherKey: `The secret ${scope.name} was sealed to another key than this machine’s; its owner must give it again.`,
      empty: `The sealed secret ${scope.name} holds no ciphertext.`,
      unopened: `The sealed secret ${scope.name} does not open for this scope with this machine’s key; it was tampered with or sealed for another.`,
    },
  });
  let parsed: unknown;
  try {
    parsed = JSON.parse(plaintext.toString('utf8'));
  } catch {
    throw new Error(`The sealed secret ${scope.name} opened but holds no JSON.`);
  }
  const body = plaintextSchema.safeParse(parsed);
  if (!body.success)
    throw new Error(`The sealed secret ${scope.name} opened but holds no value Switch accepts.`);
  return body.data.value;
}

/**
 * A moment on two clocks: the wall clock, which Switch's times are in, and a
 * monotonic one (milliseconds, `performance.now()`), which setting the
 * machine's clock does not move.
 */
export type SecretInstant = { wall: Date; mono: number };

export function secretInstantNow(): SecretInstant {
  return { wall: new Date(), mono: performance.now() };
}

/** A secret delivered in one session's running host. */
export type SecretLease = {
  /** When this host of the session was delivered it. */
  heldSince: SecretInstant;
  /** When Core last confirmed its grant, on the monotonic clock. */
  lastConfirmedMono: number;
};

/** The lease after a grant check at `at`: only one Core confirmed moves the last confirmation. */
export function recordSecretCheck(
  lease: SecretLease,
  check: { confirmed: boolean; at: SecretInstant }
): SecretLease {
  if (!check.confirmed || check.at.mono <= lease.lastConfirmedMono) return lease;
  return { ...lease, lastConfirmedMono: check.at.mono };
}

/**
 * Which bound ends a leased secret at `now`, or null while none has. The
 * hour without Core is measured on the monotonic clock, as is what was left
 * until the stored expiry when this host was delivered it, so turning the
 * wall clock back extends neither; the expiry is a wall-clock time and is
 * checked as such too, so the first bound reached ends it.
 */
export function secretLeaseEnded(
  lease: SecretLease,
  scope: SecretScope,
  now: SecretInstant
): 'offline' | 'expired' | null {
  if (now.mono - lease.lastConfirmedMono >= SECRET_OFFLINE_GRACE_MS) return 'offline';
  if (scope.expiresAt === null) return null;
  // Reached by the wall clock, or by counting down monotonically what was left of it when this host was delivered it.
  const expiry = Date.parse(scope.expiresAt);
  if (
    now.wall.getTime() >= expiry ||
    now.mono - lease.heldSince.mono >= expiry - lease.heldSince.wall.getTime()
  )
    return 'expired';
  return null;
}

function secretAad(scope: SecretScope): Buffer {
  return Buffer.from(
    [AAD_LABEL, ...AAD_FIELDS.map((field) => (scope[field] ?? '').toString())].join('\n')
  );
}
