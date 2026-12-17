import {
  classifySkillImportFile,
  DEFAULT_SKILL_LIMITS,
  formatSkillBytes,
  isExecutableSkillFile,
  skillFileTooBigMessage,
  UNSUPPORTED_SKILL_FILE_MESSAGE,
} from '@switch-console/chat-ui/model/skill-files';
import {
  isSkillHeaderRejection,
  SKILL_HEADER_MISSING_MESSAGE,
} from '@switch-console/chat-ui/model/skill-frontmatter';
import { Button } from '@switch-console/chat-ui/primitives/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@switch-console/chat-ui/primitives/dialog';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { useQuery } from '@tanstack/react-query';
import {
  AlertTriangle,
  Check,
  File as FileIcon,
  FileArchive,
  FileText,
  Folder,
  Minus,
  Upload,
  X,
} from 'lucide-react';
import { useRef, useState } from 'react';
import { getDraggedFilePaths, hasDraggedFiles } from '@renderer/lib/drag-files';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import type {
  LibrarySkillDetail,
  SkillImportConfirmation,
  SkillImportPreviewFile,
  SkillImportSkippedFile,
  SkillImportSource,
  SkillReimportConfirmation,
  SkillReimportResult,
} from '@shared/core/switch-servers/skills';
import { RpcError } from '@shared/lib/ipc/rpc-error';

function sourceDisplayLabel(
  source: SkillImportSource | { kind: 'file'; filePath: string } | null
): string {
  if (!source) return '';
  if (source.kind === 'mdText') return source.fileName;
  const raw = source.kind === 'folder' ? source.dirPath : source.filePath;
  const parts = raw.split(/[\\/]/).filter(Boolean);
  return parts[parts.length - 1] ?? raw;
}

function extractCandidatePaths(err: unknown): string[] {
  if (!(err instanceof RpcError)) return [];
  const body = err.stringField('body');
  if (!body) return [];
  try {
    const parsed = JSON.parse(body) as { detail?: { candidate_paths?: unknown } };
    const paths = parsed.detail?.candidate_paths;
    if (Array.isArray(paths)) {
      return paths.filter((p): p is string => typeof p === 'string');
    }
  } catch {
    // ignore non-JSON bodies
  }
  return [];
}

/** The server refused a SKILL.md because its header doesn't parse. */
function isHeaderRejection(err: unknown): boolean {
  if (!(err instanceof RpcError) || err.code !== 'GatewayError') return false;
  return isSkillHeaderRejection(err.stringField('code'), err.stringField('detail'));
}

function isPreviewChangedError(err: unknown): boolean {
  if (!(err instanceof RpcError)) return false;
  return err.stringField('code') === 'preview_changed';
}

function ErrorCallout({
  message,
  candidatePaths = [],
}: {
  message: string;
  candidatePaths?: string[];
}) {
  return (
    <div className="rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-xs text-destructive">
      <p>{message}</p>
      {candidatePaths.length > 0 && (
        <ul className="mt-1.5 list-disc pl-4 font-mono text-[11px]">
          {candidatePaths.map((p) => (
            <li key={p}>{p}</li>
          ))}
        </ul>
      )}
    </div>
  );
}

