import { lstatSync, readlinkSync, realpathSync, statSync } from 'node:fs';
import { dirname, isAbsolute, join, parse, relative, resolve, sep, win32 } from 'node:path';

type PathOps = Pick<
  typeof win32,
  'dirname' | 'isAbsolute' | 'join' | 'parse' | 'relative' | 'resolve' | 'sep'
>;

const defaultPath: PathOps = {
  dirname,
  isAbsolute,
  join,
  parse,
  relative,
  resolve,
  sep,
};

function pathFor(cwd: string): PathOps {
  return sep === '/' && /^[A-Za-z]:[\\/]|^\\\\/.test(cwd) ? win32 : defaultPath;
}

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
  const ops = pathFor(cwd);
  const home = homeOf(env, cwd, ops);
  const real = realTarget(anchor(cwd, expandHome(path, home, ops), ops), ops);
  if (real === null) return { scope: 'outside', real: ops.resolve(cwd, path) };
  if (!isWithin(cwd, real, ops) || hardLinked(real)) return { scope: 'outside', real };
  if (ops.relative(cwd, real).toLowerCase().split(ops.sep).includes('.git'))
    return { scope: 'protected', real };
  for (const root of protectedRoots(real, home, env, ops))
    if (isWithin(root, real, ops) && !isWithin(root, cwd, ops)) return { scope: 'protected', real };
  return { scope: 'workspace', real };
}

/** Whether `target` is `root` or inside it. */
export function isWithin(root: string, target: string, ops: PathOps = pathFor(root)): boolean {
  const path = ops.relative(root, target);
  return (
    path === '' ||
    (path !== '..' &&
      !path.startsWith(`..${ops.sep}`) &&
      !ops.isAbsolute(path) &&
      !ops.parse(path).root)
  );
}

function homeOf(env: Record<string, string>, cwd: string, ops: PathOps): string | null {
  const home = env.HOME || env.USERPROFILE;
  if (!home) return null;
  return realTarget(anchor(cwd, home, ops), ops) ?? home;
}

function expandHome(path: string, home: string | null, ops: PathOps): string {
  if (home === null) return path;
  if (path === '~') return home;
  if (path.startsWith('~/') || path.startsWith(`~${ops.sep}`))
    return `${home}${ops.sep}${path.slice(2)}`;
  return path;
}

function anchor(cwd: string, path: string, ops: PathOps): string {
  const { root } = ops.parse(path);
  const base = !root
    ? cwd
    : root.endsWith(':') && cwd.toLowerCase().startsWith(root.toLowerCase())
      ? cwd
      : ops.resolve(cwd, root);
  const rest = path.slice(root.length);
  return !rest || base.endsWith(ops.sep) ? `${base}${rest}` : `${base}${ops.sep}${rest}`;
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
function protectedRoots(
  real: string,
  home: string | null,
  env: Record<string, string>,
  ops: PathOps
): string[] {
  const roots: string[] = [];
  const bases: string[] = [];
  if (home !== null && isWithin(home, real, ops) && real !== home) {
    const first = ops.relative(home, real).split(ops.sep)[0]!;
    if (first.startsWith('.')) roots.push(ops.join(home, first));
    bases.push(ops.join(home, 'Library', 'Application Support'));
  }
  if (env.LOCALAPPDATA) bases.push(env.LOCALAPPDATA);
  if (env.APPDATA) bases.push(env.APPDATA);
  for (const base of bases) {
    if (!isWithin(base, real, ops) || real === base) continue;
    const first = ops.relative(base, real).split(ops.sep)[0]!;
    if (first.toLowerCase().startsWith('switch')) roots.push(ops.join(base, first));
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

/**
 * `path` with every symbolic link in its existing part followed, a dangling
 * one included, since writing through it creates its target; null if that
 * fails.
 */
function realTarget(path: string, ops: PathOps): string | null {
  if (!ops.isAbsolute(path)) return null;
  const { root } = ops.parse(path);
  let current: string;
  try {
    current = realpathSync.native(root);
  } catch {
    if (sep === '/' && ops === win32) current = root.replaceAll('/', '\\');
    else return null;
  }
  const missing: string[] = [];
  const segments = splitSegments(path.slice(root.length), ops);
  let links = 0;
  while (segments.length > 0) {
    const segment = segments.shift()!;
    if (segment === '' || segment === '.') continue;
    if (segment === '..') {
      if (missing.length > 0) missing.pop();
      else current = ops.dirname(current);
      continue;
    }
    if (missing.length > 0) {
      missing.push(segment);
      continue;
    }
    const next = ops.join(current, segment);
    try {
      current = realpathSync.native(next);
    } catch (error) {
      const code = (error as NodeJS.ErrnoException).code;
      if (code !== 'ENOENT' && code !== 'ENOTDIR') return null;
      const link = danglingLink(next);
      if (link !== null) {
        if (links >= MAX_LINKS) return null;
        links += 1;
        if (ops.parse(link).root) {
          const anchored = anchor(current, link, ops);
          const parsed = ops.parse(anchored);
          try {
            current = realpathSync.native(parsed.root);
          } catch {
            if (sep === '/' && ops === win32) current = parsed.root.replaceAll('/', '\\');
            else return null;
          }
          segments.unshift(...splitSegments(anchored.slice(parsed.root.length), ops));
        } else {
          segments.unshift(...splitSegments(link, ops));
        }
        continue;
      }
      missing.push(segment);
    }
  }
  return ops.join(current, ...missing);
}

function splitSegments(path: string, ops: PathOps): string[] {
  return path.split(ops.sep === '/' ? '/' : /[\\/]/);
}

function danglingLink(path: string): string | null {
  try {
    return lstatSync(path).isSymbolicLink() ? readlinkSync(path) : null;
  } catch {
    return null;
  }
}
