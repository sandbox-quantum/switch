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

interface Props {
  open: boolean;
  onClose: () => void;
  onCreated: (id: string) => void;
}

function slugify(text: string): string {
  return text
    .toLowerCase()
    .trim()
    .replace(/[^a-z0-9_-]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 64);
}

export default function CreateSkillDialog({ open, onClose, onCreated }: Props) {
  const [title, setTitle] = useState("");
  const [slug, setSlug] = useState("");
  const [slugTouched, setSlugTouched] = useState(false);
  const [description, setDescription] = useState("");
  const [content, setContent] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleTitleChange = (next: string) => {
    setTitle(next);
    if (!slugTouched) setSlug(slugify(next));
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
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
                label="Title"
                value={title}
                onChange={(e) => handleTitleChange(e.target.value)}
                placeholder="Release checklist"
                required
                fullWidth
                autoFocus
              />
              <TextField
                label="Short name"
                value={slug}
                onChange={(e) => {
                  setSlugTouched(true);
                  setSlug(e.target.value);
                }}
                placeholder="release-checklist"
                helperText="Lowercase letters, digits, hyphens or underscores."
                required
                fullWidth
                slotProps={{ htmlInput: { style: { fontFamily: "monospace" } } }}
              />
            </Stack>
            <TextField
              label="When should an agent use this skill?"
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              placeholder="Steps to verify, tag, and announce a release."
              required
              fullWidth
            />
            <TextField
              label="SKILL.md"
              value={content}
              onChange={(e) => setContent(e.target.value)}
              placeholder={"# Release checklist\n\n1. Check CI is green on main..."}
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
          <Button
            type="submit"
            variant="contained"
            disabled={submitting || !slug.trim() || !description.trim() || !content.trim()}
          >
            {submitting ? "Creating…" : "Create skill"}
          </Button>
        </DialogActions>
      </form>
    </Dialog>
  );
}
