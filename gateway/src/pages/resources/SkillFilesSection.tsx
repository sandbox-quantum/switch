import { ChevronDown, ChevronRight, MoreHorizontal, Plus, Upload } from "lucide-react";
import {
  Alert,
  Box,
  Button,
  Divider,
  IconButton,
  Menu,
  MenuItem,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { useRef, useState } from "react";
import type { SkippedImportFile } from "../../data/api";
import { MONO_SX } from "../../theme/format";
import {
  MAX_SKILL_EXTRA_FILES,
  MAX_SKILL_TOTAL_BYTES,
  isAllowedSkillFilePath,
  isScriptSkillExtension,
  skillBundleTotalBytes,
  utf8ByteLength,
  validateCompanionFilePath,
} from "./skillFiles";

export interface EditableSkillFile {
  id: string;
  path: string;
  content: string;
  isNew?: boolean;
  removed?: boolean;
}

let nextWebRowId = 1;

export function makeEditableFiles(files: Record<string, string>): EditableSkillFile[] {
  return Object.entries(files)
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([filePath, content]) => ({
      id: `wf-${nextWebRowId++}`,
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
  for (const row of active) {
    const others = active.filter((o) => o.id !== row.id).map((o) => o.path.trim());
    if (validateCompanionFilePath(row.path, others) !== null) return true;
  }
  return active.length > MAX_SKILL_EXTRA_FILES;
}

function formatKb(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  const kb = bytes / 1024;
  return kb >= 10 ? `${Math.round(kb)} KB` : `${kb.toFixed(1)} KB`;
}

function decodeUtf8(bytes: Uint8Array): string | null {
  if (bytes.includes(0)) return null;
  try {
    return new TextDecoder("utf-8", { fatal: true }).decode(bytes);
  } catch {
    return null;
  }
}

interface Props {
  mainContent: string;
  rows: EditableSkillFile[];
  disabled?: boolean;
  onChange: (next: EditableSkillFile[]) => void;
}

export default function SkillFilesSection({ mainContent, rows, disabled, onChange }: Props) {
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const rowsRef = useRef(rows);
  rowsRef.current = rows;
  const [openIds, setOpenIds] = useState<Set<string>>(() => new Set());
  const [renamingId, setRenamingId] = useState<string | null>(null);
  const [renameDraft, setRenameDraft] = useState("");
  const [addBanner, setAddBanner] = useState<{
    addedCount: number;
    refused: SkippedImportFile[];
  } | null>(null);
  const [replacePrompt, setReplacePrompt] = useState<{
    name: string;
    content: string;
    remaining: [string, string][];
  } | null>(null);

  const activeRows = rows.filter((r) => !r.removed);
  const fileCount = activeRows.length;
  const totalBytes = skillBundleTotalBytes(mainContent, activeFilesRecord(rows));
  const isFull = fileCount >= MAX_SKILL_EXTRA_FILES || totalBytes >= MAX_SKILL_TOTAL_BYTES;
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
    const id = `wf-${nextWebRowId++}`;
    onChange([...rows, { id, path: "", content: "", isNew: true }]);
    setOpenIds((prev) => new Set(prev).add(id));
    setRenamingId(id);
    setRenameDraft("");
  };

  const applyAddedEntries = (
    entries: [string, string][],
    currentRows: EditableSkillFile[],
    refused: SkippedImportFile[],
    addedSoFar: number,
  ) => {
    const working = [...currentRows];
    let added = addedSoFar;
    let runningBytes = skillBundleTotalBytes(mainContent, activeFilesRecord(working));

    for (let i = 0; i < entries.length; i++) {
      const [fileName, fileContent] = entries[i];
      const existingIdx = working.findIndex(
        (r) => !r.removed && r.path.toLowerCase() === fileName.toLowerCase(),
      );
      if (existingIdx !== -1) {
        onChange(working);
        setReplacePrompt({
          name: fileName,
          content: fileContent,
          remaining: entries.slice(i + 1),
        });
        if (refused.length > 0) setAddBanner({ addedCount: added, refused });
        return;
      }
      if (working.filter((r) => !r.removed).length >= MAX_SKILL_EXTRA_FILES) {
        refused.push({
          path: fileName,
          reason: `the skill already has ${MAX_SKILL_EXTRA_FILES} files.`,
        });
        continue;
      }
      const size = utf8ByteLength(fileContent);
      if (runningBytes + size > MAX_SKILL_TOTAL_BYTES) {
        refused.push({
          path: fileName,
          reason: `${formatKb(size)} would take the skill over 256 KB.`,
        });
        continue;
      }
      const id = `wf-${nextWebRowId++}`;
      working.push({ id, path: fileName, content: fileContent });
      setOpenIds((prev) => new Set(prev).add(id));
      runningBytes += size;
      added += 1;
    }

    onChange(working);
    setAddBanner(refused.length > 0 ? { addedCount: added, refused } : null);
  };

  const handleFilesSelected = async (fileList: FileList | null) => {
    if (!fileList || fileList.length === 0) return;
    const validEntries: [string, string][] = [];
    const refused: SkippedImportFile[] = [];

    for (const file of Array.from(fileList)) {
      const name = file.name;
      if (name.toLowerCase() === "skill.md") {
        refused.push({ path: name, reason: "SKILL.md is the main file." });
        continue;
      }
      if (!isAllowedSkillFilePath(name)) {
        refused.push({
          path: name,
          reason: isScriptSkillExtension(name)
            ? "skills can only hold text files. Scripts can't be added yet."
            : "skills can only hold text files.",
        });
        continue;
      }
      if (file.size > MAX_SKILL_TOTAL_BYTES) {
        refused.push({
          path: name,
          reason: `${formatKb(file.size)} would take the skill over 256 KB.`,
        });
        continue;
      }
      const bytes = new Uint8Array(await file.arrayBuffer());
      const text = decodeUtf8(bytes);
      if (text === null) {
        refused.push({ path: name, reason: "it isn't plain text." });
        continue;
      }
      validEntries.push([name, text]);
    }
    applyAddedEntries(validEntries, rowsRef.current, refused, 0);
  };

  const handleReplaceDecision = (replace: boolean) => {
    if (!replacePrompt) return;
    const { name, content, remaining } = replacePrompt;
    setReplacePrompt(null);
    const nextRows = replace
      ? rows.map((r) =>
          !r.removed && r.path.toLowerCase() === name.toLowerCase() ? { ...r, content } : r,
        )
      : rows;
    applyAddedEntries(remaining, nextRows, addBanner?.refused ?? [], addBanner?.addedCount ?? 0);
  };

  const cancellingRenameRef = useRef(false);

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
      rows.map((r) => (r.id === row.id ? { ...r, path: trimmed, isNew: !trimmed && r.isNew } : r)),
    );
    setRenamingId(null);
  };

  const cancelRename = (row: EditableSkillFile) => {
    cancellingRenameRef.current = true;
    if (row.isNew && !row.path.trim() && !row.content.trim()) {
      onChange(rows.filter((r) => r.id !== row.id));
    }
    setRenamingId(null);
  };

  const toggleRemove = (row: EditableSkillFile) => {
    if (row.isNew && !row.path.trim()) {
      onChange(rows.filter((r) => r.id !== row.id));
      return;
    }
    onChange(rows.map((r) => (r.id === row.id ? { ...r, removed: !r.removed } : r)));
  };

  const [menuAnchor, setMenuAnchor] = useState<{ el: HTMLElement; row: EditableSkillFile } | null>(
    null,
  );

  const sortedRows = [
    ...rows.filter((r) => !r.isNew).sort((a, b) => a.path.localeCompare(b.path)),
    ...rows.filter((r) => r.isNew),
  ];

  return (
    <Stack spacing={1.25}>
      <Stack
        direction="row"
        spacing={1}
        sx={{ alignItems: "center", justifyContent: "space-between" }}
      >
        <Typography variant="subtitle2">More files</Typography>
        <Stack direction="row" spacing={1}>
          <Tooltip title={isFull ? `A skill can hold up to ${MAX_SKILL_EXTRA_FILES} files.` : ""}>
            <span>
              <Button
                type="button"
                size="small"
                variant="outlined"
                startIcon={<Plus size="1em" />}
                disabled={disabled || isFull}
                onClick={handleNewFile}
              >
                New file
              </Button>
            </span>
          </Tooltip>
          <Tooltip title={isFull ? `A skill can hold up to ${MAX_SKILL_EXTRA_FILES} files.` : ""}>
            <span>
              <Button
                type="button"
                size="small"
                variant="outlined"
                startIcon={<Upload size="1em" />}
                disabled={disabled || isFull}
                onClick={() => fileInputRef.current?.click()}
              >
                Add files…
              </Button>
            </span>
          </Tooltip>
          <input
            ref={fileInputRef}
            type="file"
            multiple
            hidden
            onChange={(e) => {
              void handleFilesSelected(e.target.files);
              e.target.value = "";
            }}
          />
        </Stack>
      </Stack>

      {rows.length === 0 ? (
        <Typography variant="caption" sx={{ color: "text.secondary" }}>
          None yet. Add reference notes, templates or examples the agent can read when it needs
          them.
        </Typography>
      ) : (
        <Typography
          variant="caption"
          sx={{ color: isFull ? "error.main" : isWarning ? "warning.main" : "text.secondary" }}
        >
          Other files the agent can read when it needs them. {fileCount} of {MAX_SKILL_EXTRA_FILES}{" "}
          · {formatKb(totalBytes)} of 256 KB in total
          {isFull ? ". Remove a file to add another." : ""}
        </Typography>
      )}

      {replacePrompt && (
        <Alert
          severity="info"
          action={
            <Stack direction="row" spacing={1}>
              <Button size="small" onClick={() => handleReplaceDecision(true)}>
                Replace
              </Button>
              <Button size="small" color="inherit" onClick={() => handleReplaceDecision(false)}>
                Keep mine
              </Button>
            </Stack>
          }
        >
          Replace <code style={{ fontFamily: "monospace" }}>{replacePrompt.name}</code>?
        </Alert>
      )}

      {addBanner && (
        <Alert severity="warning" onClose={() => setAddBanner(null)}>
          <Typography variant="body2" sx={{ fontWeight: 500 }}>
            Added {addBanner.addedCount} {addBanner.addedCount === 1 ? "file" : "files"}.{" "}
            {addBanner.refused.length} couldn&apos;t be added:
          </Typography>
          <Box component="ul" sx={{ m: 0, pl: 2.5 }}>
            {addBanner.refused.map((item) => (
              <li key={item.path}>
                <code style={{ fontFamily: "monospace" }}>{item.path}</code>: {item.reason}
              </li>
            ))}
          </Box>
        </Alert>
      )}

      {sortedRows.length > 0 && (
        <Box sx={{ border: 1, borderColor: "divider", borderRadius: 1 }}>
          {sortedRows.map((row, idx) => {
            const isOpen = openIds.has(row.id) && !row.removed;
            const isRenaming = renamingId === row.id && !row.removed;
            const otherPaths = rows
              .filter((o) => o.id !== row.id && !o.removed)
              .map((o) => o.path.trim());
            const pathError = row.removed
              ? null
              : validateCompanionFilePath(isRenaming ? renameDraft : row.path, otherPaths);

            return (
              <Box
                key={row.id}
                sx={{
                  "&:hover .skill-row-actions, &:focus-within .skill-row-actions": {
                    opacity: 1,
                  },
                }}
              >
                {idx > 0 && <Divider />}
                <Stack
                  direction="row"
                  spacing={1}
                  sx={{ alignItems: "center", px: 1.5, py: 1 }}
                >
                  {isRenaming ? (
                    <Box sx={{ display: "flex", alignItems: "center", gap: 1, flex: 1, minWidth: 0 }}>
                      <Box
                        component="button"
                        type="button"
                        aria-label={isOpen ? "Collapse file" : "Expand file"}
                        onClick={() => toggleOpen(row.id)}
                        sx={{
                          display: "flex",
                          alignItems: "center",
                          border: 0,
                          background: "transparent",
                          color: "inherit",
                          cursor: "pointer",
                          p: 0,
                        }}
                      >
                        {isOpen ? <ChevronDown size={15} /> : <ChevronRight size={15} />}
                      </Box>
                      <TextField
                        size="small"
                        autoFocus
                        fullWidth
                        value={renameDraft}
                        placeholder="references/notes.md"
                        onChange={(e) => {
                          setRenameDraft(e.target.value);
                        }}
                        onKeyDown={(e) => {
                          if (e.key === "Enter") {
                            e.preventDefault();
                            commitRename(row);
                          } else if (e.key === "Escape") {
                            e.preventDefault();
                            e.stopPropagation();
                            cancelRename(row);
                          }
                        }}
                        onBlur={() => commitRename(row)}
                        slotProps={{ htmlInput: { style: { fontFamily: "monospace", fontSize: 13 } } }}
                      />
                    </Box>
                  ) : (
                    <Box
                      component="button"
                      type="button"
                      disabled={row.removed}
                      onClick={() => toggleOpen(row.id)}
                      sx={{
                        display: "flex",
                        alignItems: "center",
                        gap: 1,
                        flex: 1,
                        minWidth: 0,
                        border: 0,
                        background: "transparent",
                        color: "inherit",
                        cursor: row.removed ? "default" : "pointer",
                        p: 0,
                        textAlign: "left",
                      }}
                    >
                      {isOpen ? <ChevronDown size={15} /> : <ChevronRight size={15} />}
                      <Typography
                        variant="body2"
                        noWrap
                        sx={{
                          ...MONO_SX,
                          textDecoration: row.removed ? "line-through" : "none",
                          color: row.removed ? "text.secondary" : "text.primary",
                        }}
                      >
                        {row.path || "(unnamed file)"}
                      </Typography>
                    </Box>
                  )}

                  {row.removed ? (
                    <Stack direction="row" spacing={1} sx={{ alignItems: "center" }}>
                      <Typography variant="caption" sx={{ color: "text.secondary" }}>
                        Removed when you save.
                      </Typography>
                      <Button
                        type="button"
                        size="small"
                        disabled={disabled}
                        onClick={() => toggleRemove(row)}
                      >
                        Undo
                      </Button>
                    </Stack>
                  ) : (
                    <Stack direction="row" spacing={1} sx={{ alignItems: "center" }}>
                      <Typography
                        variant="caption"
                        sx={{ color: "text.secondary", display: { xs: "none", sm: "inline" } }}
                      >
                        {formatKb(utf8ByteLength(row.content))}
                      </Typography>
                      <Stack
                        direction="row"
                        spacing={0.5}
                        className="skill-row-actions"
                        sx={{
                          alignItems: "center",
                          display: { xs: "none", sm: "flex" },
                          "@media (hover: hover)": {
                            opacity: isOpen ? 1 : 0,
                          },
                          transition: "opacity 120ms ease",
                        }}
                      >
                        <Button
                          type="button"
                          size="small"
                          disabled={disabled}
                          onClick={() => startRename(row)}
                        >
                          Rename
                        </Button>
                        <Button
                          type="button"
                          size="small"
                          color="error"
                          disabled={disabled}
                          onClick={() => toggleRemove(row)}
                        >
                          Remove
                        </Button>
                      </Stack>
                      <IconButton
                        size="small"
                        aria-label={`Actions for ${row.path || "unnamed file"}`}
                        disabled={disabled}
                        onClick={(e) => setMenuAnchor({ el: e.currentTarget, row })}
                        sx={{ display: { xs: "inline-flex", sm: "none" } }}
                      >
                        <MoreHorizontal size={16} />
                      </IconButton>
                    </Stack>
                  )}
                </Stack>

                {isRenaming && (
                  <Typography variant="caption" sx={{ color: "text.secondary", px: 4, pb: 0.5, display: "block" }}>
                    Use &quot;/&quot; for folders. Text files only, such as .md, .txt, .json, .yaml
                    or .csv.
                  </Typography>
                )}

                {pathError && (
                  <Typography variant="caption" color="error" sx={{ px: 4, pb: 1, display: "block" }}>
                    {pathError}
                  </Typography>
                )}

                {isOpen && (
                  <Box sx={{ px: 1.5, pb: 1.5 }}>
                    <TextField
                      multiline
                      minRows={8}
                      fullWidth
                      disabled={disabled}
                      value={row.content}
                      placeholder="Write the file here…"
                      onChange={(e) =>
                        onChange(
                          rows.map((r) =>
                            r.id === row.id ? { ...r, content: e.target.value } : r,
                          ),
                        )
                      }
                      sx={{ "& textarea": MONO_SX }}
                    />
                  </Box>
                )}
              </Box>
            );
          })}
        </Box>
      )}
      <Menu
        anchorEl={menuAnchor?.el ?? null}
        open={Boolean(menuAnchor)}
        disableRestoreFocus
        disableEnforceFocus
        onClose={() => {
          menuAnchor?.el.focus();
          setMenuAnchor(null);
        }}
      >
        <MenuItem
          onClick={() => {
            if (menuAnchor) startRename(menuAnchor.row);
            setMenuAnchor(null);
          }}
        >
          Rename
        </MenuItem>
        <MenuItem
          sx={{ color: "error.main" }}
          onClick={() => {
            if (menuAnchor) toggleRemove(menuAnchor.row);
            setMenuAnchor(null);
          }}
        >
          Remove
        </MenuItem>
      </Menu>
    </Stack>
  );
}
