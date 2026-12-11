import { Button } from '@switch-console/chat-ui/primitives/button';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from '@switch-console/chat-ui/primitives/dialog';
import { useQuery } from '@tanstack/react-query';
import { ArrowLeft, Check, FileArchive, FolderOpen } from 'lucide-react';
import { useRef, useState } from 'react';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import type {
  LibrarySkillDetail,
  PickedSkillFolder,
  PickedSkillZip,
  PreviewImportFile,
  SkillImportInput,
  SkillImportResult,
  SkillReimportInput,
  SkillReimportResult,
  SkippedImportFile,
} from '@shared/core/switch-servers/skills';
import { RpcError } from '@shared/lib/ipc/rpc-error';

type SourceChoice =
  | { kind: 'folder'; picked: PickedSkillFolder }
  | { kind: 'zip'; picked: PickedSkillZip }
  | { kind: 'github'; url: string };

const MAX_VISIBLE_SKIPPED = 8;

function extractGatewayCode(err: unknown): string | null {
  if (err instanceof RpcError && err.code === 'GatewayError') {
    return err.stringField('code') ?? null;
  }
  return null;
}

function extractGatewayStatus(err: unknown): number | null {
  if (err instanceof RpcError && err.code === 'GatewayError') {
    return err.numberField('status') ?? null;
  }
  return null;
}

function extractCandidatePaths(err: unknown): string[] {
  if (!(err instanceof RpcError) || err.code !== 'GatewayError') return [];
  const rawBody = err.stringField('body');
  if (!rawBody) return [];
  try {
    const parsed = JSON.parse(rawBody) as { detail?: { candidate_paths?: unknown } };
    const paths = parsed.detail?.candidate_paths;
    if (Array.isArray(paths)) {
      return paths.filter((p): p is string => typeof p === 'string' && p.length > 0);
    }
  } catch {
    return [];
  }
  return [];
}

function formatImportError(err: unknown, fallback: string): string {
  const code = extractGatewayCode(err);
  if (code === 'skill_md_missing' || code === 'missing_skill_md') {
    return "There's no SKILL.md in that folder.";
  }
  return failureText(err, fallback);
}

function buildCandidateGithubUrl(baseUrl: string, candidatePath: string): string {
  const cleaned = baseUrl.trim().replace(/\/+$/, '');
  const cleanPath = candidatePath.replace(/^\/+/, '');
  const treeMatch = cleaned.match(
    /^(https:\/\/github\.com\/[^/]+\/[^/]+)\/tree\/([^/]+)(?:\/(.*))?$/i
  );
  if (treeMatch) {
    const existingSubpath = (treeMatch[3] ?? '').replace(/^\/+|\/+$/g, '');
    const joined = existingSubpath ? `${existingSubpath}/${cleanPath}` : cleanPath;
    return `${treeMatch[1]}/tree/${treeMatch[2]}/${joined}`;
  }
  const repoMatch = cleaned.match(/^(https:\/\/github\.com\/[^/]+\/[^/]+?)(?:\.git)?$/i);
  if (repoMatch) {
    return `${repoMatch[1]}/tree/HEAD/${cleanPath}`;
  }
  return `${cleaned}/${cleanPath}`;
}

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  const kb = bytes / 1024;
  return kb >= 10 ? `${Math.round(kb)} KB` : `${kb.toFixed(1)} KB`;
}

function sourceTag(sourceKind: string): string {
  if (sourceKind === 'github') return 'from GitHub';
  if (sourceKind === 'zip') return 'from zip';
  return 'from folder';
}

function formatDiffLine(diff: { changed: number; added: number; removed: number }): string {
  const c = `${diff.changed} ${diff.changed === 1 ? 'file changes' : 'files change'}`;
  const a = `${diff.added} ${diff.added === 1 ? 'is' : 'are'} new`;
  const r = `${diff.removed} ${diff.removed === 1 ? 'is' : 'are'} removed`;
  return `${c}, ${a} and ${r}.`;
}

