/**
 * Companion file validation and safe web folder picker / drag-and-drop filtering.
 * Re-exports shared validation from `@switch-console/chat-ui/model/skill-files`.
 */

import {
  DEFAULT_SKILL_LIMITS,
  formatSkillBytes,
  hasRootOrWrapperSkillMd,
  isAllowedSkillFileName,
  MAX_FOLDER_WALK_ENTRIES,
  type SkillLimits,
  type SkillLocallySkippedFile,
} from "@switch-console/chat-ui/model/skill-files";

export {
  ALLOWED_SKILL_EXTENSIONLESS_NAMES,
  ALLOWED_SKILL_FILE_EXTENSIONS,
  classifySkillImportFile,
  DEFAULT_SKILL_LIMITS,
  formatSkillApiError,
  formatSkillBytes,
  getFileExtension,
  hasRootOrWrapperSkillMd,
  isAllowedSkillFileName,
  isExecutableSkillFile,
  MAX_FOLDER_WALK_ENTRIES,
  pathCollisionKey,
  SCRIPT_SKILL_FILE_EXTENSIONS,
  skillFileTooBigMessage,
  UNSUPPORTED_SKILL_FILE_MESSAGE,
  utf8ByteLength,
  validateCompanionFilePath,
  type SkillLimits,
  type SkillLocallySkippedFile,
} from "@switch-console/chat-ui/model/skill-files";

export interface WebFolderPickEntry {
  path: string;
  file: File;
}

export interface WebFolderFilterResult {
  folderName: string;
  entries: WebFolderPickEntry[];
  skippedFiles: SkillLocallySkippedFile[];
  totalBytes: number;
}

type WebFolderInput = File | WebFolderPickEntry;

/**
 * Filter a browser folder picker selection (`webkitdirectory` or dropped folder
 * entries) locally before uploading: skips dot-folders/hidden files, records
 * their paths & reasons for Step 2, enforces the allowlist, and caps total size
 * at 512 KB.
 */
export function filterWebFolderFiles(
  items: readonly WebFolderInput[],
  explicitFolderName?: string,
  limits: SkillLimits = DEFAULT_SKILL_LIMITS,
): WebFolderFilterResult {
  const entries: WebFolderPickEntry[] = [];
  const skippedFiles: SkillLocallySkippedFile[] = [];
  const skippedHiddenDirs = new Set<string>();
  let totalBytes = 0;
  let companionCount = 0;
  let folderName = explicitFolderName || "imported-skill";

  for (const item of items) {
    const file = item instanceof File ? item : item.file;
    const rawRel =
      item instanceof File
        ? (file as File & { webkitRelativePath?: string }).webkitRelativePath || file.name
        : item.path;
    const cleaned = rawRel.replace(/\\/g, "/").replace(/^\/+/, "");
    const parts = cleaned.split("/").filter(Boolean);
    if (parts.length === 0) continue;

    let innerParts: string[];
    if (item instanceof File && parts.length >= 2) {
      if (folderName === "imported-skill") {
        folderName = parts[0];
      }
      innerParts = parts.slice(1);
    } else {
      innerParts = parts;
    }

    const hiddenIdx = innerParts.findIndex((seg) => seg.startsWith("."));
    if (hiddenIdx !== -1) {
      if (hiddenIdx < innerParts.length - 1) {
        const dirPath = `${innerParts.slice(0, hiddenIdx + 1).join("/")}/`;
        if (!skippedHiddenDirs.has(dirPath)) {
          skippedHiddenDirs.add(dirPath);
          skippedFiles.push({ path: dirPath, reason: "hidden folder" });
        }
      } else {
        skippedFiles.push({ path: innerParts.join("/"), reason: "hidden file" });
      }
      continue;
    }

    const rel = innerParts.join("/");
    const basename = innerParts[innerParts.length - 1];
    const isMain =
      rel.toLowerCase() === "skill.md" ||
      (innerParts.length === 2 && innerParts[1].toLowerCase() === "skill.md");
    if (!isMain && !isAllowedSkillFileName(basename)) {
      skippedFiles.push({ path: rel, reason: "not a text or script file type skills allow" });
      continue;
    }
    if (!isMain && companionCount >= limits.maxExtraFiles) {
      skippedFiles.push({
        path: rel,
        reason: `over the ${limits.maxExtraFiles} companion file limit`,
      });
      continue;
    }
    if (totalBytes + file.size > limits.uploadMaxBytes) {
      throw new Error(
        `That folder is too big to upload (more than ${formatSkillBytes(limits.uploadMaxBytes)}).`,
      );
    }
    totalBytes += file.size;
    if (!isMain) {
      companionCount += 1;
    }
    entries.push({ path: rel, file });
  }

  if (entries.length === 0 || !hasRootOrWrapperSkillMd(entries.map((e) => e.path))) {
    throw new Error("There's no SKILL.md in that folder.");
  }

  return { folderName, entries, skippedFiles, totalBytes };
}

