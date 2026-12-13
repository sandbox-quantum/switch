import { Button } from '@switch-console/chat-ui/primitives/button';
import { useQuery } from '@tanstack/react-query';
import { AlertTriangle, Check, Minus, Upload, X } from 'lucide-react';
import { useState } from 'react';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { formatSkillBytes } from '@shared/core/skills/file-validation';
import type {
  LibrarySkillDetail,
  SkillImportConfirmation,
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
  const [error, setError] = useState<string | null>(null);
  const [importPreview, setImportPreview] = useState<SkillImportConfirmation | null>(null);
  const [reimportPreview, setReimportPreview] = useState<SkillReimportConfirmation | null>(null);
  const [showAllSkipped, setShowAllSkipped] = useState(false);

  const effectiveSource: SkillImportSource | null =
    source && source.kind !== 'github'
      ? source
      : githubAvailable && githubUrl.trim()
        ? { kind: 'github', url: githubUrl.trim() }
        : null;

  const handleChooseFolder = async () => {
    const dirPath = await rpc.workspaces.pickSkillFolder();
    if (dirPath) {
      setSource({ kind: 'folder', dirPath });
      setError(null);
    }
  };

  const handleChooseZip = async () => {
    const filePath = await rpc.workspaces.pickSkillZip();
    if (filePath) {
      setSource({ kind: 'zip', filePath });
      setError(null);
    }
  };

  const handleContinue = async () => {
    if (!effectiveSource) return;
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
        if (outcome.kind === 'confirmation') {
          setReimportPreview(outcome.confirmation);
        } else {
          onReimported?.(outcome.result);
          onClose();
        }
      } else {
        const outcome = await rpc.workspaces.importSkill({
          workspaceId,
          source: effectiveSource,
          preview: true,
        });
        if (outcome.kind === 'confirmation') {
          setImportPreview(outcome.confirmation);
        } else {
          onImported?.(outcome.skill);
          onClose();
        }
      }
    } catch (err) {
      setError(failureText(err, 'Could not read skill source.'));
    } finally {
      setBusy(false);
    }
  };

  const handleSwitchToReimport = async (existingSkillId: string, existingSlug: string) => {
    if (!effectiveSource) return;
    setBusy(true);
    setError(null);
    try {
      const outcome = await rpc.workspaces.reimportSkill({
        workspaceId,
        skillId: existingSkillId,
        source: effectiveSource,
        confirm: false,
      });
      setTarget({
        id: existingSkillId,
        title: importPreview?.title || existingSlug,
        slug: existingSlug,
        sourceUrl: importPreview?.sourceUrl ?? null,
      });
      setImportPreview(null);
      if (outcome.kind === 'confirmation') {
        setReimportPreview(outcome.confirmation);
      }
    } catch (err) {
      setError(failureText(err, 'Could not prepare re-import.'));
    } finally {
      setBusy(false);
    }
  };

  const handleConfirmImport = async () => {
    if (!effectiveSource) return;
    setBusy(true);
    setError(null);
    try {
      const outcome = await rpc.workspaces.importSkill({
        workspaceId,
        source: effectiveSource,
        preview: false,
        confirmSkipped: true,
      });
      if (outcome.kind === 'created') {
        onImported?.(outcome.skill);
        onClose();
      }
    } catch (err) {
      setError(failureText(err, 'Could not import skill.'));
    } finally {
      setBusy(false);
    }
  };

  const handleConfirmReimport = async () => {
    if (!effectiveSource || !target) return;
    setBusy(true);
    setError(null);
    try {
      const outcome = await rpc.workspaces.reimportSkill({
        workspaceId,
        skillId: target.id,
        source: effectiveSource,
        confirm: true,
      });
      if (outcome.kind === 'updated') {
        onReimported?.(outcome.result);
        onClose();
      }
    } catch (err) {
      setError(failureText(err, 'Could not replace skill.'));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={isReimport ? 'Re-import skill' : 'Import a skill'}
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4"
    >
      <div className="relative flex max-h-[85vh] w-full max-w-lg flex-col gap-4 overflow-y-auto rounded-xl border border-border bg-background p-5 shadow-lg">
        <button
          type="button"
          aria-label="Close"
          className="text-muted-foreground absolute top-4 right-4 hover:text-foreground"
          onClick={onClose}
        >
          <X className="size-4" />
        </button>

        {!importPreview && !reimportPreview ? (
          <>
            <div className="flex flex-col gap-1 pr-6">
              <h2 className="text-base font-semibold text-foreground">
                {isReimport ? `Re-import "${target.title}"` : 'Import a skill'}
              </h2>
              <p className="text-muted-foreground text-xs">
                {githubAvailable
                  ? 'Switch keeps a copy. It remembers where it came from, but never updates by itself.'
                  : 'Switch keeps a copy of the files.'}
              </p>
            </div>

            <div className="bg-muted/20 flex flex-col items-center gap-2 rounded-lg border border-dashed border-border px-4 py-6 text-center">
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

            {error && (
              <div className="rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-xs text-destructive">
                {error}
              </div>
            )}

            <div className="flex justify-end gap-2 pt-1">
              <Button type="button" variant="outline" size="sm" onClick={onClose}>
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
          </>
        ) : importPreview ? (
          <>
            <div className="flex flex-col gap-1 pr-6">
              <h2 className="text-base font-semibold text-foreground">
                Import &quot;{importPreview.suggestedSlug}&quot;
              </h2>
              <p className="text-muted-foreground truncate text-xs">
                From {sourceDisplayLabel(effectiveSource, importPreview.sourceUrl)}
              </p>
            </div>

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
                ` ${importPreview.skippedFiles.length} will be left out.`}
            </p>

            <div className="divide-y divide-border rounded-md border border-border text-xs">
              {importPreview.files.map((f) => (
                <div key={f.path} className="flex items-center justify-between gap-2 px-3 py-1.5">
                  <span className="flex min-w-0 items-center gap-1.5 font-mono text-foreground">
                    <Check className="size-3.5 shrink-0 text-emerald-600" />
                    <span className="truncate">{f.path}</span>
                  </span>
                  <span className="text-muted-foreground shrink-0">
                    {formatSkillBytes(f.sizeBytes)}
                  </span>
                </div>
              ))}
              {(showAllSkipped
                ? importPreview.skippedFiles
                : importPreview.skippedFiles.slice(0, 8)
              ).map((s) => (
                <div
                  key={s.path}
                  className="text-muted-foreground flex items-center justify-between gap-2 px-3 py-1.5"
                >
                  <span className="flex min-w-0 items-center gap-1.5 font-mono">
                    <Minus className="size-3.5 shrink-0" />
                    <span className="truncate">{s.path}</span>
                  </span>
                  <span className="shrink-0 text-[11px]">{s.reason}</span>
                </div>
              ))}
              {!showAllSkipped && importPreview.skippedFiles.length > 8 && (
                <button
                  type="button"
                  className="text-muted-foreground w-full px-3 py-1.5 text-left text-[11px] hover:text-foreground"
                  onClick={() => setShowAllSkipped(true)}
                >
                  and {importPreview.skippedFiles.length - 8} more
                </button>
              )}
            </div>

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

            {error && (
              <div className="rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-xs text-destructive">
                {error}
              </div>
            )}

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
                <Button type="button" variant="outline" size="sm" onClick={onClose}>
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
          </>
        ) : reimportPreview ? (
          <>
            <div className="flex flex-col gap-1 pr-6">
              <h2 className="text-base font-semibold text-foreground">
                Replace &quot;{reimportPreview.title}&quot;?
              </h2>
              <p className="text-muted-foreground text-xs">
                All its files will be replaced with the {reimportPreview.fileCount}{' '}
                {reimportPreview.fileCount === 1 ? 'file' : 'files'} from{' '}
                {sourceDisplayLabel(effectiveSource, reimportPreview.sourceUrl)}.
              </p>
            </div>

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
                    {reimportPreview.skippedFiles.length === 1 ? 'file' : 'files'} will be left out.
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
                    <span className="font-mono">{reimportPreview.renamedFrom}</span>; Switch changes
                    that back.
                  </>
                )}
              </li>
            </ul>

            {error && (
              <div className="rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-xs text-destructive">
                {error}
              </div>
            )}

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
                <Button type="button" variant="outline" size="sm" onClick={onClose}>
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
          </>
        ) : null}
      </div>
    </div>
  );
}
