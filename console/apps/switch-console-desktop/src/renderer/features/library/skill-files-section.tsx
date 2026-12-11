import { Button } from '@switch-console/chat-ui/primitives/button';
import { ChevronDown, ChevronRight, Plus, Upload, X } from 'lucide-react';
import { useRef, useState } from 'react';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import {
  MAX_SKILL_EXTRA_FILES,
  MAX_SKILL_TOTAL_BYTES,
  skillBundleTotalBytes,
  utf8ByteLength,
  validateCompanionFilePath,
} from '@shared/core/skills/validation';
import type { SkippedImportFile } from '@shared/core/switch-servers/skills';

export type EditableSkillFile = {
  id: string;
  path: string;
  content: string;
  isNew?: boolean;
  removed?: boolean;
};

let _nextRowId = 1;
export function makeEditableFiles(files: Record<string, string>): EditableSkillFile[] {
  return Object.entries(files)
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([filePath, content]) => ({
      id: `f-${_nextRowId++}`,
      path: filePath,
      content,
    }));
}

export function activeFilesRecord(rows: EditableSkillFile[]): Record<string, string> {
  const out: Record<string, string> = {};
  for (const row of rows) {
    if (row.removed) continue;
    const trimmed = row.path.trim();
    if (trimmed) out[trimmed] = row.content;
  }
  return out;
}

export function hasFileValidationErrors(rows: EditableSkillFile[]): boolean {
  const active = rows.filter((r) => !r.removed);
  const allPaths = active.map((r) => r.path.trim()).filter(Boolean);
  for (const row of active) {
    const others = active.filter((other) => other.id !== row.id).map((other) => other.path.trim());
    if (validateCompanionFilePath(row.path, others) !== null) return true;
  }
  return allPaths.length > MAX_SKILL_EXTRA_FILES;
}

function formatKb(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  const kb = bytes / 1024;
  return kb >= 10 ? `${Math.round(kb)} KB` : `${kb.toFixed(1)} KB`;
}

