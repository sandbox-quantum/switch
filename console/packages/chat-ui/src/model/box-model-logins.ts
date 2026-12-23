import {
  isModelProvider,
  MODEL_PROVIDERS,
  type ModelKeySupport,
  type ModelProvider,
  modelProviderLabel,
} from './model-key-login';
import { fixedVertexRegion, type ProviderSupport } from './provider-catalogue';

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
 * What the box model login form adds to its hint for the providers on a box
 * (`supports`): that one using a Vertex AI login only in one region
 * (`fixedVertexRegion`) won't use the box's in another. Null where none does.
 */
export function boxModelLoginNote(supports: readonly ProviderSupport[]): string | null {
  for (const support of supports) {
    if (!support.cloud?.modelProviders.includes('vertex')) continue;
    const fixed = fixedVertexRegion(support.id, true);
    if (fixed) return `${fixed.why} It doesn't use a Vertex AI login in any other region.`;
  }
  return null;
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
 * The box model login a provider moves to once its own login is taken off
 * the box: the first that fits it with no login of its own, as the box picks
 * one. Null where none fits, so its agents stop until it is given a login.
 */
export function boxLoginTakeover(
  support: ProviderSupport,
  logins: readonly BoxModelLogin[]
): ModelProvider | null {
  return boxLoginInUse(fittingBoxLogins(support, logins, false));
}

/**
 * What a box last reported of a provider, as far as box model logins go:
 * whether it is signed in, and the model provider whose box model login it
 * runs on (the controller's `box_model_login`), set where that is its login,
 * working or not.
 */
export type BoxLoginReport = {
  /** Installed and signed in. */
  signedIn: boolean;
  /** Whether its CLI is installed on the box; absent where that isn't said. */
  installed?: boolean;
  /** The model provider whose box model login it runs on; absent or null where it runs on none. */
  boxModelLogin?: string | null;
};

/**
 * The box model login the box reported a provider runs on: the model
 * provider it named; null where it reported the provider signed in some
 * other way; undefined where it has not said yet (no report, or not signed
 * in and naming none, as right after a login is given).
 */
export function reportedBoxLogin(
  report: BoxLoginReport | null | undefined
): ModelProvider | null | undefined {
  if (!report) return undefined;
  if (report.boxModelLogin && isModelProvider(report.boxModelLogin)) return report.boxModelLogin;
  return report.signedIn ? null : undefined;
}

/**
 * The box model login a provider uses: the one its agent names (`chosen`)
 * where it fits; else the one its box reported it runs on (`report`), which
 * passes over one the box refused; else, until the box has said, the first
 * that fits. Null where none does.
 */
export function boxLoginInUse(
  fitting: readonly ModelProvider[],
  chosen: ModelProvider | null = null,
  report?: BoxLoginReport | null
): ModelProvider | null {
  if (chosen !== null && fitting.includes(chosen)) return chosen;
  const reported = reportedBoxLogin(report);
  if (reported === null) return null;
  // One no longer listed (just removed) is a report out of date: the guess stands until the next.
  if (reported !== undefined && fitting.includes(reported)) return reported;
  return fitting[0] ?? null;
}

/** Whether the box reported `used`, the box model login a provider uses, as not working for it. */
export function boxLoginFailed(
  used: ModelProvider | null,
  report: BoxLoginReport | null | undefined
): boolean {
  return used !== null && report?.signedIn === false && reportedBoxLogin(report) === used;
}

/**
 * What a provider row or New agent card says of a provider signed in with a
 * box model login, or, where the box reported that login failing (`failed`),
 * that it didn't work, as the box says.
 */
export function boxLoginNote(provider: ModelProvider, failed = false): string {
  const label = modelProviderLabel(provider);
  return failed ? `The box's ${label} login didn't work` : `Uses the box's ${label} login`;
}

/**
 * What the AI providers table says of where the sign-in of a provider on a
 * box model login comes from: a label short enough for its column, with
 * `boxLoginNote`'s words as its hover title.
 */
export function boxLoginSource(provider: ModelProvider): { source: string; sourceDetail: string } {
  return {
    source: `Box's ${modelProviderLabel(provider)} login`,
    sourceDetail: boxLoginNote(provider),
  };
}

/**
 * What a New agent card says of the box model login a provider uses (`used`):
 * that it uses it, once the box reported the provider installed and signed
 * in, or that it didn't work, where the box reported that. Null otherwise,
 * as for a provider not installed there, which uses nothing.
 */
export function boxLoginCardNote(
  used: ModelProvider | null,
  report: BoxLoginReport | null | undefined
): string | null {
  if (!used) return null;
  if (boxLoginFailed(used, report)) return boxLoginNote(used, true);
  return report?.signedIn && report.installed !== false ? boxLoginNote(used) : null;
}

/**
 * What a model field says where Switch lists no models for it, as on the web,
 * which reads none from a machine: to enter one, and, where the provider uses
 * a box model login (`used`), that the box lists none for that login.
 */
export function unlistedModelsNote(machineName: string, used: ModelProvider | null): string {
  return used
    ? `Enter a model ID; ${machineName} doesn't list models for the box's ${modelProviderLabel(used)} login.`
    : `Enter a model alias or ID; Switch doesn't list ${machineName}'s models here, so it isn't checked.`;
}

/**
 * A provider a box model login could be used by: its id and name, its
 * support, whether it has its own login, and what the box last reported of
 * it (`report`; absent before it has).
 */
export type BoxLoginCandidate = {
  id: string;
  name: string;
  support: ProviderSupport;
  ownLogin: boolean;
  report?: BoxLoginReport | null;
};

/**
 * What removing the box model login for `removed` does: the providers it
 * signs out (installed there, they use it, as the box reported, and no other
 * box login fits them), and those that move to another box login (`to`). A provider moves
 * only to one after `removed` in its order: one before was passed over.
 */
export function boxLoginRemoval(
  removed: ModelProvider,
  candidates: readonly BoxLoginCandidate[],
  logins: readonly BoxModelLogin[]
): { signedOut: string[]; moved: { name: string; to: ModelProvider }[] } {
  const signedOut: string[] = [];
  const moved: { name: string; to: ModelProvider }[] = [];
  for (const candidate of candidates) {
    // Not installed on the box, it uses no login there to be signed out of.
    if (candidate.report?.installed === false) continue;
    const fitting = fittingBoxLogins(candidate.support, logins, candidate.ownLogin);
    if (boxLoginInUse(fitting, null, candidate.report) !== removed) continue;
    const next = fitting[fitting.indexOf(removed) + 1];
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
