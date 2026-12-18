import {
  MODEL_PROVIDERS,
  type ModelProvider,
  modelProviderLabel,
  PROVIDER_RUNTIMES,
  parseModelKeyLogin,
} from '@switch-console/agent-providers';
import type { GivenLogin } from './sealed-logins';

/**
 * What every controller knows of box model logins (`model:<model provider>`)
 * and given logins' checks, without loading box code: the box's own handling
 * is in `box/box-model-logins.ts` and `box/login-check.ts`.
 */

/** The prefix of a box model login's id, as Switch keeps it. */
export const MODEL_LOGIN_PREFIX = 'model:';

/** The advanced configuration field an agent picks its box model login with: a model provider's id. */
export const MODEL_LOGIN_FIELD = 'modelLogin';

/** Whether `id` names a box model login rather than a provider. */
export function isModelLoginId(id: unknown): id is string {
  return typeof id === 'string' && id.startsWith(MODEL_LOGIN_PREFIX);
}

/** The model provider a box model login's id names, or null for one the box takes no login for. */
export function modelProviderOf(id: string): ModelProvider | null {
  if (!isModelLoginId(id)) return null;
  const named = id.slice(MODEL_LOGIN_PREFIX.length);
  return (MODEL_PROVIDERS as readonly string[]).includes(named) ? (named as ModelProvider) : null;
}

/**
 * The model providers whose box login `provider` can sign in with, in the
 * order it prefers them (`box.modelProviders`): those the gateway fronts its
 * model key for, and Claude Code's own (Anthropic as its API key, Vertex AI
 * and Bedrock as its own logins). Empty for a provider that takes none.
 */
export function boxModelProvidersFor(provider: string): readonly ModelProvider[] {
  return PROVIDER_RUNTIMES.find((runtime) => runtime.id === provider)?.box?.modelProviders ?? [];
}

/** Who checks a given login with its provider, as the forms name them; null for a login the box doesn't check. */
export function loginChecker(
  login: Pick<GivenLogin, 'provider' | 'kind' | 'credential'>
): string | null {
  if (login.provider === 'codex' && login.kind === 'api-key') return 'OpenAI';
  if ((login.provider === 'opencode' || login.provider === 'pi') && login.kind === 'api-key')
    return 'OpenCode Go';
  if (login.provider === 'antigravity' && login.kind === 'api-key')
    return modelProviderLabel('google');
  if (login.kind === 'vertex') return 'Google';
  if (login.provider === 'claude' && login.kind === 'bedrock') return 'Amazon Bedrock';
  if (login.kind !== 'model-key') return null;
  try {
    return modelProviderLabel(parseModelKeyLogin(login.credential).provider);
  } catch {
    return null;
  }
}
