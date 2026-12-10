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
  NEW_SKILL_STARTER,
  parseSkillFrontmatter,
  setFrontmatterKeyInPlace,
  slugifySkillTitle,
  validateSkillDescriptionInput,
  validateSkillNameInput,
} from "@switch-console/chat-ui/model/skill-frontmatter";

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
  const [content, setContent] = useState(NEW_SKILL_STARTER);
  const [touched, setTouched] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const nameError = slug || touched ? validateSkillNameInput(slug) : null;
  const descriptionError = description || touched ? validateSkillDescriptionInput(description) : null;
  const formValid =
    !validateSkillNameInput(slug) &&
    !validateSkillDescriptionInput(description) &&
    Boolean(content.trim());

  const handleTitleChange = (next: string) => {
    setTitle(next);
    setTouched(true);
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
    setTouched(true);
    setSlug(next);
    if (next.trim()) {
      setContent((prev) => (prev ? setFrontmatterKeyInPlace(prev, "name", next.trim()) : prev));
    }
  };

  const handleDescriptionChange = (next: string) => {
    setTouched(true);
    setDescription(next);
    if (next.trim()) {
      setContent((prev) =>
        prev ? setFrontmatterKeyInPlace(prev, "description", next.trim()) : prev,
      );
    }
  };

  const handleContentChange = (next: string) => {
    setTouched(true);
    setContent(next);
    const parsed = parseSkillFrontmatter(next);
    if (parsed.hasFrontmatter) {
      if (parsed.name !== null) {
        setSlug(parsed.name);
        setSlugTouched(true);
        if (!title.trim() && parsed.name) {
          setTitle(parsed.name);
        }
      }
      if (parsed.description !== null) {
        setDescription(parsed.description);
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
      });
      onCreated(created.id);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to create skill.");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Dialog open={open} onClose={onClose} maxWidth="md" fullWidth>
      <form onSubmit={handleSubmit}>
        <DialogTitle>New skill</DialogTitle>
        <DialogContent>
          <Stack spacing={2} sx={{ mt: 1 }}>
            {error && <Alert severity="error">{error}</Alert>}
            <Stack direction={{ xs: "column", sm: "row" }} spacing={2}>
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
            />
            <TextField
              label="SKILL.md"
              value={content}
              onChange={(e) => handleContentChange(e.target.value)}
              placeholder={
                "---\nname: release-checklist\ndescription: Steps to verify, tag, and announce a release.\n---\n\n# Release checklist\n\n1. Check CI is green on main..."
              }
              multiline
              minRows={10}
              required
              fullWidth
              sx={{ "& textarea": MONO_SX }}
            />
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button onClick={onClose} disabled={submitting}>
            Cancel
          </Button>
          <Button type="submit" variant="contained" disabled={submitting || !formValid}>
            {submitting ? "Creating…" : "Create skill"}
          </Button>
        </DialogActions>
      </form>
    </Dialog>
  );
}
