import {
  defaultModel,
  type ModelKeyLogin,
  type ModelProvider,
  modelProviderLabel,
  PROVIDER_RUNTIMES,
} from '@switch-console/agent-providers';
import { boxModelProvidersFor, MODEL_LOGIN_PREFIX } from '../model-logins';
import type { BoxModelLogin, GivenLogin, LoginProblem } from '../sealed-logins';
import { isBedrockRegion, isVertexRegion } from './cloud-regions';

/**
 * Box model logins: one model provider's login (an Anthropic key, a Bedrock
 * API key, a Vertex AI service account…) given once to a Switch Cloud box,
 * for every provider on it that can use that model provider. Switch keeps
 * each as a sealed login under the id `model:<model provider>` (switch-core's
 * `providers/box_model_logins.py`), offered only where the server's
 * `additional_agent_providers` flag is on and the box reports
 * `MODEL_LOGINS_FEATURE`.
 *
 * A provider signs in with one only when it has no login of its own
 * (`ProviderStatuses`): the agent's own choice first (`modelLogin` in its
 * definition's advanced configuration), then the first of the provider's
 * model providers (`boxModelProvidersFor`) the box has a login for. The login
 * is then that provider's own kind of login (`givenLoginFromBoxModelLogin`),
 * which the provider gateway fronts as it fronts one given to the provider:
 * the agents hold only the gateway's token.
 */

/** What the box's status says it takes: box model logins. */
export const MODEL_LOGINS_FEATURE = 'provider.model_logins';

/**
 * Why the box can't use `key` as a box model login, or null where it can: an
 * endpoint of the person's own, which the gateway never calls (`modelKeyPlan`),
 * or a region it has no host for (`upstreamFor`: Bedrock's `BEDROCK_REGIONS`,
 * Vertex AI's `VERTEX_REGIONS`).
 */
export function boxModelLoginRefusal(key: ModelKeyLogin): string | null {
  const label = modelProviderLabel(key.provider);
  if (key.baseUrl !== undefined)
    return `A box model login can't name an endpoint of its own: the box calls ${label} itself.`;
  if (
    (key.provider === 'amazon-bedrock' && !isBedrockRegion(key.region ?? '')) ||
    (key.provider === 'vertex' && !isVertexRegion(key.region ?? ''))
  )
    return `The box can't call ${label} in ${key.region ?? 'no region'}.`;
  return null;
}

/**
 * `model` as `provider` signs in with it: a model provider key for a CLI
 * that takes one, with the model provider's usual model where the CLI must
 * name one and the login names none (Goose); Claude Code's API key, Vertex AI
 * or Bedrock login; Antigravity's Vertex AI login. Its revision names the box
 * login's, so a new one is a new login for the provider. Null for a model
 * provider the provider can't use.
 */
export function givenLoginFromBoxModelLogin(
  provider: string,
  model: BoxModelLogin
): GivenLogin | null {
  if (!boxModelProvidersFor(provider).includes(model.modelProvider)) return null;
  const base = {
    status: 'connected' as const,
    provider,
    revision: `${model.id}#${model.revision}`,
    boxModelLogin: model.modelProvider,
    ...(model.owner ? { owner: model.owner } : {}),
  };
  const { key } = model;
  const vertex = (project: string, region: string, credentials: unknown) =>
    ({
      ...base,
      kind: 'vertex',
      credential: JSON.stringify({ v: 1, project, region, credentials }),
    }) as GivenLogin;
  // Antigravity takes no model key: Vertex AI is its own Vertex AI login.
  if (provider === 'antigravity')
    return key.provider === 'vertex' ? vertex(key.project, key.region, key.serviceAccount) : null;
  if (provider !== 'claude') {
    const runtime = PROVIDER_RUNTIMES.find((each) => each.id === provider);
    const needsModel = runtime?.modelKey?.model === 'required' && !key.model;
    const credential = needsModel
      ? JSON.stringify({ ...key, model: defaultModel(key.provider, key.region) })
      : model.credential;
    return { ...base, kind: 'model-key', credential } as GivenLogin;
  }
  switch (key.provider) {
    case 'anthropic':
      return { ...base, kind: 'api-key', credential: key.key } as GivenLogin;
    case 'vertex':
      return vertex(key.project, key.region, key.serviceAccount);
    case 'amazon-bedrock':
      return {
        ...base,
        kind: 'bedrock',
        credential: JSON.stringify({
          v: 1,
          key: key.key,
          region: key.region,
          ...(key.model ? { model: key.model } : {}),
        }),
      } as GivenLogin;
    default:
      return null;
  }
}

