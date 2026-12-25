import { createHash, randomUUID } from 'node:crypto';
import { chmod, chown, lstat, mkdir, readdir, rename } from 'node:fs/promises';
import { join, posix } from 'node:path';
import { z } from 'zod';
import { dirMode } from './host-permissions';
import {
  isSafeSkillFilePath,
  type ManagedSkill,
  SKILL_NAME_RE,
  writeSkillBundle,
} from './managed-skills';
import { removeTree } from './replace-file';
import { readUntrusted } from './untrusted-file';

/**
 * Skills as pieces. Each skill reaches a device as one folder in its native
 * shape (`SKILL.md` and its files), named by a digest of its contents, so no
 * file or message on the way grows with the size of an agent's whole set. An
 * agent's pieces live in `skills/` under its host's root, and each session's
 * under its own folder; `execution.skillIndex` and `execution.skillRefs` name
 * them by digest, kept beside `config.json` (`skill-index-file.ts`).
 *
 * The digest and the path rule are shared with switch-core
 * (`core/switch_core/skill_delivery.py`), both pinned by
 * `skill-pieces.fixture.json`.
 */

/** The largest piece (`SKILL.md` plus files, raw bytes) a device takes: Core's `SKILL_PIECE_MAX_BYTES`. */
export const SKILL_PIECE_MAX_BYTES = 1024 * 1024;
/** Where a root keeps its pieces, one folder per digest. */
export const SKILL_PIECES_DIR = 'skills';
export const SKILL_PIECE_MAIN_FILE = 'SKILL.md';
const DIGEST_TAG = Buffer.from('switch-skill-piece/1\0');
const DIGEST_RE = /^[0-9a-f]{64}$/;

/** One skill as a device stores it: its files' bytes by relative path, `SKILL.md` included. */
export interface SkillPiece {
  name: string;
  digest: string;
  files: ReadonlyMap<string, Buffer>;
}

/** A skill named by digest, as an index or a session's refs carry it. */
export interface SkillRef {
  name: string;
  digest: string;
}

export function isPieceDigest(value: string): boolean {
  return DIGEST_RE.test(value);
}

/**
 * The digest a piece is named and checked by: SHA-256 over the skill's name,
 * then each file sorted by its UTF-8 path, as path, length and bytes,
 * NUL-separated. File modes are not part of it.
 */
export function pieceDigest(name: string, files: ReadonlyMap<string, Uint8Array>): string {
  const hash = createHash('sha256').update(DIGEST_TAG);
  hash.update(Buffer.from(`${name}\0`, 'utf8'));
  const paths = [...files.keys()].map((path) => ({ path, bytes: Buffer.from(path, 'utf8') }));
  paths.sort((a, b) => Buffer.compare(a.bytes, b.bytes));
  for (const { path, bytes } of paths) {
    const data = files.get(path)!;
    hash.update(Buffer.concat([bytes, Buffer.from(`\0${data.length}\0`, 'utf8')]));
    hash.update(data);
  }
  return hash.digest('hex');
}

/**
 * A skill as a piece: `SKILL.md` and each file a device writes
 * (`isSafeSkillFilePath`), encoded as UTF-8. A file the writer would skip is
 * left out here too, so the folder written always matches the digest.
 */
export function pieceOf(skill: ManagedSkill): SkillPiece {
  const files = new Map<string, Buffer>([
    [SKILL_PIECE_MAIN_FILE, Buffer.from(skill.content, 'utf8')],
  ]);
  for (const [path, text] of Object.entries(skill.files ?? {}))
    if (isSafeSkillFilePath(path)) files.set(path, Buffer.from(text, 'utf8'));
  return { name: skill.name, digest: pieceDigest(skill.name, files), files };
}

export function pieceSize(piece: SkillPiece): number {
  let size = 0;
  for (const data of piece.files.values()) size += data.length;
  return size;
}

/** A piece as the skill a session takes (`execution.skills`), or null when its text isn't UTF-8. */
export function skillOfPiece(piece: SkillPiece): ManagedSkill | null {
  const decoder = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true });
  try {
    const files: Record<string, string> = {};
    let content = '';
    for (const [path, data] of piece.files) {
      const text = decoder.decode(data);
      if (path === SKILL_PIECE_MAIN_FILE) content = text;
      else files[path] = text;
    }
    return {
      name: piece.name,
      content,
      ...(Object.keys(files).length > 0 ? { files } : {}),
    };
  } catch {
    return null;
  }
}

