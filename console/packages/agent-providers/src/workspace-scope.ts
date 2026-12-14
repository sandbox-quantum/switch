import { lstatSync, readlinkSync, realpathSync, statSync } from 'node:fs';
import { dirname, isAbsolute, join, parse, relative, resolve, sep } from 'node:path';

/**
 * Where a path a tool names lies, for an adapter that decides file access
 * itself rather than leaving it to its vendor (Pi).
 *
 * - `workspace`: inside the session's working directory.
 * - `protected`: inside the working directory, but somewhere a change runs
 *   code or widens what the agent may do: a git directory (its hooks and
 *   config run commands), an entry of the home directory whose name starts
 *   with a dot (shell start-up files, keys, and Switch's own state, the
 *   watcher configuration that carries an agent's runtime mode among it), or
 *   Switch's application data. A working directory inside one of those makes
 *   it the workspace again: the agent was put there to work on it.
 * - `outside`: anywhere else, and anything that cannot be resolved. A file
 *   with more than one hard link is outside too, wherever it is: its other
 *   names could be anywhere, a dot file in the home directory among them, and
 *   nothing says where.
 *
 * Symbolic links are followed through the deepest part of the path that
 * exists, so a link inside the workspace to a file outside it is outside.
 * `cwd` must already be a real path.
 */
export type PathScope = 'workspace' | 'protected' | 'outside';

export function pathScope(
  path: string,
  scope: { cwd: string; env: Record<string, string> }
): { scope: PathScope; real: string } {
  const { cwd, env } = scope;
  const home = homeOf(env);
  const expanded = expandHome(path, home);
  const real = realTarget(anchor(cwd, expanded));
  if (real === null) return { scope: 'outside', real: resolve(cwd, path) };
  if (!isWithin(cwd, real) || hardLinked(real)) return { scope: 'outside', real };
  if (relative(cwd, real).toLowerCase().split(sep).includes('.git'))
    return { scope: 'protected', real };
  for (const root of protectedRoots(real, home, env))
    if (isWithin(root, real) && !isWithin(root, cwd)) return { scope: 'protected', real };
  return { scope: 'workspace', real };
}

/** Whether `target` is `root` or inside it. */
export function isWithin(root: string, target: string): boolean {
  const path = relative(root, target);
  return (
    path === '' ||
    (path !== '..' &&
      !path.startsWith(`..${sep}`) &&
      !isAbsolute(path) &&
      !path.startsWith('\\') &&
      !/^[A-Za-z]:/.test(path))
  );
}

function homeOf(env: Record<string, string>): string | null {
  const home = env.HOME || env.USERPROFILE;
  if (!home) return null;
  return realTarget(home) ?? home;
}

function expandHome(path: string, home: string | null): string {
  if (home === null) return path;
  if (path === '~') return home;
  if (path.startsWith('~/') || path.startsWith(`~${sep}`)) return `${home}${sep}${path.slice(2)}`;
  return path;
}

/**
 * The home directory's dot entry `real` is in, and the application data
 * folder of Switch's own that it is in: any entry whose name starts with
 * "switch", whatever its case, in macOS's Application Support or Windows'
 * roaming and local app data. That covers the agent controller (`Switch`) and
 * every Switch Console profile (`switchdash`, `switchdash-canary`,
 * `switchdash-dev`). The name is read off `real`, so it is the case the
 * folder has on disk.
 */
function protectedRoots(real: string, home: string | null, env: Record<string, string>): string[] {
  const roots: string[] = [];
  const bases: string[] = [];
  if (home !== null && isWithin(home, real) && real !== home) {
    const first = relative(home, real).split(sep)[0]!;
    if (first.startsWith('.')) roots.push(join(home, first));
    bases.push(join(home, 'Library', 'Application Support'));
  }
  if (env.LOCALAPPDATA) bases.push(env.LOCALAPPDATA);
  if (env.APPDATA) bases.push(env.APPDATA);
  for (const base of bases) {
    if (!isWithin(base, real) || real === base) continue;
    const first = relative(base, real).split(sep)[0]!;
    if (first.toLowerCase().startsWith('switch')) roots.push(join(base, first));
  }
  return roots;
}

