import type { Session, SkippedImportFile } from "../../data/api";

export const SKILLS_IMPORT_MIN_GATEWAY_REVISION = 16;
export const SKILLS_SAVED_BY_MIN_GATEWAY_REVISION = 17;

function serverSpeaksGatewayRevision(
  session: Session | null | undefined,
  minRevision: number,
): boolean {
  const gw = session?.server?.contracts?.["gateway-api"];
  if (!gw || typeof gw !== "object") return false;
  const { speaks, accepts } = gw;
  if (
    typeof speaks !== "number" ||
    !Number.isInteger(speaks) ||
    typeof accepts !== "number" ||
    !Number.isInteger(accepts) ||
    accepts < 1 ||
    accepts > speaks
  ) {
    return false;
  }
  return speaks >= minRevision;
}

/** Whether the connected Switch server speaks gateway-api >= 16 (skill import/re-import/Trust). */
export function serverSupportsSkillImport(session: Session | null | undefined): boolean {
  return serverSpeaksGatewayRevision(session, SKILLS_IMPORT_MIN_GATEWAY_REVISION);
}

/** Whether the connected Switch server speaks gateway-api >= 17 (agent-saved skill provenance). */
export function serverSupportsSkillsRev17(session: Session | null | undefined): boolean {
  return serverSpeaksGatewayRevision(session, SKILLS_SAVED_BY_MIN_GATEWAY_REVISION);
}

export const SKILLS_USAGE_MIN_GATEWAY_REVISION = 18;

/** Whether the connected Switch server speaks gateway-api >= 18 (30-day skill load usage analytics). */
export function serverSupportsSkillsRev18(session: Session | null | undefined): boolean {
  return serverSpeaksGatewayRevision(session, SKILLS_USAGE_MIN_GATEWAY_REVISION);
}

export const MAX_SKILL_BYTES = 64 * 1024;
export const MAX_SKILL_EXTRA_FILES = 20;
export const MAX_SKILL_TOTAL_BYTES = 256 * 1024;
export const MAX_SKILL_FILE_PATH_CHARS = 200;
export const MAX_SKILL_FILE_SEGMENT_BYTES = 255;
export const MAX_FOLDER_UPLOAD_BYTES = 512 * 1024;
export const MAX_ZIP_UPLOAD_BYTES = 3_800_000;
export const ZIP_TOO_BIG_MESSAGE =
  "That zip is too big to upload (more than 3.8 MB, or more than 5,000 files).";

export const ALLOWED_SKILL_FILE_EXTENSIONS = new Set([
  ".md",
  ".markdown",
  ".txt",
  ".json",
  ".yaml",
  ".yml",
  ".toml",
  ".csv",
  ".tsv",
  ".xml",
  ".sql",
  ".graphql",
  ".gql",
  ".proto",
  ".cfg",
  ".ini",
  ".conf",
  ".rst",
  ".adoc",
  ".tex",
]);

export const ALLOWED_SKILL_EXTENSIONLESS_NAMES = new Set([
  "LICENSE",
  "README",
  "CHANGELOG",
  "NOTICE",
  "AUTHORS",
]);

const SCRIPT_EXTENSIONS = new Set([".sh", ".py", ".js", ".ts", ".ps1", ".bat", ".cmd"]);

const WINDOWS_RESERVED_NAMES = new Set([
  "CON",
  "PRN",
  "AUX",
  "NUL",
  "COM1",
  "COM2",
  "COM3",
  "COM4",
  "COM5",
  "COM6",
  "COM7",
  "COM8",
  "COM9",
  "LPT1",
  "LPT2",
  "LPT3",
  "LPT4",
  "LPT5",
  "LPT6",
  "LPT7",
  "LPT8",
  "LPT9",
]);

