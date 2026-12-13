import { Check, Minus, Upload } from "lucide-react";
import {
  Alert,
  Box,
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Divider,
  Link,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useEffect, useRef, useState } from "react";
import {
  type SkillDetail,
  type SkillImportConfirmation,
  type SkillReimportConfirmation,
  type SkillReimportResult,
  type WebSkillImportSource,
  type WorkspaceSkillsSettings,
  importSkill,
  loadWorkspaceSkillsSettings,
  reimportSkill,
} from "../../data/api";
import { MONO_SX } from "../../theme/format";
import { MAX_ZIP_UPLOAD_BYTES, filterWebFolderFiles, formatSkillBytes } from "./skillFiles";

interface ReimportTarget {
  id: string;
  title: string;
  slug: string;
  sourceUrl?: string | null;
}

interface Props {
  open: boolean;
  reimportTarget?: ReimportTarget | null;
  onClose: () => void;
  onImported?: (skill: SkillDetail) => void;
  onReimported?: (result: SkillReimportResult) => void;
}

function sourceDisplayLabel(
  source: WebSkillImportSource | null,
  sourceUrl?: string | null,
): string {
  if (sourceUrl) return sourceUrl.replace(/^https?:\/\//, "");
  if (!source) return "";
  if (source.kind === "github") return source.url.replace(/^https?:\/\//, "");
  if (source.kind === "zip") return source.file.name;
  return source.folderName;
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

  const [settings, setSettings] = useState<WorkspaceSkillsSettings | null>(null);
  const [source, setSource] = useState<WebSkillImportSource | null>(
    reimportTarget?.sourceUrl ? { kind: "github", url: reimportTarget.sourceUrl } : null,
  );
  const [githubUrl, setGithubUrl] = useState(reimportTarget?.sourceUrl ?? "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [importPreview, setImportPreview] = useState<SkillImportConfirmation | null>(null);
  const [reimportPreview, setReimportPreview] = useState<SkillReimportConfirmation | null>(null);
  const [showAllSkipped, setShowAllSkipped] = useState(false);

  const zipInputRef = useRef<HTMLInputElement | null>(null);
  const folderInputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (!open) return;
    let active = true;
    loadWorkspaceSkillsSettings()
      .then((s) => {
        if (active) setSettings(s);
      })
      .catch(() => {
        // Default to GitHub hidden if settings cannot be read.
      });
    return () => {
      active = false;
    };
  }, [open]);

  const serverFlagOn = settings?.server_flag_enabled === true;
  const orgOn = settings?.org_github_import_enabled !== false;
  const wsOn = settings?.workspace_github_import_enabled !== false;
  const githubAvailable = serverFlagOn && orgOn && wsOn;

  const effectiveSource: WebSkillImportSource | null =
    source && source.kind !== "github"
      ? source
      : githubAvailable && githubUrl.trim()
        ? { kind: "github", url: githubUrl.trim() }
        : null;

  const handleZipPicked = (fileList: FileList | null) => {
    const file = fileList?.[0];
    if (!file) return;
    if (file.size > MAX_ZIP_UPLOAD_BYTES) {
      setError("That zip is too big to upload (more than 25 MB, or more than 5,000 files).");
      return;
    }
    setSource({ kind: "zip", file });
    setError(null);
  };

  const handleFolderPicked = (fileList: FileList | null) => {
    if (!fileList || fileList.length === 0) return;
    try {
      const filtered = filterWebFolderFiles(Array.from(fileList));
      setSource({
        kind: "folder",
        folderName: filtered.folderName,
        entries: filtered.entries,
      });
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not read folder.");
    }
  };

  const handleContinue = async () => {
    if (!effectiveSource) return;
    setBusy(true);
    setError(null);
    try {
      if (isReimport && target) {
        const res = await reimportSkill(target.id, effectiveSource, { confirm: false });
        if ("requires_confirmation" in res && res.requires_confirmation) {
          setReimportPreview(res);
        } else {
          onReimported?.(res as SkillReimportResult);
          onClose();
        }
      } else {
        const res = await importSkill(effectiveSource, { preview: true });
        if ("requires_confirmation" in res && res.requires_confirmation) {
          setImportPreview(res);
        } else {
          onImported?.(res as SkillDetail);
          onClose();
        }
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not read skill source.");
    } finally {
      setBusy(false);
    }
  };

  const handleSwitchToReimport = async (existingId: string, existingSlug: string) => {
    if (!effectiveSource) return;
    setBusy(true);
    setError(null);
    try {
      const res = await reimportSkill(existingId, effectiveSource, { confirm: false });
      setTarget({
        id: existingId,
        title: importPreview?.title || existingSlug,
        slug: existingSlug,
        sourceUrl: importPreview?.source_url,
      });
      setImportPreview(null);
      if ("requires_confirmation" in res && res.requires_confirmation) {
        setReimportPreview(res);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not prepare re-import.");
    } finally {
      setBusy(false);
    }
  };

  const handleConfirmImport = async () => {
    if (!effectiveSource) return;
    setBusy(true);
    setError(null);
    try {
      const res = await importSkill(effectiveSource, {
        preview: false,
        confirmSkipped: true,
      });
      if (!("requires_confirmation" in res)) {
        onImported?.(res);
        onClose();
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not import skill.");
    } finally {
      setBusy(false);
    }
  };

  const handleConfirmReimport = async () => {
    if (!effectiveSource || !target) return;
    setBusy(true);
    setError(null);
    try {
      const res = await reimportSkill(target.id, effectiveSource, { confirm: true });
      if (!("requires_confirmation" in res)) {
        onReimported?.(res);
        onClose();
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not replace skill.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={open} onClose={onClose} maxWidth="sm" fullWidth>
      {!importPreview && !reimportPreview ? (
        <>
          <DialogTitle>
            {isReimport ? `Re-import "${target.title}"` : "Import a skill"}
          </DialogTitle>
          <DialogContent>
            <Stack spacing={2} sx={{ pt: 0.5 }}>
              <Typography variant="body2" sx={{ color: "text.secondary" }}>
                {githubAvailable
                  ? "Switch keeps a copy. It remembers where it came from, but never updates by itself."
                  : "Switch keeps a copy of the files."}
              </Typography>

              <Box
                onDragOver={(e) => e.preventDefault()}
                onDrop={(e) => {
                  e.preventDefault();
                  const dropped = e.dataTransfer.files;
                  if (dropped.length === 1 && dropped[0].name.toLowerCase().endsWith(".zip")) {
                    handleZipPicked(dropped);
                  } else if (dropped.length > 0) {
                    handleFolderPicked(dropped);
                  }
                }}
                sx={{
                  border: "1px dashed",
                  borderColor: "divider",
                  borderRadius: 2,
                  p: 3,
                  textAlign: "center",
                  bgcolor: "action.hover",
                }}
              >
                <Upload size={20} />
                <Typography variant="body2" sx={{ fontWeight: 500, mt: 0.5 }}>
                  Drop a folder or a .zip here
                </Typography>
                <Typography variant="caption" sx={{ color: "text.secondary" }}>
                  or{" "}
                  <Link
                    component="button"
                    type="button"
                    onClick={() => folderInputRef.current?.click()}
                  >
                    choose a folder
                  </Link>{" "}
                  ·{" "}
                  <Link
                    component="button"
                    type="button"
                    onClick={() => zipInputRef.current?.click()}
                  >
                    choose a zip
                  </Link>
                </Typography>
                {source && source.kind !== "github" && (
                  <Typography variant="caption" sx={{ ...MONO_SX, display: "block", mt: 1 }}>
                    Selected: {sourceDisplayLabel(source)}
                  </Typography>
                )}
                <input
                  ref={zipInputRef}
                  type="file"
                  accept=".zip"
                  style={{ display: "none" }}
                  onChange={(e) => handleZipPicked(e.target.files)}
                />
                <input
                  ref={folderInputRef}
                  type="file"
                  multiple
                  webkitdirectory=""
                  style={{ display: "none" }}
                  onChange={(e) => handleFolderPicked(e.target.files)}
                />
              </Box>

              {serverFlagOn && !orgOn && (
                <Typography variant="caption" sx={{ color: "text.secondary" }}>
                  Importing from GitHub is turned off for your organization.
                </Typography>
              )}
              {serverFlagOn && orgOn && !wsOn && (
                <Typography variant="caption" sx={{ color: "text.secondary" }}>
                  Importing from GitHub is turned off for this workspace.
                </Typography>
              )}

              {githubAvailable && (
                <>
                  <Divider>
                    <Typography variant="caption" sx={{ color: "text.secondary" }}>
                      or
                    </Typography>
                  </Divider>
                  <TextField
                    label="GitHub link"
                    placeholder="https://github.com/…"
                    helperText="A public repo, a folder in one, or a single SKILL.md."
                    value={githubUrl}
                    onChange={(e) => {
                      setGithubUrl(e.target.value);
                      setSource(null);
                      setError(null);
                    }}
                    fullWidth
                    slotProps={{ htmlInput: { style: { fontFamily: "monospace" } } }}
                  />
                </>
              )}

              {error && <Alert severity="error">{error}</Alert>}
            </Stack>
          </DialogContent>
          <DialogActions>
            <Button onClick={onClose}>Cancel</Button>
            <Button
              variant="contained"
              disabled={busy || !effectiveSource}
              onClick={() => void handleContinue()}
            >
              {busy
                ? effectiveSource?.kind === "github"
                  ? "Fetching from GitHub…"
                  : "Reading files…"
                : "Continue"}
            </Button>
          </DialogActions>
        </>
      ) : importPreview ? (
        <>
          <DialogTitle>Import &quot;{importPreview.suggested_slug}&quot;</DialogTitle>
          <DialogContent>
            <Stack spacing={2}>
              <Typography variant="caption" sx={{ color: "text.secondary" }}>
                From {sourceDisplayLabel(effectiveSource, importPreview.source_url)}
              </Typography>

              <Box sx={{ border: 1, borderColor: "divider", borderRadius: 1, p: 1.5 }}>
                <Stack direction="row" spacing={1} sx={{ alignItems: "baseline" }}>
                  <Typography variant="subtitle2">{importPreview.title}</Typography>
                  <Typography variant="caption" sx={{ ...MONO_SX, color: "text.secondary" }}>
                    {importPreview.suggested_slug}
                  </Typography>
                </Stack>
                {importPreview.description && (
                  <Typography variant="caption" sx={{ color: "text.secondary", display: "block", mt: 0.5 }}>
                    {importPreview.description}
                  </Typography>
                )}
              </Box>

              <Typography variant="body2">
                {importPreview.files.length} {importPreview.files.length === 1 ? "file" : "files"}{" "}
                will be imported ({formatSkillBytes(importPreview.total_size_bytes)}).
                {importPreview.skipped_files.length > 0 &&
                  ` ${importPreview.skipped_files.length} will be left out.`}
              </Typography>

              <Box sx={{ border: 1, borderColor: "divider", borderRadius: 1, overflow: "hidden" }}>
                {importPreview.files.map((f, idx) => (
                  <Stack
                    key={f.path}
                    direction="row"
                    sx={{
                      px: 1.5,
                      py: 0.75,
                      borderTop: idx > 0 ? 1 : 0,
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
                    </Stack>
                    <Typography variant="caption" sx={{ color: "text.secondary" }}>
                      {formatSkillBytes(f.size_bytes)}
                    </Typography>
                  </Stack>
                ))}
                {(showAllSkipped
                  ? importPreview.skipped_files
                  : importPreview.skipped_files.slice(0, 8)
                ).map((s) => (
                  <Stack
                    key={s.path}
                    direction="row"
                    sx={{
                      px: 1.5,
                      py: 0.75,
                      borderTop: 1,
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
                    <Typography variant="caption">{s.reason}</Typography>
                  </Stack>
                ))}
                {!showAllSkipped && importPreview.skipped_files.length > 8 && (
                  <Box sx={{ px: 1.5, py: 0.75, borderTop: 1, borderColor: "divider" }}>
                    <Link
                      component="button"
                      type="button"
                      variant="caption"
                      onClick={() => setShowAllSkipped(true)}
                    >
                      and {importPreview.skipped_files.length - 8} more
                    </Link>
                  </Box>
                )}
              </Box>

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

              {error && <Alert severity="error">{error}</Alert>}
            </Stack>
          </DialogContent>
          <DialogActions sx={{ justifyContent: "space-between" }}>
            <Button
              disabled={busy}
              onClick={() => {
                setImportPreview(null);
                setError(null);
              }}
            >
              ← Back
            </Button>
            <Stack direction="row" spacing={1}>
              <Button onClick={onClose}>Cancel</Button>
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
                {sourceDisplayLabel(effectiveSource, reimportPreview.source_url)}.
              </Typography>

              {reimportPreview.edited_since_import && (
                <Alert severity="warning">
                  This skill was changed after it was imported. Those changes will be lost.
                </Alert>
              )}

              <Box component="ul" sx={{ m: 0, pl: 2.5, "& li": { mb: 0.75, fontSize: 14 } }}>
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
              </Box>

              {error && <Alert severity="error">{error}</Alert>}
            </Stack>
          </DialogContent>
          <DialogActions sx={{ justifyContent: "space-between" }}>
            <Button
              disabled={busy}
              onClick={() => {
                setReimportPreview(null);
                setError(null);
              }}
            >
              ← Back
            </Button>
            <Stack direction="row" spacing={1}>
              <Button onClick={onClose}>Cancel</Button>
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
