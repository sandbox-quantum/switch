import { Button } from '@switch-console/chat-ui/primitives/button';
import { useQuery } from '@tanstack/react-query';
import { ArrowLeft, FolderOpen, FileArchive, X } from 'lucide-react';
import { useState } from 'react';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import type {
  LibrarySkillDetail,
  PickedSkillFolder,
  PickedSkillZip,
  SkillImportInput,
  SkillImportResult,
  SkillReimportInput,
  SkillReimportResult,
  SkippedImportFile,
} from '@shared/core/switch-servers/skills';

type SourceChoice =
  | { kind: 'folder'; picked: PickedSkillFolder }
  | { kind: 'zip'; picked: PickedSkillZip }
  | { kind: 'github'; url: string };

const MAX_VISIBLE_SKIPPED = 8;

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
  const isReimport = Boolean(reimportTarget);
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
  const [busyLabel, setBusyLabel] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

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

  const handleContinue = async () => {
    const src = effectiveSource();
    if (!src) return;
    setError(null);
    setBusyLabel(src.kind === 'github' ? 'Fetching from GitHub…' : 'Reading files…');
    try {
      if (isReimport && reimportTarget) {
        const res = await rpc.workspaces.reimportSkill({
          workspaceId,
          skillId: reimportTarget.id,
          input: toReimportInput(src, false),
        });
        setReimportPreview({
          source: src,
          result: { ...res, skippedFiles: mergeSkipped(src, res.skippedFiles) },
        });
      } else {
        const res = await rpc.workspaces.importSkill({
          workspaceId,
          input: toImportInput(src, false),
        });
        setImportPreview({
          source: src,
          result: { ...res, skippedFiles: mergeSkipped(src, res.skippedFiles) },
        });
      }
    } catch (err) {
      setError(failureText(err, 'Could not import skill.'));
    } finally {
      setBusyLabel(null);
    }
  };

  const handleConfirm = async () => {
    setError(null);
    if (reimportPreview && reimportTarget) {
      setBusyLabel('Replacing skill…');
      try {
        const res = await rpc.workspaces.reimportSkill({
          workspaceId,
          skillId: reimportTarget.id,
          input: toReimportInput(
            reimportPreview.source,
            true,
            reimportPreview.result.previewSha256
          ),
        });
        if (res.skill) onImported(res.skill);
      } catch (err) {
        setError(failureText(err, 'Could not replace skill.'));
      } finally {
        setBusyLabel(null);
      }
      return;
    }
    if (importPreview) {
      setBusyLabel('Importing skill…');
      try {
        const res = await rpc.workspaces.importSkill({
          workspaceId,
          input: toImportInput(importPreview.source, true, importPreview.result.previewSha256),
        });
        if (res.skill) onImported(res.skill);
      } catch (err) {
        setError(failureText(err, 'Could not import skill.'));
      } finally {
        setBusyLabel(null);
      }
    }
  };

  const renderSkipped = (skipped: SkippedImportFile[]) => {
    if (skipped.length === 0) return null;
    const shown = skipped.slice(0, MAX_VISIBLE_SKIPPED);
    const extra = skipped.length - shown.length;
    return (
      <div className="bg-muted/30 rounded-md border border-border p-2.5 text-xs">
        <p className="text-muted-foreground mb-1.5 font-medium">
          {skipped.length} {skipped.length === 1 ? 'file' : 'files'} will be left out:
        </p>
        <ul className="flex flex-col gap-1">
          {shown.map((item) => (
            <li key={`${item.path}-${item.reason}`} className="flex justify-between gap-2">
              <span className="text-muted-foreground truncate font-mono">– {item.path}</span>
              <span className="text-muted-foreground shrink-0">{item.reason}</span>
            </li>
          ))}
          {extra > 0 && <li className="text-muted-foreground">and {extra} more</li>}
        </ul>
      </div>
    );
  };

  const canContinue = Boolean(effectiveSource()) && !busyLabel;

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4">
      <div className="bg-card flex w-full max-w-lg flex-col gap-4 rounded-xl border border-border p-5 shadow-xl">
        <div className="flex items-start justify-between gap-3">
          <div className="flex flex-col gap-0.5">
            <h2 className="text-base font-semibold text-foreground">
              {reimportPreview && reimportTarget
                ? `Replace "${reimportTarget.title}"?`
                : importPreview
                  ? `Import "${importPreview.result.slug}"`
                  : isReimport && reimportTarget
                    ? `Re-import "${reimportTarget.title}"`
                    : 'Import a skill'}
            </h2>
            {!importPreview && !reimportPreview && (
              <p className="text-muted-foreground text-xs">
                {githubEnabled
                  ? 'Switch keeps a copy. It remembers where it came from, but never updates by itself.'
                  : 'Switch keeps a copy of the files.'}
              </p>
            )}
          </div>
          <button
            type="button"
            aria-label="Close"
            className="text-muted-foreground hover:text-foreground"
            onClick={onClose}
          >
            <X className="size-4" />
          </button>
        </div>

        {error && (
          <div className="rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-xs text-destructive">
            {error}
          </div>
        )}

        {reimportPreview && reimportTarget ? (
          <div className="flex flex-col gap-3 text-xs">
            <p className="text-foreground">
              All its files will be replaced with the files from{' '}
              <span className="font-mono">{sourceLabel(reimportPreview.source)}</span>.
            </p>
            {reimportPreview.result.editedSinceImport && (
              <div className="rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-amber-900 dark:text-amber-200">
                This skill was changed after it was imported. Those changes will be lost.
              </div>
            )}
            <p className="text-muted-foreground">
              {reimportPreview.result.diff.changed} files change,{' '}
              {reimportPreview.result.diff.added} are new and {reimportPreview.result.diff.removed}{' '}
              are removed.
            </p>
            <p className="text-muted-foreground">
              {reimportTarget.attachedAgents.length > 0
                ? `It stays attached to ${reimportTarget.attachedAgents.map((a) => a.displayName || a.name).join(', ')}.`
                : "It isn't attached to any agent."}
            </p>
            <p className="text-muted-foreground">
              It keeps the short name <code className="font-mono">{reimportTarget.slug}</code>.
              {reimportPreview.result.renamedFrom
                ? ` The new SKILL.md calls it ${reimportPreview.result.renamedFrom}; Switch changes that back.`
                : ''}
            </p>
            {renderSkipped(reimportPreview.result.skippedFiles)}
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
                <Button type="button" variant="ghost" size="sm" onClick={onClose}>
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
            <p className="text-muted-foreground truncate">
              From <span className="font-mono">{sourceLabel(importPreview.source)}</span>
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
              </div>
            )}
            <p className="text-foreground">
              {importPreview.result.fileCount}{' '}
              {importPreview.result.fileCount === 1 ? 'file' : 'files'} will be imported.
              {importPreview.result.skippedFiles.length > 0
                ? ` ${importPreview.result.skippedFiles.length} will be left out.`
                : ''}
            </p>
            {renderSkipped(importPreview.result.skippedFiles)}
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
                <Button type="button" variant="ghost" size="sm" onClick={onClose}>
                  Cancel
                </Button>
                <Button
                  type="button"
                  size="sm"
                  disabled={Boolean(busyLabel)}
                  onClick={() => void handleConfirm()}
                >
                  {busyLabel ?? `Import ${importPreview.result.fileCount} files`}
                </Button>
              </div>
            </div>
          </div>
        ) : (
          <div className="flex flex-col gap-3">
            <div className="bg-muted/20 flex flex-col items-center gap-2 rounded-lg border border-dashed border-border px-4 py-6 text-center">
              <p className="text-xs font-medium text-foreground">
                {selectedSource?.kind === 'folder'
                  ? `Selected folder: ${selectedSource.picked.folderName} (${Object.keys(selectedSource.picked.files).length} files)`
                  : selectedSource?.kind === 'zip'
                    ? `Selected archive: ${selectedSource.picked.fileName}`
                    : 'Choose a folder or a .zip archive'}
              </p>
              <div className="flex items-center gap-2">
                <Button type="button" variant="outline" size="sm" onClick={() => void pickFolder()}>
                  <FolderOpen className="size-3.5" />
                  Choose a folder
                </Button>
                <Button type="button" variant="outline" size="sm" onClick={() => void pickZip()}>
                  <FileArchive className="size-3.5" />
                  Choose a zip
                </Button>
              </div>
            </div>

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
                    placeholder="https://github.com/…"
                    onChange={(e) => {
                      setGithubUrl(e.target.value);
                      if (e.target.value.trim()) setSelectedSource(null);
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

            <div className="flex items-center justify-end gap-2 pt-2">
              <Button type="button" variant="ghost" size="sm" onClick={onClose}>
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
    </div>
  );
}