/**
 * Reads the piece in `dir` and checks it against `ref`: every file, never
 * through a link, at most `SKILL_PIECE_MAX_BYTES` in all. Null when it is
 * missing, unreadable, too large or not the piece `ref` names.
 */
export async function readPiece(dir: string, ref: SkillRef): Promise<SkillPiece | null> {
  const files = new Map<string, Buffer>();
  let budget = SKILL_PIECE_MAX_BYTES;
  const walk = async (folder: string, prefix: string): Promise<boolean> => {
    const entries = await readdir(folder, { withFileTypes: true });
    for (const entry of entries) {
      const rel = prefix ? `${prefix}/${entry.name}` : entry.name;
      const path = join(folder, entry.name);
      if (entry.isDirectory()) {
        if (!(await walk(path, rel))) return false;
      } else if (entry.isFile()) {
        const text = await readUntrusted(path, { maxBytes: budget, within: dir });
        if (text === null) return false;
        const data = Buffer.from(text, 'utf8');
        budget -= data.length;
        files.set(posix.normalize(rel), data);
      } else return false; // a link, or anything else a writer never makes
    }
    return true;
  };
  try {
    const found = await lstat(dir);
    if (!found.isDirectory()) return null;
    if (!(await walk(dir, ''))) return null;
  } catch {
    return null;
  }
  const piece = { name: ref.name, digest: ref.digest, files };
  return pieceDigest(ref.name, files) === ref.digest ? piece : null;
}

/**
 * Of `refs`, the digests whose folders in `store` hold that piece intact. A
 * folder that doesn't (damaged since it was written, or half-made) is
 * deleted, so whoever publishes next writes it again.
 */
export async function verifiedPieces(
  store: string,
  refs: readonly SkillRef[]
): Promise<Set<string>> {
  const present = new Set<string>();
  for (const ref of refs) {
    if (present.has(ref.digest) || !isPieceDigest(ref.digest)) continue;
    const dir = join(store, ref.digest);
    if (await readPiece(dir, ref)) present.add(ref.digest);
    else await removeTree(dir);
  }
  return present;
}

/**
 * Writes `piece` into `store` as `<digest>/`: into a folder of its own first,
 * checked against its digest, then renamed into place. A folder already there
 * for the digest is left alone (`verifiedPieces` vouches for it).
 */
export async function writePiece(
  store: string,
  piece: SkillPiece,
  options: { gid?: number } = {}
): Promise<void> {
  if (!isPieceDigest(piece.digest)) throw new Error('A skill piece has no valid digest.');
  const skill = skillOfPiece(piece);
  if (!skill) throw new Error(`The skill ${piece.name} is not UTF-8 text, so it was not written.`);
  await mkdir(store, { recursive: true, mode: dirMode(0o700) });
  if (options.gid !== undefined) await shareWithGroup(store, options.gid);
  const target = join(store, piece.digest);
  if (await lstat(target).catch(() => null)) return;
  const temporary = join(store, `.${piece.digest}.${randomUUID()}`);
  try {
    await writeSkillBundle(temporary, skill);
    if (options.gid !== undefined) await shareTreeWithGroup(temporary, options.gid);
    if (!(await readPiece(temporary, piece)))
      throw new Error(`The skill ${piece.name} did not match its digest once written.`);
    try {
      await rename(temporary, target);
    } catch (error) {
      // Written meanwhile by someone else: theirs is the same piece.
      const code = (error as NodeJS.ErrnoException).code;
      if (code !== 'EEXIST' && code !== 'ENOTEMPTY' && code !== 'EPERM') throw error;
    }
  } finally {
    await removeTree(temporary);
  }
}

/**
 * `path` readable, never writable, by `gid`: for an agent host that runs as a
 * user of its own whose group the controller writing its pieces shares
 * (`SWITCH_HOST_SHARED_GROUP`). Files stay read-only to everyone.
 */