/**
 * Whether `real` is a file with more than one hard link. One whose status
 * cannot be read for any reason but not existing counts as one.
 */
function hardLinked(real: string): boolean {
  try {
    const stats = statSync(real);
    return stats.isFile() && stats.nlink > 1;
  } catch (error) {
    const code = (error as NodeJS.ErrnoException).code;
    return code !== 'ENOENT' && code !== 'ENOTDIR';
  }
}

/** Links followed through a dangling one before giving up, as the system does at 40. */
const MAX_LINKS = 40;

function rootOf(path: string): string {
  return (
    parse(path).root || /^[A-Za-z]:[\\/]|^[\\/]{2}[^\\/]+[\\/][^\\/]+[\\/]?/.exec(path)?.[0] || ''
  );
}

function anchor(base: string, target: string): string | null {
  if (target === '') return base;
  if (/^[A-Za-z]:/.test(target)) {
    return sep === '\\' && /^[A-Za-z]:[\\/]/.test(target) ? target : null;
  }
  if (target.startsWith('/') || target.startsWith('\\')) {
    if (sep === '/') return target.startsWith('/') ? target : null;
    if (rootOf(target).length > 1) return target;
    const baseRoot = rootOf(base);
    if (baseRoot.length <= 1) return null;
    return `${baseRoot.replace(/[\\/]+$/, '')}${sep}${target.replace(/^[\\/]+/, '')}`;
  }
  return `${base}${sep}${target}`;
}

/**
 * `path` with every symbolic link in its existing part followed, a dangling
 * one included, since writing through it creates its target; null if that
 * fails.
 */
function realTarget(path: string | null): string | null {
  if (path === null || !isAbsolute(path)) return null;
  const root = rootOf(path);
  if (root === '' || (sep === '\\' && root.length <= 1)) return null;
  let current: string;
  try {
    current = realpathSync.native(root);
  } catch {
    return null;
  }
  const missing: string[] = [];
  const segments = splitSegments(path.slice(root.length));
  let links = 0;
  while (segments.length > 0) {
    const segment = segments.shift()!;
    if (segment === '' || segment === '.') continue;
    if (segment === '..') {
      if (missing.length > 0) missing.pop();
      else current = dirname(current);
      continue;
    }
    if (missing.length > 0) {
      missing.push(segment);
      continue;
    }
    const next = join(current, segment);
    try {
      current = realpathSync.native(next);
    } catch (error) {
      const code = (error as NodeJS.ErrnoException).code;
      if (code !== 'ENOENT' && code !== 'ENOTDIR') return null;
      const link = danglingLink(next);
      if (link !== null) {
        if (links >= MAX_LINKS) return null;
        links += 1;
        if (link.startsWith('/') || link.startsWith('\\') || /^[A-Za-z]:/.test(link)) {
          const anchored = anchor(current, link);
          if (anchored === null || !isAbsolute(anchored)) return null;
          const linkRoot = rootOf(anchored);
          if (linkRoot === '' || (sep === '\\' && linkRoot.length <= 1)) return null;
          try {
            current = realpathSync.native(linkRoot);
          } catch {
            return null;
          }
          segments.unshift(...splitSegments(anchored.slice(linkRoot.length)));
        } else {
          segments.unshift(...splitSegments(link));
        }
        continue;
      }
      missing.push(segment);
    }
  }
  return join(current, ...missing);
}

function splitSegments(path: string): string[] {
  return path.split(sep === '/' ? '/' : /[\\/]/);
}

function danglingLink(path: string): string | null {
  try {
    return lstatSync(path).isSymbolicLink() ? readlinkSync(path) : null;
  } catch {
    return null;
  }
}