export function SkillImportDialog({
  workspaceId,
  reimportTarget,
  onClose,
  onImported,
}: {
  workspaceId: string;
  /** When set, the dialog runs in Re-import mode for this existing skill. */
  reimportTarget?: LibrarySkillDetail | null;
  onClose: () => void;
  onImported: (skill: LibrarySkillDetail) => void;
}) {
  const [activeReimportTarget, setActiveReimportTarget] = useState<LibrarySkillDetail | null>(
    reimportTarget ?? null
  );
  const isReimport = Boolean(activeReimportTarget);

  const settingsQuery = useQuery({
    queryKey: ['workspace-skills-settings', workspaceId],
    queryFn: () => rpc.workspaces.getWorkspaceSkillsSettings({ workspaceId }),
  });

  const settings = settingsQuery.data;
  const serverFlagOn = settings?.serverFlagEnabled ?? false;
  const githubEnabled = settings?.githubImportEnabled ?? false;
  const disabledBy = settings?.disabledBy ?? null;

  const [githubUrl, setGithubUrl] = useState(
    reimportTarget?.sourceKind === 'github' && reimportTarget.sourceUrl
      ? reimportTarget.sourceUrl
      : ''
  );
  const [selectedSource, setSelectedSource] = useState<SourceChoice | null>(null);
  const [isDragOver, setIsDragOver] = useState(false);
  const [busyLabel, setBusyLabel] = useState<string | null>(null);
  const [isSaving, setIsSaving] = useState(false);
  const requestGenRef = useRef(0);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [candidatePaths, setCandidatePaths] = useState<string[]>([]);
  const [candidateSourceKind, setCandidateSourceKind] = useState<SourceChoice['kind'] | null>(null);

  const [importPreview, setImportPreview] = useState<{
    source: SourceChoice;
    result: SkillImportResult;
  } | null>(null);
  const [reimportPreview, setReimportPreview] = useState<{
    source: SourceChoice;
    result: SkillReimportResult;
  } | null>(null);

  const pickFolder = async () => {
    setError(null);
    try {
      const picked = await rpc.workspaces.pickSkillFolder();
      if (picked) {
        setSelectedSource({ kind: 'folder', picked });
      }
    } catch (err) {
      setError(failureText(err, 'Could not read that folder.'));
    }
  };

  const pickZip = async () => {
    setError(null);
    try {
      const picked = await rpc.workspaces.pickSkillZip();
      if (picked) {
        setSelectedSource({ kind: 'zip', picked });
      }
    } catch (err) {
      setError(failureText(err, 'Could not read that .zip file.'));
    }
  };

  const effectiveSource = (): SourceChoice | null => {
    if (selectedSource) return selectedSource;
    const trimmed = githubUrl.trim();
    if (githubEnabled && trimmed) {
      return { kind: 'github', url: trimmed };
    }
    return null;
  };

  const sourceLabel = (src: SourceChoice): string => {
    if (src.kind === 'github') return src.url;
    if (src.kind === 'zip') return src.picked.fileName;
    return src.picked.folderName;
  };

  const toImportInput = (
    src: SourceChoice,
    confirm: boolean,
    previewSha256?: string
  ): SkillImportInput => {
    if (src.kind === 'zip') {
      return { source: 'zip', zipPath: src.picked.zipPath, confirm, previewSha256 };
    }
    if (src.kind === 'folder') {
      return {
        source: 'folder',
        files: src.picked.files,
        folderName: src.picked.folderName,
        confirm,
        previewSha256,
      };
    }
    return { source: 'github', url: src.url, confirm, previewSha256 };
  };

  const toReimportInput = (
    src: SourceChoice,
    confirm: boolean,
    previewSha256?: string
  ): SkillReimportInput => {
    if (src.kind === 'zip') {
      return { source: 'zip', zipPath: src.picked.zipPath, confirm, previewSha256 };
    }
    if (src.kind === 'folder') {
      return {
        source: 'folder',
        files: src.picked.files,
        folderName: src.picked.folderName,
        confirm,
        previewSha256,
      };
    }
    return { source: 'github', url: src.url, confirm, previewSha256 };
  };

  const mergeSkipped = (
    src: SourceChoice,
    serverSkipped: SkippedImportFile[]
  ): SkippedImportFile[] => {
    const localSkipped = src.kind === 'folder' ? src.picked.skippedFiles : [];
    if (localSkipped.length === 0) return serverSkipped;
    const seen = new Set(serverSkipped.map((item) => item.path));
    return [...localSkipped.filter((item) => !seen.has(item.path)), ...serverSkipped];
  };

  const handleDrop = async (event: React.DragEvent<HTMLDivElement>) => {
    event.preventDefault();
    setIsDragOver(false);
    if (busyLabel) return;
    const files = Array.from(event.dataTransfer.files);
    if (files.length === 0) return;
    const filePath = window.electronAPI?.getPathForFile?.(files[0])?.trim() ?? '';
    if (!filePath) {
      setError('Could not read the dropped item. Use Choose a folder or Choose a zip instead.');
      return;
    }
    setError(null);
    try {
      const dropped = await rpc.workspaces.readDroppedSkillPath({ filePath });
      setSelectedSource(dropped);
    } catch (err) {
      setError(failureText(err, 'Drop a folder or a .zip archive.'));
    }
  };

  const displaySource = (sourceUrl: string | null | undefined, src: SourceChoice): string => {
    if (sourceUrl) return sourceUrl.replace(/^https?:\/\//, '');
    return sourceLabel(src);
  };

  const handleCancel = () => {
    if (isSaving) return;
    requestGenRef.current += 1;
    onClose();
  };

  const runPreviewForSource = async (src: SourceChoice) => {
    const gen = ++requestGenRef.current;
    setError(null);
    setNotice(null);
    setCandidatePaths([]);
    setCandidateSourceKind(null);
    setBusyLabel(src.kind === 'github' ? 'Fetching from GitHub…' : 'Reading files…');
    try {
      if (isReimport && activeReimportTarget) {
        const res = await rpc.workspaces.reimportSkill({
          workspaceId,
          skillId: activeReimportTarget.id,
          input: toReimportInput(src, false),
        });
        if (requestGenRef.current !== gen) return;
        setReimportPreview({
          source: src,
          result: { ...res, skippedFiles: mergeSkipped(src, res.skippedFiles) },
        });
      } else {
        const res = await rpc.workspaces.importSkill({
          workspaceId,
          input: toImportInput(src, false),
        });
        if (requestGenRef.current !== gen) return;
        setImportPreview({
          source: src,
          result: { ...res, skippedFiles: mergeSkipped(src, res.skippedFiles) },
        });
      }
    } catch (err) {
      if (requestGenRef.current !== gen) return;
      const paths = extractCandidatePaths(err);
      setCandidatePaths(paths);
      setCandidateSourceKind(paths.length > 0 ? src.kind : null);
      setError(formatImportError(err, 'Could not import skill.'));
    } finally {
      if (requestGenRef.current === gen) {
        setBusyLabel(null);
      }
    }
  };

  const handleContinue = async () => {
    const src = effectiveSource();
    if (!src) return;
    await runPreviewForSource(src);
  };

  const handlePickCandidatePath = async (candidatePath: string) => {
    const nextUrl = buildCandidateGithubUrl(githubUrl, candidatePath);
    setGithubUrl(nextUrl);
    setSelectedSource(null);
    await runPreviewForSource({ kind: 'github', url: nextUrl });
  };

  const handleSwitchToReplaceExisting = async (existingSkillId: string, src: SourceChoice) => {
    const gen = ++requestGenRef.current;
    setError(null);
    setBusyLabel('Checking existing skill…');
    try {
      const existing = await rpc.workspaces.getSkill({ workspaceId, skillId: existingSkillId });
      const res = await rpc.workspaces.reimportSkill({
        workspaceId,
        skillId: existing.id,
        input: toReimportInput(src, false),
      });
      if (requestGenRef.current !== gen) return;
      setActiveReimportTarget(existing);
      setImportPreview(null);
      setReimportPreview({
        source: src,
        result: { ...res, skippedFiles: mergeSkipped(src, res.skippedFiles) },
      });
    } catch (err) {
      if (requestGenRef.current !== gen) return;
      setError(failureText(err, 'Could not prepare replacement preview.'));
    } finally {
      if (requestGenRef.current === gen) {
        setBusyLabel(null);
      }
    }
  };

  const handleConfirm = async () => {
    setError(null);
    setNotice(null);
    if (reimportPreview && activeReimportTarget) {
      setIsSaving(true);
      setBusyLabel('Replacing skill…');
      try {
        const res = await rpc.workspaces.reimportSkill({
          workspaceId,
          skillId: activeReimportTarget.id,
          input: toReimportInput(
            reimportPreview.source,
            true,
            reimportPreview.result.previewSha256
          ),
        });
        if (res.skill) onImported(res.skill);
      } catch (err) {
        if (extractGatewayStatus(err) === 409 && extractGatewayCode(err) === 'preview_changed') {
          setBusyLabel('Refreshing preview…');
          try {
            const refreshed = await rpc.workspaces.reimportSkill({
              workspaceId,
              skillId: activeReimportTarget.id,
              input: toReimportInput(reimportPreview.source, false),
            });
            setReimportPreview({
              source: reimportPreview.source,
              result: {
                ...refreshed,
                skippedFiles: mergeSkipped(reimportPreview.source, refreshed.skippedFiles),
              },
            });
            setNotice(
              'This skill or its source changed while you were reviewing. Review the updated diff before replacing.'
            );
          } catch (refreshErr) {
            setError(formatImportError(refreshErr, 'Could not refresh preview.'));
          }
        } else {
          setError(formatImportError(err, 'Could not replace skill.'));
        }
      } finally {
        setIsSaving(false);
        setBusyLabel(null);
      }
      return;
    }
    if (importPreview) {
      setIsSaving(true);
      setBusyLabel('Importing skill…');
      try {
        const res = await rpc.workspaces.importSkill({
          workspaceId,
          input: toImportInput(importPreview.source, true, importPreview.result.previewSha256),
        });
        if (res.skill) onImported(res.skill);
      } catch (err) {
        if (extractGatewayStatus(err) === 409 && extractGatewayCode(err) === 'preview_changed') {
          setBusyLabel('Refreshing preview…');
          try {
            const refreshed = await rpc.workspaces.importSkill({
              workspaceId,
              input: toImportInput(importPreview.source, false),
            });
            setImportPreview({
              source: importPreview.source,
              result: {
                ...refreshed,
                skippedFiles: mergeSkipped(importPreview.source, refreshed.skippedFiles),
              },
            });
            setNotice(
              'The source changed while you were reviewing. Review the updated preview before importing.'
            );
          } catch (refreshErr) {
            setError(formatImportError(refreshErr, 'Could not refresh preview.'));
          }
        } else {
          setError(formatImportError(err, 'Could not import skill.'));
        }
      } finally {
        setIsSaving(false);
        setBusyLabel(null);
      }
    }
  };

  const renderFileLists = (included: PreviewImportFile[], skipped: SkippedImportFile[]) => {
    if (included.length === 0 && skipped.length === 0) return null;
    const shownSkipped = skipped.slice(0, MAX_VISIBLE_SKIPPED);
    const extraSkipped = skipped.length - shownSkipped.length;
    return (
      <div className="bg-muted/30 max-h-56 overflow-y-auto rounded-md border border-border p-2.5 text-xs">
        <ul className="flex flex-col gap-1">
          {included.map((item) => (
            <li key={item.path} className="flex items-center justify-between gap-2">
              <span className="flex min-w-0 items-center gap-1.5 font-mono text-foreground">
                <Check className="size-3.5 shrink-0 text-emerald-600 dark:text-emerald-400" />
                <span className="truncate">{item.path}</span>
              </span>
              <span className="text-muted-foreground shrink-0">{formatBytes(item.sizeBytes)}</span>
            </li>
          ))}
          {shownSkipped.map((item) => (
            <li key={`${item.path}-${item.reason}`} className="flex justify-between gap-2">
              <span className="text-muted-foreground truncate font-mono">– {item.path}</span>
              <span className="text-muted-foreground shrink-0">{item.reason}</span>
            </li>
          ))}
          {extraSkipped > 0 && <li className="text-muted-foreground">and {extraSkipped} more</li>}
        </ul>
      </div>
    );
  };

  const canContinue = Boolean(effectiveSource()) && !busyLabel;
  const headingText =
    reimportPreview && activeReimportTarget
      ? `Replace "${activeReimportTarget.title}"?`
      : importPreview
        ? `Import "${importPreview.result.slug}"`
        : isReimport && activeReimportTarget
          ? `Re-import "${activeReimportTarget.title}"`
          : 'Import a skill';

  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !isSaving) handleCancel();
      }}
    >
      <DialogContent className="sm:max-w-lg">
        <DialogHeader showCloseButton={!isSaving}>
          <DialogTitle className="text-base font-semibold text-foreground">
            {headingText}
          </DialogTitle>
        </DialogHeader>

        <div className="flex flex-col gap-4 overflow-y-auto px-6 pb-6">
          {!importPreview && !reimportPreview && (
            <p className="text-muted-foreground text-xs">
              {githubEnabled
                ? 'Switch keeps a copy. It remembers where it came from, but never updates by itself.'
                : 'Switch keeps a copy of the files.'}
            </p>
          )}

          {notice && (
            <div className="rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-900 dark:text-amber-200">
              {notice}
            </div>
          )}

          {error && (
            <div className="flex flex-col gap-2 rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-xs text-destructive">
              <span>{error}</span>
              {candidatePaths.length > 0 && candidateSourceKind === 'github' && (
                <div className="flex flex-col gap-1.5">
                  <span className="text-muted-foreground">
                    Pick one of the skills in this repository:
                  </span>
                  <div className="flex flex-wrap gap-1.5">
                    {candidatePaths.map((p) => (
                      <Button
                        key={p}
                        type="button"
                        variant="outline"
                        size="sm"
                        className="h-7 px-2 font-mono text-[11px]"
                        disabled={Boolean(busyLabel)}
                        onClick={() => void handlePickCandidatePath(p)}
                      >
                        {p}
                      </Button>
                    ))}
                  </div>
                </div>
              )}
              {candidatePaths.length > 0 && candidateSourceKind !== 'github' && (
                <div className="flex flex-col gap-1">
                  <span className="text-muted-foreground">Import one skill folder at a time.</span>
                  <ul className="flex flex-col gap-0.5 font-mono text-[11px]">
                    {candidatePaths.map((p) => (
                      <li key={p}>• {p}</li>
                    ))}
                  </ul>
                </div>
              )}
            </div>
          )}

          {reimportPreview && activeReimportTarget ? (
            <div className="flex flex-col gap-3 text-xs">
              <p className="text-foreground">
                All its files will be replaced with the {reimportPreview.result.files.length}{' '}
                {reimportPreview.result.files.length === 1 ? 'file' : 'files'} from{' '}
                <span className="font-mono">
                  {displaySource(reimportPreview.result.sourceUrl, reimportPreview.source)}
                </span>
                .
              </p>
              {reimportPreview.result.editedSinceImport && (
                <div className="rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-amber-900 dark:text-amber-200">
                  This skill was changed after it was imported. Those changes will be lost.
                </div>
              )}
              <p className="text-muted-foreground">{formatDiffLine(reimportPreview.result.diff)}</p>
              <p className="text-muted-foreground">
                {activeReimportTarget.attachedAgents.length > 0
                  ? `It stays attached to ${activeReimportTarget.attachedAgents.map((a) => a.displayName || a.name).join(', ')}.`
                  : "It isn't attached to any agent."}
              </p>
              <p className="text-muted-foreground">
                It keeps the short name{' '}
                <code className="font-mono">{activeReimportTarget.slug}</code>.
                {reimportPreview.result.renamedFrom
                  ? ` The new SKILL.md calls it ${reimportPreview.result.renamedFrom}; Switch changes that back.`
                  : ''}
              </p>
              {renderFileLists(reimportPreview.result.files, reimportPreview.result.skippedFiles)}
              <div className="flex items-center justify-between pt-2">
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  disabled={Boolean(busyLabel)}
                  onClick={() => setReimportPreview(null)}
                >
                  <ArrowLeft className="size-3.5" />
                  Back
                </Button>
                <div className="flex items-center gap-2">
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    disabled={isSaving}
                    onClick={handleCancel}
                  >
                    Cancel
                  </Button>
                  <Button
                    type="button"
                    variant="destructive"
                    size="sm"
                    disabled={Boolean(busyLabel)}
                    onClick={() => void handleConfirm()}
                  >
                    {busyLabel ?? 'Replace skill'}
                  </Button>
                </div>
              </div>
            </div>
          ) : importPreview ? (
            <div className="flex flex-col gap-3 text-xs">
              <p className="text-muted-foreground break-words">
                From{' '}
                <span className="font-mono break-all">
                  {displaySource(importPreview.result.sourceUrl, importPreview.source)}
                </span>{' '}
                · {sourceTag(importPreview.result.sourceKind)}
              </p>
              <div className="rounded-md border border-border p-3">
                <div className="font-medium text-foreground">{importPreview.result.title}</div>
                <div className="text-muted-foreground font-mono text-[11px]">
                  {importPreview.result.slug}
                </div>
                {importPreview.result.description && (
                  <p className="text-muted-foreground mt-1">{importPreview.result.description}</p>
                )}
              </div>
              {importPreview.result.renamedFrom && (
                <div className="rounded-md border border-blue-500/40 bg-blue-500/10 px-3 py-2 text-blue-900 dark:text-blue-200">
                  You already have a skill called{' '}
                  <code className="font-mono">{importPreview.result.renamedFrom}</code>, so this one
                  will be <code className="font-mono">{importPreview.result.slug}</code>.
                  {importPreview.result.existingSkillId && (
                    <>
                      {' '}
                      <button
                        type="button"
                        className="font-medium underline hover:opacity-80"
                        disabled={Boolean(busyLabel)}
                        onClick={() =>
                          void handleSwitchToReplaceExisting(
                            importPreview.result.existingSkillId!,
                            importPreview.source
                          )
                        }
                      >
                        Replace mine instead…
                      </button>
                    </>
                  )}
                </div>
              )}
              <p className="text-foreground">
                {importPreview.result.fileCount}{' '}
                {importPreview.result.fileCount === 1 ? 'file' : 'files'} will be imported (
                {formatBytes(importPreview.result.files.reduce((sum, f) => sum + f.sizeBytes, 0))}
                ).
                {importPreview.result.skippedFiles.length > 0
                  ? ` ${importPreview.result.skippedFiles.length} will be left out.`
                  : ''}
              </p>
              {renderFileLists(importPreview.result.files, importPreview.result.skippedFiles)}
              <div className="flex items-center justify-between pt-2">
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  disabled={Boolean(busyLabel)}
                  onClick={() => setImportPreview(null)}
                >
                  <ArrowLeft className="size-3.5" />
                  Back
                </Button>
                <div className="flex items-center gap-2">
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    disabled={isSaving}
                    onClick={handleCancel}
                  >
                    Cancel
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    disabled={Boolean(busyLabel)}
                    onClick={() => void handleConfirm()}
                  >
                    {busyLabel ??
                      `Import ${importPreview.result.fileCount} ${importPreview.result.fileCount === 1 ? 'file' : 'files'}`}
                  </Button>
                </div>
              </div>
            </div>
          ) : (
            <div className="flex flex-col gap-3">
              <div
                onDragOver={(e) => {
                  e.preventDefault();
                  if (!busyLabel) setIsDragOver(true);
                }}
                onDragLeave={() => setIsDragOver(false)}
                onDrop={(e) => void handleDrop(e)}
                className={`flex flex-col items-center gap-2 rounded-lg border border-dashed px-4 py-6 text-center transition-colors ${
                  isDragOver ? 'border-primary bg-primary/5' : 'bg-muted/20 border-border'
                }`}
              >
                <p className="text-xs font-medium text-foreground">
                  {selectedSource?.kind === 'folder'
                    ? (() => {
                        const count =
                          Object.keys(selectedSource.picked.files).length +
                          selectedSource.picked.skippedFiles.length;
                        return `Selected folder: ${selectedSource.picked.folderName} (${count} ${count === 1 ? 'file' : 'files'})`;
                      })()
                    : selectedSource?.kind === 'zip'
                      ? `Selected archive: ${selectedSource.picked.fileName}`
                      : 'Drop a folder or a .zip here'}
                </p>
                <div className="flex items-center gap-2">
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={Boolean(busyLabel)}
                    onClick={() => void pickFolder()}
                  >
                    <FolderOpen className="size-3.5" />
                    Choose a folder
                  </Button>
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={Boolean(busyLabel)}
                    onClick={() => void pickZip()}
                  >
                    <FileArchive className="size-3.5" />
                    Choose a zip
                  </Button>
                </div>
              </div>

              {settingsQuery.isPending ? (
                <p className="text-muted-foreground text-xs">
                  Checking GitHub import availability…
                </p>
              ) : settingsQuery.isError ? (
                <div className="flex items-center justify-between gap-2 rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-900 dark:text-amber-200">
                  <span>Could not check GitHub import settings.</span>
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    className="h-6 px-2 text-xs"
                    onClick={() => void settingsQuery.refetch()}
                  >
                    Retry
                  </Button>
                </div>
              ) : (
                <>
                  {serverFlagOn && githubEnabled && (
                    <>
                      <div className="text-muted-foreground flex items-center gap-2 text-xs">
                        <div className="h-px flex-1 bg-border" />
                        <span>or</span>
                        <div className="h-px flex-1 bg-border" />
                      </div>
                      <label className="flex flex-col gap-1.5 text-xs font-medium text-foreground">
                        GitHub link
                        <input
                          type="url"
                          value={githubUrl}
                          disabled={Boolean(busyLabel)}
                          placeholder="https://github.com/…"
                          onChange={(e) => {
                            setGithubUrl(e.target.value);
                            if (e.target.value.trim()) setSelectedSource(null);
                          }}
                          onKeyDown={(e) => {
                            if (e.key === 'Enter' && canContinue) {
                              e.preventDefault();
                              void handleContinue();
                            }
                          }}
                          className="border-input rounded-md border bg-background px-3 py-2 text-xs text-foreground"
                        />
                        <span className="text-muted-foreground font-normal">
                          A public repo, a folder in one, or a single SKILL.md.
                        </span>
                      </label>
                    </>
                  )}

                  {serverFlagOn && !githubEnabled && disabledBy === 'organization' && (
                    <p className="text-muted-foreground text-xs">
                      Importing from GitHub is turned off for your organization.
                    </p>
                  )}

                  {serverFlagOn && !githubEnabled && disabledBy === 'workspace' && (
                    <p className="text-muted-foreground text-xs">
                      Importing from GitHub is turned off for this workspace.
                    </p>
                  )}
                </>
              )}

              <div className="flex items-center justify-end gap-2 pt-2">
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  disabled={isSaving}
                  onClick={handleCancel}
                >
                  Cancel
                </Button>
                <Button
                  type="button"
                  size="sm"
                  disabled={!canContinue}
                  onClick={() => void handleContinue()}
                >
                  {busyLabel ?? 'Continue'}
                </Button>
              </div>
            </div>
          )}
        </div>
      </DialogContent>
    </Dialog>
  );
}
