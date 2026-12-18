import { mkdir, readFile, rename, rm, writeFile } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import {
  boxLoginMode,
  gheEgressHosts,
  keepsSignInFiles,
  loginVariables,
  parseCopilotLogin,
  PROVIDER_RUNTIMES,
  providerLoginEnvironment,
} from '@switch-console/agent-providers';
import {
  KEPT_LOGIN_FILES,
  KEPT_LOGIN_SETTINGS,
  type KeptLoginProvider,
  settingsKey,
} from '@switch-console/plugins/browser-sign-in';
import type { GivenLogin } from '../sealed-logins';

/**
 * Cursor's and Antigravity's logins on a box. Their CLIs read a login only
 * from their own files in the home they run in, so the gateway can't front
 * them: a browser sign-in's login files are put in the agents' home, where
 * every agent on the box reads them. The agents' CLI then holds the real
 * login, so a prompt-injected agent could read it; that risk is accepted for
 * these two, as a box is one person's.
 *
 * The sign-in runs in the controller with a home of its own
 * (`keepLoginFiles`); the files are then written here into the agents' home:
 * the controller's own on an unsplit box, the launcher's (the agents
 * container's, on its data volume) on a split one. Either way on the box's
 * data volume, so they outlive a restart.
 */

function hasKeptLoginFiles(provider: string): provider is KeptLoginProvider {
  return Object.hasOwn(KEPT_LOGIN_FILES, provider);
}

/**
 * The providers whose browser sign-in a box keeps itself (a runtime's
 * `box.login` of `kept`, with `box.browserSignIn`). Each needs its login
 * files in `KEPT_LOGIN_FILES`, where its browser sign-in reads them, or this
 * build refuses to start.
 */
export const KEPT_LOGIN_PROVIDERS: readonly KeptLoginProvider[] = PROVIDER_RUNTIMES.filter(
  (runtime) => keepsSignInFiles(runtime.box)
).map(({ id }) => {
  if (!hasKeptLoginFiles(id))
    throw new Error(`A box keeps ${id}'s login, but KEPT_LOGIN_FILES names no files for it.`);
  return id;
});

export function isKeptLoginProvider(provider: string): provider is KeptLoginProvider {
  return (KEPT_LOGIN_PROVIDERS as readonly string[]).includes(provider);
}

/**
 * Writes `content` to `target` whole: a fresh 0600 file beside it, in folders
 * made 0700, renamed over it.
 */
async function replaceWhole(target: string, content: string): Promise<void> {
  await mkdir(dirname(target), { recursive: true, mode: 0o700 });
  const next = `${target}.switch-new`;
  await rm(next, { force: true });
  // `wx`: never through a file or link already at the new copy's path.
  await writeFile(next, content, { mode: 0o600, flag: 'wx' });
  await rename(next, target);
}

/** The JSON object in the file at `target`, or an empty one where there is none to read. */
async function settingsAt(target: string): Promise<Record<string, unknown>> {
  let text: string;
  try {
    text = await readFile(target, 'utf8');
  } catch {
    return {};
  }
  try {
    const parsed: unknown = JSON.parse(text);
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : {};
  } catch {
    return {};
  }
}

/**
 * Sets (or, with `value` undefined, removes) the login's key in a settings
 * file (`KEPT_LOGIN_SETTINGS`), keeping every other setting in it. A file
 * that would be left with nothing of the login and was not there is not made.
 */
async function setSettingsKey(target: string, key: string, value: unknown): Promise<void> {
  const settings = await settingsAt(target);
  if (value === undefined) {
    if (!Object.hasOwn(settings, key)) return;
    delete settings[key];
  } else settings[key] = value;
  await replaceWhole(target, `${JSON.stringify(settings, null, 2)}\n`);
}

/**
 * Removes the provider's login files from `home` (its sign-out on the box):
 * the CLI then has no login there. Files already gone are not an error. Of a
 * settings file only the login's key goes.
 */
export async function forgetKeptLogin(home: string, provider: KeptLoginProvider): Promise<void> {
  for (const path of KEPT_LOGIN_FILES[provider]) {
    const key = KEPT_LOGIN_SETTINGS[path];
    if (key !== undefined) await setSettingsKey(join(home, path), key, undefined);
    else await rm(join(home, path), { force: true });
  }
}

