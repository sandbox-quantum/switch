import {
  DEFAULT_SKILL_LIMITS,
  formatSkillBytes,
  isAllowedSkillFileName,
  isExecutableSkillFile,
  pathCollisionKey,
  type SkillLimits,
  utf8ByteLength,
  validateCompanionFilePath,
} from '@switch-console/chat-ui/model/skill-files';
import { Button } from '@switch-console/chat-ui/primitives/button';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@switch-console/chat-ui/primitives/dropdown-menu';
import { ChevronDown, ChevronRight, MoreHorizontal, Plus, Upload, X } from 'lucide-react';
import { type ReactNode, useRef, useState } from 'react';
import { hasDraggedFiles } from '@renderer/lib/drag-files';

export type EditableCompanionFile = {
  id: string;
  path: string;
  content: string;
  /** Original path already stored on the server; unchanged existing paths bypass the new-file allowlist. */
  existingPath?: string;
  removed?: boolean;
  isNew?: boolean;
};

type RefusedAdd = { name: string; reason: string };
type PendingReplace = { name: string; content: string; existingId: string };

let nextRowId = 1;
export function makeCompanionFileRow(
  path: string,
  content: string,
  opts: { isNew?: boolean; existingPath?: string } = {}
): EditableCompanionFile {
  return {
    id: `sf-${nextRowId++}`,
    path,
    content,
    existingPath: opts.existingPath,
    isNew: opts.isNew,
  };
}

export function rowsFromFilesMap(files: Record<string, string>): EditableCompanionFile[] {
  return Object.entries(files)
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([path, content]) => makeCompanionFileRow(path, content, { existingPath: path }));
}

export function filesMapFromRows(rows: readonly EditableCompanionFile[]): Record<string, string> {
  const out: Record<string, string> = {};
  for (const row of rows) {
    if (row.removed) continue;
    const trimmed = row.path.trim();
    if (trimmed) {
      out[trimmed] = row.content;
    }
  }
  return out;
}

export function hasCompanionFileErrors(
  rows: readonly EditableCompanionFile[],
  mainContent: string,
  limits: SkillLimits = DEFAULT_SKILL_LIMITS,
  unchangedFiles?: Record<string, string>
): boolean {
  const active = rows.filter((r) => !r.removed);
  const allUnchanged =
    unchangedFiles !== undefined &&
    active.length === Object.keys(unchangedFiles).length &&
    active.every((r) => unchangedFiles[r.path.trim()] === r.content);
  if (!allUnchanged && active.length > limits.maxExtraFiles) return true;
  const totalBytes =
    utf8ByteLength(mainContent) + active.reduce((sum, r) => sum + utf8ByteLength(r.content), 0);
  if (!allUnchanged && totalBytes > limits.maxTotalBytes) return true;
  for (const row of active) {
    const trimmed = row.path.trim();
    const others = active.filter((r) => r.id !== row.id).map((r) => r.path.trim());
    const allowExistingPath = Boolean(row.existingPath && trimmed === row.existingPath);
    if (validateCompanionFilePath(row.path, others, { allowExistingPath }) !== null) return true;
    const isUnchangedExisting =
      unchangedFiles !== undefined && unchangedFiles[trimmed] === row.content;
    if (!isUnchangedExisting && utf8ByteLength(row.content) > limits.maxFileBytes) return true;
  }
  return false;
}

