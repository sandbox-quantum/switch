import {
  isModelProvider,
  MODEL_PROVIDERS,
  type ModelKeySupport,
  type ModelProvider,
  modelProviderLabel,
} from './model-key-login';
import type { ProviderSupport } from './provider-catalogue';

/**
 * Box model logins: a model provider's login given once to a Switch Cloud
 * box, for every provider there that can use that model provider and has
 * no login of its own. Switch keeps one as a sealed provider login under
 * the id `model:<model provider>` (`modelLoginId`), given, listed and
 * removed through the same provider-logins API as a provider's. A provider
 * uses the first of its Cloud model providers (`ProviderSupport.cloud
 * .modelProviders`) the box has a login for, unless its agent names another
 * (`MODEL_LOGIN_CONFIG_KEY`).
 */

const PREFIX = 'model:';

/** The managed agent definition's advanced config key naming the box model login it uses. */
export const MODEL_LOGIN_CONFIG_KEY = 'modelLogin';

/** The provider-logins id a box model login for `provider` is kept under. */
export function modelLoginId(provider: ModelProvider): string {
  return `${PREFIX}${provider}`;
}

/** The model provider a provider-logins id names a box model login for; null for a provider's own. */
export function modelProviderOfLogin(id: string): ModelProvider | null {
  if (!id.startsWith(PREFIX)) return null;
  const provider = id.slice(PREFIX.length);
  return isModelProvider(provider) ? provider : null;
}

/** A login Switch holds for a machine, as `GET …/provider-logins` lists it. */
export type ListedLogin = { provider: string; revision: number; updatedAt: string | null };

/** A box model login, as the box's Model logins section lists it. */
export type BoxModelLogin = {
  modelProvider: ModelProvider;
  revision: number;
  updatedAt: string | null;
};

/** The box model logins among a machine's listed logins, in `MODEL_PROVIDERS` order. */
export function boxModelLogins(listed: readonly ListedLogin[]): BoxModelLogin[] {
  return listed
    .flatMap((login): BoxModelLogin[] => {
      const modelProvider = modelProviderOfLogin(login.provider);
      return modelProvider
        ? [{ modelProvider, revision: login.revision, updatedAt: login.updatedAt }]
        : [];
    })
    .sort(
      (a, b) => MODEL_PROVIDERS.indexOf(a.modelProvider) - MODEL_PROVIDERS.indexOf(b.modelProvider)
    );
}

/** The providers among a machine's listed logins that hold one of their own, box model logins left out. */
export function ownLogins(listed: readonly ListedLogin[]): string[] {
  return listed
    .filter((login) => !login.provider.startsWith(PREFIX))
    .map((login) => login.provider);
}

/**
 * Whether a machine is offered box model logins: a Switch Cloud box whose
 * controller says it takes them (the server's `model_logins`), on a server
 * with `additional_agent_providers` on.
 */
export function boxModelLoginsOffered(machine: {
  flag: boolean;
  cloud: boolean;
  takesModelLogins: boolean | null | undefined;
}): boolean {
  return machine.flag && machine.cloud && machine.takesModelLogins === true;
}

/**
 * The model providers a box takes a model login for: every one some
 * provider on it can use there, in `MODEL_PROVIDERS` order.
 */
export function boxModelProviders(supports: readonly ProviderSupport[]): ModelProvider[] {
  const used = new Set(supports.flatMap((support) => support.cloud?.modelProviders ?? []));
  return MODEL_PROVIDERS.filter((provider) => used.has(provider));
}

/**
 * How the box model login form takes a login: any of `providers`, with the
 * model every provider using it starts on, and never an endpoint of the
 * person's own.
 */
export function boxModelLoginSupport(providers: readonly ModelProvider[]): ModelKeySupport {
  return { providers, model: 'required', baseUrl: false };
}

/**
 * The box model logins that fit a provider with `support`, in the order it
 * uses them: its Cloud model providers the box has a login for. Empty where
 * it has a login of its own (`ownLogin`), which comes first.
 */
export function fittingBoxLogins(
  support: ProviderSupport,
  logins: readonly BoxModelLogin[],
  ownLogin: boolean
): ModelProvider[] {
  if (ownLogin) return [];
  const given = new Set(logins.map((login) => login.modelProvider));
  return (support.cloud?.modelProviders ?? []).filter((provider) => given.has(provider));
}

/**
 * The box model login a provider uses: the one its agent names (`chosen`)
 * where it fits, else the first that fits; null where none does.
 */
export function boxLoginInUse(
  fitting: readonly ModelProvider[],
  chosen: ModelProvider | null = null
): ModelProvider | null {
  if (chosen !== null && fitting.includes(chosen)) return chosen;
  return fitting[0] ?? null;
}

/** What a provider row or New agent card says of a provider signed in with a box model login. */
export function boxLoginNote(provider: ModelProvider): string {
  return `Uses the box's ${modelProviderLabel(provider)} login`;
}

/** A provider a box model login could be used by: its id and name, its support, and whether it has its own login. */
export type BoxLoginCandidate = {
  id: string;
  name: string;
  support: ProviderSupport;
  ownLogin: boolean;
};

/**
 * What removing the box model login for `removed` does: the providers it
 * signs out (they use it and no other box login fits them), and those that
 * move to another box login (`to`).
 */
export function boxLoginRemoval(
  removed: ModelProvider,
  candidates: readonly BoxLoginCandidate[],
  logins: readonly BoxModelLogin[]
): { signedOut: string[]; moved: { name: string; to: ModelProvider }[] } {
  const signedOut: string[] = [];
  const moved: { name: string; to: ModelProvider }[] = [];
  for (const candidate of candidates) {
    const fitting = fittingBoxLogins(candidate.support, logins, candidate.ownLogin);
    if (boxLoginInUse(fitting) !== removed) continue;
    const next = fitting.find((provider) => provider !== removed);
    if (next) moved.push({ name: candidate.name, to: next });
    else signedOut.push(candidate.name);
  }
  return { signedOut, moved };
}

/** `names` as a sentence lists them: "A", "A and B", "A, B and C". */
export function listed(names: readonly string[]): string {
  if (names.length <= 1) return names[0] ?? '';
  return `${names.slice(0, -1).join(', ')} and ${names.at(-1)}`;
}

/** What the removal confirmation says removing the box model login for `removed` from `machineName` does. */
export function boxLoginRemovalDescription(
  removed: ModelProvider,
  machineName: string,
  removal: { signedOut: string[]; moved: { name: string; to: ModelProvider }[] }
): string {
  const label = modelProviderLabel(removed);
  const parts: string[] = [];
  if (removal.signedOut.length > 0)
    parts.push(
      `This signs out ${listed(removal.signedOut)} on ${machineName}: their agents stop working until you give a login again.`
    );
  for (const each of removal.moved)
    parts.push(`${each.name} moves to the box's ${modelProviderLabel(each.to)} login.`);
  if (parts.length === 0) parts.push(`No provider on ${machineName} uses it now.`);
  parts.push(`This doesn’t delete the key at ${label}; revoke it there if it may have leaked.`);
  return parts.join(' ');
}
