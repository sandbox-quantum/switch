import {
  Check,
  File as FileIcon,
  FileArchive,
  FileText,
  Folder,
  Minus,
  Upload,
  X,
} from "lucide-react";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  Link,
  Stack,
  Typography,
} from "@mui/material";
import { useEffect, useRef, useState } from "react";
import type {
  SkillDetail,
  SkillImportConfirmation,
  SkillImportPreviewFile,
  SkillImportSkippedFile,
  SkillReimportConfirmation,
  SkillReimportResult,
  WebSkillImportSource,
} from "@switch-console/switch-client/contracts/skills";
import { skillsClient } from "../../data/clients";
import { ApiError } from "../../data/gatewayCall";
import {
  SKILL_HEADER_MISSING_MESSAGE,
  isFallbackSkillName,
  isSkillHeaderRejection,
  skillHeaderProblem,
} from "@switch-console/chat-ui/model/skill-frontmatter";
import { MONO_SX } from "../../theme/format";
import {
  UNSUPPORTED_SKILL_FILE_MESSAGE,
  classifySkillImportFile,
  filterWebFolderFiles,
  formatSkillApiError,
  formatSkillBytes,
  isExecutableSkillFile,
  readDroppedWebFolder,
  skillFileTooBigMessage,
} from "./skillFiles";
import { useSkillLimits } from "./useSkillLimits";

interface ReimportTarget {
  id: string;
  title: string;
  slug: string;
}

interface Props {
  open: boolean;
  reimportTarget?: ReimportTarget | null;
  onClose: () => void;
  onImported?: (skill: SkillDetail) => void;
  onReimported?: (result: SkillReimportResult) => void;
}

function sourceDisplayLabel(source: WebSkillImportSource | null): string {
  if (!source) return "";
  if (source.kind === "folder") return source.folderName;
  return source.file.name;
}

class LocalSourceChangedError extends Error {
  constructor() {
    super(
      "The selected skill files changed since the preview. Choose the file or folder again to review an updated preview.",
    );
    this.name = "LocalSourceChangedError";
  }
}

/** Probe selected browser File handles before sending confirm so a file
 * modified on disk after selection (which otherwise causes Chromium's
 * ERR_UPLOAD_FILE_CHANGED -> TypeError: Failed to fetch) surfaces a clear
 * preview-changed message instead of a raw network failure. */
async function assertSourceReadable(source: WebSkillImportSource): Promise<void> {
  const files = source.kind === "folder" ? source.entries.map((e) => e.file) : [source.file];
  for (const file of files) {
    if (typeof file.slice !== "function") continue;
    try {
      await file.slice(0, 1).arrayBuffer();
    } catch {
      throw new LocalSourceChangedError();
    }
  }
}

function isLocalSourceChangedFailure(err: unknown): boolean {
  if (err instanceof LocalSourceChangedError) return true;
  if (err instanceof DOMException && err.name === "NotReadableError") return true;
  return false;
}

function extractCandidatePaths(err: unknown): string[] {
  if (err instanceof ApiError && err.detail && typeof err.detail === "object") {
    const raw = (err.detail as { candidate_paths?: unknown }).candidate_paths;
    if (Array.isArray(raw)) {
      return raw.filter((p): p is string => typeof p === "string");
    }
  }
  return [];
}

/** The server refused a SKILL.md because its header doesn't parse. */
function isHeaderRejection(err: unknown): boolean {
  if (err instanceof ApiError && err.detail && typeof err.detail === "object") {
    const detail = err.detail as { error_code?: unknown; message?: unknown };
    return isSkillHeaderRejection(detail.error_code, detail.message);
  }
  return false;
}

function isPreviewChangedError(err: unknown): boolean {
  if (err instanceof ApiError && err.detail && typeof err.detail === "object") {
    return (err.detail as { error_code?: unknown }).error_code === "preview_changed";
  }
  return false;
}