/** How long a box model login fetched from Switch stands before it is fetched again. */
export const BOX_MODEL_LOGIN_TTL_MS = 60_000;

type Fetched = { at: number; result: { login: BoxModelLogin } | { problem: LoginProblem } };

/**
 * The box's model logins as Switch has them, each fetched at most every
 * `BOX_MODEL_LOGIN_TTL_MS` unless forgotten (a login given, replaced or
 * removed: `forget`), and resolved for a provider. Offered only while
 * `enabled` says so (the server's flag); a box of another server finds none.
 */
export class BoxModelLogins {
  private readonly fetched = new Map<ModelProvider, Fetched>();

  constructor(
    private readonly deps: {
      fetch: (id: string) => Promise<{ login: BoxModelLogin } | { problem: LoginProblem }>;
      enabled: () => boolean;
      now: () => number;
      ttlMs?: number;
    }
  ) {}

  /** Whether box model logins are offered now. */
  enabled(): boolean {
    return this.deps.enabled();
  }

  /** Why the box can't use `key` as a box model login, or null where it can (`boxModelLoginRefusal`). */
  refusal(key: ModelKeyLogin): string | null {
    return boxModelLoginRefusal(key);
  }

  /** The login for `modelProvider` changed or went: it is fetched again when next needed. */
  forget(modelProvider: ModelProvider): void {
    this.fetched.delete(modelProvider);
  }

  /** The box's login for `modelProvider`, or why there is none. A failure to reach Switch throws. */
  async get(
    modelProvider: ModelProvider
  ): Promise<{ login: BoxModelLogin } | { problem: LoginProblem }> {
    const held = this.fetched.get(modelProvider);
    const ttl = this.deps.ttlMs ?? BOX_MODEL_LOGIN_TTL_MS;
    if (held && this.deps.now() - held.at < ttl) return held.result;
    const result = await this.deps.fetch(`${MODEL_LOGIN_PREFIX}${modelProvider}`);
    this.fetched.set(modelProvider, { at: this.deps.now(), result });
    return result;
  }

  /**
   * The box model login `provider` signs in with when it has none of its own:
   * `choice` where the box has that one and the provider can use it, else
   * the first of its model providers the box has a login for. Null when none
   * fits, or box model logins aren't offered. One that can't be opened is
   * said, and the next is tried; so is one `refused` names (its check refused
   * it), which comes back only when nothing else fits. A failure to reach
   * Switch throws.
   */
  async resolve(
    provider: string,
    choice?: string,
    refused?: (login: GivenLogin) => boolean
  ): Promise<{ login: GivenLogin; problems: LoginProblem[] } | null> {
    if (!this.enabled()) return null;
    const candidates = boxModelProvidersFor(provider);
    const ordered = [
      ...candidates.filter((each) => each === choice),
      ...candidates.filter((each) => each !== choice),
    ];
    const problems: LoginProblem[] = [];
    let refusedOne: GivenLogin | null = null;
    for (const modelProvider of ordered) {
      const got = await this.get(modelProvider);
      if ('problem' in got) {
        if (got.problem.code !== 'provider_login_missing') problems.push(got.problem);
        continue;
      }
      const login = givenLoginFromBoxModelLogin(provider, got.login);
      if (login && refused?.(login)) refusedOne ??= login;
      else if (login) return { login, problems };
    }
    return refusedOne ? { login: refusedOne, problems } : null;
  }
}
