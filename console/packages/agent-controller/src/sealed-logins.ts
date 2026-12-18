import {
  generateSealingKeyPair,
  type HostedCredential,
  hostedCredentialSchema,
  type ModelKeyLogin,
  type ModelProvider,
  openProviderLogin,
  parseModelKeyLogin,
  type SealingKeyPair,
} from '@switch-console/agent-providers';
import { z } from 'zod';
import { ControllerApiError, type ControllerClient } from './api';
import { errorMessage, type Logger } from './log';
import type { Provider } from './schemas';
import { SEALING_KEY, type SecretStore } from './secrets';

/**
 * A login Switch gave this machine for a provider, opened. `owner` is the
 * user who gave it, from servers that say so.
 */
export type GivenLogin = Extract<HostedCredential, { status: 'connected' }> & {
  owner?: string;
  /**
   * Set on a provider's login that is the box's model login for this model
   * provider (`box-model-logins.ts`): the provider has none of its own.
   */
  boxModelLogin?: ModelProvider;
};

/**
 * A box model login (`model:<model provider>`), opened: one model provider's
 * login, given once to a Switch Cloud box for every provider on it that can
 * use it. `credential` is a `model-key` login's JSON, `key` that parsed.
 */
export type BoxModelLogin = {
  id: string;
  modelProvider: ModelProvider;
  credential: string;
  key: ModelKeyLogin;
  revision: string;
  owner?: string;
};

const keyPairSchema = z.strictObject({ publicKey: z.string(), privateKey: z.string() });

/**
 * This machine's sealing keypair, from the secret store, made and kept there
 * when it has none. A store that does not outlive the process (a credential
 * handed over by a parent) has one only where the parent handed it over too,
 * as it keeps it across starts (Switch Console, `--sealing-key-stdin`); null
 * where it did not: a key made there would be lost at the next start, while
 * Switch went on sealing to it.
 */
export async function sealingKeys(secrets: SecretStore): Promise<SealingKeyPair | null> {
  const saved = await secrets.get(SEALING_KEY);
  if (saved !== null) return keyPairSchema.parse(JSON.parse(saved));
  if (!secrets.persistent) return null;
  const keys = generateSealingKeyPair();
  await secrets.set(SEALING_KEY, JSON.stringify(keys));
  return keys;
}

/**
 * The public half of this machine's sealing keypair as the store keeps it, or
 * null when it keeps none. Only reads: unlike {@link sealingKeys}, it never
 * makes one.
 */
export async function savedSealingPublicKey(secrets: SecretStore): Promise<string | null> {
  const saved = await secrets.get(SEALING_KEY);
  return saved === null ? null : keyPairSchema.parse(JSON.parse(saved)).publicKey;
}

/**
 * Registers the key with Switch, which keeps the first one it is given. Says
 * so and answers false when Switch holds another, or cannot take one: then no
 * login given to this machine could be opened here.
 */
export async function registerSealingKey(
  client: Pick<ControllerClient, 'registerPublicKey'>,
  keys: SealingKeyPair,
  log: Logger
): Promise<boolean> {
  try {
    await client.registerPublicKey(keys.publicKey);
    return true;
  } catch (error) {
    if (error instanceof ControllerApiError && error.status === 409) {
      log.error(
        'Switch holds another key for this machine, so provider logins given to it cannot be opened here. Enroll the machine again to give it this one.',
        { error: error.message }
      );
      return false;
    }
    if (error instanceof ControllerApiError && error.status === 422) {
      log.warn(
        'This Switch server does not take a key for sealed provider logins; only logins on this machine are used.',
        { error: error.message }
      );
      return false;
    }
    log.warn(
      'Could not register the key for sealed provider logins; trying again at the next start',
      {
        error: errorMessage(error),
      }
    );
    return true;
  }
}

/** Why a login given to this machine is not used. */
export type LoginProblem = { code: 'provider_login_missing' | 'internal'; message: string };

/**
 * The provider logins Switch gave this machine, sealed to its key: fetched,
 * opened with the private key, and kept in memory only. Nothing of them is
 * written to disk here; the agent that uses one gets it with its credentials.
 */
