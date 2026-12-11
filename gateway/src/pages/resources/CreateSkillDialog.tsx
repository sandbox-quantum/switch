import {
  Alert,
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Stack,
  TextField,
} from "@mui/material";
import { useState } from "react";
import { createSkill } from "../../data/api";
import { MONO_SX } from "../../theme/format";
import {
  parseSkillFrontmatter,
  setFrontmatterKeyInPlace,
  slugifySkillTitle,
  validateSkillDescriptionInput,
  validateSkillNameInput,
} from "@switch-console/chat-ui/model/skill-frontmatter";
import SkillFilesSection, {
  type EditableSkillFile,
  activeFilesRecord,
  hasFileValidationErrors,
} from "./SkillFilesSection";
import {
  MAX_SKILL_BYTES,
  MAX_SKILL_TOTAL_BYTES,
  skillBundleTotalBytes,
  utf8ByteLength,
} from "./skillFiles";

interface Props {
  open: boolean;
  onClose: () => void;
  onCreated: (id: string) => void;
}

export default function CreateSkillDialog({ open, onClose, onCreated }: Props) {
  const [title, setTitle] = useState("");
  const [slug, setSlug] = useState("");
  const [slugTouched, setSlugTouched] = useState(false);
  const [description, setDescription] = useState("");
  const [descTouched, setDescTouched] = useState(false);
  const [content, setContent] = useState("");
  const [fileRows, setFileRows] = useState<EditableSkillFile[]>([]);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const nameError = slug || slugTouched ? validateSkillNameInput(slug) : null;
  const descriptionError =
    description || descTouched ? validateSkillDescriptionInput(description) : null;
  const mainBytes = utf8ByteLength(content);
  const mainOverLimit = mainBytes > MAX_SKILL_BYTES;
  const totalBytes = skillBundleTotalBytes(content, activeFilesRecord(fileRows));
  const totalOverLimit = totalBytes > MAX_SKILL_TOTAL_BYTES;
  const filesInvalid = hasFileValidationErrors(fileRows);
  const formValid =
    !validateSkillNameInput(slug) &&
    !validateSkillDescriptionInput(description) &&
    Boolean(content.trim()) &&
    !mainOverLimit &&
    !totalOverLimit &&
    !filesInvalid;

  const handleTitleChange = (next: string) => {
    setTitle(next);
    if (!slugTouched) {
      const nextSlug = slugifySkillTitle(next);
      setSlug(nextSlug);
      if (nextSlug) {
        setContent((prev) => (prev ? setFrontmatterKeyInPlace(prev, "name", nextSlug) : prev));
      }
    }
  };

  const handleSlugChange = (next: string) => {
    setSlugTouched(true);
    setSlug(next);
    if (next.trim()) {
      setContent((prev) => (prev ? setFrontmatterKeyInPlace(prev, "name", next.trim()) : prev));
    }
  };

  const handleDescriptionChange = (next: string) => {
    setDescTouched(true);
    setDescription(next);
    if (next.trim()) {
      setContent((prev) =>
        prev ? setFrontmatterKeyInPlace(prev, "description", next.trim()) : prev,
      );
    }
  };

  const handleContentChange = (next: string) => {
    setContent(next);
    const parsed = parseSkillFrontmatter(next);
    if (parsed.hasFrontmatter) {
      if (parsed.name !== null) {
        setSlug(parsed.name);
        setSlugTouched(true);
      }
      if (parsed.description !== null) {
        setDescription(parsed.description);
        setDescTouched(true);
      }
    }
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!formValid) return;
    setError(null);
    setSubmitting(true);
    try {
      const created = await createSkill({
        slug: slug.trim(),
        title: title.trim() || slug.trim(),
        description: description.trim(),
        content,
        files: activeFilesRecord(fileRows),
      });
      onCreated(created.id);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to create skill.");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Dialog
      open={open}
      onClose={() => {
        if (!submitting) onClose();
      }}
      maxWidth="md"
      fullWidth
      slotProps={{
        paper: {
          component: "form",
          onSubmit: handleSubmit,
          sx: {
            height: "min(85vh, 760px)",
            maxHeight: "90vh",
            display: "flex",
            flexDirection: "column",
          },
        },
      }}
    >
      <DialogTitle sx={{ flexShrink: 0 }}>New skill</DialogTitle>
      <DialogContent
        dividers
        sx={{
          display: "flex",
          flexDirection: "column",
          flex: 1,
          minHeight: 0,
          overflow: "auto",
        }}
      >
        <Stack spacing={2} sx={{ flex: 1, minHeight: 0 }}>
          {error && (
            <Alert severity="error" sx={{ flexShrink: 0 }}>
              {error}
            </Alert>
          )}
          <Stack direction={{ xs: "column", sm: "row" }} spacing={2} sx={{ flexShrink: 0 }}>
            <TextField
              label="Title (optional)"
              value={title}
              onChange={(e) => handleTitleChange(e.target.value)}
              placeholder="Release checklist"
              fullWidth
              autoFocus
            />
            <TextField
              label="Short name"
              value={slug}
              onChange={(e) => handleSlugChange(e.target.value)}
              placeholder="release-checklist"
              error={Boolean(nameError)}
              helperText={nameError ?? "Synced with frontmatter name (max 64 chars)."}
              required
              fullWidth
              slotProps={{ htmlInput: { style: { fontFamily: "monospace" } } }}
            />
          </Stack>
          <TextField
            label="When should an agent use this skill?"
            value={description}
            onChange={(e) => handleDescriptionChange(e.target.value)}
            placeholder="Steps to verify, tag, and announce a release."
            error={Boolean(descriptionError)}
            helperText={descriptionError ?? "Synced with frontmatter description (max 1024 chars)."}
            required
            fullWidth
            sx={{ flexShrink: 0 }}
          />
          <TextField
            label="SKILL.md"
            value={content}
            onChange={(e) => handleContentChange(e.target.value)}
            placeholder={
              "# Release checklist\n\n1. Check CI is green on main.\n2. Tag the release and post the summary."
            }
            multiline
            required
            fullWidth
            error={mainOverLimit}
            helperText={
              mainOverLimit
                ? `SKILL.md is ${Math.ceil(mainBytes / 1024)} KB. It can be up to 64 KB: move some detail into another file.`
                : "Up to 64 KB."
            }
            sx={{
              flex: 1,
              minHeight: 160,
              display: "flex",
              flexDirection: "column",
              "& .MuiInputBase-root": {
                flex: 1,
                minHeight: 0,
                alignItems: "stretch",
              },
              "& textarea": {
                ...MONO_SX,
                height: "100% !important",
                overflow: "auto !important",
              },
            }}
          />
          <SkillFilesSection
            mainContent={content}
            rows={fileRows}
            disabled={submitting}
            onChange={setFileRows}
          />
        </Stack>
      </DialogContent>
      <DialogActions sx={{ flexShrink: 0 }}>
        <Button onClick={onClose} disabled={submitting}>
          Cancel
        </Button>
        <Button type="submit" variant="contained" disabled={submitting || !formValid}>
          {submitting ? "Creating…" : "Create skill"}
        </Button>
      </DialogActions>
    </Dialog>
  );
}