function PreviewFileList({
  files,
  skippedFiles,
  showAllSkipped,
  onShowAllSkipped,
}: {
  files: SkillImportPreviewFile[];
  skippedFiles: SkillImportSkippedFile[];
  showAllSkipped: boolean;
  onShowAllSkipped: () => void;
}) {
  return (
    <div className="max-h-[40vh] divide-y divide-border overflow-y-auto rounded-md border border-border text-xs">
      {(showAllSkipped ? skippedFiles : skippedFiles.slice(0, 8)).map((s) => (
        <div
          key={`skip:${s.path}`}
          className="text-muted-foreground flex items-center justify-between gap-2 px-3 py-1.5"
        >
          <span className="flex min-w-0 items-center gap-1.5 font-mono">
            <Minus className="size-3.5 shrink-0" />
            <span className="truncate">{s.path}</span>
          </span>
          <span className="shrink-0 text-[11px]">{s.reason}</span>
        </div>
      ))}
      {!showAllSkipped && skippedFiles.length > 8 && (
        <button
          type="button"
          className="text-muted-foreground w-full px-3 py-1.5 text-left text-[11px] hover:text-foreground"
          onClick={onShowAllSkipped}
        >
          and {skippedFiles.length - 8} more left out
        </button>
      )}
      {files.map((f) => (
        <div key={f.path} className="flex items-center justify-between gap-2 px-3 py-1.5">
          <span className="flex min-w-0 items-center gap-1.5 font-mono text-foreground">
            <Check className="size-3.5 shrink-0 text-emerald-600" />
            <span className="truncate">{f.path}</span>
            {(f.runnable || isExecutableSkillFile(f.path)) && (
              <span className="shrink-0 rounded bg-amber-500/15 px-1.5 py-0.5 font-sans text-[10px] font-medium text-amber-800 emdark:text-amber-200">
                Runnable
              </span>
            )}
          </span>
          <span className="text-muted-foreground shrink-0">{formatSkillBytes(f.sizeBytes)}</span>
        </div>
      ))}
    </div>
  );
}

type FailedPick = { kind: 'md' | 'zip' | 'folder' | 'file'; name: string; meta: string };

const FAILED_PICK_META = {
  md: 'Markdown file',
  zip: 'Zip archive',
  folder: 'Folder',
  file: 'File',
};
const FAILED_PICK_ICON = { md: FileText, zip: FileArchive, folder: Folder, file: FileIcon };

/** What a refused pick shows in the drop zone. Console knows a file's size
 * only when it was dropped; a pick from the dialog shows its kind instead. */
function describePick(
  source: SkillImportSource | { kind: 'file'; filePath: string },
  sizeBytes?: number
): FailedPick {
  const kind = source.kind === 'mdText' ? 'md' : source.kind;
  return {
    kind,
    name: sourceDisplayLabel(source),
    meta:
      sizeBytes !== undefined && kind !== 'folder'
        ? formatSkillBytes(sizeBytes)
        : FAILED_PICK_META[kind],
  };
}

function ChooseLinks({
  onChooseFolder,
  onChooseFile,
}: {
  onChooseFolder: () => void;
  onChooseFile: () => void;
}) {
  return (
    <>
      <button type="button" className="text-primary hover:underline" onClick={onChooseFolder}>
        choose a folder
      </button>
      <span>·</span>
      <button type="button" className="text-primary hover:underline" onClick={onChooseFile}>
        choose a file
      </button>
    </>
  );
}

/** The drop zone after a pick was refused: what was picked, a × to clear it,
 * and the same ways to pick again. */
function FailedPickCard({
  failed,
  onClear,
  onChooseFolder,
  onChooseFile,
}: {
  failed: FailedPick;
  onClear: () => void;
  onChooseFolder: () => void;
  onChooseFile: () => void;
}) {
  const Icon = FAILED_PICK_ICON[failed.kind];
  return (
    <div className="flex w-full flex-col gap-2.5 text-left">
      <div className="flex items-center gap-3">
        <span className="flex size-9 shrink-0 items-center justify-center rounded-md bg-[var(--jade-4)] text-[var(--jade-11)]">
          <Icon className="size-[18px]" />
        </span>
        <span className="flex min-w-0 flex-1 flex-col">
          <span className="truncate font-mono text-sm font-medium text-foreground">
            {failed.name}
          </span>
          <span className="text-xs text-foreground-muted">{failed.meta}</span>
        </span>
        <button
          type="button"
          aria-label="Clear selection"
          title="Clear selection"
          className="hover:bg-muted rounded p-1 text-foreground-muted hover:text-foreground"
          onClick={onClear}
        >
          <X className="size-4" />
        </button>
      </div>
      <div className="flex items-center gap-1.5 border-t border-border/60 pt-2 text-xs text-foreground-muted">
        <span>Drop another item, or</span>
        <ChooseLinks onChooseFolder={onChooseFolder} onChooseFile={onChooseFile} />
      </div>
    </div>
  );
}

