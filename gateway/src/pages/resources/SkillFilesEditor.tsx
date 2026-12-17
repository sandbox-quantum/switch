import { ChevronDown, ChevronRight, MoreHorizontal, Plus, Upload } from "lucide-react";
import {
  Alert,
  Box,
  Button,
  Chip,
  IconButton,
  Menu,
  MenuItem,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { type ReactNode, useRef, useState } from "react";
import { MONO_SX } from "../../theme/format";
import {
  DEFAULT_SKILL_LIMITS,
  formatSkillBytes,
  isAllowedSkillFileName,
  isExecutableSkillFile,
  pathCollisionKey,
  type SkillLimits,
  utf8ByteLength,
  validateCompanionFilePath,
} from "./skillFiles";

function hasDraggedFiles(dataTransfer: DataTransfer): boolean {
  return Array.from(dataTransfer.types ?? []).includes("Files");
}

export interface EditableCompanionFile {
  id: string;
  path: string;
  content: string;
  /** Original path already stored on the server; unchanged existing paths bypass the new-file allowlist. */
  existingPath?: string;
  removed?: boolean;
  isNew?: boolean;
}

interface RefusedAdd {
  name: string;
  reason: string;
}

interface PendingReplace {
  name: string;
  content: string;
  existingId: string;
}

let nextId = 1;
export function makeWebCompanionRow(
  path: string,
  content: string,
  opts: { isNew?: boolean; existingPath?: string } = {},
): EditableCompanionFile {
  return {
    id: `wsf-${nextId++}`,
    path,
    content,
    existingPath: opts.existingPath,
    isNew: opts.isNew,
  };
}

export function webRowsFromFilesMap(files: Record<string, string>): EditableCompanionFile[] {
  return Object.entries(files)
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([path, content]) => makeWebCompanionRow(path, content, { existingPath: path }));
}

export function webFilesMapFromRows(rows: readonly EditableCompanionFile[]): Record<string, string> {
  const out: Record<string, string> = {};
  for (const row of rows) {
    if (row.removed) continue;
    const trimmed = row.path.trim();
    if (trimmed) out[trimmed] = row.content;
  }
  return out;
}

export function hasWebCompanionFileErrors(
  rows: readonly EditableCompanionFile[],
  mainContent: string,
  limits: SkillLimits = DEFAULT_SKILL_LIMITS,
  unchangedFiles?: Record<string, string>,
): boolean {
  const active = rows.filter((r) => !r.removed);
  const allUnchanged =
    unchangedFiles !== undefined &&
    active.length === Object.keys(unchangedFiles).length &&
    active.every((r) => unchangedFiles[r.path.trim()] === r.content);
  if (!allUnchanged && active.length > limits.maxExtraFiles) return true;
  const totalBytes =
    utf8ByteLength(mainContent) + active.reduce((sum, r) => sum + utf8ByteLength(r.content), 0);
  if (!allUnchanged && totalBytes > limits.maxTotalBytes) return true;
  for (const row of active) {
    const trimmed = row.path.trim();
    const others = active.filter((r) => r.id !== row.id).map((r) => r.path.trim());
    const allowExistingPath = Boolean(row.existingPath && trimmed === row.existingPath);
    if (validateCompanionFilePath(row.path, others, { allowExistingPath }) !== null) return true;
    const isUnchangedExisting =
      unchangedFiles !== undefined && unchangedFiles[trimmed] === row.content;
    if (!isUnchangedExisting && utf8ByteLength(row.content) > limits.maxFileBytes) return true;
  }
  return false;
}

interface Props {
  rows: EditableCompanionFile[];
  mainContent: string;
  limits?: SkillLimits;
  unchangedFiles?: Record<string, string>;
  disabled?: boolean;
  /** Shows the files without any way to add, rename, remove or edit one. */
  readOnly?: boolean;
  /** A line above the files, such as a warning that some of them run. */
  note?: ReactNode;
  onChange: (next: EditableCompanionFile[]) => void;
}