const OS_INVALID_CHARS_RE = /[<>:"|?*\x00-\x1f]/;

export function skillPathCollisionKey(relPath: string): string {
  // Match Python's str.casefold() for case-folding pairs like ß / SS.
  return relPath.normalize("NFC").toUpperCase().toLowerCase();
}

export function isHiddenSkillPath(relPath: string): boolean {
  return relPath.split("/").some((seg) => seg.startsWith("."));
}

export function hasOsInvalidSkillSegment(relPath: string): boolean {
  for (const seg of relPath.split("/")) {
    if (!seg) return true;
    if (seg.endsWith(".") || seg.endsWith(" ")) return true;
    if (OS_INVALID_CHARS_RE.test(seg)) return true;
    const stem = seg.split(".", 1)[0].toUpperCase();
    if (WINDOWS_RESERVED_NAMES.has(stem)) return true;
  }
  return false;
}

export function getSkillFileExtension(relPath: string): string {
  const base = relPath.split("/").pop() ?? "";
  const dotIdx = base.lastIndexOf(".");
  if (dotIdx <= 0) return "";
  return base.slice(dotIdx).toLowerCase();
}

export function isAllowedSkillFilePath(relPath: string): boolean {
  const base = relPath.split("/").pop() ?? "";
  if (!base) return false;
  if (!base.includes(".")) {
    return ALLOWED_SKILL_EXTENSIONLESS_NAMES.has(base);
  }
  return ALLOWED_SKILL_FILE_EXTENSIONS.has(getSkillFileExtension(base));
}

export function isScriptSkillExtension(relPath: string): boolean {
  return SCRIPT_EXTENSIONS.has(getSkillFileExtension(relPath));
}

export function validateCompanionFilePath(
  rawPath: string,
  existingPaths: Iterable<string>,
  ignorePath?: string,
): string | null {
  const trimmed = rawPath.trim();
  if (!trimmed) return "Give the file a name.";
  if (
    trimmed.startsWith("/") ||
    trimmed.endsWith("/") ||
    trimmed.includes("\\") ||
    trimmed.includes("\x00")
  ) {
    return 'Names can\'t contain < > : " | ? * or start/end with a slash.';
  }
  const segments = trimmed.split("/");
  if (segments.some((s) => s === "" || s === "." || s === "..")) {
    return "Invalid folder path.";
  }
  if (trimmed.length > MAX_SKILL_FILE_PATH_CHARS) {
    return `File path must be at most ${MAX_SKILL_FILE_PATH_CHARS} characters.`;
  }
  if (segments.some((s) => utf8ByteLength(s) > MAX_SKILL_FILE_SEGMENT_BYTES)) {
    return `Each folder or file name must be at most ${MAX_SKILL_FILE_SEGMENT_BYTES} bytes.`;
  }
  if (trimmed.toLowerCase() === "skill.md") {
    return "SKILL.md is the main file. Choose another name.";
  }
  if (isHiddenSkillPath(trimmed)) {
    return "Names can't start with a dot (.github, .env).";
  }
  for (const seg of segments) {
    if (seg.endsWith(".") || seg.endsWith(" ") || OS_INVALID_CHARS_RE.test(seg)) {
      return 'Names can\'t contain < > : " | ? * or end with a dot or space.';
    }
    const stem = seg.split(".", 1)[0].toUpperCase();
    if (WINDOWS_RESERVED_NAMES.has(stem)) {
      return `"${seg}" is reserved on Windows. Choose another name.`;
    }
  }
  if (!isAllowedSkillFilePath(trimmed)) {
    const baseMsg = "Skills can only hold text files, such as .md, .txt, .json, .yaml or .csv.";
    return isScriptSkillExtension(trimmed) ? `${baseMsg} Scripts can't be added yet.` : baseMsg;
  }

  const candidateKey = skillPathCollisionKey(trimmed);
  const candidateParts = trimmed.split("/");
  const ignoreKey = ignorePath ? skillPathCollisionKey(ignorePath) : null;

  for (const existing of existingPaths) {
    const existingKey = skillPathCollisionKey(existing);
    if (ignoreKey !== null && existingKey === ignoreKey) continue;
    if (existingKey === candidateKey) {
      return `There's already a file called ${existing}. Names can't differ only in capitals.`;
    }
    if (existingKey.startsWith(`${candidateKey}/`)) {
      return `"${trimmed}" is already a folder, so it can't also be a file.`;
    }
    for (let depth = 1; depth < candidateParts.length; depth++) {
      const prefix = candidateParts.slice(0, depth).join("/");
      if (skillPathCollisionKey(prefix) === existingKey) {
        return `"${prefix}" is already a file, so it can't also be a folder.`;
      }
    }
  }
  return null;
}

export function utf8ByteLength(text: string): number {
  return new TextEncoder().encode(text).length;
}

export function skillBundleTotalBytes(content: string, files: Record<string, string>): number {
  let total = utf8ByteLength(content);
  for (const text of Object.values(files)) {
    total += utf8ByteLength(text);
  }
  return total;
}

export interface BrowserFolderEntry {
  relativePath: string;
  size: number;
  readBytes: () => Promise<Uint8Array>;
}

export interface PreparedFolderUpload {
  folderName: string;
  files: Record<string, string>;
  skippedFiles: SkippedImportFile[];
  totalBytes: number;
}

function decodeUtf8(bytes: Uint8Array): string | null {
  if (bytes.includes(0)) return null;
  try {
    return new TextDecoder("utf-8", { fatal: true }).decode(bytes);
  } catch {
    return null;
  }
}

/**
 * Filter a browser-picked folder locally before uploading:
 * skips dot-folders, disallowed extensions, OS-invalid paths, and binaries,
 * and enforces the 512 KB cap so secrets in `.git`/`.env` or large binaries never leave the browser.
 */
export async function prepareFolderUpload(
  entries: BrowserFolderEntry[],
  fallbackFolderName = "imported-skill",
): Promise<PreparedFolderUpload> {
  const files: Record<string, string> = {};
  const skippedFiles: SkippedImportFile[] = [];
  let totalBytes = 0;
  let folderName = fallbackFolderName;

  const normalized = entries
    .map((e) => ({
      ...e,
      cleanPath: e.relativePath.replace(/\\/g, "/").replace(/^\/+/, ""),
    }))
    .filter((e) => e.cleanPath && !e.cleanPath.endsWith("/"))
    .sort((a, b) => a.cleanPath.localeCompare(b.cleanPath));

  // Detect a single shared top-level folder name from webkitRelativePath.
  const topSegments = new Set(
    normalized.filter((e) => e.cleanPath.includes("/")).map((e) => e.cleanPath.split("/", 1)[0]),
  );
  const allUnderOneRoot =
    normalized.length > 0 &&
    topSegments.size === 1 &&
    normalized.every((e) => e.cleanPath.includes("/"));
  const rootPrefix = allUnderOneRoot ? `${[...topSegments][0]}/` : "";
  if (allUnderOneRoot) {
    folderName = [...topSegments][0] || fallbackFolderName;
  }

  for (const entry of normalized) {
    const relPath = rootPrefix ? entry.cleanPath.slice(rootPrefix.length) : entry.cleanPath;
    if (!relPath) continue;

    if (isHiddenSkillPath(relPath)) {
      const segs = relPath.split("/");
      const hiddenDir = segs.slice(0, -1).some((s) => s.startsWith("."));
      skippedFiles.push({ path: relPath, reason: hiddenDir ? "hidden folder" : "hidden file" });
      continue;
    }
    if (hasOsInvalidSkillSegment(relPath)) {
      skippedFiles.push({ path: relPath, reason: "name not allowed on every computer" });
      continue;
    }
    const isMain = relPath.toLowerCase() === "skill.md" || relPath.toLowerCase().endsWith("/skill.md");
    if (!isMain && !isAllowedSkillFilePath(relPath)) {
      skippedFiles.push({ path: relPath, reason: "not a text file type skills allow" });
      continue;
    }
    if (entry.size > MAX_FOLDER_UPLOAD_BYTES || totalBytes + entry.size > MAX_FOLDER_UPLOAD_BYTES) {
      throw new Error(
        `That folder is too big to upload (more than ${MAX_FOLDER_UPLOAD_BYTES / 1024} KB of skill files).`,
      );
    }
    const bytes = await entry.readBytes();
    const text = decodeUtf8(bytes);
    if (text === null) {
      skippedFiles.push({ path: relPath, reason: "not plain text" });
      continue;
    }
    totalBytes += bytes.byteLength;
    files[relPath] = text;
  }

  const hasSkillMd = Object.keys(files).some(
    (p) => p.toLowerCase() === "skill.md" || p.toLowerCase().endsWith("/skill.md"),
  );
  if (!hasSkillMd) {
    throw new Error("There's no SKILL.md in that folder.");
  }

  return { folderName, files, skippedFiles, totalBytes };
}