export function SkillFilesSection({
  mainContent,
  rows,
  disabled,
  onChange,
}: {
  mainContent: string;
  rows: EditableSkillFile[];
  disabled?: boolean;
  onChange: (next: EditableSkillFile[]) => void;
}) {
  const [openIds, setOpenIds] = useState<Set<string>>(() => new Set());
  const [renamingId, setRenamingId] = useState<string | null>(null);
  const [renameDraft, setRenameDraft] = useState('');
  const cancellingRenameRef = useRef(false);
  const [addBanner, setAddBanner] = useState<{
    addedCount: number;
    refused: SkippedImportFile[];
  } | null>(null);
  const [addError, setAddError] = useState<string | null>(null);
  const rowsRef = useRef(rows);
  rowsRef.current = rows;
  const [replacePrompt, setReplacePrompt] = useState<{
    name: string;
    content: string;
    remaining: [string, string][];
  } | null>(null);

  const activeRows = rows.filter((r) => !r.removed);
  const fileCount = activeRows.length;
  const totalBytes = skillBundleTotalBytes(mainContent, activeFilesRecord(rows));
  const atFileCap = fileCount >= MAX_SKILL_EXTRA_FILES;
  const atByteCap = totalBytes >= MAX_SKILL_TOTAL_BYTES;
  const isFull = atFileCap || atByteCap;
  const isWarning = !isFull && (fileCount >= 16 || totalBytes >= 205 * 1024);

  const toggleOpen = (id: string) => {
    setOpenIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const handleNewFile = () => {
    if (disabled || isFull) return;
    cancellingRenameRef.current = false;
    const id = `f-${_nextRowId++}`;
    onChange([...rows, { id, path: '', content: '', isNew: true }]);
    setOpenIds((prev) => new Set(prev).add(id));
    setRenamingId(id);
    setRenameDraft('');
  };

  const applyAddedEntries = (
    entries: [string, string][],
    currentRows: EditableSkillFile[],
    refused: SkippedImportFile[],
    addedSoFar: number
  ) => {
    const working = [...currentRows];
    let added = addedSoFar;
    let runningBytes = skillBundleTotalBytes(mainContent, activeFilesRecord(working));

    for (let i = 0; i < entries.length; i++) {
      const [fileName, fileContent] = entries[i];
      const existingIdx = working.findIndex(
        (r) => !r.removed && r.path.toLowerCase() === fileName.toLowerCase()
      );
      if (existingIdx !== -1) {
        onChange(working);
        setReplacePrompt({
          name: fileName,
          content: fileContent,
          remaining: entries.slice(i + 1),
        });
        if (refused.length > 0) {
          setAddBanner({ addedCount: added, refused });
        }
        return;
      }
      const activeCount = working.filter((r) => !r.removed).length;
      if (activeCount >= MAX_SKILL_EXTRA_FILES) {
        refused.push({
          path: fileName,
          reason: `the skill already has ${MAX_SKILL_EXTRA_FILES} files.`,
        });
        continue;
      }
      const fileSize = utf8ByteLength(fileContent);
      if (runningBytes + fileSize > MAX_SKILL_TOTAL_BYTES) {
        refused.push({
          path: fileName,
          reason: `${formatKb(fileSize)} would take the skill over 256 KB.`,
        });
        continue;
      }
      const id = `f-${_nextRowId++}`;
      working.push({ id, path: fileName, content: fileContent });
      setOpenIds((prev) => new Set(prev).add(id));
      runningBytes += fileSize;
      added += 1;
    }

    onChange(working);
    if (refused.length > 0) {
      setAddBanner({ addedCount: added, refused });
    } else {
      setAddBanner(null);
    }
  };

  const handleAddFiles = async () => {
    if (disabled || isFull) return;
    setAddError(null);
    try {
      const picked = await rpc.workspaces.pickSkillCompanionFiles();
      if (!picked) return;
      const entries = Object.entries(picked.added);
      applyAddedEntries(entries, rowsRef.current, [...picked.refused], 0);
    } catch (err) {
      setAddError(failureText(err, 'Could not add files.'));
    }
  };

  const handleReplaceDecision = (replace: boolean) => {
    if (!replacePrompt) return;
    const { name, content, remaining } = replacePrompt;
    setReplacePrompt(null);
    let nextRows = rows;
    if (replace) {
      nextRows = rows.map((r) =>
        !r.removed && r.path.toLowerCase() === name.toLowerCase() ? { ...r, content } : r
      );
    }
    applyAddedEntries(remaining, nextRows, addBanner?.refused ?? [], addBanner?.addedCount ?? 0);
  };

  const startRename = (row: EditableSkillFile) => {
    cancellingRenameRef.current = false;
    setRenamingId(row.id);
    setRenameDraft(row.path);
  };

  const commitRename = (row: EditableSkillFile) => {
    if (cancellingRenameRef.current) {
      cancellingRenameRef.current = false;
      return;
    }
    const trimmed = renameDraft.trim();
    onChange(
      rows.map((r) => (r.id === row.id ? { ...r, path: trimmed, isNew: !trimmed && r.isNew } : r))
    );
    setRenamingId(null);
  };

  const cancelRename = (row: EditableSkillFile) => {
    cancellingRenameRef.current = true;
    if (row.isNew && !row.path.trim() && !row.content.trim()) {
      onChange(rows.filter((r) => r.id !== row.id));
    }
    setRenamingId(null);
    setRenameDraft('');
  };

  const toggleRemove = (row: EditableSkillFile) => {
    if (row.isNew && !row.path.trim()) {
      onChange(rows.filter((r) => r.id !== row.id));
      return;
    }
    onChange(rows.map((r) => (r.id === row.id ? { ...r, removed: !r.removed } : r)));
  };

  const sortedRows = [
    ...rows.filter((r) => !r.isNew).sort((a, b) => a.path.localeCompare(b.path)),
    ...rows.filter((r) => r.isNew),
  ];

  const limitTooltip = isFull
    ? `${fileCount} of ${MAX_SKILL_EXTRA_FILES} · ${formatKb(totalBytes)} of 256 KB in total. Remove a file to add another.`
    : undefined;

  return (
    <div className="flex flex-col gap-2 sm:col-span-2">
      <div className="flex items-center justify-between gap-2">
        <span className="text-xs font-medium text-foreground">More files</span>
        <div className="flex items-center gap-1.5">
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="h-7 px-2 text-xs"
            disabled={disabled || isFull}
            title={limitTooltip}
            onClick={handleNewFile}
          >
            <Plus className="size-3.5" />
            New file
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="h-7 px-2 text-xs"
            disabled={disabled || isFull}
            title={limitTooltip}
            onClick={() => void handleAddFiles()}
          >
            <Upload className="size-3.5" />
            Add files…
          </Button>
        </div>
      </div>

      {rows.length === 0 ? (
        <p className="text-muted-foreground text-xs">
          None yet. Add reference notes, templates or examples the agent can read when it needs
          them.
        </p>
      ) : (
        <p
          className={`text-xs ${
            isFull
              ? 'font-medium text-destructive'
              : isWarning
                ? 'text-amber-700 dark:text-amber-300'
                : 'text-muted-foreground'
          }`}
        >
          Other files the agent can read when it needs them. {fileCount} of {MAX_SKILL_EXTRA_FILES}{' '}
          · {formatKb(totalBytes)} of 256 KB in total
          {isFull ? '. Remove a file to add another.' : ''}
        </p>
      )}

      {addError && (
        <div className="rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-xs text-destructive">
          {addError}
        </div>
      )}

      {replacePrompt && (
        <div className="bg-muted/40 flex items-center justify-between gap-2 rounded-md border border-border px-3 py-2 text-xs">
          <span>
            Replace <code className="font-mono">{replacePrompt.name}</code>?
          </span>
          <div className="flex items-center gap-1.5">
            <Button
              type="button"
              size="sm"
              className="h-6 px-2 text-xs"
              onClick={() => handleReplaceDecision(true)}
            >
              Replace
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-6 px-2 text-xs"
              onClick={() => handleReplaceDecision(false)}
            >
              Keep mine
            </Button>
          </div>
        </div>
      )}

      {addBanner && (
        <div className="flex items-start justify-between gap-2 rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-900 dark:text-amber-200">
          <div className="flex flex-col gap-1">
            <span className="font-medium">
              Added {addBanner.addedCount} {addBanner.addedCount === 1 ? 'file' : 'files'}.{' '}
              {addBanner.refused.length} couldn&apos;t be added:
            </span>
            <ul className="list-disc pl-4">
              {addBanner.refused.map((item) => (
                <li key={item.path}>
                  <code className="font-mono">{item.path}</code>: {item.reason}
                </li>
              ))}
            </ul>
          </div>
          <button
            type="button"
            aria-label="Dismiss"
            className="text-amber-900/70 hover:text-amber-900 dark:text-amber-200"
            onClick={() => setAddBanner(null)}
          >
            <X className="size-3.5" />
          </button>
        </div>
      )}

      {sortedRows.length > 0 && (
        <div className="divide-y divide-border rounded-md border border-border">
          {sortedRows.map((row) => {
            const isOpen = openIds.has(row.id) && !row.removed;
            const isRenaming = renamingId === row.id && !row.removed;
            const otherPaths = rows
              .filter((other) => other.id !== row.id && !other.removed)
              .map((other) => other.path.trim());
            const pathError = row.removed
              ? null
              : validateCompanionFilePath(isRenaming ? renameDraft : row.path, otherPaths);

            return (
              <div key={row.id} className="group flex flex-col">
                <div className="flex items-center gap-2 px-3 py-2 text-xs">
                  {isRenaming ? (
                    <div className="flex min-w-0 flex-1 items-center gap-1.5">
                      <button
                        type="button"
                        aria-label={isOpen ? 'Collapse file' : 'Expand file'}
                        className="shrink-0"
                        onClick={() => toggleOpen(row.id)}
                      >
                        {isOpen ? (
                          <ChevronDown className="text-muted-foreground size-3.5 shrink-0" />
                        ) : (
                          <ChevronRight className="text-muted-foreground size-3.5 shrink-0" />
                        )}
                      </button>
                      <input
                        type="text"
                        autoFocus
                        value={renameDraft}
                        placeholder="references/notes.md"
                        onChange={(e) => {
                          setRenameDraft(e.target.value);
                        }}
                        onKeyDown={(e) => {
                          if (e.key === 'Enter') {
                            e.preventDefault();
                            commitRename(row);
                          } else if (e.key === 'Escape') {
                            e.preventDefault();
                            cancelRename(row);
                          }
                        }}
                        onBlur={() => commitRename(row)}
                        className="border-input w-full rounded border bg-background px-2 py-0.5 font-mono text-xs text-foreground"
                      />
                    </div>
                  ) : (
                    <button
                      type="button"
                      className="flex min-w-0 flex-1 items-center gap-1.5 text-left"
                      disabled={row.removed}
                      onClick={() => toggleOpen(row.id)}
                    >
                      {isOpen ? (
                        <ChevronDown className="text-muted-foreground size-3.5 shrink-0" />
                      ) : (
                        <ChevronRight className="text-muted-foreground size-3.5 shrink-0" />
                      )}
                      <span
                        className={`truncate font-mono ${
                          row.removed ? 'text-muted-foreground line-through' : 'text-foreground'
                        }`}
                      >
                        {row.path || '(unnamed file)'}
                      </span>
                    </button>
                  )}

                  {row.removed ? (
                    <div className="flex items-center gap-2">
                      <span className="text-muted-foreground text-[11px]">
                        Removed when you save.
                      </span>
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        className="h-6 px-2 text-xs"
                        disabled={disabled}
                        onClick={() => toggleRemove(row)}
                      >
                        Undo
                      </Button>
                    </div>
                  ) : (
                    <div className="flex shrink-0 items-center gap-2">
                      <span className="text-muted-foreground hidden text-[11px] sm:inline">
                        {formatKb(utf8ByteLength(row.content))}
                      </span>
                      <div
                        className={`flex items-center gap-1 ${
                          isOpen
                            ? 'opacity-100'
                            : 'opacity-0 transition-opacity group-focus-within:opacity-100 group-hover:opacity-100'
                        }`}
                      >
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          className="h-6 px-1.5 text-xs"
                          disabled={disabled}
                          onClick={() => startRename(row)}
                        >
                          Rename
                        </Button>
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          className="h-6 px-1.5 text-xs text-destructive hover:text-destructive"
                          disabled={disabled}
                          onClick={() => toggleRemove(row)}
                        >
                          Remove
                        </Button>
                      </div>
                    </div>
                  )}
                </div>

                {isRenaming && (
                  <p className="text-muted-foreground px-8 pb-1 text-[11px]">
                    Use &quot;/&quot; for folders. Text files only, such as .md, .txt, .json, .yaml
                    or .csv.
                  </p>
                )}

                {pathError && <p className="px-8 pb-2 text-[11px] text-destructive">{pathError}</p>}

                {isOpen && (
                  <div className="bg-muted/20 border-t border-border px-3 py-2">
                    <textarea
                      value={row.content}
                      disabled={disabled}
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
    </div>
  );
}