export function SkillImportDialog({
  workspaceId,
  reimportTarget,
  onClose,
  onImported,
  onReimported,
}: {
  workspaceId: string;
  reimportTarget?: {
    id: string;
    title: string;
    slug: string;
  } | null;
  onClose: () => void;
  onImported?: (skill: LibrarySkillDetail) => void;
  onReimported?: (result: SkillReimportResult) => void;
}) {
  const [target, setTarget] = useState(reimportTarget ?? null);
  const isReimport = target !== null;

  const limitsQuery = useQuery({
    queryKey: ['skills-limits', workspaceId],
    queryFn: () => rpc.workspaces.getSkillLimits({ workspaceId }),
  });
  const limits = limitsQuery.data ?? DEFAULT_SKILL_LIMITS;

  const [source, setSource] = useState<SkillImportSource | null>(null);
  const [busy, setBusy] = useState(false);
  const [savingStep2, setSavingStep2] = useState(false);
  const [dragOver, setDragOver] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [candidatePaths, setCandidatePaths] = useState<string[]>([]);
  const [importPreview, setImportPreview] = useState<SkillImportConfirmation | null>(null);
  const [reimportPreview, setReimportPreview] = useState<SkillReimportConfirmation | null>(null);
  const [showAllSkipped, setShowAllSkipped] = useState(false);
  // What was picked when it was refused, shown in the drop zone above the error.
  const [failed, setFailed] = useState<FailedPick | null>(null);

  // Track dialog dismissal & active request generation so Cancel aborts in-flight
  // completions and never navigates after the dialog has closed.
  const closedRef = useRef(false);
  const reqIdRef = useRef(0);

  const handleClose = () => {
    if (savingStep2) return;
    closedRef.current = true;
    reqIdRef.current += 1;
    onClose();
  };

  const forceClose = () => {
    closedRef.current = true;
    reqIdRef.current += 1;
    onClose();
  };

  const effectiveSource: SkillImportSource | null = source;
  const shownFailure = error ? failed : null;

  /** Refuse what was picked: step 1 shows the error and the picked item, and
   * the drop zone takes another pick straight away. */
  const refuse = (message: string, what: FailedPick | null, paths: string[] = []) => {
    setSource(null);
    setError(message);
    setFailed(what);
    setCandidatePaths(paths);
  };

  /** Back from a preview: an empty step 1. */
  const backToStart = () => {
    setSource(null);
    setError(null);
    setFailed(null);
    setCandidatePaths([]);
  };

  /** Check a picked source straight away through the server's preview (the
   * main process refuses a lone .md with no header first). Success opens the
   * preview; anything else stays on step 1. */
  const checkSource = async (picked: SkillImportSource, sizeBytes?: number) => {
    const reqId = ++reqIdRef.current;
    const what = describePick(picked, sizeBytes);
    setBusy(true);
    setSource(null);
    setError(null);
    setFailed(null);
    setCandidatePaths([]);
    const stale = () => closedRef.current || reqIdRef.current !== reqId;
    // These catch a header the server read differently and found no
    // description in.
    const isMd = picked.kind === 'md' || picked.kind === 'mdText';
    try {
      if (isReimport && target) {
        const outcome = await rpc.workspaces.reimportSkill({
          workspaceId,
          skillId: target.id,
          source: picked,
          confirm: false,
        });
        if (stale()) return;
        if (isMd && outcome.kind === 'confirmation' && outcome.confirmation.descriptionPreserved) {
          refuse(SKILL_HEADER_MISSING_MESSAGE, what);
          return;
        }
        setSource(picked);
        if (outcome.kind === 'confirmation') {
          setReimportPreview(outcome.confirmation);
          setShowAllSkipped(false);
        } else {
          onReimported?.(outcome.result);
          handleClose();
        }
      } else {
        const outcome = await rpc.workspaces.importSkill({
          workspaceId,
          source: picked,
          preview: true,
        });
        if (stale()) return;
        if (isMd && outcome.kind === 'confirmation' && !outcome.confirmation.description) {
          refuse(SKILL_HEADER_MISSING_MESSAGE, what);
          return;
        }
        setSource(picked);
        if (outcome.kind === 'confirmation') {
          setImportPreview(outcome.confirmation);
          setShowAllSkipped(false);
        } else {
          onImported?.(outcome.skill);
          handleClose();
        }
      }
    } catch (err) {
      if (stale()) return;
      if (isMd && isHeaderRejection(err)) {
        refuse(SKILL_HEADER_MISSING_MESSAGE, what);
        return;
      }
      refuse(failureText(err, 'Could not read that skill.'), what, extractCandidatePaths(err));
    } finally {
      if (!closedRef.current && reqIdRef.current === reqId) {
        setBusy(false);
      }
    }
  };

  const pickFilePath = (filePath: string, sizeBytes?: number) => {
    const kind = classifySkillImportFile(filePath);
    if (!kind) {
      refuse(UNSUPPORTED_SKILL_FILE_MESSAGE, describePick({ kind: 'file', filePath }, sizeBytes));
      return;
    }
    void checkSource({ kind, filePath }, sizeBytes);
  };

  const handleChooseFolder = async () => {
    if (busy) return;
    const dirPath = await rpc.workspaces.pickSkillFolder();
    if (dirPath && !closedRef.current) void checkSource({ kind: 'folder', dirPath });
  };

  const handleChooseFile = async () => {
    if (busy) return;
    const filePath = await rpc.workspaces.pickSkillFile();
    if (filePath && !closedRef.current) pickFilePath(filePath);
  };

  /** A dropped .md is read here and sent as text, so the main process never
   * opens a dropped path: it imports from any folder, hidden ones included. */
  const dropMarkdown = async (file: File) => {
    const what = describePick({ kind: 'md', filePath: file.name }, file.size);
    if (file.size > limits.maxSkillBytes) {
      refuse(skillFileTooBigMessage(limits.maxSkillBytes), what);
      return;
    }
    // A pick made while this file is read takes over: its check bumps reqId.
    const reqId = ++reqIdRef.current;
    const stale = () => closedRef.current || reqIdRef.current !== reqId;
    let text: string;
    try {
      text = await file.text();
    } catch {
      if (!stale()) {
        refuse("Switch Console couldn't read that file. Use choose a file instead.", what);
      }
      return;
    }
    if (!stale()) void checkSource({ kind: 'mdText', fileName: file.name, text }, file.size);
  };

  const handleDrop = (e: React.DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    setDragOver(false);
    if (busy || !hasDraggedFiles(e.dataTransfer)) return;
    const dropped = e.dataTransfer.files[0];
    const entry = e.dataTransfer.items?.[0]?.webkitGetAsEntry?.() ?? null;
    if (dropped && !entry?.isDirectory && classifySkillImportFile(dropped.name) === 'md') {
      void dropMarkdown(dropped);
      return;
    }
    const paths = getDraggedFilePaths(e.dataTransfer);
    const droppedPath = paths[0];
    if (!droppedPath) {
      // Electron gives no path for some drag sources. Say so rather than
      // leaving the dialog looking as if nothing happened.
      refuse(
        "Switch Console couldn't read what was dropped. Use choose a folder or choose a file instead.",
        dropped ? describePick({ kind: 'file', filePath: dropped.name }, dropped.size) : null
      );
      return;
    }
    if (entry?.isFile || (!entry?.isDirectory && classifySkillImportFile(droppedPath))) {
      pickFilePath(droppedPath, e.dataTransfer.files[0]?.size);
    } else {
      void checkSource({ kind: 'folder', dirPath: droppedPath });
    }
  };

  const handleSwitchToReimport = async (existingSkillId: string, existingSlug: string) => {
    if (!effectiveSource || savingStep2) return;
    const reqId = ++reqIdRef.current;
    setBusy(true);
    setError(null);
    setCandidatePaths([]);
    try {
      const outcome = await rpc.workspaces.reimportSkill({
        workspaceId,
        skillId: existingSkillId,
        source: effectiveSource,
        confirm: false,
      });
      if (closedRef.current || reqIdRef.current !== reqId) return;
      setTarget({
        id: existingSkillId,
        title: importPreview?.title || existingSlug,
        slug: existingSlug,
      });
      setImportPreview(null);
      setShowAllSkipped(false);
      if (outcome.kind === 'confirmation') {
        setReimportPreview(outcome.confirmation);
      } else {
        onReimported?.(outcome.result);
        forceClose();
      }
    } catch (err) {
      if (closedRef.current || reqIdRef.current !== reqId) return;
      setError(failureText(err, 'Could not prepare re-import.'));
    } finally {
      if (!closedRef.current && reqIdRef.current === reqId) {
        setBusy(false);
      }
    }
  };

  const handleConfirmImport = async () => {
    if (!effectiveSource || !importPreview) return;
    const reqId = ++reqIdRef.current;
    setBusy(true);
    setSavingStep2(true);
    setError(null);
    try {
      const outcome = await rpc.workspaces.importSkill({
        workspaceId,
        source: effectiveSource,
        preview: false,
        confirm: true,
        confirmSkipped: true,
        previewSha256: importPreview.previewSha256,
      });
      if (closedRef.current || reqIdRef.current !== reqId) return;
      if (outcome.kind === 'created') {
        onImported?.(outcome.skill);
        forceClose();
      }
    } catch (err) {
      if (closedRef.current || reqIdRef.current !== reqId) return;
      if (isPreviewChangedError(err)) {
        setImportPreview(null);
        refuse(
          failureText(err, 'Could not import skill.'),
          effectiveSource ? describePick(effectiveSource) : null
        );
      } else {
        setError(failureText(err, 'Could not import skill.'));
      }
    } finally {
      if (!closedRef.current && reqIdRef.current === reqId) {
        setBusy(false);
        setSavingStep2(false);
      }
    }
  };

  const handleConfirmReimport = async () => {
    if (!effectiveSource || !target || !reimportPreview) return;
    const reqId = ++reqIdRef.current;
    setBusy(true);
    setSavingStep2(true);
    setError(null);
    try {
      const outcome = await rpc.workspaces.reimportSkill({
        workspaceId,
        skillId: target.id,
        source: effectiveSource,
        confirm: true,
        previewSha256: reimportPreview.previewSha256,
      });
      if (closedRef.current || reqIdRef.current !== reqId) return;
      if (outcome.kind === 'updated') {
        onReimported?.(outcome.result);
        forceClose();
      }
    } catch (err) {
      if (closedRef.current || reqIdRef.current !== reqId) return;
      if (isPreviewChangedError(err)) {
        setReimportPreview(null);
        refuse(
          failureText(err, 'Could not replace skill.'),
          effectiveSource ? describePick(effectiveSource) : null
        );
      } else {
        setError(failureText(err, 'Could not replace skill.'));
      }
    } finally {
      if (!closedRef.current && reqIdRef.current === reqId) {
        setBusy(false);
        setSavingStep2(false);
      }
    }
  };

  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !savingStep2) handleClose();
      }}
    >
      <DialogContent className="flex max-h-[85vh] max-w-lg flex-col overflow-hidden p-0">
        {!importPreview && !reimportPreview ? (
          <div className="flex min-h-0 flex-1 flex-col">
            <DialogHeader
              showCloseButton={!savingStep2}
              className="flex-col items-start gap-1 text-left"
            >
              <DialogTitle>
                {isReimport ? `Re-import "${target.title}"` : 'Import a skill'}
              </DialogTitle>
              <DialogDescription>
                Up to {formatSkillBytes(limits.uploadMaxBytes)}.
              </DialogDescription>
            </DialogHeader>
            <div className="flex flex-col gap-4 overflow-y-auto px-6 pb-5">
              <div
                aria-busy={busy}
                onDragOver={(e) => {
                  if (hasDraggedFiles(e.dataTransfer)) {
                    e.preventDefault();
                    if (!busy) setDragOver(true);
                  }
                }}
                onDragLeave={() => setDragOver(false)}
                onDrop={handleDrop}
                className={`flex flex-col items-center gap-2 rounded-lg border text-center transition-colors ${
                  shownFailure ? 'px-3 py-3' : 'px-4 py-6'
                } ${
                  dragOver
                    ? 'border-dashed border-[var(--jade-8)] bg-[var(--jade-3)]'
                    : shownFailure
                      ? 'border-solid border-[var(--jade-8)] bg-[var(--jade-3)]'
                      : 'bg-muted/20 border-dashed border-border'
                }`}
              >
                {busy ? (
                  <>
                    <Spinner className="text-foreground-muted" aria-label="Reading files" />
                    <p className="text-sm font-medium text-foreground">Reading files…</p>
                  </>
                ) : shownFailure ? (
                  <FailedPickCard
                    failed={shownFailure}
                    onClear={backToStart}
                    onChooseFolder={() => void handleChooseFolder()}
                    onChooseFile={() => void handleChooseFile()}
                  />
                ) : (
                  <>
                    <Upload className="size-5 text-foreground-muted" />
                    <p className="text-sm font-medium text-foreground">
                      Drop a folder, a .zip or a skill&apos;s .md file here
                    </p>
                    <div className="flex items-center gap-1.5 text-xs text-foreground-muted">
                      <span>or</span>
                      <ChooseLinks
                        onChooseFolder={() => void handleChooseFolder()}
                        onChooseFile={() => void handleChooseFile()}
                      />
                    </div>
                  </>
                )}
              </div>

              {error && <ErrorCallout message={error} candidatePaths={candidatePaths} />}

              <div className="flex justify-end gap-2 pt-1">
                <Button type="button" variant="outline" size="sm" onClick={handleClose}>
                  Cancel
                </Button>
              </div>
            </div>
          </div>
        ) : importPreview ? (
          <div className="flex min-h-0 flex-1 flex-col">
            <DialogHeader
              showCloseButton={!savingStep2}
              className="flex-col items-start gap-1 text-left"
            >
              <DialogTitle>Import &quot;{importPreview.suggestedSlug}&quot;</DialogTitle>
              <DialogDescription className="truncate">
                From {sourceDisplayLabel(effectiveSource)}
              </DialogDescription>
            </DialogHeader>
            <div className="flex min-h-0 flex-1 flex-col gap-4 px-6 pb-5">
              <div className="bg-muted/20 rounded-lg border border-border p-3">
                <div className="flex items-center gap-2">
                  <span className="text-sm font-medium text-foreground">{importPreview.title}</span>
                  <span className="text-muted-foreground font-mono text-xs">
                    {importPreview.suggestedSlug}
                  </span>
                </div>
                {importPreview.description && (
                  <p className="text-muted-foreground mt-1 text-xs">{importPreview.description}</p>
                )}
              </div>

              <p className="text-xs text-foreground">
                {importPreview.files.length} {importPreview.files.length === 1 ? 'file' : 'files'}{' '}
                will be imported ({formatSkillBytes(importPreview.totalSizeBytes)}).
                {importPreview.skippedFiles.length > 0 &&
                  ` ${importPreview.skippedFiles.length} ${importPreview.skippedFiles.length === 1 ? 'file' : 'files'} will be left out.`}
              </p>

              <PreviewFileList
                files={importPreview.files}
                skippedFiles={importPreview.skippedFiles}
                showAllSkipped={showAllSkipped}
                onShowAllSkipped={() => setShowAllSkipped(true)}
              />

              {importPreview.existingSkillId && (
                <div className="rounded-md border border-blue-500/40 bg-blue-500/10 px-3 py-2 text-xs text-blue-950 emdark:text-blue-100">
                  You already have a skill called{' '}
                  <span className="font-mono">{importPreview.slug}</span>, so this one will be{' '}
                  <span className="font-mono">{importPreview.suggestedSlug}</span>.{' '}
                  <button
                    type="button"
                    disabled={busy}
                    className="font-medium underline disabled:cursor-not-allowed disabled:opacity-50"
                    onClick={() =>
                      void handleSwitchToReimport(
                        importPreview.existingSkillId as string,
                        importPreview.slug
                      )
                    }
                  >
                    Replace mine instead…
                  </button>
                </div>
              )}

              {error && <ErrorCallout message={error} />}

              <div className="flex items-center justify-between pt-1">
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  disabled={busy}
                  onClick={() => {
                    setImportPreview(null);
                    backToStart();
                  }}
                >
                  ← Back
                </Button>
                <div className="flex items-center gap-2">
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={savingStep2}
                    onClick={handleClose}
                  >
                    Cancel
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    disabled={busy}
                    onClick={() => void handleConfirmImport()}
                  >
                    {busy
                      ? 'Importing…'
                      : `Import ${importPreview.files.length} ${importPreview.files.length === 1 ? 'file' : 'files'}`}
                  </Button>
                </div>
              </div>
            </div>
          </div>
        ) : reimportPreview ? (
          <div className="flex min-h-0 flex-1 flex-col">
            <DialogHeader
              showCloseButton={!savingStep2}
              className="flex-col items-start gap-1 text-left"
            >
              <DialogTitle>Replace &quot;{reimportPreview.title}&quot;?</DialogTitle>
              <DialogDescription>
                All its files will be replaced with the {reimportPreview.fileCount}{' '}
                {reimportPreview.fileCount === 1 ? 'file' : 'files'} from{' '}
                {sourceDisplayLabel(effectiveSource)}.
              </DialogDescription>
            </DialogHeader>
            <div className="flex min-h-0 flex-1 flex-col gap-4 px-6 pb-5">
              {reimportPreview.editedSinceImport && (
                <div className="flex items-start gap-2 rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-950 emdark:text-amber-100">
                  <AlertTriangle className="mt-0.5 size-3.5 shrink-0" />
                  <span>
                    This skill was changed after it was imported. Those changes will be lost.
                  </span>
                </div>
              )}

              <ul className="list-disc space-y-1.5 pl-5 text-xs text-foreground">
                <li>
                  {reimportPreview.diff.changed}{' '}
                  {reimportPreview.diff.changed === 1 ? 'file changes' : 'files change'},{' '}
                  {reimportPreview.diff.added} {reimportPreview.diff.added === 1 ? 'is' : 'are'} new
                  and {reimportPreview.diff.removed}{' '}
                  {reimportPreview.diff.removed === 1 ? 'is' : 'are'} removed.
                  {reimportPreview.skippedFiles.length > 0 && (
                    <>
                      {' '}
                      {reimportPreview.skippedFiles.length}{' '}
                      {reimportPreview.skippedFiles.length === 1 ? 'file' : 'files'} will be left
                      out.
                    </>
                  )}
                </li>
                <li>
                  {reimportPreview.attachedAgents.length === 0
                    ? "It isn't attached to any agent."
                    : `It stays attached to ${reimportPreview.attachedAgents.map((a) => a.displayName || a.name).join(', ')}.`}
                </li>
                <li>
                  It keeps the short name <span className="font-mono">{reimportPreview.slug}</span>.
                  {reimportPreview.renamedFrom && (
                    <>
                      {' '}
                      The new SKILL.md calls it{' '}
                      <span className="font-mono">{reimportPreview.renamedFrom}</span>; Switch
                      changes that back.
                    </>
                  )}
                </li>
                {reimportPreview.descriptionPreserved && (
                  <li>The new SKILL.md has no description; Switch keeps your current one.</li>
                )}
              </ul>

              <PreviewFileList
                files={reimportPreview.files}
                skippedFiles={reimportPreview.skippedFiles}
                showAllSkipped={showAllSkipped}
                onShowAllSkipped={() => setShowAllSkipped(true)}
              />

              {error && <ErrorCallout message={error} />}

              <div className="flex items-center justify-between pt-1">
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  disabled={busy}
                  onClick={() => {
                    setReimportPreview(null);
                    setTarget(reimportTarget ?? null);
                    backToStart();
                  }}
                >
                  ← Back
                </Button>
                <div className="flex items-center gap-2">
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={savingStep2}
                    onClick={handleClose}
                  >
                    Cancel
                  </Button>
                  <Button
                    type="button"
                    variant="destructive"
                    size="sm"
                    disabled={busy}
                    onClick={() => void handleConfirmReimport()}
                  >
                    {busy ? 'Replacing…' : 'Replace skill'}
                  </Button>
                </div>
              </div>
            </div>
          </div>
        ) : null}
      </DialogContent>
    </Dialog>
  );
}
