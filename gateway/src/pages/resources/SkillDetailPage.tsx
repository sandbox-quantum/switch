import { ArrowLeft, RefreshCw, Trash2 } from "lucide-react";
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
  Divider,
  Link,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useCallback, useEffect, useState } from "react";
import { Link as RouterLink, useBlocker, useNavigate, useParams } from "react-router";
import PageHeader from "../../components/PageHeader";
import { agentPath } from "../../data/agentPaths";
import { type SkillDetail, deleteSkill, loadSkill, updateSkill } from "../../data/api";
import { MONO_SX, formatDateTime } from "../../theme/format";
import {
  parseSkillFrontmatter,
  setFrontmatterKeyInPlace,
  validateSkillDescriptionInput,
  validateSkillNameInput,
} from "@switch-console/chat-ui/model/skill-frontmatter";
import {
  formatAttachedAgentUses,
  formatSkillUsageSummary,
} from "@switch-console/chat-ui/model/skill-usage";
import ImportSkillDialog from "./ImportSkillDialog";
import SkillFilesEditor, {
  type EditableCompanionFile,
  hasWebCompanionFileErrors,
  webFilesMapFromRows,
  webRowsFromFilesMap,
} from "./SkillFilesEditor";
import {
  MAX_SKILL_BYTES,
  formatSkillApiError,
  splitTrustBlockedError,
  utf8ByteLength,
} from "./skillFiles";

