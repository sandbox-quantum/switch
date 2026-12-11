import { mkdir, rename, rm, writeFile } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { PROVIDER_RUNTIMES } from '@switch-console/agent-providers';
import { KEPT_LOGIN_FILES, type KeptLoginProvider } from '@switch-console/plugins/browser-sign-in';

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
 * The providers whose login a box keeps itself (a runtime's `box.login` of
 * `kept`). Each needs its login files in `KEPT_LOGIN_FILES`, where its
 * browser sign-in reads them, or this build refuses to start.
 */
export const KEPT_LOGIN_PROVIDERS: readonly KeptLoginProvider[] = PROVIDER_RUNTIMES.filter(
  (runtime) => runtime.box?.login === 'kept'
).map(({ id }) => {
  if (!hasKeptLoginFiles(id))
    throw new Error(`A box keeps ${id}'s login, but KEPT_LOGIN_FILES names no files for it.`);
  return id;
});

export function isKeptLoginProvider(provider: string): provider is KeptLoginProvider {
  return (KEPT_LOGIN_PROVIDERS as readonly string[]).includes(provider);
}

/**
 * Removes the provider's login files from `home` (its sign-out on the box):
 * the CLI then has no login there. Files already gone are not an error.
 */
export async function forgetKeptLogin(home: string, provider: KeptLoginProvider): Promise<void> {
  for (const path of KEPT_LOGIN_FILES[provider]) await rm(join(home, path), { force: true });
}

/**
 * Writes `files` (by their path in `KEPT_LOGIN_FILES`) under `home`, each 0600
 * in folders made 0700, replacing any login there. A known file the sign-in
 * didn't write is removed, so nothing of an older login is left beside it.
 * Any other path is refused, so nothing outside those files is ever written.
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
    if (content === undefined) {
      await rm(target, { force: true });
      continue;
    }
    await mkdir(dirname(target), { recursive: true, mode: 0o700 });
    const next = `${target}.switch-new`;
    await rm(next, { force: true });
    // `wx`: never through a file or link already at the new copy's path.
    await writeFile(next, content, { mode: 0o600, flag: 'wx' });
    await rename(next, target);
  }
}