export class SealedLogins {
  /** The login last opened for each provider, until Switch has none for it. */
  private readonly opened = new Map<string, GivenLogin>();

  constructor(
    private readonly deps: {
      client: Pick<ControllerClient, 'sealedLogin'>;
      keys: SealingKeyPair;
      controllerId: string;
    }
  ) {}

  /**
   * The provider's login as Switch has it now: the login, or why there is
   * none to use. A failure to reach Switch throws.
   */
  async fetch(provider: Provider): Promise<{ login: GivenLogin } | { problem: LoginProblem }> {
    const answer = await this.deps.client.sealedLogin(provider);
    if (answer === null) {
      this.opened.delete(provider);
      return {
        problem: {
          code: 'provider_login_missing',
          message: `No ${provider} login has been given to this machine.`,
        },
      };
    }
    const opened = this.open(
      provider,
      answer.sealed,
      String(answer.revision),
      answer.sealed_by ?? null
    );
    if ('login' in opened) this.opened.set(provider, opened.login);
    else this.opened.delete(provider);
    return opened;
  }

  /**
   * The provider's login as this machine last fetched it, or null when the
   * last fetch found none (or there was none yet). Nothing is asked of Switch.
   */
  latest(provider: Provider): GivenLogin | null {
    return this.opened.get(provider) ?? null;
  }

  /**
   * The box model login `id` names (`model:anthropic`) as Switch has it now,
   * or why there is none to use. A failure to reach Switch throws.
   */
  async fetchModelLogin(id: string): Promise<{ login: BoxModelLogin } | { problem: LoginProblem }> {
    const answer = await this.deps.client.sealedLogin(id);
    if (answer === null)
      return {
        problem: {
          code: 'provider_login_missing',
          message: `No ${id} login has been given to this box.`,
        },
      };
    return this.openModelLogin(
      id,
      answer.sealed,
      String(answer.revision),
      answer.sealed_by ?? null
    );
  }

  /**
   * A box model login opened here: sealed for `id` (the AAD names it), a
   * `model-key` login, and for the model provider `id` names.
   */
  openModelLogin(
    id: string,
    sealed: unknown,
    revision: string,
    owner: string | null
  ): { login: BoxModelLogin } | { problem: LoginProblem } {
    try {
      const opened = openProviderLogin({
        keys: this.deps.keys,
        controllerId: this.deps.controllerId,
        provider: id,
        sealed: sealed as Parameters<typeof openProviderLogin>[0]['sealed'],
      });
      if (opened.kind !== 'model-key')
        throw new Error(`The ${id} login is a ${opened.kind} login, not a model provider's key.`);
      const key = parseModelKeyLogin(opened.credential);
      if (`model:${key.provider}` !== id)
        throw new Error(`The ${id} login is for another model provider.`);
      return {
        login: {
          id,
          modelProvider: key.provider,
          credential: opened.credential,
          key,
          revision,
          ...(owner ? { owner } : {}),
        },
      };
    } catch (error) {
      return { problem: { code: 'internal', message: errorMessage(error) } };
    }
  }

  /**
   * A sealed login opened here, as `fetch` opens the one Switch keeps: also
   * for one sent only to be checked, which is never kept (`revision` says so).
   * `owner` is who gave it, where Switch says so.
   */
  open(
    provider: Provider,
    sealed: unknown,
    revision: string,
    owner: string | null
  ): { login: GivenLogin } | { problem: LoginProblem } {
    try {
      const opened = openProviderLogin({
        keys: this.deps.keys,
        controllerId: this.deps.controllerId,
        provider,
        sealed: sealed as Parameters<typeof openProviderLogin>[0]['sealed'],
      });
      const login = hostedCredentialSchema.safeParse({
        status: 'connected',
        provider,
        revision,
        kind: opened.kind,
        credential: opened.credential,
      });
      if (!login.success || login.data.status !== 'connected')
        throw new Error(
          `The ${provider} login given to this machine cannot be used: ${login.error?.issues[0]?.message ?? 'it is not a connected login'}`
        );
      return {
        login: { ...login.data, ...(owner ? { owner } : {}) },
      };
    } catch (error) {
      return { problem: { code: 'internal', message: errorMessage(error) } };
    }
  }
}