export default function SkillFilesEditor({
  rows,
  mainContent,
  limits = DEFAULT_SKILL_LIMITS,
  unchangedFiles,
  disabled,
  readOnly = false,
  note,
  onChange,
}: Props) {
  const [openIds, setOpenIds] = useState<Set<string>>(
    () => new Set(rows.filter((r) => r.isNew).map((r) => r.id)),
  );
  const [renamingId, setRenamingId] = useState<string | null>(null);
  const [renameDraft, setRenameDraft] = useState("");
  const [renameOriginalPath, setRenameOriginalPath] = useState("");
  const [addBanner, setAddBanner] = useState<{ added: number; refused: RefusedAdd[] } | null>(null);
  const [pendingReplaces, setPendingReplaces] = useState<PendingReplace[]>([]);
  const [menuAnchor, setMenuAnchor] = useState<{ el: HTMLElement; rowId: string } | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const [fileDragOver, setFileDragOver] = useState(false);
  const rowFocusRefs = useRef<Map<string, HTMLButtonElement | null>>(new Map());

  const activeRows = rows.filter((r) => !r.removed);
  const activeCount = activeRows.length;
  const totalBytes =
    utf8ByteLength(mainContent) + activeRows.reduce((sum, r) => sum + utf8ByteLength(r.content), 0);
  const totalCapLabel = formatSkillBytes(limits.maxTotalBytes);
  const fileCapLabel = formatSkillBytes(limits.maxFileBytes);
  const isNearLimit =
    (limits.maxExtraFiles > 0 && activeCount >= Math.floor(limits.maxExtraFiles * 0.8)) ||
    totalBytes >= Math.floor(limits.maxTotalBytes * 0.8);
  const isFull = activeCount >= limits.maxExtraFiles || totalBytes >= limits.maxTotalBytes;
  const dropBlocked = Boolean(disabled) || isFull;
  const fullTooltip = `${activeCount} of ${limits.maxExtraFiles} · ${formatSkillBytes(totalBytes)} of ${totalCapLabel} in total. Remove a file to add another.`;

  const toggleOpen = (id: string) => {
    setOpenIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const handleNewFile = () => {
    if (isFull || disabled) return;
    const row = makeWebCompanionRow("", "", { isNew: true });
    onChange([...rows, row]);
    setOpenIds((prev) => new Set(prev).add(row.id));
    setRenamingId(row.id);
    setRenameDraft("");
    setRenameOriginalPath("");
  };

  const startRename = (row: EditableCompanionFile) => {
    setRenamingId(row.id);
    setRenameDraft(row.path);
    setRenameOriginalPath(row.path);
  };

  const commitRename = (row: EditableCompanionFile, nextPath: string) => {
    const trimmed = nextPath.trim();
    if (!row.isNew && trimmed === renameOriginalPath) {
      setRenamingId(null);
      return;
    }
    onChange(
      rows.map((r) =>
        r.id === row.id ? { ...r, path: trimmed, isNew: trimmed ? false : r.isNew } : r,
      ),
    );
    setRenamingId(null);
  };

  const cancelRename = (row: EditableCompanionFile) => {
    const removedRow = row.isNew && !renameOriginalPath.trim() && !row.content;
    if (removedRow) {
      onChange(rows.filter((r) => r.id !== row.id));
    }
    setRenamingId(null);
    if (!removedRow) {
      queueMicrotask(() => {
        rowFocusRefs.current.get(row.id)?.focus();
      });
    }
  };

  const handleAddFiles = async (fileList: FileList | null) => {
    if (!fileList || fileList.length === 0) return;
    const files = Array.from(fileList);
    if (fileInputRef.current) fileInputRef.current.value = "";

    let nextRows = [...rows];
    let currentCount = activeCount;
    let currentBytes = totalBytes;
    let added = 0;
    const refused: RefusedAdd[] = [];
    const clashes: PendingReplace[] = [];

    for (const file of files) {
      const name = file.name;
      if (name.toLowerCase() === "skill.md") {
        refused.push({ name, reason: "SKILL.md is the main file." });
        continue;
      }
      if (!isAllowedSkillFileName(name)) {
        refused.push({
          name,
          reason: "skills can only hold text and script files (.md, .txt, .json, .yaml, .sh, .py, .js, .ps1).",
        });
        continue;
      }
      const pathErr = validateCompanionFilePath(name, []);
      if (pathErr) {
        refused.push({ name, reason: pathErr });
        continue;
      }
      if (file.size > limits.maxFileBytes) {
        refused.push({
          name,
          reason: `${formatSkillBytes(file.size)} is over the ${fileCapLabel} per-file limit.`,
        });
        continue;
      }
      let buf: ArrayBuffer;
      try {
        buf = await file.arrayBuffer();
      } catch {
        // A dropped folder, or a file that went away.
        refused.push({ name, reason: "it couldn't be read." });
        continue;
      }
      let text: string;
      try {
        text = new TextDecoder("utf-8", { fatal: true }).decode(buf);
      } catch {
        refused.push({ name, reason: "it isn't plain text." });
        continue;
      }
      if (text.includes("\0")) {
        refused.push({ name, reason: "it isn't plain text." });
        continue;
      }
      const byteLen = utf8ByteLength(text);
      if (byteLen > limits.maxFileBytes) {
        refused.push({
          name,
          reason: `${formatSkillBytes(byteLen)} is over the ${fileCapLabel} per-file limit.`,
        });
        continue;
      }
      const key = pathCollisionKey(name);
      const existing = nextRows.find(
        (r) => !r.removed && pathCollisionKey(r.path.trim()) === key,
      );
      if (existing) {
        const replacedTotal = currentBytes - utf8ByteLength(existing.content) + byteLen;
        if (replacedTotal > limits.maxTotalBytes) {
          refused.push({
            name,
            reason: `${formatSkillBytes(byteLen)} would take the skill over ${totalCapLabel}.`,
          });
          continue;
        }
        clashes.push({ name, content: text, existingId: existing.id });
        continue;
      }
      if (currentCount >= limits.maxExtraFiles) {
        refused.push({ name, reason: `the skill already has ${limits.maxExtraFiles} files.` });
        continue;
      }
      if (currentBytes + byteLen > limits.maxTotalBytes) {
        refused.push({
          name,
          reason: `${formatSkillBytes(byteLen)} would take the skill over ${totalCapLabel}.`,
        });
        continue;
      }
      nextRows = [...nextRows, makeWebCompanionRow(name, text)];
      currentCount += 1;
      currentBytes += byteLen;
      added += 1;
    }

    if (added > 0) {
      nextRows.sort((a, b) => a.path.localeCompare(b.path));
      onChange(nextRows);
    }
    if (clashes.length > 0) {
      setPendingReplaces((prev) => [...prev, ...clashes]);
    }
    setAddBanner(refused.length > 0 ? { added, refused } : null);
  };

  return (
    <Stack spacing={1.25}>
      <Box>
        <Typography variant="subtitle2">More files</Typography>
        {readOnly ? (
          <Typography variant="caption" sx={{ color: "text.secondary", display: "block" }}>
            Other files the agent can read when it needs them.
          </Typography>
        ) : (
          <>
        <Typography variant="caption" sx={{ color: "text.secondary", display: "block" }}>
          Notes, templates or examples the agent opens when it needs them.
        </Typography>
        <Typography
          variant="caption"
          sx={{
            display: "block",
            color: isFull ? "error.main" : isNearLimit ? "warning.main" : "text.secondary",
          }}
        >
          {rows.length === 0
            ? `Up to ${limits.maxExtraFiles} files, ${totalCapLabel} in total.`
            : isFull
              ? fullTooltip
              : `${activeCount} of ${limits.maxExtraFiles} · ${formatSkillBytes(totalBytes)} of ${totalCapLabel} in total`}
        </Typography>
          </>
        )}
      </Box>

      {note}

      {pendingReplaces.length > 0 && (
        <Alert
          severity="info"
          action={
            <Stack direction="row" spacing={1}>
              <Button
                size="small"
                onClick={() => {
                  const current = pendingReplaces[0];
                  onChange(
                    rows.map((r) =>
                      r.id === current.existingId ? { ...r, content: current.content } : r,
                    ),
                  );
                  setPendingReplaces((prev) => prev.slice(1));
                }}
              >
                Replace
              </Button>
              <Button
                size="small"
                color="inherit"
                onClick={() => setPendingReplaces((prev) => prev.slice(1))}
              >
                Keep mine
              </Button>
            </Stack>
          }
        >
          Replace {pendingReplaces[0].name}?
          {pendingReplaces.length > 1 ? ` (${pendingReplaces.length} files)` : ""}
        </Alert>
      )}

      {addBanner && (
        <Alert severity="warning" onClose={() => setAddBanner(null)}>
          <Typography variant="body2" sx={{ fontWeight: 600 }}>
            {addBanner.added > 0
              ? `Added ${addBanner.added} ${addBanner.added === 1 ? "file" : "files"}. ${addBanner.refused.length} couldn't be added:`
              : `${addBanner.refused.length} ${addBanner.refused.length === 1 ? "file couldn't" : "files couldn't"} be added:`}
          </Typography>
          <Box component="ul" sx={{ m: 0, mt: 0.5, pl: 2.5 }}>
            {addBanner.refused.map((item) => (
              <li key={item.name}>
                <Box component="span" sx={MONO_SX}>
                  {item.name}
                </Box>
                : {item.reason}
              </li>
            ))}
          </Box>
        </Alert>
      )}

      {rows.length > 0 && (
        <Box sx={{ border: 1, borderColor: "divider", borderRadius: 1, overflow: "hidden" }}>
          {rows.map((row, idx) => {
            const isOpen = openIds.has(row.id) && !row.removed;
            const isRenaming = renamingId === row.id;
            const currentPath = isRenaming ? renameDraft : row.path;
            const otherPaths = rows
              .filter((r) => !r.removed && r.id !== row.id)
              .map((r) => r.path.trim());
            const allowExistingPath = Boolean(
              row.existingPath && currentPath.trim() === row.existingPath,
            );
            const pathErr = row.removed
              ? null
              : validateCompanionFilePath(currentPath, otherPaths, { allowExistingPath });

            return (
              <Box
                key={row.id}
                sx={{
                  borderTop: idx > 0 ? 1 : 0,
                  borderColor: "divider",
                  "& .row-actions": {
                    opacity: isOpen || isRenaming ? 1 : 0,
                    transition: "opacity 120ms",
                  },
                  "&:hover .row-actions, &:focus-within .row-actions": { opacity: 1 },
                }}
              >
                <Stack
                  direction="row"
                  spacing={1}
                  sx={{ alignItems: "center", px: 1.5, py: 1, cursor: row.removed ? "default" : "pointer" }}
                  onClick={() => {
                    if (!isRenaming && !row.removed) toggleOpen(row.id);
                  }}
                >
                  <IconButton
                    ref={(el) => {
                      if (el) rowFocusRefs.current.set(row.id, el);
                      else rowFocusRefs.current.delete(row.id);
                    }}
                    size="small"
                    disabled={row.removed}
                    aria-label={isOpen ? `Collapse ${row.path || "file"}` : `Open ${row.path || "file"}`}
                    onClick={(e) => {
                      e.stopPropagation();
                      if (!row.removed) toggleOpen(row.id);
                    }}
                  >
                    {isOpen ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                  </IconButton>

                  <Box sx={{ flex: 1, minWidth: 0 }}>
                    {isRenaming ? (
                      <TextField
                        size="small"
                        autoFocus
                        disabled={disabled}
                        value={renameDraft}
                        placeholder="references/notes.md"
                        error={Boolean(pathErr)}
                        slotProps={{ htmlInput: { style: { fontFamily: "monospace", fontSize: 13 } } }}
                        onClick={(e) => e.stopPropagation()}
                        onChange={(e) => {
                          setRenameDraft(e.target.value);
                        }}
                        onKeyDown={(e) => {
                          if (e.key === "Enter") {
                            e.preventDefault();
                            commitRename(row, renameDraft);
                          } else if (e.key === "Escape") {
                            e.preventDefault();
                            e.stopPropagation();
                            cancelRename(row);
                          }
                        }}
                        onBlur={() => commitRename(row, renameDraft)}
                        sx={{ maxWidth: 320, width: "100%" }}
                      />
                    ) : (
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
                    )}
                    {!isRenaming && !row.removed && isExecutableSkillFile(row.path) && (
                      <Chip
                        label="Runnable"
                        size="small"
                        color="warning"
                        variant="outlined"
                        sx={{ ml: 1, height: 18, fontSize: "0.68rem" }}
                      />
                    )}
                  </Box>

                  {row.removed ? (
                    <Stack direction="row" spacing={1} sx={{ alignItems: "center" }}>
                      <Typography variant="caption" sx={{ color: "text.secondary" }}>
                        Removed when you save.
                      </Typography>
                      <Button
                        size="small"
                        disabled={disabled}
                        onClick={(e) => {
                          e.stopPropagation();
                          onChange(
                            rows.map((r) => (r.id === row.id ? { ...r, removed: false } : r)),
                          );
                        }}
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
                        {formatSkillBytes(utf8ByteLength(row.content))}
                      </Typography>
                      <Stack
                        direction="row"
                        spacing={0.5}
                        className="row-actions"
                        sx={{ display: readOnly ? "none" : { xs: "none", sm: "flex" } }}
                      >
                        {!isRenaming && (
                          <Button
                            size="small"
                            disabled={disabled}
                            onClick={(e) => {
                              e.stopPropagation();
                              startRename(row);
                            }}
                          >
                            Rename
                          </Button>
                        )}
                        <Button
                          size="small"
                          color="error"
                          disabled={disabled}
                          onClick={(e) => {
                            e.stopPropagation();
                            if (row.isNew && !row.content) {
                              onChange(rows.filter((r) => r.id !== row.id));
                            } else {
                              onChange(
                                rows.map((r) => (r.id === row.id ? { ...r, removed: true } : r)),
                              );
                            }
                          }}
                        >
                          Remove
                        </Button>
                      </Stack>
                      <IconButton
                        size="small"
                        disabled={disabled}
                        aria-label={`Actions for ${row.path || "file"}`}
                        sx={{ display: readOnly ? "none" : { xs: "inline-flex", sm: "none" } }}
                        onClick={(e) => {
                          e.stopPropagation();
                          setMenuAnchor({ el: e.currentTarget, rowId: row.id });
                        }}
                      >
                        <MoreHorizontal size={16} />
                      </IconButton>
                    </Stack>
                  )}
                </Stack>

                {isRenaming && !pathErr && (
                  <Typography variant="caption" sx={{ display: "block", px: 5.5, pb: 1, color: "text.secondary" }}>
                    Use &quot;/&quot; for folders. Text and script files, such as .md, .txt, .json, .yaml, .sh or .py.
                  </Typography>
                )}
                {pathErr && (
                  <Typography variant="caption" color="error" sx={{ display: "block", px: 5.5, pb: 1 }}>
                    {pathErr}
                  </Typography>
                )}
                {!row.removed &&
                  !(unchangedFiles !== undefined && unchangedFiles[row.path.trim()] === row.content) &&
                  utf8ByteLength(row.content) > limits.maxFileBytes && (
                    <Typography variant="caption" color="error" sx={{ display: "block", px: 5.5, pb: 1 }}>
                      This file is {formatSkillBytes(utf8ByteLength(row.content))}. Companion files
                      can be up to {fileCapLabel}.
                    </Typography>
                  )}

                {isOpen && (
                  <Box sx={{ px: 2, pb: 2 }}>
                    <TextField
                      value={row.content}
                      disabled={disabled}
                      multiline
                      minRows={6}
                      fullWidth
                      placeholder={readOnly ? undefined : "Write the file here…"}
                      slotProps={{ htmlInput: { readOnly } }}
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


      {!readOnly && (
      <Tooltip title={isFull ? fullTooltip : ""}>
        <Box
          role="group"
          aria-label="Drop files to add them"
          aria-disabled={dropBlocked}
          onDragOver={(e) => {
            if (!hasDraggedFiles(e.dataTransfer)) return;
            e.preventDefault();
            e.dataTransfer.dropEffect = dropBlocked ? "none" : "copy";
            if (!dropBlocked) setFileDragOver(true);
          }}
          onDragLeave={() => setFileDragOver(false)}
          onDrop={(e) => {
            e.preventDefault();
            setFileDragOver(false);
            if (dropBlocked) return;
            void handleAddFiles(e.dataTransfer.files);
          }}
          sx={{
            border: "1px dashed",
            borderColor: fileDragOver ? "primary.main" : "divider",
            borderRadius: 2,
            bgcolor: fileDragOver ? "action.selected" : "action.hover",
            p: rows.length === 0 ? 3 : 1.25,
            textAlign: "center",
            opacity: dropBlocked ? 0.6 : 1,
          }}
        >
          {rows.length === 0 && <Upload size={20} />}
          <Stack
            direction={rows.length === 0 ? "column" : "row"}
            spacing={1}
            sx={{ alignItems: "center", justifyContent: "center", flexWrap: "wrap" }}
          >
            <Typography
              variant={rows.length === 0 ? "body2" : "caption"}
              sx={{
                fontWeight: rows.length === 0 ? 500 : undefined,
                color: rows.length === 0 ? undefined : "text.secondary",
              }}
            >
              {rows.length === 0 ? "Drop files here" : "Drop more files here, or"}
            </Typography>
            <Stack direction="row" spacing={1} sx={{ justifyContent: "center" }}>
              <Button
                size="small"
                variant="outlined"
                startIcon={<Plus size="1em" />}
                disabled={dropBlocked}
                onClick={handleNewFile}
              >
                New file
              </Button>
              <Button
                size="small"
                variant="outlined"
                startIcon={<Upload size="1em" />}
                disabled={dropBlocked}
                onClick={() => fileInputRef.current?.click()}
              >
                Add files…
              </Button>
            </Stack>
          </Stack>
          <input
            ref={fileInputRef}
            type="file"
            multiple
            style={{ display: "none" }}
            onChange={(e) => void handleAddFiles(e.target.files)}
          />
        </Box>
      </Tooltip>
      )}

      <Menu
        open={Boolean(menuAnchor)}
        anchorEl={menuAnchor?.el}
        disableEnforceFocus
        onClose={() => setMenuAnchor(null)}
      >
        {(() => {
          const targetRow = menuAnchor ? rows.find((r) => r.id === menuAnchor.rowId) : null;
          if (!targetRow) return null;
          return [
            <MenuItem
              key="rename"
              onClick={() => {
                setMenuAnchor(null);
                setTimeout(() => startRename(targetRow), 0);
              }}
            >
              Rename
            </MenuItem>,
            <MenuItem
              key="remove"
              sx={{ color: "error.main" }}
              onClick={() => {
                setMenuAnchor(null);
                if (targetRow.isNew && !targetRow.content) {
                  onChange(rows.filter((r) => r.id !== targetRow.id));
                } else {
                  onChange(
                    rows.map((r) => (r.id === targetRow.id ? { ...r, removed: true } : r)),
                  );
                }
              }}
            >
              Remove
            </MenuItem>,
          ];
        })()}
      </Menu>
    </Stack>
  );
}
