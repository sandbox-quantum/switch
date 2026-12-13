import {
  formatSkillApiError,
  formatSkillBytes,
  splitTrustBlockedError,
} from '@switch-console/chat-ui/model/skill-files';
import { Button } from '@switch-console/chat-ui/primitives/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@switch-console/chat-ui/primitives/dialog';
import { useQuery } from '@tanstack/react-query';
import { AlertTriangle, Check, Minus, Upload } from 'lucide-react';
import { useRef, useState } from 'react';
import { getDraggedFilePaths, hasDraggedFiles } from '@renderer/lib/drag-files';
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

function sourceDisplayLabel(source: SkillImportSource | null, sourceUrl?: string | null): string {
  if (sourceUrl) return sourceUrl.replace(/^https?:\/\//, '');
  if (!source) return '';
  if (source.kind === 'github') return source.url.replace(/^https?:\/\//, '');
  const raw = source.kind === 'zip' ? source.filePath : source.dirPath;
  const parts = raw.split(/[\\/]/).filter(Boolean);
  return parts[parts.length - 1] ?? raw;
}

function ErrorCallout({ message }: { message: string }) {
  const trust = splitTrustBlockedError(message);
  return (
    <div className="rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-xs text-destructive">
      {trust ? (
        <>
          <p className="font-semibold">{trust.headline}</p>
          {trust.body && <p className="mt-1">{trust.body}</p>}
        </>
      ) : (
        message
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
          </span>
          <span className="text-muted-foreground shrink-0">{formatSkillBytes(f.sizeBytes)}</span>
        </div>
      ))}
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
    sourceUrl: string | null;
  } | null;
  onClose: () => void;
  onImported?: (skill: LibrarySkillDetail) => void;
  onReimported?: (result: SkillReimportResult) => void;
}) {
  const [target, setTarget] = useState(reimportTarget ?? null);
  const isReimport = target !== null;

  const settingsQuery = useQuery({
    queryKey: ['skills-settings', workspaceId],
    queryFn: () => rpc.workspaces.getWorkspaceSkillsSettings({ workspaceId }),
  });

  const settings = settingsQuery.data;
  const serverFlagOn = settings?.serverFlagEnabled === true;
  const orgOn = settings?.orgGithubImportEnabled !== false;
  const wsOn = settings?.workspaceGithubImportEnabled !== false;
  const githubAvailable = serverFlagOn && orgOn && wsOn;

  const [source, setSource] = useState<SkillImportSource | null>(
    target?.sourceUrl ? { kind: 'github', url: target.sourceUrl } : null
  );
  const [githubUrl, setGithubUrl] = useState(target?.sourceUrl ?? '');
  const [busy, setBusy] = useState(false);
  const [savingStep2, setSavingStep2] = useState(false);
  const [dragOver, setDragOver] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [importPreview, setImportPreview] = useState<SkillImportConfirmation | null>(null);
  const [reimportPreview, setReimportPreview] = useState<SkillReimportConfirmation | null>(null);
  const [showAllSkipped, setShowAllSkipped] = useState(false);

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

  const effectiveSource: SkillImportSource | null =
    source && source.kind !== 'github'
      ? source
      : githubAvailable && githubUrl.trim()
        ? { kind: 'github', url: githubUrl.trim() }
        : null;

  const handleChooseFolder = async () => {
    const dirPath = await rpc.workspaces.pickSkillFolder();
    if (dirPath && !closedRef.current) {
      setSource({ kind: 'folder', dirPath });
      setError(null);
    }
  };

  const handleChooseZip = async () => {
    const filePath = await rpc.workspaces.pickSkillZip();
    if (filePath && !closedRef.current) {
      setSource({ kind: 'zip', filePath });
      setError(null);
    }
  };

  const handleDrop = (e: React.DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    setDragOver(false);
    if (!hasDraggedFiles(e.dataTransfer)) return;
    const paths = getDraggedFilePaths(e.dataTransfer);
    const droppedPath = paths[0];
    if (!droppedPath) return;
    if (droppedPath.toLowerCase().endsWith('.zip')) {
      setSource({ kind: 'zip', filePath: droppedPath });
    } else {
      setSource({ kind: 'folder', dirPath: droppedPath });
    }
    setError(null);
  };

  const handleContinue = async () => {
    if (!effectiveSource) return;
    const reqId = ++reqIdRef.current;
    setBusy(true);
    setError(null);
    try {
      if (isReimport && target) {
        const outcome = await rpc.workspaces.reimportSkill({
          workspaceId,
          skillId: target.id,
          source: effectiveSource,
          confirm: false,
        });
        if (closedRef.current || reqIdRef.current !== reqId) return;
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
          source: effectiveSource,
          preview: true,
        });
        if (closedRef.current || reqIdRef.current !== reqId) return;
        if (outcome.kind === 'confirmation') {
          setImportPreview(outcome.confirmation);
          setShowAllSkipped(false);
        } else {
          onImported?.(outcome.skill);
          handleClose();
        }
      }
    } catch (err) {
      if (closedRef.current || reqIdRef.current !== reqId) return;
      setError(formatSkillApiError(err, 'Could not read that skill.'));
    } finally {
      if (!closedRef.current && reqIdRef.current === reqId) {
        setBusy(false);
      }
    }
  };

  const handleSwitchToReimport = async (existingSkillId: string, existingSlug: string) => {
    if (!effectiveSource) return;
    const reqId = ++reqIdRef.current;
    setBusy(true);
    setError(null);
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
        sourceUrl: importPreview?.sourceUrl ?? null,
      });
      setImportPreview(null);
      setShowAllSkipped(false);
      if (outcome.kind === 'confirmation') {
        setReimportPreview(outcome.confirmation);
      }
    } catch (err) {
      if (closedRef.current || reqIdRef.current !== reqId) return;
      setError(formatSkillApiError(err, 'Could not prepare re-import.'));
    } finally {
      if (!closedRef.current && reqIdRef.current === reqId) {
        setBusy(false);
      }
    }
  };

  const handleConfirmImport = async () => {
    if (!effectiveSource) return;
    const reqId = ++reqIdRef.current;
    setBusy(true);
    setSavingStep2(true);
    setError(null);
    try {
      const outcome = await rpc.workspaces.importSkill({
        workspaceId,
        source: effectiveSource,
        preview: false,
        confirmSkipped: true,
      });
      if (closedRef.current || reqIdRef.current !== reqId) return;
      if (outcome.kind === 'created') {
        onImported?.(outcome.skill);
        forceClose();
      }
    } catch (err) {
      if (closedRef.current || reqIdRef.current !== reqId) return;
      setError(formatSkillApiError(err, 'Could not import skill.'));
    } finally {
      if (!closedRef.current && reqIdRef.current === reqId) {
        setBusy(false);
        setSavingStep2(false);
      }
    }
  };

  const handleConfirmReimport = async () => {
    if (!effectiveSource || !target) return;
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
      });
      if (closedRef.current || reqIdRef.current !== reqId) return;
      if (outcome.kind === 'updated') {
        onReimported?.(outcome.result);
        forceClose();
      }
    } catch (err) {
      if (closedRef.current || reqIdRef.current !== reqId) return;
      setError(formatSkillApiError(err, 'Could not replace skill.'));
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
                {githubAvailable
                  ? 'Switch keeps a copy. It remembers where it came from, but never updates by itself.'
                  : 'Switch keeps a copy of the files.'}
              </DialogDescription>
            </DialogHeader>
            <div className="flex flex-col gap-4 overflow-y-auto px-6 pb-5">
              <div
                onDragOver={(e) => {
                  if (hasDraggedFiles(e.dataTransfer)) {
                    e.preventDefault();
                    setDragOver(true);
                  }
                }}
                onDragLeave={() => setDragOver(false)}
                onDrop={handleDrop}
                className={`flex flex-col items-center gap-2 rounded-lg border border-dashed px-4 py-6 text-center transition-colors ${
                  dragOver ? 'border-primary bg-primary/5' : 'bg-muted/20 border-border'
                }`}
              >
                <Upload className="size-5 text-foreground-muted" />
                <p className="text-sm font-medium text-foreground">Drop a folder or a .zip here</p>
                <div className="flex items-center gap-1.5 text-xs text-foreground-muted">
                  <span>or</span>
                  <button
                    type="button"
                    className="text-primary hover:underline"
                    onClick={() => void handleChooseFolder()}
                  >
                    choose a folder
                  </button>
                  <span>·</span>
                  <button
                    type="button"
                    className="text-primary hover:underline"
                    onClick={() => void handleChooseZip()}
                  >
                    choose a zip
                  </button>
                </div>
                {source && source.kind !== 'github' && (
                  <p className="bg-muted mt-1 rounded px-2 py-0.5 font-mono text-xs text-foreground">
                    Selected: {sourceDisplayLabel(source)}
                  </p>
                )}
              </div>

              {settingsQuery.isError && (
                <ErrorCallout
                  message={formatSkillApiError(
                    settingsQuery.error,
                    'Could not load workspace GitHub import settings.'
                  )}
                />
              )}

              {serverFlagOn && !orgOn && (
                <p className="text-muted-foreground text-xs">
                  Importing from GitHub is turned off for your organization.
                </p>
              )}
              {serverFlagOn && orgOn && !wsOn && (
                <p className="text-muted-foreground text-xs">
                  Importing from GitHub is turned off for this workspace.
                </p>
              )}

              {githubAvailable && (
                <>
                  <div className="flex items-center gap-3 text-xs text-foreground-muted">
                    <div className="h-px flex-1 bg-border" />
                    <span>or</span>
                    <div className="h-px flex-1 bg-border" />
                  </div>

                  <label className="flex flex-col gap-1.5 text-xs font-medium text-foreground">
                    GitHub link
                    <input
                      type="url"
                      value={githubUrl}
                      placeholder="https://github.com/…"
                      onChange={(e) => {
                        setGithubUrl(e.target.value);
                        setSource(null);
                        setError(null);
                      }}
                      className="border-input rounded-md border bg-background px-3 py-2 font-mono text-xs text-foreground"
                    />
                    <span className="text-muted-foreground font-normal">
                      A public repo, a folder in one, or a single SKILL.md.
                    </span>
                  </label>
                </>
              )}

              {error && <ErrorCallout message={error} />}

              <div className="flex justify-end gap-2 pt-1">
                <Button type="button" variant="outline" size="sm" onClick={handleClose}>
                  Cancel
                </Button>
                <Button
                  type="button"
                  size="sm"
                  disabled={busy || !effectiveSource}
                  onClick={() => void handleContinue()}
                >
                  {busy
                    ? effectiveSource?.kind === 'github'
                      ? 'Fetching from GitHub…'
                      : 'Reading files…'
                    : 'Continue'}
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
                From {sourceDisplayLabel(effectiveSource, importPreview.sourceUrl)}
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
                <div className="rounded-md border border-blue-500/40 bg-blue-500/10 px-3 py-2 text-xs text-blue-950 dark:text-blue-100">
                  You already have a skill called{' '}
                  <span className="font-mono">{importPreview.slug}</span>, so this one will be{' '}
                  <span className="font-mono">{importPreview.suggestedSlug}</span>.{' '}
                  <button
                    type="button"
                    className="font-medium underline"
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
                    setError(null);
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
                {sourceDisplayLabel(effectiveSource, reimportPreview.sourceUrl)}.
              </DialogDescription>
            </DialogHeader>
            <div className="flex min-h-0 flex-1 flex-col gap-4 px-6 pb-5">
              {reimportPreview.editedSinceImport && (
                <div className="flex items-start gap-2 rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-950 dark:text-amber-100">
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
                    setError(null);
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