type WebkitEntry = {
  isFile: boolean;
  isDirectory: boolean;
  name: string;
  file?: (success: (file: File) => void, error?: (err: unknown) => void) => void;
  createReader?: () => {
    readEntries: (
      success: (entries: WebkitEntry[]) => void,
      error?: (err: unknown) => void,
    ) => void;
  };
};

async function readAllDirectoryEntries(dir: WebkitEntry): Promise<WebkitEntry[]> {
  if (!dir.createReader) return [];
  const reader = dir.createReader();
  const out: WebkitEntry[] = [];
  while (true) {
    const batch = await new Promise<WebkitEntry[]>((resolve, reject) => {
      reader.readEntries(resolve, reject);
    });
    if (batch.length === 0) break;
    out.push(...batch);
  }
  return out;
}

function readFileFromEntry(entry: WebkitEntry): Promise<File> {
  return new Promise((resolve, reject) => {
    if (!entry.file) {
      reject(new Error("Could not read dropped file."));
      return;
    }
    entry.file(resolve, reject);
  });
}

/**
 * Walk a dropped directory via `DataTransferItem.webkitGetAsEntry()`.
 * Returns `null` if the drop does not contain a directory entry.
 */
export async function readDroppedWebFolder(
  items: DataTransferItemList,
  limits: SkillLimits = DEFAULT_SKILL_LIMITS,
): Promise<WebFolderFilterResult | null> {
  let rootDir: WebkitEntry | null = null;
  for (let i = 0; i < items.length; i += 1) {
    const item = items[i] as DataTransferItem & {
      webkitGetAsEntry?: () => WebkitEntry | null;
    };
    const entry = item.webkitGetAsEntry?.() ?? null;
    if (entry && entry.isDirectory) {
      rootDir = entry;
      break;
    }
  }
  if (!rootDir) return null;

  const collected: WebFolderPickEntry[] = [];
  const skippedHidden: SkillLocallySkippedFile[] = [];
  let walked = 0;

  async function walk(dir: WebkitEntry, prefix: string): Promise<void> {
    const children = await readAllDirectoryEntries(dir);
    children.sort((a, b) => a.name.localeCompare(b.name));
    for (const child of children) {
      walked += 1;
      if (walked > MAX_FOLDER_WALK_ENTRIES) {
        throw new Error(
          `That folder has too many files to scan (more than ${MAX_FOLDER_WALK_ENTRIES.toLocaleString()}).`,
        );
      }
      const rel = prefix ? `${prefix}/${child.name}` : child.name;
      if (child.name.startsWith(".")) {
        skippedHidden.push({
          path: child.isDirectory ? `${rel}/` : rel,
          reason: child.isDirectory ? "hidden folder" : "hidden file",
        });
        continue;
      }
      if (child.isDirectory) {
        await walk(child, rel);
      } else if (child.isFile) {
        const file = await readFileFromEntry(child);
        collected.push({ path: rel, file });
      }
    }
  }

  await walk(rootDir, "");
  const filtered = filterWebFolderFiles(collected, rootDir.name || "imported-skill", limits);
  return {
    ...filtered,
    skippedFiles: [...skippedHidden, ...filtered.skippedFiles],
  };
}
