import { ArrowLeft, FileArchive, FolderOpen } from "lucide-react";
import {
  Alert,
  Box,
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Divider,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useEffect, useRef, useState } from "react";
import {
  ApiError,
  type SkillDetail,
  type SkillImportResponse,
  type SkillReimportResponse,
  type SkippedImportFile,
  type WebSkillImportInput,
  type WebSkillReimportInput,
  type WorkspaceSkillsSettings,
  importSkill,
  loadSkill,
  loadWorkspaceSkillsSettings,
  reimportSkill,
} from "../../data/api";
import { MONO_SX } from "../../theme/format";
import {
  MAX_ZIP_UPLOAD_BYTES,
  type PreparedFolderUpload,
  ZIP_TOO_BIG_MESSAGE,
  prepareFolderUpload,
} from "./skillFiles";

function extractErrorCode(err: unknown): string | null {
  if (err instanceof ApiError && err.detail && typeof err.detail === "object") {
    const code = (err.detail as Record<string, unknown>).code;
    return typeof code === "string" ? code : null;
  }
  return null;
}

function extractCandidatePaths(err: unknown): string[] {
  if (err instanceof ApiError && err.detail && typeof err.detail === "object") {
    const paths = (err.detail as Record<string, unknown>).candidate_paths;
    if (Array.isArray(paths)) {
      return paths.filter((p): p is string => typeof p === "string" && p.length > 0);
    }
  }
  return [];
}

function formatImportError(err: unknown, fallback: string): string {
  const code = extractErrorCode(err);
  if (code === "skill_md_missing" || code === "missing_skill_md") {
    return "There's no SKILL.md in that folder.";
  }
  return err instanceof Error ? err.message : fallback;
}

function buildCandidateGithubUrl(baseUrl: string, candidatePath: string): string {
  const cleaned = baseUrl.trim().replace(/\/+$/, "");
  const cleanPath = candidatePath.replace(/^\/+/, "");
  const treeMatch = cleaned.match(/^(https:\/\/github\.com\/[^/]+\/[^/]+)\/tree\/([^/]+)(?:\/(.*))?$/i);
  if (treeMatch) {
    const existingSubpath = (treeMatch[3] ?? "").replace(/^\/+|\/+$/g, "");
    const joined = existingSubpath ? `${existingSubpath}/${cleanPath}` : cleanPath;
    return `${treeMatch[1]}/tree/${treeMatch[2]}/${joined}`;
  }
  const repoMatch = cleaned.match(/^(https:\/\/github\.com\/[^/]+\/[^/]+?)(?:\.git)?$/i);
  if (repoMatch) {
    return `${repoMatch[1]}/tree/HEAD/${cleanPath}`;
  }
  return `${cleaned}/${cleanPath}`;
}

function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  const kb = bytes / 1024;
  return `${kb < 10 ? kb.toFixed(1) : Math.round(kb)} KB`;
}

function formatDiffSummary(diff: { changed: number; added: number; removed: number }): string {
  const changedPart = `${diff.changed} ${diff.changed === 1 ? "file changes" : "files change"}`;
  const addedPart = `${diff.added} ${diff.added === 1 ? "is new" : "are new"}`;
  const removedPart = `${diff.removed} ${diff.removed === 1 ? "is removed" : "are removed"}`;
  return `${changedPart}, ${addedPart} and ${removedPart}.`;
}

interface DropEntry {
  isFile: boolean;
  isDirectory: boolean;
  name: string;
  file?: (cb: (file: File) => void, err?: (e: unknown) => void) => void;
  createReader?: () => {
    readEntries: (cb: (entries: DropEntry[]) => void, err?: (e: unknown) => void) => void;
  };
}