/**
 * Writes `files` (by their path in `KEPT_LOGIN_FILES`) under `home`, each 0600
 * in folders made 0700, replacing any login there. A known file the sign-in
 * didn't write is removed, so nothing of an older login is left beside it.
 * Any other path is refused, so nothing outside those files is ever written.
 * A settings file (`KEPT_LOGIN_SETTINGS`: Cursor's `cli-config.json`, for the
 * team chosen at sign-in) has only the login's key replaced.
 */
export async function writeKeptLogin(
  home: string,
  provider: KeptLoginProvider,
  files: Record<string, string>
): Promise<void> {
  const known: readonly string[] = KEPT_LOGIN_FILES[provider];
  const unknown = Object.keys(files).filter((path) => !known.includes(path));
  if (unknown.length > 0) throw new Error(`Not a ${provider} login file: ${unknown.join(', ')}`);
  if (!Object.hasOwn(files, known[0]!))
    throw new Error(`The ${provider} login has no ${known[0]}.`);
  for (const path of known) {
    const target = join(home, path);
    const content = Object.hasOwn(files, path) ? files[path] : undefined;
    const key = KEPT_LOGIN_SETTINGS[path];
    if (key !== undefined) {
      // Only the login's key, put into the settings the agents already have.
      await setSettingsKey(
        target,
        key,
        content === undefined ? undefined : settingsKey(content, key)
      );
      continue;
    }
    if (content === undefined) {
      await rm(target, { force: true });
      continue;
    }
    await replaceWhole(target, content);
  }
}

/**
 * A `kept` provider's given key on a box (Copilot's, Droid's, Cline's,
 * Junie's): the gateway doesn't speak its API, so the key goes in its
 * agents' environment (`loginEnvironment`), as on a machine of the person's
 * own, and egress lets its CLI reach only that provider's hosts. The agents
 * then hold the key, so a prompt-injected agent could read it: the risk
 * already accepted for Cursor's and Antigravity's kept sign-ins, as a box is
 * one person's and the key is that person's own. Only the kinds a box takes
 * for it (`box.loginKinds`) and keeps (`boxLoginMode`): never a subscription
 * or a sign-in file, and never a model provider's key Cline or Junie runs on
 * through the gateway, which is fronted, sign-in check and all.
 */
export function keptGivenLogin(login: GivenLogin): boolean {
  const runtime = PROVIDER_RUNTIMES.find((each) => each.id === login.provider);
  if (!runtime?.box || runtime.loginEnvironment === null) return false;
  return (
    runtime.box.loginKinds.includes(login.kind) && boxLoginMode(runtime.box, login.kind) === 'kept'
  );
}

/**
 * The hosts the box's agents must reach for a kept given key that names a
 * host of its own, beyond its provider's egress part: a Copilot token made in
 * a GHE.com tenant, whose CLI calls the tenant's API and Copilot API. None
 * for any other login. Reported to Switch (`login_hosts`), which lets this
 * box's agents through to them while the login is there.
 */
export function keptLoginHosts(login: GivenLogin | null): string[] {
  if (!login || login.provider !== 'copilot' || !keptGivenLogin(login)) return [];
  try {
    const { host } = parseCopilotLogin(login.credential);
    return host ? gheEgressHosts(host) : [];
  } catch {
    return [];
  }
}

/** The agents' environment for a kept given key (`keptGivenLogin`), or null for any other login. */
export function keptLoginEnvironment(
  root: string,
  login: GivenLogin
): Record<string, string> | null {
  return keptGivenLogin(login) ? providerLoginEnvironment(root, login) : null;
}

/**
 * The variables a kept given key of `provider` travels in: the only
 * credential-carrying variables a split box lets into its agents container
 * outside the gateway's tokens (`credentialsCrossing`), and only for an
 * agent or check on that provider.
 */
export function keptLoginVariables(provider: string): readonly string[] {
  const runtime = PROVIDER_RUNTIMES.find((each) => each.id === provider);
  if (!runtime?.box) return [];
  const box = runtime.box;
  const keptKinds = box.loginKinds.filter((kind) => boxLoginMode(box, kind) === 'kept');
  if (keptKinds.length === 0) return [];
  return loginVariables(runtime, keptKinds);
}