export function SkillFilesEditor({
  rows,
  mainContent,
  limits = DEFAULT_SKILL_LIMITS,
  unchangedFiles,
  disabled,
  readOnly = false,
  note,
  onChange,
}: {
  rows: EditableCompanionFile[];
  mainContent: string;
  limits?: SkillLimits;
  unchangedFiles?: Record<string, string>;
  disabled?: boolean;
  /** The files can be opened and read, and nothing about them changed. */
  readOnly?: boolean;
  /** A line above the files, such as what running them means. */
  note?: ReactNode;
  onChange: (next: EditableCompanionFile[]) => void;
}) {
  const [openIds, setOpenIds] = useState<Set<string>>(
    () => new Set(rows.filter((r) => r.isNew).map((r) => r.id))
  );
  const [renamingId, setRenamingId] = useState<string | null>(null);
  const [renameDraft, setRenameDraft] = useState('');
  const [renameOriginalPath, setRenameOriginalPath] = useState('');
  const [addBanner, setAddBanner] = useState<{ added: number; refused: RefusedAdd[] } | null>(null);
  const [pendingReplaces, setPendingReplaces] = useState<PendingReplace[]>([]);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const [fileDragOver, setFileDragOver] = useState(false);

  const activeRows = rows.filter((r) => !r.removed);
  const activeCount = activeRows.length;
  const totalBytes =
    utf8ByteLength(mainContent) + activeRows.reduce((sum, r) => sum + utf8ByteLength(r.content), 0);
  const totalCapLabel = formatSkillBytes(limits.maxTotalBytes);
  const fileCapLabel = formatSkillBytes(limits.maxFileBytes);
  const isNearLimit =
    (limits.maxExtraFiles > 0 && activeCount >= Math.floor(limits.maxExtraFiles * 0.8)) ||
    totalBytes >= Math.floor(limits.maxTotalBytes * 0.8);
  const isFull = activeCount >= limits.maxExtraFiles || totalBytes >= limits.maxTotalBytes;
  const dropBlocked = Boolean(disabled) || isFull;
  const fullTooltip = `${activeCount} of ${limits.maxExtraFiles} · ${formatSkillBytes(totalBytes)} of ${totalCapLabel} in total. Remove a file to add another.`;

  const toggleOpen = (id: string) => {
    setOpenIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const handleNewFile = () => {
    if (isFull || disabled) return;
    const row = makeCompanionFileRow('', '', { isNew: true });
    onChange([...rows, row]);
    setOpenIds((prev) => new Set(prev).add(row.id));
    setRenamingId(row.id);
    setRenameDraft('');
    setRenameOriginalPath('');
  };

  const startRename = (row: EditableCompanionFile) => {
    setRenamingId(row.id);
    setRenameDraft(row.path);
    setRenameOriginalPath(row.path);
  };

  const commitRename = (row: EditableCompanionFile, nextPath: string) => {
    const trimmed = nextPath.trim();
    if (!row.isNew && trimmed === renameOriginalPath) {
      setRenamingId(null);
      return;
    }
    onChange(
      rows.map((r) =>
        r.id === row.id ? { ...r, path: trimmed, isNew: trimmed ? false : r.isNew } : r
      )
    );
    setRenamingId(null);
  };

  const cancelRename = (row: EditableCompanionFile) => {
    if (row.isNew && !renameOriginalPath.trim() && !row.content) {
      onChange(rows.filter((r) => r.id !== row.id));
    }
    setRenamingId(null);
  };

  const handleAddFiles = async (fileList: FileList | null) => {
    if (!fileList || fileList.length === 0) return;
    const files = Array.from(fileList);
    if (fileInputRef.current) fileInputRef.current.value = '';

    let nextRows = [...rows];
    let currentCount = activeCount;
    let currentBytes = totalBytes;
    let added = 0;
    const refused: RefusedAdd[] = [];
    const clashes: PendingReplace[] = [];

    for (const file of files) {
      const name = file.name;
      if (name.toLowerCase() === 'skill.md') {
        refused.push({ name, reason: 'SKILL.md is the main file.' });
        continue;
      }
      if (!isAllowedSkillFileName(name)) {
        refused.push({
          name,
          reason:
            'skills can only hold text and script files (.md, .txt, .json, .yaml, .sh, .py, .js, .ps1).',
        });
        continue;
      }
      const pathErr = validateCompanionFilePath(name, []);
      if (pathErr) {
        refused.push({ name, reason: pathErr });
        continue;
      }
      if (file.size > limits.maxFileBytes) {
        refused.push({
          name,
          reason: `${formatSkillBytes(file.size)} is over the ${fileCapLabel} per-file limit.`,
        });
        continue;
      }
      let buf: ArrayBuffer;
      try {
        buf = await file.arrayBuffer();
      } catch {
        // A dropped folder, or a file that went away.
        refused.push({ name, reason: "it couldn't be read." });
        continue;
      }
      let text: string;
      try {
        text = new TextDecoder('utf-8', { fatal: true }).decode(buf);
      } catch {
        refused.push({ name, reason: "it isn't plain text." });
        continue;
      }
      if (text.includes('\0')) {
        refused.push({ name, reason: "it isn't plain text." });
        continue;
      }

      const byteLen = utf8ByteLength(text);
      if (byteLen > limits.maxFileBytes) {
        refused.push({
          name,
          reason: `${formatSkillBytes(byteLen)} is over the ${fileCapLabel} per-file limit.`,
        });
        continue;
      }

      const key = pathCollisionKey(name);
      const existing = nextRows.find((r) => !r.removed && pathCollisionKey(r.path.trim()) === key);
      if (existing) {
        const replacedTotal = currentBytes - utf8ByteLength(existing.content) + byteLen;
        if (replacedTotal > limits.maxTotalBytes) {
          refused.push({
            name,
            reason: `${formatSkillBytes(byteLen)} would take the skill over ${totalCapLabel}.`,
          });
          continue;
        }
        clashes.push({ name, content: text, existingId: existing.id });
        continue;
      }
      if (currentCount >= limits.maxExtraFiles) {
        refused.push({ name, reason: `the skill already has ${limits.maxExtraFiles} files.` });
        continue;
      }
      if (currentBytes + byteLen > limits.maxTotalBytes) {
        refused.push({
          name,
          reason: `${formatSkillBytes(byteLen)} would take the skill over ${totalCapLabel}.`,
        });
        continue;
      }
      const row = makeCompanionFileRow(name, text);
      nextRows = [...nextRows, row];
      currentCount += 1;
      currentBytes += byteLen;
      added += 1;
    }

    if (added > 0) {
      nextRows.sort((a, b) => a.path.localeCompare(b.path));
      onChange(nextRows);
    }
    if (clashes.length > 0) {
      setPendingReplaces((prev) => [...prev, ...clashes]);
    }
    if (refused.length > 0) {
      setAddBanner({ added, refused });
    } else {
      setAddBanner(null);
    }
  };

  return (
    <div className="flex flex-col gap-2 sm:col-span-2">
      <div className="flex flex-col gap-0.5">
        <span className="text-xs font-medium text-foreground">More files</span>
        {readOnly ? (
          <p className="text-muted-foreground text-xs">
            Other files the agent can read when it needs them.
          </p>
        ) : (
          <>
            <p className="text-muted-foreground text-xs">
              Notes, templates or examples the agent opens when it needs them.
            </p>
            <p
              className={
                isFull
                  ? 'text-xs text-destructive'
                  : isNearLimit
                    ? 'text-xs text-amber-700 emdark:text-amber-300'
                    : 'text-muted-foreground text-xs'
              }
            >
              {rows.length === 0
                ? `Up to ${limits.maxExtraFiles} files, ${totalCapLabel} in total.`
                : isFull
                  ? fullTooltip
                  : `${activeCount} of ${limits.maxExtraFiles} · ${formatSkillBytes(totalBytes)} of ${totalCapLabel} in total`}
            </p>
          </>
        )}
      </div>

      {note}

      {pendingReplaces.length > 0 && (
        <div className="bg-muted/40 flex items-center justify-between gap-2 rounded-md border border-border px-3 py-2 text-xs">
          <span>
            Replace {pendingReplaces[0].name}?
            {pendingReplaces.length > 1 ? ` (${pendingReplaces.length} files)` : ''}
          </span>
          <div className="flex items-center gap-1.5">
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={() => {
                const current = pendingReplaces[0];
                const targetRow = rows.find((r) => r.id === current.existingId);
                if (targetRow) {
                  const newBytes = utf8ByteLength(current.content);
                  const nextTotal = totalBytes - utf8ByteLength(targetRow.content) + newBytes;
                  if (newBytes > limits.maxFileBytes) {
                    setAddBanner({
                      added: 0,
                      refused: [
                        {
                          name: current.name,
                          reason: `${formatSkillBytes(newBytes)} is over the ${fileCapLabel} per-file limit.`,
                        },
                      ],
                    });
                    setPendingReplaces((prev) => prev.slice(1));
                    return;
                  }
                  if (nextTotal > limits.maxTotalBytes) {
                    setAddBanner({
                      added: 0,
                      refused: [
                        {
                          name: current.name,
                          reason: `${formatSkillBytes(newBytes)} would take the skill over ${totalCapLabel}.`,
                        },
                      ],
                    });
                    setPendingReplaces((prev) => prev.slice(1));
                    return;
                  }
                }
                onChange(
                  rows.map((r) =>
                    r.id === current.existingId ? { ...r, content: current.content } : r
                  )
                );
                setPendingReplaces((prev) => prev.slice(1));
              }}
            >
              Replace
            </Button>
            <Button
              type="button"
              size="sm"
              variant="ghost"
              onClick={() => setPendingReplaces((prev) => prev.slice(1))}
            >
              Keep mine
            </Button>
          </div>
        </div>
      )}

      {addBanner && (
        <div className="relative rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-950 emdark:text-amber-100">
          <button
            type="button"
            aria-label="Dismiss"
            className="absolute top-2 right-2 text-amber-800 hover:text-amber-950 emdark:text-amber-200 emdark:hover:text-amber-50"
            onClick={() => setAddBanner(null)}
          >
            <X className="size-3.5" />
          </button>
          <p className="pr-5 font-medium">
            {addBanner.added > 0
              ? `Added ${addBanner.added} ${addBanner.added === 1 ? 'file' : 'files'}. ${addBanner.refused.length} couldn't be added:`
              : `${addBanner.refused.length} ${addBanner.refused.length === 1 ? "file couldn't" : "files couldn't"} be added:`}
          </p>
          <ul className="mt-1 list-disc space-y-0.5 pl-4">
            {addBanner.refused.map((item) => (
              <li key={item.name}>
                <span className="font-mono">{item.name}</span>: {item.reason}
              </li>
            ))}
          </ul>
        </div>
      )}

      {rows.length > 0 && (
        <div className="divide-y divide-border rounded-md border border-border">
          {rows.map((row) => {
            const isOpen = openIds.has(row.id) && !row.removed;
            const isRenaming = renamingId === row.id;
            const currentPath = isRenaming ? renameDraft : row.path;
            const otherPaths = rows
              .filter((r) => !r.removed && r.id !== row.id)
              .map((r) => r.path.trim());
            const allowExistingPath = Boolean(
              row.existingPath && currentPath.trim() === row.existingPath
            );
            const pathErr = row.removed
              ? null
              : validateCompanionFilePath(currentPath, otherPaths, { allowExistingPath });

            return (
              <div key={row.id} className="group flex flex-col">
                <div className="flex items-center gap-2 px-3 py-2 text-xs">
                  {isRenaming ? (
                    <div className="flex min-w-0 flex-1 items-center gap-1.5">
                      {isOpen ? (
                        <ChevronDown className="size-3.5 shrink-0 text-foreground-muted" />
                      ) : (
                        <ChevronRight className="size-3.5 shrink-0 text-foreground-muted" />
                      )}
                      <input
                        type="text"
                        autoFocus
                        disabled={disabled}
                        value={renameDraft}
                        aria-label="File path"
                        placeholder="references/notes.md"
                        className={`w-full max-w-xs rounded border bg-background px-2 py-0.5 font-mono text-xs text-foreground ${
                          pathErr ? 'border-destructive' : 'border-input'
                        }`}
                        onChange={(e) => {
                          setRenameDraft(e.target.value);
                        }}
                        onKeyDown={(e) => {
                          if (e.key === 'Enter') {
                            e.preventDefault();
                            commitRename(row, renameDraft);
                          } else if (e.key === 'Escape') {
                            e.preventDefault();
                            e.stopPropagation();
                            cancelRename(row);
                          }
                        }}
                        onBlur={() => commitRename(row, renameDraft)}
                      />
                    </div>
                  ) : (
                    <button
                      type="button"
                      disabled={row.removed}
                      aria-expanded={isOpen}
                      aria-label={
                        isOpen ? `Collapse ${row.path || 'file'}` : `Open ${row.path || 'file'}`
                      }
                      className="flex min-w-0 flex-1 items-center gap-1.5 text-left"
                      onClick={() => {
                        if (!row.removed) toggleOpen(row.id);
                      }}
                    >
                      {isOpen ? (
                        <ChevronDown className="size-3.5 shrink-0 text-foreground-muted" />
                      ) : (
                        <ChevronRight className="size-3.5 shrink-0 text-foreground-muted" />
                      )}
                      <span
                        className={`truncate font-mono ${
                          row.removed ? 'text-muted-foreground line-through' : 'text-foreground'
                        }`}
                      >
                        {row.path || '(unnamed file)'}
                      </span>
                      {!row.removed && isExecutableSkillFile(row.path) && (
                        <span className="shrink-0 rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-800 emdark:text-amber-200">
                          Runnable
                        </span>
                      )}
                    </button>
                  )}

                  {row.removed ? (
                    <div className="flex items-center gap-2">
                      <span className="text-muted-foreground text-[11px]">
                        Removed when you save.
                      </span>
                      <button
                        type="button"
                        disabled={disabled}
                        className="font-medium text-foreground hover:underline"
                        onClick={() =>
                          onChange(
                            rows.map((r) => (r.id === row.id ? { ...r, removed: false } : r))
                          )
                        }
                      >
                        Undo
                      </button>
                    </div>
                  ) : (
                    <div className="flex shrink-0 items-center gap-2">
                      <span className="text-muted-foreground hidden sm:inline">
                        {formatSkillBytes(utf8ByteLength(row.content))}
                      </span>
                      <div
                        className={`hidden items-center gap-2 ${readOnly ? '' : 'sm:flex'} ${
                          isOpen || isRenaming
                            ? 'opacity-100'
                            : 'opacity-0 transition-opacity group-hover:opacity-100 focus-within:opacity-100'
                        }`}
                      >
                        {!isRenaming && (
                          <button
                            type="button"
                            disabled={disabled}
                            className="text-foreground-muted hover:text-foreground"
                            onClick={() => startRename(row)}
                          >
                            Rename
                          </button>
                        )}
                        <button
                          type="button"
                          disabled={disabled}
                          className="text-destructive hover:underline"
                          onClick={() => {
                            if (row.isNew && !row.content) {
                              onChange(rows.filter((r) => r.id !== row.id));
                            } else {
                              onChange(
                                rows.map((r) => (r.id === row.id ? { ...r, removed: true } : r))
                              );
                            }
                          }}
                        >
                          Remove
                        </button>
                      </div>
                      <div className={readOnly ? 'hidden' : 'sm:hidden'}>
                        <DropdownMenu>
                          <DropdownMenuTrigger
                            disabled={disabled}
                            aria-label={`Actions for ${row.path || 'file'}`}
                            className="rounded p-1 text-foreground-muted hover:text-foreground"
                          >
                            <MoreHorizontal className="size-4" />
                          </DropdownMenuTrigger>
                          <DropdownMenuContent align="end">
                            {!isRenaming && (
                              <DropdownMenuItem onClick={() => startRename(row)}>
                                Rename
                              </DropdownMenuItem>
                            )}
                            <DropdownMenuItem
                              variant="destructive"
                              onClick={() => {
                                if (row.isNew && !row.content) {
                                  onChange(rows.filter((r) => r.id !== row.id));
                                } else {
                                  onChange(
                                    rows.map((r) => (r.id === row.id ? { ...r, removed: true } : r))
                                  );
                                }
                              }}
                            >
                              Remove
                            </DropdownMenuItem>
                          </DropdownMenuContent>
                        </DropdownMenu>
                      </div>
                    </div>
                  )}
                </div>

                {isRenaming && !pathErr && (
                  <p className="text-muted-foreground px-8 pb-1.5 text-[11px]">
                    Use &quot;/&quot; for folders. Text and script files, such as .md, .txt, .json,
                    .yaml, .sh or .py.
                  </p>
                )}
                {pathErr && <p className="px-8 pb-1.5 text-[11px] text-destructive">{pathErr}</p>}
                {!row.removed &&
                  !(
                    unchangedFiles !== undefined && unchangedFiles[row.path.trim()] === row.content
                  ) &&
                  utf8ByteLength(row.content) > limits.maxFileBytes && (
                    <p className="px-8 pb-1.5 text-[11px] text-destructive">
                      This file is {formatSkillBytes(utf8ByteLength(row.content))}. Companion files
                      can be up to {fileCapLabel}.
                    </p>
                  )}

                {isOpen && (
                  <div className="px-3 pb-3">
                    <textarea
                      value={row.content}
                      disabled={disabled}
                      readOnly={readOnly}
                      rows={8}
                      placeholder="Write the file here…"
                      onChange={(e) =>
                        onChange(
                          rows.map((r) => (r.id === row.id ? { ...r, content: e.target.value } : r))
                        )
                      }
                      className="border-input w-full rounded-md border bg-background p-2.5 font-mono text-xs leading-relaxed text-foreground"
                    />
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      {!readOnly && (
        <div
          role="group"
          aria-label="Drop files to add them"
          aria-disabled={dropBlocked}
          title={isFull ? fullTooltip : undefined}
          onDragOver={(e) => {
            if (!hasDraggedFiles(e.dataTransfer)) return;
            e.preventDefault();
            e.dataTransfer.dropEffect = dropBlocked ? 'none' : 'copy';
            if (!dropBlocked) setFileDragOver(true);
          }}
          onDragLeave={() => setFileDragOver(false)}
          onDrop={(e) => {
            e.preventDefault();
            setFileDragOver(false);
            if (dropBlocked) return;
            void handleAddFiles(e.dataTransfer.files);
          }}
          className={`flex items-center justify-center gap-2 rounded-lg border border-dashed text-center transition-colors ${
            rows.length === 0 ? 'flex-col px-4 py-6' : 'flex-wrap px-3 py-2'
          } ${fileDragOver ? 'border-[var(--jade-8)] bg-[var(--jade-3)]' : 'bg-muted/20 border-border'} ${
            dropBlocked ? 'opacity-60' : ''
          }`}
        >
          {rows.length === 0 && <Upload className="size-5 text-foreground-muted" />}
          <span
            className={
              rows.length === 0
                ? 'text-sm font-medium text-foreground'
                : 'text-xs text-foreground-muted'
            }
          >
            {rows.length === 0 ? 'Drop files here' : 'Drop more files here, or'}
          </span>
          <div className="flex items-center gap-1.5">
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={dropBlocked}
              onClick={handleNewFile}
            >
              <Plus className="size-3.5" />
              New file
            </Button>
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={dropBlocked}
              onClick={() => fileInputRef.current?.click()}
            >
              <Upload className="size-3.5" />
              Add files…
            </Button>
            <input
              ref={fileInputRef}
              type="file"
              multiple
              className="hidden"
              onChange={(e) => void handleAddFiles(e.target.files)}
            />
          </div>
        </div>
      )}
    </div>
  );
}