async function collectDroppedDirectory(
  dir: DropEntry,
  prefix: string,
  out: { relativePath: string; size: number; readBytes: () => Promise<Uint8Array> }[],
): Promise<void> {
  if (!dir.createReader) return;
  const reader = dir.createReader();
  const readBatch = (): Promise<DropEntry[]> =>
    new Promise((resolve, reject) => reader.readEntries(resolve, reject));
  while (true) {
    const batch = await readBatch();
    if (batch.length === 0) break;
    for (const child of batch) {
      const nextPath = `${prefix}/${child.name}`;
      if (child.isDirectory) {
        await collectDroppedDirectory(child, nextPath, out);
      } else if (child.isFile && child.file) {
        const file = await new Promise<File>((resolve, reject) => child.file!(resolve, reject));
        out.push({
          relativePath: nextPath,
          size: file.size,
          readBytes: async () => new Uint8Array(await file.arrayBuffer()),
        });
      }
    }
  }
}

type SourceChoice =
  | { kind: "folder"; prepared: PreparedFolderUpload }
  | { kind: "zip"; file: File }
  | { kind: "github"; url: string };

const MAX_VISIBLE_SKIPPED = 8;

interface Props {
  open: boolean;
  reimportTarget?: SkillDetail | null;
  onClose: () => void;
  onImported: (skill: SkillDetail) => void;
}