async function shareWithGroup(path: string, gid: number): Promise<void> {
  if (process.platform === 'win32') return;
  await chown(path, -1, gid);
  const info = await lstat(path);
  if (info.isDirectory()) await chmod(path, (info.mode & 0o700) | 0o050);
  // Files: the group gets read, never write, whatever mode they were written with.
  else await chmod(path, (info.mode & 0o707) | ((info.mode & 0o400) >> 3));
}

export async function shareTreeWithGroup(dir: string, gid: number): Promise<void> {
  await shareWithGroup(dir, gid);
  for (const entry of await readdir(dir, { withFileTypes: true })) {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) await shareTreeWithGroup(path, gid);
    else if (entry.isFile()) await shareWithGroup(path, gid);
  }
}

/** Deletes every piece in `store` that `keep` doesn't name, and any half-written folder. */
export async function prunePieces(store: string, keep: ReadonlySet<string>): Promise<void> {
  let names: string[];
  try {
    names = await readdir(store);
  } catch {
    return;
  }
  for (const name of names) if (!keep.has(name)) await removeTree(join(store, name));
}

export const skillRefSchema = z.strictObject({
  name: z.string().regex(SKILL_NAME_RE),
  digest: z.string().regex(DIGEST_RE),
});

/**
 * An agent's skills as its controller names them
 * (`execution.skillIndex`, in `skill-index.json` on disk): a pool of pieces, the indexes of the agent's own,
 * and each room's. Bounded by Core's count limits, never by skill sizes.
 */
export const skillIndexSchema = z.strictObject({
  skills: z.array(skillRefSchema).max(4096),
  own: z.array(z.number().int().nonnegative()).max(4096),
  rooms: z.record(z.string().min(1), z.array(z.number().int().nonnegative()).max(4096)).optional(),
});
export type SkillIndex = z.infer<typeof skillIndexSchema>;

/**
 * The skills a session in `roomId` runs with: the agent's own, then the
 * room's, a later one of a name already taken left out.
 */
export function skillRefsFor(index: SkillIndex, roomId: string | null): SkillRef[] {
  const room =
    roomId !== null && index.rooms && Object.hasOwn(index.rooms, roomId)
      ? index.rooms[roomId]
      : undefined;
  const picked = [...index.own, ...(room ?? [])];
  const refs: SkillRef[] = [];
  const names = new Set<string>();
  for (const at of picked) {
    const ref = index.skills[at];
    if (!ref || names.has(ref.name)) continue;
    names.add(ref.name);
    refs.push({ name: ref.name, digest: ref.digest });
  }
  return refs;
}

/**
 * Copies the pieces `refs` names from the agent's store into a session's own
 * folder (`<sessionRoot>/skills/`), so the session keeps its skills however
 * the agent's change later, and deletes any it no longer has. Returns the
 * names it couldn't copy (missing or damaged in the agent's store): the
 * session starts without those.
 */
export async function stageSessionPieces(
  agentStore: string,
  sessionRoot: string,
  refs: readonly SkillRef[]
): Promise<string[]> {
  const store = join(sessionRoot, SKILL_PIECES_DIR);
  const present = await verifiedPieces(store, refs);
  const missing: string[] = [];
  for (const ref of refs) {
    if (present.has(ref.digest)) continue;
    const piece = await readPiece(join(agentStore, ref.digest), ref);
    if (!piece) {
      missing.push(ref.name);
      continue;
    }
    await writePiece(store, piece);
    present.add(ref.digest);
  }
  await prunePieces(store, present);
  return missing;
}

/**
 * The skills of a session whose config names them by digest
 * (`execution.skillRefs`), read from its own folder and checked: a piece that
 * is missing or doesn't match is left out, and its name returned in `missing`.
 */
export async function loadSessionSkills(
  sessionRoot: string,
  refs: readonly SkillRef[]
): Promise<{ skills: ManagedSkill[]; missing: string[] }> {
  const skills: ManagedSkill[] = [];
  const missing: string[] = [];
  for (const ref of refs) {
    const piece = await readPiece(join(sessionRoot, SKILL_PIECES_DIR, ref.digest), ref);
    const skill = piece && skillOfPiece(piece);
    if (skill) skills.push(skill);
    else missing.push(ref.name);
  }
  return { skills, missing };
}