export default function SkillDetailPage() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const [skill, setSkill] = useState<SkillDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [title, setTitle] = useState("");
  const [slug, setSlug] = useState("");
  const [description, setDescription] = useState("");
  const [content, setContent] = useState("");
  const [fileRows, setFileRows] = useState<EditableCompanionFile[]>([]);
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [deleteOpen, setDeleteOpen] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [reimportOpen, setReimportOpen] = useState(false);
  const [reimportUnsavedOpen, setReimportUnsavedOpen] = useState(false);

  const fetchDetail = useCallback(async () => {
    if (!id) return;
    setLoading(true);
    setError(null);
    try {
      const data = await loadSkill(id);
      setSkill(data);
      setTitle(data.title);
      setSlug(data.slug);
      setDescription(data.description);
      setContent(data.content);
      setFileRows(webRowsFromFilesMap(data.files ?? {}));
      setDirty(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not load skill.");
    } finally {
      setLoading(false);
    }
  }, [id]);

  useEffect(() => {
    void fetchDetail();
  }, [fetchDetail]);

  const nameError = validateSkillNameInput(slug);
  const descriptionError = validateSkillDescriptionInput(description);
  const mainBytes = utf8ByteLength(content);
  const mainTooBig = mainBytes > MAX_SKILL_BYTES;
  const filesHaveErrors = hasWebCompanionFileErrors(fileRows, content);
  const formValid =
    !nameError && !descriptionError && Boolean(content.trim()) && !mainTooBig && !filesHaveErrors;

  const handleSlugChange = (next: string) => {
    setSlug(next);
    setDirty(true);
    setSaved(false);
    if (next.trim()) {
      setContent((prev) => (prev ? setFrontmatterKeyInPlace(prev, "name", next.trim()) : prev));
    }
  };

  const handleDescriptionChange = (next: string) => {
    setDescription(next);
    setDirty(true);
    setSaved(false);
    if (next.trim()) {
      setContent((prev) =>
        prev ? setFrontmatterKeyInPlace(prev, "description", next.trim()) : prev,
      );
    }
  };

  const handleContentChange = (next: string) => {
    setContent(next);
    setDirty(true);
    setSaved(false);
    const parsed = parseSkillFrontmatter(next);
    if (parsed.hasFrontmatter) {
      if (parsed.name !== null) setSlug(parsed.name);
      if (parsed.description !== null) setDescription(parsed.description);
    }
  };

  const handleBack = () => {
    navigate("/resources?tab=skills");
  };

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!id || !formValid) return;
    setSaveError(null);
    setSaved(false);
    setSaving(true);
    try {
      const updated = await updateSkill(id, {
        slug: slug.trim(),
        title: title.trim() || slug.trim(),
        description: description.trim(),
        content,
        files: webFilesMapFromRows(fileRows),
      });
      setSkill(updated);
      setTitle(updated.title);
      setSlug(updated.slug);
      setDescription(updated.description);
      setContent(updated.content);
      setFileRows(webRowsFromFilesMap(updated.files ?? {}));
      setDirty(false);
      setSaved(true);
    } catch (err) {
      setSaveError(formatSkillApiError(err, "Could not save skill."));
    } finally {
      setSaving(false);
    }
  };

  const blocker = useBlocker(
    ({ currentLocation, nextLocation }) =>
      dirty &&
      !deleting &&
      (currentLocation.pathname !== nextLocation.pathname ||
        currentLocation.search !== nextLocation.search),
  );

  useEffect(() => {
    if (blocker.state === "blocked" && !dirty) {
      blocker.proceed?.();
    }
  }, [blocker, dirty]);

  useEffect(() => {
    if (!dirty) return;
    const refuseUnload = (event: BeforeUnloadEvent) => event.preventDefault();
    window.addEventListener("beforeunload", refuseUnload);
    return () => window.removeEventListener("beforeunload", refuseUnload);
  }, [dirty]);

  const handleDelete = async () => {
    if (!id) return;
    setDeleting(true);
    try {
      await deleteSkill(id);
      setDirty(false);
      navigate("/resources?tab=skills", { replace: true });
    } catch (err) {
      setSaveError(err instanceof Error ? err.message : "Could not delete skill.");
      setDeleteOpen(false);
    } finally {
      setDeleting(false);
    }
  };

  if (loading) {
    return (
      <Box sx={{ display: "flex", justifyContent: "center", py: 6 }}>
        <CircularProgress size={28} />
      </Box>
    );
  }

  if (error || !skill) {
    return (
      <Stack spacing={2}>
        <Button
          startIcon={<ArrowLeft size="1em" />}
          onClick={() => navigate("/resources?tab=skills")}
          sx={{ alignSelf: "flex-start" }}
        >
          Back to skills
        </Button>
        <Alert severity="error">{error ?? "Skill not found."}</Alert>
      </Stack>
    );
  }

  return (
    <Stack spacing={3} sx={{ maxWidth: 920 }}>
      <Box>
        <Button startIcon={<ArrowLeft size="1em" />} onClick={handleBack} sx={{ mb: 1 }}>
          Back to skills
        </Button>
        <PageHeader
          title={
            <Stack direction="row" spacing={1.5} sx={{ alignItems: "center" }}>
              <Typography variant="h5">{skill.title}</Typography>
              <Chip label={skill.slug} size="small" sx={MONO_SX} />
            </Stack>
          }
          actions={
            <Stack direction="row" spacing={1}>
              <Button
                variant="outlined"
                startIcon={<RefreshCw size="1em" />}
                onClick={() => {
                  if (dirty) {
                    setReimportUnsavedOpen(true);
                  } else {
                    setReimportOpen(true);
                  }
                }}
              >
                Re-import
              </Button>
              <Button
                color="error"
                variant="outlined"
                startIcon={<Trash2 size="1em" />}
                onClick={() => setDeleteOpen(true)}
              >
                Delete
              </Button>
            </Stack>
          }
        />
        <Typography variant="caption" sx={{ color: "text.secondary" }}>
          Private skill
          {skill.saved_by_agent_name ? (
            <>
              {" "}
              · Saved by {skill.saved_by_agent_name} · {formatDateTime(skill.updated_at)}
            </>
          ) : (
            <>
              {" "}
              · Updated {formatDateTime(skill.updated_at)}
              {skill.source_url && (
                <>
                  {" "}
                  · Imported from{" "}
                  <Link href={skill.source_url} target="_blank" rel="noreferrer" underline="hover">
                    {skill.source_url.replace(/^https?:\/\//, "")}
                  </Link>
                  {skill.imported_at ? ` on ${new Date(skill.imported_at).toLocaleDateString()}` : ""}
                </>
              )}
            </>
          )}
          {(() => {
            const usage = formatSkillUsageSummary({
              count: skill.usage_30d_count,
              lastUsedAt: skill.last_used_at,
              createdAt: skill.created_at,
              attachedAgentsCount: skill.attached_agents_count,
              hasTrackedAgents: skill.has_tracked_agents,
              separator: "comma",
            });
            if (!usage) return null;
            return (
              <>
                {" · "}
                <Box
                  component="span"
                  sx={{ color: usage.tone === "amber" ? "warning.main" : "inherit" }}
                >
                  {usage.text}
                </Box>
              </>
            );
          })()}
        </Typography>
      </Box>

      {skill.trust_status === "alerted" && (
        <Alert severity="warning">
          <strong>Switch Trust flagged this skill when it was saved.</strong>{" "}
          {skill.trust_note ? `${skill.trust_note}. ` : ""}It&apos;s saved and agents can use it.
        </Alert>
      )}
      {skill.trust_status === "errored" && (
        <Box
          role="status"
          sx={{
            border: 1,
            borderColor: "divider",
            borderRadius: 1,
            bgcolor: "action.hover",
            px: 2,
            py: 1.25,
          }}
        >
          <Typography variant="body2" sx={{ color: "text.secondary" }}>
            Switch Trust couldn&apos;t fully check this skill when it was saved. It&apos;s saved as
            is.
          </Typography>
        </Box>
      )}

      <form onSubmit={handleSave}>
        <Stack spacing={2.5}>
          {saveError && (
            <Alert severity="error">
              {(() => {
                const trust = splitTrustBlockedError(saveError);
                if (!trust) return saveError;
                return (
                  <>
                    <strong>{trust.headline}</strong>
                    {trust.body ? (
                      <Typography variant="body2" sx={{ mt: 0.5 }}>
                        {trust.body}
                      </Typography>
                    ) : null}
                  </>
                );
              })()}
            </Alert>
          )}
          <Stack direction={{ xs: "column", sm: "row" }} spacing={2}>
            <TextField
              label="Title (optional)"
              value={title}
              onChange={(e) => {
                setTitle(e.target.value);
                setDirty(true);
                setSaved(false);
              }}
              fullWidth
            />
            <TextField
              label="Short name"
              value={slug}
              onChange={(e) => handleSlugChange(e.target.value)}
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
            error={Boolean(descriptionError)}
            helperText={descriptionError ?? "Synced with frontmatter description (max 1024 chars)."}
            required
            fullWidth
          />
          <TextField
            label="SKILL.md"
            value={content}
            disabled={saving}
            onChange={(e) => handleContentChange(e.target.value)}
            error={mainTooBig}
            helperText={
              mainTooBig
                ? `SKILL.md is ${Math.ceil(mainBytes / 1024)} KB. It can be up to 64 KB: move some detail into another file.`
                : "Up to 64 KB."
            }
            multiline
            minRows={14}
            required
            fullWidth
            sx={{ "& textarea": MONO_SX }}
          />
          <SkillFilesEditor
            rows={fileRows}
            mainContent={content}
            disabled={saving}
            onChange={(next) => {
              setFileRows(next);
              setDirty(true);
              setSaved(false);
            }}
          />
          <Stack direction="row" spacing={2} sx={{ alignItems: "center", justifyContent: "flex-end" }}>
            {saved && (
              <Typography variant="body2" sx={{ color: "text.secondary" }}>
                Saved
              </Typography>
            )}
            <Button
              type="submit"
              variant="contained"
              disabled={saving || !dirty || !formValid}
            >
              {saving ? "Saving…" : "Save changes"}
            </Button>
          </Stack>
        </Stack>
      </form>

      <Divider />

      <Stack spacing={1.5}>
        <Typography variant="h6">
          Attached agents ({skill.attached_agents.length})
        </Typography>
        {skill.attached_agents.length === 0 ? (
          <Typography variant="body2" sx={{ color: "text.secondary" }}>
            Not attached to any agent yet. Open one of your agents to attach this skill.
          </Typography>
        ) : (
          <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: "wrap" }}>
            {skill.attached_agents.map((agent) => (
              <Chip
                key={agent.id}
                component={RouterLink}
                to={agentPath(agent.id)}
                clickable
                label={(() => {
                  const base = agent.display_name || agent.name;
                  const uses =
                    agent.usage_tracked !== false
                      ? formatAttachedAgentUses(agent.agent_usage_30d_count)
                      : null;
                  const parts = [base];
                  if (uses) parts.push(uses);
                  if (agent.controller_supports_skills === false) parts.push("not active yet");
                  return parts.join(" · ");
                })()}
                color={agent.controller_supports_skills === false ? "warning" : "default"}
                variant="outlined"
              />
            ))}
          </Stack>
        )}
      </Stack>

      <Dialog
        open={blocker.state === "blocked"}
        onClose={() => blocker.reset?.()}
        maxWidth="xs"
        fullWidth
      >
        <DialogTitle>You have unsaved changes</DialogTitle>
        <DialogContent>
          <Typography variant="body2">
            If you leave now, your changes to this skill will be lost.
          </Typography>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => blocker.reset?.()}>Stay</Button>
          <Button color="error" variant="contained" onClick={() => blocker.proceed?.()}>
            Discard and leave
          </Button>
        </DialogActions>
      </Dialog>

      <Dialog
        open={deleteOpen}
        onClose={() => {
          if (!deleting) setDeleteOpen(false);
        }}
        maxWidth="xs"
        fullWidth
      >
        <DialogTitle>Delete skill</DialogTitle>
        <DialogContent>
          <Typography variant="body2">
            {skill.attached_agents.length > 0
              ? `Delete "${skill.title}" and detach it from ${skill.attached_agents.length} ${skill.attached_agents.length === 1 ? "agent" : "agents"}?`
              : `Delete "${skill.title}"? This cannot be undone.`}
          </Typography>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setDeleteOpen(false)} disabled={deleting}>
            Cancel
          </Button>
          <Button color="error" variant="contained" onClick={handleDelete} disabled={deleting}>
            {deleting ? "Deleting…" : "Delete"}
          </Button>
        </DialogActions>
      </Dialog>

      <Dialog
        open={reimportUnsavedOpen}
        onClose={() => setReimportUnsavedOpen(false)}
        maxWidth="xs"
        fullWidth
      >
        <DialogTitle>You have unsaved changes</DialogTitle>
        <DialogContent>
          <Typography variant="body2">
            Re-importing replaces this skill&apos;s files, so your unsaved edits will be lost.
          </Typography>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setReimportUnsavedOpen(false)}>Stay</Button>
          <Button
            color="error"
            variant="contained"
            onClick={() => {
              setReimportUnsavedOpen(false);
              setReimportOpen(true);
            }}
          >
            Discard and re-import
          </Button>
        </DialogActions>
      </Dialog>

      {reimportOpen && (
        <ImportSkillDialog
          open
          reimportTarget={{
            id: skill.id,
            title: skill.title,
            slug: skill.slug,
            sourceUrl: skill.source_url,
          }}
          onClose={() => setReimportOpen(false)}
          onReimported={() => {
            setDirty(false);
            setReimportOpen(false);
            void fetchDetail();
          }}
        />
      )}
    </Stack>
  );
}