export default function SkillImportDialog({ open, reimportTarget, onClose, onImported }: Props) {
  const isReimport = Boolean(reimportTarget);
  const folderInputRef = useRef<HTMLInputElement | null>(null);
  const zipInputRef = useRef<HTMLInputElement | null>(null);

  const [settings, setSettings] = useState<WorkspaceSkillsSettings | null>(null);
  const [settingsLoading, setSettingsLoading] = useState(true);
  const [settingsError, setSettingsError] = useState<string | null>(null);
  const [replaceTarget, setReplaceTarget] = useState<SkillDetail | null>(null);
  const activeReimportTarget = reimportTarget ?? replaceTarget;
  const [githubUrl, setGithubUrl] = useState(
    reimportTarget?.source_kind === "github" && reimportTarget.source_url
      ? reimportTarget.source_url
      : "",
  );
  const [selectedSource, setSelectedSource] = useState<SourceChoice | null>(null);
  const [isDragOver, setIsDragOver] = useState(false);
  const [busyLabel, setBusyLabel] = useState<string | null>(null);
  const [isSaving, setIsSaving] = useState(false);
  const requestGenRef = useRef(0);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [candidatePaths, setCandidatePaths] = useState<string[]>([]);
  const [candidateSourceKind, setCandidateSourceKind] = useState<SourceChoice["kind"] | null>(null);

  const [importPreview, setImportPreview] = useState<{
    source: SourceChoice;
    result: SkillImportResponse;
  } | null>(null);
  const [reimportPreview, setReimportPreview] = useState<{
    source: SourceChoice;
    result: SkillReimportResponse;
  } | null>(null);

  const fetchSettings = () => {
    setSettingsLoading(true);
    setSettingsError(null);
    return loadWorkspaceSkillsSettings()
      .then((data) => {
        setSettings(data);
        setSettingsError(null);
      })
      .catch((err) => {
        setSettings(null);
        setSettingsError(
          err instanceof Error ? err.message : "Could not check GitHub import settings.",
        );
      })
      .finally(() => {
        setSettingsLoading(false);
      });
  };

  useEffect(() => {
    if (!open) return;
    let active = true;
    setSettingsLoading(true);
    setSettingsError(null);
    loadWorkspaceSkillsSettings()
      .then((data) => {
        if (active) {
          setSettings(data);
          setSettingsError(null);
        }
      })
      .catch((err) => {
        if (active) {
          setSettings(null);
          setSettingsError(
            err instanceof Error ? err.message : "Could not check GitHub import settings.",
          );
        }
      })
      .finally(() => {
        if (active) setSettingsLoading(false);
      });
    return () => {
      active = false;
    };
  }, [open]);

  const serverFlagOn = settings?.server_flag_enabled ?? false;
  const githubEnabled = settings?.github_import_enabled ?? false;
  const disabledBy = settings?.disabled_by ?? null;

  const handleFolderPicked = async (fileList: FileList | null) => {
    if (!fileList || fileList.length === 0) return;
    setError(null);
    try {
      const entries = Array.from(fileList).map((f) => ({
        relativePath: (f as File & { webkitRelativePath?: string }).webkitRelativePath || f.name,
        size: f.size,
        readBytes: async () => new Uint8Array(await f.arrayBuffer()),
      }));
      const prepared = await prepareFolderUpload(entries);
      setSelectedSource({ kind: "folder", prepared });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not read that folder.");
    }
  };

  const handleZipPicked = (fileList: FileList | null) => {
    const file = fileList?.[0];
    if (!file) return;
    setError(null);
    if (file.size > MAX_ZIP_UPLOAD_BYTES) {
      setError(ZIP_TOO_BIG_MESSAGE);
      return;
    }
    setSelectedSource({ kind: "zip", file });
  };

  const handleDrop = async (e: React.DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    setIsDragOver(false);
    if (busyLabel) return;
    setError(null);
    const items = Array.from(e.dataTransfer.items ?? []);
    const firstWithEntry = items.find(
      (item) => typeof (item as DataTransferItem & { webkitGetAsEntry?: () => unknown }).webkitGetAsEntry === "function",
    ) as (DataTransferItem & { webkitGetAsEntry: () => DropEntry | null }) | undefined;
    const entry = firstWithEntry?.webkitGetAsEntry?.() ?? null;
    if (entry?.isDirectory) {
      try {
        const collected: {
          relativePath: string;
          size: number;
          readBytes: () => Promise<Uint8Array>;
        }[] = [];
        await collectDroppedDirectory(entry, entry.name, collected);
        if (collected.length === 0) {
          setError("That folder doesn't have any files.");
          return;
        }
        const prepared = await prepareFolderUpload(collected);
        setSelectedSource({ kind: "folder", prepared });
      } catch (err) {
        setError(err instanceof Error ? err.message : "Could not read that folder.");
      }
      return;
    }
    const file = e.dataTransfer.files?.[0];
    if (file && file.name.toLowerCase().endsWith(".zip")) {
      if (file.size > MAX_ZIP_UPLOAD_BYTES) {
        setError(ZIP_TOO_BIG_MESSAGE);
        return;
      }
      setSelectedSource({ kind: "zip", file });
      return;
    }
    setError("Drop a folder or a .zip archive.");
  };

  const displaySource = (sourceUrl: string | null | undefined, src: SourceChoice): string => {
    if (sourceUrl) return sourceUrl.replace(/^https?:\/\//, "");
    return sourceLabel(src);
  };

  const effectiveSource = (): SourceChoice | null => {
    if (selectedSource) return selectedSource;
    const trimmed = githubUrl.trim();
    if (githubEnabled && trimmed) return { kind: "github", url: trimmed };
    return null;
  };

  const sourceLabel = (src: SourceChoice): string => {
    if (src.kind === "github") return src.url;
    if (src.kind === "zip") return src.file.name;
    return src.prepared.folderName;
  };

  const mergeSkipped = (src: SourceChoice, serverSkipped: SkippedImportFile[]): SkippedImportFile[] => {
    const localSkipped = src.kind === "folder" ? src.prepared.skippedFiles : [];
    if (localSkipped.length === 0) return serverSkipped;
    const seen = new Set(serverSkipped.map((s) => s.path));
    return [...localSkipped.filter((s) => !seen.has(s.path)), ...serverSkipped];
  };

  const toImportInput = (
    src: SourceChoice,
    confirm: boolean,
    previewSha256?: string,
  ): WebSkillImportInput => {
    if (src.kind === "zip") return { source: "zip", file: src.file, confirm, previewSha256 };
    if (src.kind === "folder") {
      return {
        source: "folder",
        files: src.prepared.files,
        folderName: src.prepared.folderName,
        confirm,
        previewSha256,
      };
    }
    return { source: "github", url: src.url, confirm, previewSha256 };
  };

  const toReimportInput = (
    src: SourceChoice,
    confirm: boolean,
    previewSha256?: string,
  ): WebSkillReimportInput => {
    if (src.kind === "zip") return { source: "zip", file: src.file, confirm, previewSha256 };
    if (src.kind === "folder") {
      return {
        source: "folder",
        files: src.prepared.files,
        folderName: src.prepared.folderName,
        confirm,
        previewSha256,
      };
    }
    return { source: "github", url: src.url, confirm, previewSha256 };
  };

  const handleCancel = () => {
    if (isSaving) return;
    requestGenRef.current += 1;
    setBusyLabel(null);
    onClose();
  };

  const runPreviewForSource = async (src: SourceChoice) => {
    const gen = ++requestGenRef.current;
    setError(null);
    setNotice(null);
    setCandidatePaths([]);
    setCandidateSourceKind(null);
    setBusyLabel(src.kind === "github" ? "Fetching from GitHub…" : "Reading files…");
    try {
      if (isReimport && reimportTarget) {
        const res = await reimportSkill(reimportTarget.id, toReimportInput(src, false));
        if (requestGenRef.current !== gen) return;
        setReimportPreview({
          source: src,
          result: { ...res, skipped_files: mergeSkipped(src, res.skipped_files) },
        });
      } else {
        const res = await importSkill(toImportInput(src, false));
        if (requestGenRef.current !== gen) return;
        setImportPreview({
          source: src,
          result: { ...res, skipped_files: mergeSkipped(src, res.skipped_files) },
        });
      }
    } catch (err) {
      if (requestGenRef.current !== gen) return;
      const paths = extractCandidatePaths(err);
      setCandidatePaths(paths);
      setCandidateSourceKind(paths.length > 0 ? src.kind : null);
      setError(formatImportError(err, "Could not import skill."));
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
    await runPreviewForSource({ kind: "github", url: nextUrl });
  };

  const handleReplaceExisting = async () => {
    if (!importPreview?.result.existing_skill_id) return;
    const gen = ++requestGenRef.current;
    setError(null);
    setBusyLabel("Checking existing skill…");
    try {
      const existing = await loadSkill(importPreview.result.existing_skill_id);
      const res = await reimportSkill(existing.id, toReimportInput(importPreview.source, false));
      if (requestGenRef.current !== gen) return;
      setReplaceTarget(existing);
      setReimportPreview({
        source: importPreview.source,
        result: { ...res, skipped_files: mergeSkipped(importPreview.source, res.skipped_files) },
      });
      setImportPreview(null);
    } catch (err) {
      if (requestGenRef.current !== gen) return;
      setError(err instanceof Error ? err.message : "Could not load existing skill.");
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
      setBusyLabel("Replacing skill…");
      try {
        const res = await reimportSkill(
          activeReimportTarget.id,
          toReimportInput(reimportPreview.source, true, reimportPreview.result.preview_sha256),
        );
        if (res.skill) onImported(res.skill);
      } catch (err) {
        if (
          err instanceof ApiError &&
          err.status === 409 &&
          extractErrorCode(err) === "preview_changed"
        ) {
          setBusyLabel("Refreshing preview…");
          try {
            const refreshed = await reimportSkill(
              activeReimportTarget.id,
              toReimportInput(reimportPreview.source, false),
            );
            setReimportPreview({
              source: reimportPreview.source,
              result: {
                ...refreshed,
                skipped_files: mergeSkipped(reimportPreview.source, refreshed.skipped_files),
              },
            });
            setNotice(
              "This skill or its source changed while you were reviewing. Review the updated diff before replacing.",
            );
          } catch (refreshErr) {
            setError(formatImportError(refreshErr, "Could not refresh preview."));
          }
        } else {
          setError(formatImportError(err, "Could not replace skill."));
        }
      } finally {
        setIsSaving(false);
        setBusyLabel(null);
      }
      return;
    }
    if (importPreview) {
      setIsSaving(true);
      setBusyLabel("Importing skill…");
      try {
        const res = await importSkill(
          toImportInput(importPreview.source, true, importPreview.result.preview_sha256),
        );
        if (res.skill) onImported(res.skill);
      } catch (err) {
        if (
          err instanceof ApiError &&
          err.status === 409 &&
          extractErrorCode(err) === "preview_changed"
        ) {
          setBusyLabel("Refreshing preview…");
          try {
            const refreshed = await importSkill(toImportInput(importPreview.source, false));
            setImportPreview({
              source: importPreview.source,
              result: {
                ...refreshed,
                skipped_files: mergeSkipped(importPreview.source, refreshed.skipped_files),
              },
            });
            setNotice(
              "The source changed while you were reviewing. Review the updated preview before importing.",
            );
          } catch (refreshErr) {
            setError(formatImportError(refreshErr, "Could not refresh preview."));
          }
        } else {
          setError(formatImportError(err, "Could not import skill."));
        }
      } finally {
        setIsSaving(false);
        setBusyLabel(null);
      }
    }
  };

  const renderSkipped = (skipped: SkippedImportFile[]) => {
    if (skipped.length === 0) return null;
    const shown = skipped.slice(0, MAX_VISIBLE_SKIPPED);
    const extra = skipped.length - shown.length;
    return (
      <Box sx={{ border: 1, borderColor: "divider", borderRadius: 1, p: 1.5 }}>
        <Typography
          variant="caption"
          sx={{ color: "text.secondary", fontWeight: 500, display: "block", mb: 0.5 }}
        >
          {skipped.length} {skipped.length === 1 ? "file" : "files"} will be left out:
        </Typography>
        <Stack spacing={0.5}>
          {shown.map((item) => (
            <Stack
              key={`${item.path}-${item.reason}`}
              direction="row"
              spacing={2}
              sx={{ justifyContent: "space-between" }}
            >
              <Typography variant="caption" noWrap sx={{ ...MONO_SX, color: "text.secondary" }}>
                – {item.path}
              </Typography>
              <Typography variant="caption" sx={{ color: "text.secondary", flexShrink: 0 }}>
                {item.reason}
              </Typography>
            </Stack>
          ))}
          {extra > 0 && (
            <Typography variant="caption" sx={{ color: "text.secondary" }}>
              and {extra} more
            </Typography>
          )}
        </Stack>
      </Box>
    );
  };

  const title =
    reimportPreview && activeReimportTarget
      ? `Replace "${activeReimportTarget.title}"?`
      : importPreview
        ? `Import "${importPreview.result.slug}"`
        : isReimport && reimportTarget
          ? `Re-import "${reimportTarget.title}"`
          : "Import a skill";

  return (
    <Dialog open={open} onClose={isSaving ? undefined : handleCancel} maxWidth="sm" fullWidth>
      <DialogTitle>{title}</DialogTitle>
      <DialogContent>
        <Stack spacing={2} sx={{ pt: 0.5 }}>
          {!importPreview && !reimportPreview && (
            <Typography variant="body2" sx={{ color: "text.secondary" }}>
              {githubEnabled
                ? "Switch keeps a copy. It remembers where it came from, but never updates by itself."
                : "Switch keeps a copy of the files."}
            </Typography>
          )}

          {notice && <Alert severity="warning">{notice}</Alert>}
          {error && (
            <Alert severity="error">
              <Stack spacing={1}>
                <Typography variant="body2">{error}</Typography>
                {candidatePaths.length > 0 && candidateSourceKind === "github" && (
                  <Stack spacing={0.5}>
                    <Typography variant="caption" sx={{ color: "text.secondary" }}>
                      Pick one of the skills in this repository:
                    </Typography>
                    <Stack direction="row" spacing={0.75} useFlexGap sx={{ flexWrap: "wrap" }}>
                      {candidatePaths.map((p) => (
                        <Button
                          key={p}
                          size="small"
                          variant="outlined"
                          disabled={Boolean(busyLabel)}
                          onClick={() => void handlePickCandidatePath(p)}
                          sx={{ ...MONO_SX, textTransform: "none" }}
                        >
                          {p}
                        </Button>
                      ))}
                    </Stack>
                  </Stack>
                )}
                {candidatePaths.length > 0 && candidateSourceKind !== "github" && (
                  <Stack spacing={0.5}>
                    <Typography variant="caption" sx={{ color: "text.secondary" }}>
                      Import one skill folder at a time.
                    </Typography>
                    <Stack spacing={0.25}>
                      {candidatePaths.map((p) => (
                        <Typography key={p} variant="caption" sx={MONO_SX}>
                          • {p}
                        </Typography>
                      ))}
                    </Stack>
                  </Stack>
                )}
              </Stack>
            </Alert>
          )}

          {reimportPreview && activeReimportTarget ? (
            <Stack spacing={1.5}>
              <Typography variant="body2">
                All its files will be replaced with the{" "}
                {reimportPreview.result.files?.length ?? 0}{" "}
                {(reimportPreview.result.files?.length ?? 0) === 1 ? "file" : "files"} from{" "}
                <Box component="span" sx={MONO_SX}>
                  {displaySource(reimportPreview.result.source_url, reimportPreview.source)}
                </Box>
                .
              </Typography>
              {reimportPreview.result.edited_since_import && (
                <Alert severity="warning">
                  This skill was changed after it was imported. Those changes will be lost.
                </Alert>
              )}
              <Typography variant="body2" sx={{ color: "text.secondary" }}>
                {formatDiffSummary(reimportPreview.result.diff)}
              </Typography>
              <Typography variant="body2" sx={{ color: "text.secondary" }}>
                {activeReimportTarget.attached_agents.length > 0
                  ? `It stays attached to ${activeReimportTarget.attached_agents.map((a) => a.display_name || a.name).join(", ")}.`
                  : "It isn't attached to any agent."}
              </Typography>
              <Typography variant="body2" sx={{ color: "text.secondary" }}>
                It keeps the short name{" "}
                <Box component="span" sx={MONO_SX}>
                  {activeReimportTarget.slug}
                </Box>
                .
                {reimportPreview.result.renamed_from
                  ? ` The new SKILL.md calls it ${reimportPreview.result.renamed_from}; Switch changes that back.`
                  : ""}
              </Typography>
              {reimportPreview.result.files && reimportPreview.result.files.length > 0 && (
                <Box sx={{ border: 1, borderColor: "divider", borderRadius: 1, p: 1.5 }}>
                  <Stack spacing={0.5}>
                    {reimportPreview.result.files.map((item) => (
                      <Stack
                        key={item.path}
                        direction="row"
                        spacing={2}
                        sx={{ justifyContent: "space-between" }}
                      >
                        <Typography variant="caption" noWrap sx={MONO_SX}>
                          ✓ {item.path}
                        </Typography>
                        <Typography variant="caption" sx={{ color: "text.secondary", flexShrink: 0 }}>
                          {formatSize(item.size_bytes)}
                        </Typography>
                      </Stack>
                    ))}
                  </Stack>
                </Box>
              )}
              {renderSkipped(reimportPreview.result.skipped_files)}
            </Stack>
          ) : importPreview ? (
            <Stack spacing={1.5}>
              <Typography variant="caption" sx={{ color: "text.secondary" }} noWrap>
                From{" "}
                <Box component="span" sx={MONO_SX}>
                  {displaySource(importPreview.result.source_url, importPreview.source)}
                </Box>
                {importPreview.result.source_kind === "github" ? " · from GitHub" : ""}
              </Typography>
              <Box sx={{ border: 1, borderColor: "divider", borderRadius: 1, p: 1.5 }}>
                <Typography variant="subtitle2">{importPreview.result.title}</Typography>
                <Typography
                  variant="caption"
                  sx={{ color: "text.secondary", ...MONO_SX, display: "block" }}
                >
                  {importPreview.result.slug}
                </Typography>
                {importPreview.result.description && (
                  <Typography variant="body2" sx={{ color: "text.secondary", mt: 0.5 }}>
                    {importPreview.result.description}
                  </Typography>
                )}
              </Box>
              {importPreview.result.renamed_from && (
                <Alert severity="info">
                  You already have a skill called{" "}
                  <Box component="span" sx={MONO_SX}>
                    {importPreview.result.renamed_from}
                  </Box>
                  , so this one will be{" "}
                  <Box component="span" sx={MONO_SX}>
                    {importPreview.result.slug}
                  </Box>
                  .
                  {importPreview.result.existing_skill_id && (
                    <>
                      {" "}
                      <Button
                        type="button"
                        size="small"
                        variant="text"
                        disabled={Boolean(busyLabel)}
                        onClick={() => void handleReplaceExisting()}
                        sx={{ p: 0, minWidth: 0, textTransform: "none", verticalAlign: "baseline" }}
                      >
                        Replace mine instead…
                      </Button>
                    </>
                  )}
                </Alert>
              )}
              <Typography variant="body2">
                {importPreview.result.file_count}{" "}
                {importPreview.result.file_count === 1 ? "file" : "files"} will be imported.
                {importPreview.result.skipped_files.length > 0
                  ? ` ${importPreview.result.skipped_files.length} will be left out.`
                  : ""}
              </Typography>
              {importPreview.result.files && importPreview.result.files.length > 0 && (
                <Box sx={{ border: 1, borderColor: "divider", borderRadius: 1, p: 1.5 }}>
                  <Stack spacing={0.5}>
                    {importPreview.result.files.map((item) => (
                      <Stack
                        key={item.path}
                        direction="row"
                        spacing={2}
                        sx={{ justifyContent: "space-between" }}
                      >
                        <Typography variant="caption" noWrap sx={MONO_SX}>
                          ✓ {item.path}
                        </Typography>
                        <Typography variant="caption" sx={{ color: "text.secondary", flexShrink: 0 }}>
                          {formatSize(item.size_bytes)}
                        </Typography>
                      </Stack>
                    ))}
                  </Stack>
                </Box>
              )}
              {renderSkipped(importPreview.result.skipped_files)}
            </Stack>
          ) : (
            <Stack spacing={2}>
              <Box
                onDragOver={(e) => {
                  e.preventDefault();
                  if (!busyLabel) setIsDragOver(true);
                }}
                onDragLeave={() => setIsDragOver(false)}
                onDrop={(e) => void handleDrop(e)}
                sx={{
                  border: 1,
                  borderStyle: "dashed",
                  borderColor: isDragOver ? "primary.main" : "divider",
                  bgcolor: isDragOver ? "action.hover" : "transparent",
                  borderRadius: 1.5,
                  p: 3,
                  textAlign: "center",
                  transition: "border-color 120ms ease, background-color 120ms ease",
                }}
              >
                <Typography variant="body2" sx={{ mb: 1.5 }}>
                  {selectedSource?.kind === "folder"
                    ? (() => {
                        const count = Object.keys(selectedSource.prepared.files).length;
                        return `Selected folder: ${selectedSource.prepared.folderName} (${count} ${count === 1 ? "file" : "files"})`;
                      })()
                    : selectedSource?.kind === "zip"
                      ? `Selected archive: ${selectedSource.file.name}`
                      : "Drop a folder or a .zip here"}
                </Typography>
                <Stack direction="row" spacing={1.5} sx={{ justifyContent: "center" }}>
                  <Button
                    type="button"
                    variant="outlined"
                    size="small"
                    startIcon={<FolderOpen size="1em" />}
                    disabled={Boolean(busyLabel)}
                    onClick={() => folderInputRef.current?.click()}
                  >
                    Choose a folder
                  </Button>
                  <Button
                    type="button"
                    variant="outlined"
                    size="small"
                    startIcon={<FileArchive size="1em" />}
                    disabled={Boolean(busyLabel)}
                    onClick={() => zipInputRef.current?.click()}
                  >
                    Choose a zip
                  </Button>
                </Stack>
                <input
                  ref={folderInputRef}
                  type="file"
                  hidden
                  multiple
                  {...({ webkitdirectory: "", directory: "" } as Record<string, string>)}
                  onChange={(e) => {
                    void handleFolderPicked(e.target.files);
                    e.target.value = "";
                  }}
                />
                <input
                  ref={zipInputRef}
                  type="file"
                  accept=".zip,application/zip"
                  hidden
                  onChange={(e) => {
                    handleZipPicked(e.target.files);
                    e.target.value = "";
                  }}
                />
              </Box>

              {settingsLoading ? (
                <Typography variant="caption" sx={{ color: "text.secondary" }}>
                  Checking GitHub import settings…
                </Typography>
              ) : settingsError ? (
                <Alert
                  severity="warning"
                  action={
                    <Button
                      color="inherit"
                      size="small"
                      onClick={() => void fetchSettings()}
                    >
                      Retry
                    </Button>
                  }
                >
                  Could not check GitHub import settings.
                </Alert>
              ) : serverFlagOn && githubEnabled ? (
                <>
                  <Divider>or</Divider>
                  <TextField
                    label="GitHub link"
                    placeholder="https://github.com/…"
                    helperText="A public repo, a folder in one, or a single SKILL.md."
                    value={githubUrl}
                    disabled={Boolean(busyLabel)}
                    onChange={(e) => {
                      setGithubUrl(e.target.value);
                      if (e.target.value.trim()) setSelectedSource(null);
                    }}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" && effectiveSource() && !busyLabel) {
                        e.preventDefault();
                        void handleContinue();
                      }
                    }}
                    fullWidth
                  />
                </>
              ) : serverFlagOn && !githubEnabled && disabledBy === "organization" ? (
                <Typography variant="body2" sx={{ color: "text.secondary" }}>
                  Importing from GitHub is turned off for your organization.
                </Typography>
              ) : serverFlagOn && !githubEnabled && disabledBy === "workspace" ? (
                <Typography variant="body2" sx={{ color: "text.secondary" }}>
                  Importing from GitHub is turned off for this workspace.
                </Typography>
              ) : null}
            </Stack>
          )}
        </Stack>
      </DialogContent>
      <DialogActions sx={{ justifyContent: importPreview || reimportPreview ? "space-between" : "flex-end" }}>
        {(importPreview || reimportPreview) && (
          <Button
            startIcon={<ArrowLeft size="1em" />}
            disabled={Boolean(busyLabel)}
            onClick={() => {
              setImportPreview(null);
              setReimportPreview(null);
              setReplaceTarget(null);
            }}
          >
            Back
          </Button>
        )}
        <Stack direction="row" spacing={1}>
          <Button onClick={handleCancel} disabled={isSaving}>
            Cancel
          </Button>
          {reimportPreview ? (
            <Button
              variant="contained"
              color="error"
              disabled={Boolean(busyLabel)}
              onClick={() => void handleConfirm()}
            >
              {busyLabel ?? "Replace skill"}
            </Button>
          ) : importPreview ? (
            <Button
              variant="contained"
              disabled={Boolean(busyLabel)}
              onClick={() => void handleConfirm()}
            >
              {busyLabel ??
                `Import ${importPreview.result.file_count} ${importPreview.result.file_count === 1 ? "file" : "files"}`}
            </Button>
          ) : (
            <Button
              variant="contained"
              disabled={!effectiveSource() || Boolean(busyLabel)}
              onClick={() => void handleContinue()}
            >
              {busyLabel ?? "Continue"}
            </Button>
          )}
        </Stack>
      </DialogActions>
    </Dialog>
  );
}