function ErrorAlert({
  message,
  candidatePaths = [],
}: {
  message: string;
  candidatePaths?: string[];
}) {
  return (
    <Alert severity="error">
      <Typography variant="body2">{message}</Typography>
      {candidatePaths.length > 0 && (
        <Box component="ul" sx={{ mt: 0.75, mb: 0, pl: 2.5, ...MONO_SX, fontSize: 12 }}>
          {candidatePaths.map((p) => (
            <li key={p}>{p}</li>
          ))}
        </Box>
      )}
    </Alert>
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
  const visibleSkipped = showAllSkipped ? skippedFiles : skippedFiles.slice(0, 8);
  const hasSkipped = visibleSkipped.length > 0;
  return (
    <Box
      sx={{
        border: 1,
        borderColor: "divider",
        borderRadius: 1,
        maxHeight: "38vh",
        overflowY: "auto",
      }}
    >
      {visibleSkipped.map((s, idx) => (
        <Stack
          key={`skip:${s.path}`}
          direction="row"
          sx={{
            px: 1.5,
            py: 0.75,
            borderTop: idx > 0 ? 1 : 0,
            borderColor: "divider",
            justifyContent: "space-between",
            alignItems: "center",
            color: "text.secondary",
          }}
        >
          <Stack direction="row" spacing={1} sx={{ alignItems: "center", minWidth: 0 }}>
            <Minus size={14} />
            <Typography variant="caption" noWrap sx={MONO_SX}>
              {s.path}
            </Typography>
          </Stack>
          <Typography variant="caption" sx={{ color: "text.secondary", ml: 1 }}>
            {s.reason}
          </Typography>
        </Stack>
      ))}
      {!showAllSkipped && skippedFiles.length > 8 && (
        <Box sx={{ borderTop: 1, borderColor: "divider", px: 1.5, py: 0.5 }}>
          <Link component="button" type="button" variant="caption" onClick={onShowAllSkipped}>
            and {skippedFiles.length - 8} more left out
          </Link>
        </Box>
      )}
      {files.map((f, idx) => (
        <Stack
          key={f.path}
          direction="row"
          sx={{
            px: 1.5,
            py: 0.75,
            borderTop: idx > 0 || hasSkipped ? 1 : 0,
            borderColor: "divider",
            justifyContent: "space-between",
            alignItems: "center",
          }}
        >
          <Stack direction="row" spacing={1} sx={{ alignItems: "center", minWidth: 0 }}>
            <Check size={14} />
            <Typography variant="caption" noWrap sx={MONO_SX}>
              {f.path}
            </Typography>
            {(f.runnable || isExecutableSkillFile(f.path)) && (
              <Chip
                label="Runnable"
                size="small"
                color="warning"
                variant="outlined"
                sx={{ height: 18, fontSize: "0.68rem" }}
              />
            )}
          </Stack>
          <Typography variant="caption" sx={{ color: "text.secondary" }}>
            {formatSkillBytes(f.size_bytes)}
          </Typography>
        </Stack>
      ))}
    </Box>
  );
}

type FailedPick = { kind: "md" | "zip" | "folder" | "file"; name: string; meta: string };

function describeFile(file: File): FailedPick {
  return {
    kind: classifySkillImportFile(file.name) ?? "file",
    name: file.name,
    meta: formatSkillBytes(file.size),
  };
}

function describeSource(source: WebSkillImportSource): FailedPick {
  if (source.kind !== "folder") return describeFile(source.file);
  const count = source.entries.length;
  const bytes = source.entries.reduce((sum, e) => sum + e.file.size, 0);
  return {
    kind: "folder",
    name: source.folderName,
    meta: `${count} ${count === 1 ? "file" : "files"} · ${formatSkillBytes(bytes)}`,
  };
}

const FAILED_PICK_ICON = { md: FileText, zip: FileArchive, folder: Folder, file: FileIcon };

function ChooseLinks({
  onChooseFolder,
  onChooseFile,
}: {
  onChooseFolder: () => void;
  onChooseFile: () => void;
}) {
  return (
    <>
      <Link component="button" type="button" onClick={onChooseFolder}>
        choose a folder
      </Link>{" "}
      ·{" "}
      <Link component="button" type="button" onClick={onChooseFile}>
        choose a file
      </Link>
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
    <Stack spacing={1.25} sx={{ textAlign: "left" }}>
      <Stack direction="row" spacing={1.5} sx={{ alignItems: "center" }}>
        <Box
          sx={{
            width: 38,
            height: 38,
            borderRadius: 1,
            bgcolor: "action.hover",
            color: "primary.main",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            flexShrink: 0,
          }}
        >
          <Icon size={18} />
        </Box>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography variant="body2" noWrap sx={{ ...MONO_SX, fontWeight: 500 }}>
            {failed.name}
          </Typography>
          <Typography variant="caption" sx={{ color: "text.secondary" }}>
            {failed.meta}
          </Typography>
        </Box>
        <IconButton size="small" aria-label="Clear selection" title="Clear selection" onClick={onClear}>
          <X size={16} />
        </IconButton>
      </Stack>
      <Typography
        variant="caption"
        sx={{ color: "text.secondary", borderTop: 1, borderColor: "divider", pt: 1 }}
      >
        Drop another item, or{" "}
        <ChooseLinks onChooseFolder={onChooseFolder} onChooseFile={onChooseFile} />
      </Typography>
    </Stack>
  );
}

export default function ImportSkillDialog({
  open,
  reimportTarget,
  onClose,
  onImported,
  onReimported,
}: Props) {
  const [target, setTarget] = useState<ReimportTarget | null>(reimportTarget ?? null);
  const isReimport = target !== null;

  const [source, setSource] = useState<WebSkillImportSource | null>(null);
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

  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const folderInputRef = useRef<HTMLInputElement | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const closedRef = useRef(false);

  useEffect(() => {
    closedRef.current = !open;
    return () => {
      closedRef.current = true;
      abortRef.current?.abort();
    };
  }, [open]);

  const handleClose = () => {
    if (savingStep2) return;
    closedRef.current = true;
    abortRef.current?.abort();
    abortRef.current = null;
    onClose();
  };

  const forceClose = () => {
    closedRef.current = true;
    abortRef.current?.abort();
    abortRef.current = null;
    onClose();
  };

  const limits = useSkillLimits(open);
  const effectiveSource: WebSkillImportSource | null = source;
  const shownFailure = error ? failed : null;

  const nextAbortController = () => {
    abortRef.current?.abort();
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    return ctrl;
  };

  /** Refuse what was picked: step 1 shows the error and the picked name, and
   * the drop zone takes another pick straight away. */
  const refuse = (message: string, what: FailedPick | null, paths: string[] = []) => {
    setSource(null);
    setError(message);
    setFailed(what);
    setCandidatePaths(paths);
  };

  /** Check a picked source straight away: the header of a lone .md, then the
   * server's preview. Success opens the preview; anything else stays on step 1. */
  const checkSource = async (picked: WebSkillImportSource) => {
    const ctrl = nextAbortController();
    const what = describeSource(picked);
    setBusy(true);
    setSource(null);
    setError(null);
    setFailed(null);
    setCandidatePaths([]);
    const stale = () => closedRef.current || ctrl.signal.aborted;
    // A lone .md must look like a skill. The server would otherwise name it
    // after the file and import it with no description.
    const isMd = picked.kind === "md";
    try {
      const mdText = isMd ? await picked.file.text() : "";
      const headerProblem = isMd ? skillHeaderProblem(mdText) : null;
      if (headerProblem) {
        if (!stale()) refuse(headerProblem, what);
        return;
      }
      if (isReimport && target) {
        const res = await skillsClient.reimport(target.id, picked, {
          confirm: false,
          signal: ctrl.signal,
        });
        if (stale()) return;
        // The server found no description in the header after all.
        if (isMd && "requires_confirmation" in res && res.description_preserved) {
          refuse(SKILL_HEADER_MISSING_MESSAGE, what);
          return;
        }
        setSource(picked);
        if ("requires_confirmation" in res && res.requires_confirmation) {
          setReimportPreview(res);
          setShowAllSkipped(false);
        } else {
          onReimported?.(res as SkillReimportResult);
          handleClose();
        }
      } else {
        const res = await skillsClient.import(picked, {
          preview: true,
          signal: ctrl.signal,
        });
        if (stale()) return;
        // The server found no description or no name in the header after all.
        if (
          isMd &&
          "requires_confirmation" in res &&
          (!res.description || isFallbackSkillName(res.slug, mdText))
        ) {
          refuse(SKILL_HEADER_MISSING_MESSAGE, what);
          return;
        }
        setSource(picked);
        if ("requires_confirmation" in res && res.requires_confirmation) {
          setImportPreview(res);
          setShowAllSkipped(false);
        } else {
          onImported?.(res as SkillDetail);
          handleClose();
        }
      }
    } catch (err) {
      if (stale()) return;
      if (isMd && isHeaderRejection(err)) {
        refuse(SKILL_HEADER_MISSING_MESSAGE, what);
        return;
      }
      refuse(
        formatSkillApiError(err, "Could not read that skill."),
        what,
        extractCandidatePaths(err),
      );
    } finally {
      if (!closedRef.current && abortRef.current === ctrl) {
        setBusy(false);
      }
    }
  };

  const handleFilePicked = (fileList: FileList | File[] | null) => {
    const file = fileList?.[0];
    if (!file || busy) return;
    const kind = classifySkillImportFile(file.name);
    if (!kind) {
      refuse(UNSUPPORTED_SKILL_FILE_MESSAGE, describeFile(file));
      return;
    }
    // A .md gets the skill's own limit first, however big it is, as in Console.
    if (kind === "md" && file.size > limits.maxSkillBytes) {
      refuse(skillFileTooBigMessage(limits.maxSkillBytes), describeFile(file));
      return;
    }
    if (file.size > limits.uploadMaxBytes) {
      refuse(
        `That file is too big to upload (more than ${formatSkillBytes(limits.uploadMaxBytes)}).`,
        describeFile(file),
      );
      return;
    }
    void checkSource({ kind, file });
  };

  const handleFolderPicked = (fileList: FileList | File[] | null) => {
    if (!fileList || fileList.length === 0 || busy) return;
    const files = Array.from(fileList);
    try {
      const filtered = filterWebFolderFiles(files, undefined, limits);
      void checkSource({
        kind: "folder",
        folderName: filtered.folderName,
        entries: filtered.entries,
        skippedFiles: filtered.skippedFiles,
      });
    } catch (err) {
      const folderName = files[0]?.webkitRelativePath?.split("/")[0];
      refuse(
        formatSkillApiError(err, "Could not read folder."),
        folderName ? { kind: "folder", name: folderName, meta: "Folder" } : null,
      );
    }
  };

  const handleDrop = async (e: React.DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    setDragOver(false);
    if (busy) return;
    // Snapshot synchronously before any `await`: browsers clear
    // `DataTransfer.files` as soon as the synchronous drop handler returns.
    const droppedFiles = Array.from(e.dataTransfer.files);
    try {
      if (e.dataTransfer.items && e.dataTransfer.items.length > 0) {
        // Busy while a dropped folder is walked, so a pick made meanwhile
        // can't be overwritten when the walk ends.
        setBusy(true);
        let walked: Awaited<ReturnType<typeof readDroppedWebFolder>>;
        try {
          walked = await readDroppedWebFolder(e.dataTransfer.items, limits);
        } finally {
          if (!closedRef.current) setBusy(false);
        }
        if (closedRef.current) return;
        if (walked) {
          void checkSource({
            kind: "folder",
            folderName: walked.folderName,
            entries: walked.entries,
            skippedFiles: walked.skippedFiles,
          });
          return;
        }
      }
      if (droppedFiles.length === 1) {
        handleFilePicked(droppedFiles);
      } else if (droppedFiles.length > 0) {
        handleFolderPicked(droppedFiles);
      }
    } catch (err) {
      if (!closedRef.current) {
        refuse(formatSkillApiError(err, "Could not read dropped folder."), null);
      }
    }
  };

  /** Back from a preview: an empty step 1. */
  const backToStart = () => {
    setSource(null);
    setError(null);
    setFailed(null);
    setCandidatePaths([]);
  };

  const handleSwitchToReimport = async (existingId: string, existingSlug: string) => {
    if (!effectiveSource) return;
    const ctrl = nextAbortController();
    setBusy(true);
    setError(null);
    try {
      const res = await skillsClient.reimport(existingId, effectiveSource, {
        confirm: false,
        signal: ctrl.signal,
      });
      if (closedRef.current || ctrl.signal.aborted) return;
      setTarget({
        id: existingId,
        title: importPreview?.title || existingSlug,
        slug: existingSlug,
      });
      setImportPreview(null);
      setShowAllSkipped(false);
      if ("requires_confirmation" in res && res.requires_confirmation) {
        setReimportPreview(res);
      }
    } catch (err) {
      if (closedRef.current || ctrl.signal.aborted) return;
      setError(formatSkillApiError(err, "Could not prepare re-import."));
    } finally {
      if (!closedRef.current && abortRef.current === ctrl) {
        setBusy(false);
      }
    }
  };

  const handleConfirmImport = async () => {
    if (!effectiveSource || !importPreview) return;
    const ctrl = nextAbortController();
    setBusy(true);
    setSavingStep2(true);
    setError(null);
    try {
      await assertSourceReadable(effectiveSource);
      const res = await skillsClient.import(effectiveSource, {
        preview: false,
        confirm: true,
        confirmSkipped: true,
        previewSha256: importPreview.preview_sha256,
        signal: ctrl.signal,
      });
      if (closedRef.current || ctrl.signal.aborted) return;
      if (!("requires_confirmation" in res)) {
        onImported?.(res);
        forceClose();
      }
    } catch (err) {
      if (closedRef.current || ctrl.signal.aborted) return;
      if (isLocalSourceChangedFailure(err)) {
        setImportPreview(null);
        refuse(new LocalSourceChangedError().message, effectiveSource ? describeSource(effectiveSource) : null);
      } else if (isPreviewChangedError(err)) {
        setImportPreview(null);
        refuse(formatSkillApiError(err, "Could not import skill."), effectiveSource ? describeSource(effectiveSource) : null);
      } else {
        setError(formatSkillApiError(err, "Could not import skill."));
      }
    } finally {
      if (!closedRef.current && abortRef.current === ctrl) {
        setBusy(false);
        setSavingStep2(false);
      }
    }
  };

  const handleConfirmReimport = async () => {
    if (!effectiveSource || !target || !reimportPreview) return;
    const ctrl = nextAbortController();
    setBusy(true);
    setSavingStep2(true);
    setError(null);
    try {
      await assertSourceReadable(effectiveSource);
      const res = await skillsClient.reimport(target.id, effectiveSource, {
        confirm: true,
        previewSha256: reimportPreview.preview_sha256,
        signal: ctrl.signal,
      });
      if (closedRef.current || ctrl.signal.aborted) return;
      if (!("requires_confirmation" in res)) {
        onReimported?.(res);
        forceClose();
      }
    } catch (err) {
      if (closedRef.current || ctrl.signal.aborted) return;
      if (isLocalSourceChangedFailure(err)) {
        setReimportPreview(null);
        refuse(new LocalSourceChangedError().message, effectiveSource ? describeSource(effectiveSource) : null);
      } else if (isPreviewChangedError(err)) {
        setReimportPreview(null);
        refuse(formatSkillApiError(err, "Could not replace skill."), effectiveSource ? describeSource(effectiveSource) : null);
      } else {
        setError(formatSkillApiError(err, "Could not replace skill."));
      }
    } finally {
      if (!closedRef.current && abortRef.current === ctrl) {
        setBusy(false);
        setSavingStep2(false);
      }
    }
  };

  return (
    <Dialog open={open} onClose={handleClose} maxWidth="sm" fullWidth>
      {!importPreview && !reimportPreview ? (
        <>
          <DialogTitle>
            {isReimport ? `Re-import "${target.title}"` : "Import a skill"}
          </DialogTitle>
          <DialogContent>
            <Stack spacing={2} sx={{ pt: 0.5 }}>
              <Typography variant="body2" sx={{ color: "text.secondary" }}>
                Up to {formatSkillBytes(limits.uploadMaxBytes)}.
              </Typography>

              <Box
                aria-busy={busy}
                onDragOver={(e) => {
                  e.preventDefault();
                  if (!busy) setDragOver(true);
                }}
                onDragLeave={() => setDragOver(false)}
                onDrop={(e) => void handleDrop(e)}
                sx={{
                  border: shownFailure && !dragOver ? "1px solid" : "1px dashed",
                  borderColor: dragOver || shownFailure ? "primary.main" : "divider",
                  borderRadius: 2,
                  p: shownFailure ? 1.5 : 3,
                  textAlign: "center",
                  bgcolor: dragOver || shownFailure ? "action.selected" : "action.hover",
                }}
              >
                {busy ? (
                  <Stack spacing={0.5} sx={{ alignItems: "center" }}>
                    <CircularProgress size={20} aria-label="Reading files" />
                    <Typography variant="body2" sx={{ fontWeight: 500 }}>
                      Reading files…
                    </Typography>
                  </Stack>
                ) : shownFailure ? (
                  <FailedPickCard
                    failed={shownFailure}
                    onClear={backToStart}
                    onChooseFolder={() => folderInputRef.current?.click()}
                    onChooseFile={() => fileInputRef.current?.click()}
                  />
                ) : (
                  <>
                    <Upload size={20} />
                    <Typography variant="body2" sx={{ fontWeight: 500, mt: 0.5 }}>
                      Drop a folder, a .zip or a skill&apos;s .md file here
                    </Typography>
                    <Typography variant="caption" sx={{ color: "text.secondary" }}>
                      or{" "}
                      <ChooseLinks
                        onChooseFolder={() => folderInputRef.current?.click()}
                        onChooseFile={() => fileInputRef.current?.click()}
                      />
                    </Typography>
                  </>
                )}
                <input
                  ref={fileInputRef}
                  type="file"
                  accept=".zip,.md"
                  style={{ display: "none" }}
                  onChange={(e) => {
                    handleFilePicked(e.target.files);
                    e.target.value = "";
                  }}
                />
                <input
                  ref={folderInputRef}
                  type="file"
                  multiple
                  webkitdirectory=""
                  style={{ display: "none" }}
                  onChange={(e) => {
                    handleFolderPicked(e.target.files);
                    e.target.value = "";
                  }}
                />
              </Box>

              {error && <ErrorAlert message={error} candidatePaths={candidatePaths} />}
            </Stack>
          </DialogContent>
          <DialogActions>
            <Button onClick={handleClose}>Cancel</Button>
          </DialogActions>
        </>
      ) : importPreview ? (
        <>
          <DialogTitle>Import &quot;{importPreview.suggested_slug}&quot;</DialogTitle>
          <DialogContent>
            <Stack spacing={2}>
              <Typography variant="caption" sx={{ color: "text.secondary" }}>
                From {sourceDisplayLabel(effectiveSource)}
              </Typography>

              <Box sx={{ border: 1, borderColor: "divider", borderRadius: 1, p: 1.5 }}>
                <Stack direction="row" spacing={1} sx={{ alignItems: "baseline" }}>
                  <Typography variant="subtitle2">{importPreview.title}</Typography>
                  <Typography variant="caption" sx={{ ...MONO_SX, color: "text.secondary" }}>
                    {importPreview.suggested_slug}
                  </Typography>
                </Stack>
                {importPreview.description && (
                  <Typography
                    variant="caption"
                    sx={{ color: "text.secondary", display: "block", mt: 0.5 }}
                  >
                    {importPreview.description}
                  </Typography>
                )}
              </Box>

              <Typography variant="body2">
                {importPreview.files.length} {importPreview.files.length === 1 ? "file" : "files"}{" "}
                will be imported ({formatSkillBytes(importPreview.total_size_bytes)}).
                {importPreview.skipped_files.length > 0 &&
                  ` ${importPreview.skipped_files.length} ${importPreview.skipped_files.length === 1 ? "file" : "files"} will be left out.`}
              </Typography>

              <PreviewFileList
                files={importPreview.files}
                skippedFiles={importPreview.skipped_files}
                showAllSkipped={showAllSkipped}
                onShowAllSkipped={() => setShowAllSkipped(true)}
              />

              {importPreview.existing_skill_id && (
                <Alert severity="info">
                  You already have a skill called{" "}
                  <Box component="span" sx={MONO_SX}>
                    {importPreview.slug}
                  </Box>
                  , so this one will be{" "}
                  <Box component="span" sx={MONO_SX}>
                    {importPreview.suggested_slug}
                  </Box>
                  .{" "}
                  <Link
                    component="button"
                    type="button"
                    onClick={() =>
                      void handleSwitchToReimport(
                        importPreview.existing_skill_id as string,
                        importPreview.slug,
                      )
                    }
                  >
                    Replace mine instead…
                  </Link>
                </Alert>
              )}

              {error && <ErrorAlert message={error} />}
            </Stack>
          </DialogContent>
          <DialogActions sx={{ justifyContent: "space-between", px: 3 }}>
            <Button
              disabled={busy}
              onClick={() => {
                setImportPreview(null);
                backToStart();
              }}
            >
              ← Back
            </Button>
            <Stack direction="row" spacing={1}>
              <Button disabled={savingStep2} onClick={handleClose}>
                Cancel
              </Button>
              <Button
                variant="contained"
                disabled={busy}
                onClick={() => void handleConfirmImport()}
              >
                {busy
                  ? "Importing…"
                  : `Import ${importPreview.files.length} ${importPreview.files.length === 1 ? "file" : "files"}`}
              </Button>
            </Stack>
          </DialogActions>
        </>
      ) : reimportPreview ? (
        <>
          <DialogTitle>Replace &quot;{reimportPreview.title}&quot;?</DialogTitle>
          <DialogContent>
            <Stack spacing={2}>
              <Typography variant="body2" sx={{ color: "text.secondary" }}>
                All its files will be replaced with the {reimportPreview.file_count}{" "}
                {reimportPreview.file_count === 1 ? "file" : "files"} from{" "}
                {sourceDisplayLabel(effectiveSource)}.
              </Typography>

              {reimportPreview.edited_since_import && (
                <Alert severity="warning">
                  This skill was changed after it was imported. Those changes will be lost.
                </Alert>
              )}

              <Box component="ul" sx={{ m: 0, pl: 2.5, "& li": { mb: 0.75, fontSize: 13 } }}>
                <li>
                  {reimportPreview.diff.changed}{" "}
                  {reimportPreview.diff.changed === 1 ? "file changes" : "files change"},{" "}
                  {reimportPreview.diff.added} {reimportPreview.diff.added === 1 ? "is" : "are"} new
                  and {reimportPreview.diff.removed}{" "}
                  {reimportPreview.diff.removed === 1 ? "is" : "are"} removed.
                  {reimportPreview.skipped_files.length > 0 &&
                    ` ${reimportPreview.skipped_files.length} ${reimportPreview.skipped_files.length === 1 ? "file" : "files"} will be left out.`}
                </li>
                <li>
                  {reimportPreview.attached_agents.length === 0
                    ? "It isn't attached to any agent."
                    : `It stays attached to ${reimportPreview.attached_agents.map((a) => a.display_name || a.name).join(", ")}.`}
                </li>
                <li>
                  It keeps the short name{" "}
                  <Box component="span" sx={MONO_SX}>
                    {reimportPreview.slug}
                  </Box>
                  .
                  {reimportPreview.renamed_from && (
                    <>
                      {" "}
                      The new SKILL.md calls it{" "}
                      <Box component="span" sx={MONO_SX}>
                        {reimportPreview.renamed_from}
                      </Box>
                      ; Switch changes that back.
                    </>
                  )}
                </li>
                {reimportPreview.description_preserved && (
                  <li>The new SKILL.md has no description; Switch keeps your current one.</li>
                )}
              </Box>

              <PreviewFileList
                files={reimportPreview.files}
                skippedFiles={reimportPreview.skipped_files}
                showAllSkipped={showAllSkipped}
                onShowAllSkipped={() => setShowAllSkipped(true)}
              />

              {error && <ErrorAlert message={error} />}
            </Stack>
          </DialogContent>
          <DialogActions sx={{ justifyContent: "space-between", px: 3 }}>
            <Button
              disabled={busy}
              onClick={() => {
                setReimportPreview(null);
                setTarget(reimportTarget ?? null);
                backToStart();
              }}
            >
              ← Back
            </Button>
            <Stack direction="row" spacing={1}>
              <Button disabled={savingStep2} onClick={handleClose}>
                Cancel
              </Button>
              <Button
                variant="contained"
                color="error"
                disabled={busy}
                onClick={() => void handleConfirmReimport()}
              >
                {busy ? "Replacing…" : "Replace skill"}
              </Button>
            </Stack>
          </DialogActions>
        </>
      ) : null}
    </Dialog>
  );
}
