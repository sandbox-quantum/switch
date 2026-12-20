import { ArrowLeft, Lock, Plus, RefreshCw, Trash2, Users } from "lucide-react";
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
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useCallback, useEffect, useRef, useState } from "react";
import { useBlocker, useLocation, useNavigate, useParams } from "react-router";
import { AccessSelect } from "../../components/AccessControls";
import ConfirmDialog from "../../components/ConfirmDialog";
import PageHeader from "../../components/PageHeader";
import { useAuth } from "../../data/AuthContext";
import SuccessSnackbar from "../../components/SuccessSnackbar";
import type { SkillDetail } from "@switch-console/switch-client/contracts/skills";
import { skillsClient } from "../../data/clients";
import type { AccessLevel } from "../../data/visibility";
import { MONO_SX } from "../../theme/format";
import {
  parseSkillFrontmatter,
  setFrontmatterKeyInPlace,
  validateSkillDescriptionInput,
  validateSkillNameInput,
} from "@switch-console/chat-ui/model/skill-frontmatter";
import AttachSkillDialog from "./AttachSkillDialog";
import ImportSkillDialog from "./ImportSkillDialog";
import SkillAttachChip from "./SkillAttachChip";
import SkillFilesEditor, {
  type EditableCompanionFile,
  hasWebCompanionFileErrors,
  webFilesMapFromRows,
  webRowsFromFilesMap,
} from "./SkillFilesEditor";
import {
  formatSkillApiError,
  formatSkillBytes,
  utf8ByteLength,
} from "./skillFiles";
import SkillReadOnlyView from "./SkillReadOnlyView";
import {
  SKILLS_PATH,
  type SkillPageState,
  canEdit,
  isShared,
  SHARED_WHILE_OFF_TEXT,
  SHARING_OFF_REASON,
  isSkillGone,
  offersDeleteForEveryone,
  othersAgents,
  othersText,
} from "./skillSharing";
import {
  SkillAgentChips,
  SkillCallout,
  type SkillQuestion,
  SkillUnavailable,
  RemoveFromWorkspaceButton,
  SharingLoadErrors,
  SkillWhen,
  deleteQuestion,
  makePrivateQuestion,
  shareQuestion,
  useSkillSharingState,
} from "./skillSharingParts";
import { useSkillLimits } from "./useSkillLimits";

/** A skill is private or shared; the dashboard's "read-only" level is the shared one. */
const ACCESS_LEVELS: AccessLevel[] = ["private", "read_only"];
const ACCESS_LABELS = { private: "Private (only me)", read_only: "Shared" };
const ACCESS_HELPERS = {
  private: "Only you can see it or attach it.",
  read_only: "Everyone in the workspace can see it and attach it to their agents. Only you can change it.",
};

/** What the owner is asked before a skill's reach changes, and what to say if it fails. */
type Asked = { kind: "share" | "private" | "delete"; question: SkillQuestion };
const ASK_FAILED = {
  share: "Could not share the skill.",
  private: "Could not make the skill private.",
  delete: "Could not delete the skill.",
};

function filesMapsEqual(a: Record<string, string>, b: Record<string, string>): boolean {
  const keysA = Object.keys(a);
  const keysB = Object.keys(b);
  if (keysA.length !== keysB.length) return false;
  return keysA.every((k) => Object.prototype.hasOwnProperty.call(b, k) && a[k] === b[k]);
}

export default function SkillDetailPage() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const location = useLocation();
  const pageState = location.state as SkillPageState | null;
  const limits = useSkillLimits();
  const [skill, setSkill] = useState<SkillDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  // Deleted, or no longer shared with this viewer.
  const [gone, setGone] = useState(false);
  const admin = useAuth().capabilities.administersWorkspace;
  const { sharingOff, settingError, notices, noticesError, reload } = useSkillSharingState();
  const [notice, setNotice] = useState<string | null>(null);

  const [title, setTitle] = useState("");
  const [typedSlug, setSlug] = useState("");
  const [description, setDescription] = useState("");
  const [content, setContent] = useState("");
  const [fileRows, setFileRows] = useState<EditableCompanionFile[]>([]);
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [asked, setAsked] = useState<Asked | null>(null);
  const [askOpen, setAskOpen] = useState(false);
  const [accessBusy, setAccessBusy] = useState(false);
  const [accessError, setAccessError] = useState<string | null>(null);
  // Why reading the viewer's agents again, or Delete for everyone's counts, failed.
  const [refreshError, setRefreshError] = useState<string | null>(null);
  const [removeError, setRemoveError] = useState<string | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [reimportOpen, setReimportOpen] = useState(false);
  const [reimportUnsavedOpen, setReimportUnsavedOpen] = useState(false);
  const [attachOpen, setAttachOpen] = useState(false);

  // The page stays mounted when a duplicate opens its copy, so an answer about
  // the skill it showed before can arrive late. Only the latest load is taken.
  const requestSeqRef = useRef(0);
  const saveSeqRef = useRef(0);
  const dirtyRef = useRef(false);
  dirtyRef.current = dirty;

  const fetchDetail = useCallback(async () => {
    if (!id) return;
    const seq = ++requestSeqRef.current;
    setLoading(true);
    setError(null);
    setRefreshError(null);
    setRemoveError(null);
    setGone(false);
    setAccessError(null);
    try {
      const data = await skillsClient.get(id);
      if (seq !== requestSeqRef.current) return;
      setSkill(data);
      setTitle(data.title);
      setSlug(data.slug);
      setDescription(data.description);
      setContent(data.content);
      setFileRows(webRowsFromFilesMap(data.files ?? {}));
      setDirty(false);
    } catch (err) {
      if (seq !== requestSeqRef.current) return;
      if (isSkillGone(err)) setGone(true);
      else setError(err instanceof Error ? err.message : "Could not load skill.");
    } finally {
      if (seq === requestSeqRef.current) setLoading(false);
    }
  }, [id]);

  useEffect(() => {
    // Another skill starts clean: nothing said or asked about the last one carries over.
    setSkill(null);
    setSaving(false);
    setSaved(false);
    setSaveError(null);
    setAsked(null);
    setAskOpen(false);
    setAccessBusy(false);
    setDeleting(false);
    setReimportOpen(false);
    setReimportUnsavedOpen(false);
    void fetchDetail();
  }, [fetchDetail]);

  /** Refresh skill detail and attached agents after an attach without clobbering
   * a concurrent save, an unsaved draft, or a newer refresh. */
  const refreshAgents = async () => {
    if (!id) return;
    const seq = ++requestSeqRef.current;
    const saveSeq = saveSeqRef.current;
    try {
      const data = await skillsClient.get(id);
      if (seq !== requestSeqRef.current) return;
      setRefreshError(null);
      if (saveSeq !== saveSeqRef.current || dirtyRef.current) {
        setSkill((prev) =>
          prev
            ? {
                ...prev,
                attached_agents: data.attached_agents,
                attached_agents_count: data.attached_agents_count,
              }
            : data,
        );
      } else {
        setSkill(data);
        setTitle(data.title);
        setSlug(data.slug);
        setDescription(data.description);
        setContent(data.content);
        setFileRows(webRowsFromFilesMap(data.files ?? {}));
      }
    } catch (err) {
      if (seq !== requestSeqRef.current) return;
      if (isSkillGone(err)) setGone(true);
      else setRefreshError(err instanceof Error ? err.message : "Could not read the skill again.");
    }
  };

  // What the page that led here had to say is said once, then forgotten, so a
  // reload doesn't say it again.
  const arrivedWith = pageState?.notice;
  useEffect(() => {
    if (!arrivedWith) return;
    setNotice(arrivedWith);
    navigate(location.pathname + location.search, {
      replace: true,
      state: { ...pageState, notice: undefined },
    });
    // Only a new notice matters; the rest is read as it stands then.
  }, [arrivedWith]);

  // While a skill is shared its short name is other people's agents' name for
  // it, so nothing here may change it: not the field, not the SKILL.md header.
  const locked = skill !== null && isShared(skill);
  const slug = locked ? skill.slug : typedSlug;
  const writtenName = locked ? parseSkillFrontmatter(content).name : null;
  const nameMismatch = locked && writtenName !== null && writtenName !== skill.slug;

  const nameError = validateSkillNameInput(slug);
  const descriptionError = validateSkillDescriptionInput(description);
  const mainBytes = utf8ByteLength(content);
  const syncedSkillContent = (() => {
    if (!skill) return null;
    let next = skill.content;
    if (slug.trim()) next = setFrontmatterKeyInPlace(next, "name", slug.trim());
    if (description.trim()) {
      next = setFrontmatterKeyInPlace(next, "description", description.trim());
    }
    return next;
  })();
  const contentUnchanged =
    skill !== null && (content === skill.content || content === syncedSkillContent);
  const mainTooBig = !contentUnchanged && mainBytes > limits.maxSkillBytes;
  const filesHaveErrors = hasWebCompanionFileErrors(fileRows, content, limits, skill?.files);
  const formValid =
    !nameError &&
    !nameMismatch &&
    !descriptionError &&
    Boolean(content.trim()) &&
    !mainTooBig &&
    !filesHaveErrors;
  const hasNetChanges =
    skill !== null &&
    (title !== skill.title ||
      slug !== skill.slug ||
      description !== skill.description ||
      content !== skill.content ||
      !filesMapsEqual(webFilesMapFromRows(fileRows), skill.files ?? {}));
  useEffect(() => {
    setDirty(hasNetChanges);
  }, [hasNetChanges]);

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
      if (parsed.name !== null && !locked) setSlug(parsed.name);
      if (parsed.description !== null) setDescription(parsed.description);
    }
  };

  const handleBack = () => {
    navigate(SKILLS_PATH);
  };

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!id || !formValid) return;
    setSaveError(null);
    setSaved(false);
    setSaving(true);
    try {
      const nextSlug = slug.trim();
      const nextTitle = title.trim() || nextSlug;
      const nextDesc = description.trim();
      const nextFiles = webFilesMapFromRows(fileRows);
      const patch: {
        slug?: string;
        title?: string;
        description?: string;
        content?: string;
        files?: Record<string, string>;
      } = {};
      if (!skill || nextSlug !== skill.slug) patch.slug = nextSlug;
      if (!skill || nextTitle !== skill.title) patch.title = nextTitle;
      if (!skill || nextDesc !== skill.description) patch.description = nextDesc;
      if (!contentUnchanged) patch.content = content;
      if (!skill || !filesMapsEqual(nextFiles, skill.files ?? {})) patch.files = nextFiles;
      const updated = await skillsClient.update(id, patch);
      saveSeqRef.current += 1;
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

  const ask = (kind: Asked["kind"], question: SkillQuestion) => {
    setAsked({ kind, question });
    setAskOpen(true);
  };

  /** The form keeps what was typed: only the skill's reach changed. */
  const reachChanged = (updated: SkillDetail) => {
    setSkill(updated);
    setAccessError(null);
    // Unlocked again, the short name follows the SKILL.md header as it does for any private skill.
    if (!isShared(updated)) setSlug(parseSkillFrontmatter(content).name ?? updated.slug);
  };

  const handleAccessChange = async (level: AccessLevel) => {
    if (!skill || !id) return;
    const share = level !== "private";
    if (share === isShared(skill)) return;
    if (share) {
      ask("share", shareQuestion(skill));
      return;
    }
    const question = makePrivateQuestion(skill);
    if (question) {
      ask("private", question);
      return;
    }
    // Nobody else has it, so there is nothing to warn about.
    setAccessBusy(true);
    setAccessError(null);
    try {
      reachChanged(await skillsClient.unshare(id));
    } catch (err) {
      setAccessError(formatSkillApiError(err, ASK_FAILED.private));
    } finally {
      setAccessBusy(false);
    }
  };

  /** Does what was asked. A failure is thrown for the dialog to show, and it stays open. */
  const handleAnswer = async () => {
    if (!id || !asked) return;
    const { kind } = asked;
    if (kind === "delete") setDeleting(true);
    try {
      if (kind === "delete") {
        await skillsClient.delete(id);
        setDirty(false);
        navigate(SKILLS_PATH, { replace: true });
      } else {
        reachChanged(kind === "share" ? await skillsClient.share(id) : await skillsClient.unshare(id));
      }
    } catch (err) {
      setDeleting(false);
      throw new Error(formatSkillApiError(err, ASK_FAILED[kind]));
    }
  };

  if (loading) {
    return (
      <Box sx={{ display: "flex", justifyContent: "center", py: 6 }}>
        <CircularProgress size={28} />
      </Box>
    );
  }

  if (gone) {
    // Removed by an admin says so; anything else may simply be private now.
    const removed = notices.find((notice) => notice.skill_id === id);
    return <SkillUnavailable removedAt={removed?.removed_at} />;
  }

  if (error || !skill) {
    return (
      <Stack spacing={2}>
        <Button
          startIcon={<ArrowLeft size="1em" />}
          onClick={() => navigate(SKILLS_PATH)}
          sx={{ alignSelf: "flex-start" }}
        >
          Back to skills
        </Button>
        <Alert severity="error">{error ?? "Skill not found."}</Alert>
      </Stack>
    );
  }

  if (!canEdit(skill)) {
    return (
      <SkillReadOnlyView
        skill={skill}
        fromAgent={pageState?.fromAgent}
        admin={admin}
        onGone={() => setGone(true)}
        onChanged={() => void refreshAgents()}
        refreshError={refreshError}
      />
    );
  }

  const removed = (message: string) => {
    setDirty(false);
    navigate(SKILLS_PATH, { replace: true, state: { notice: message } satisfies SkillPageState });
  };

  const shared = isShared(skill);
  const attachChip = (
    <SkillAttachChip
      skill={skill}
      onAttached={(message) => {
        setNotice(message);
        void refreshAgents();
      }}
      onGone={() => {
        setDirty(false);
        navigate(SKILLS_PATH, {
          replace: true,
          state: { notice: "This skill was deleted." } satisfies SkillPageState,
        });
      }}
      onOpenPicker={() => setAttachOpen(true)}
    />
  );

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
                variant="contained"
                startIcon={<Plus size="1em" />}
                onClick={() => setAttachOpen(true)}
              >
                Attach to agent…
              </Button>
              <Button
                color="error"
                variant="outlined"
                startIcon={<Trash2 size="1em" />}
                onClick={() => ask("delete", deleteQuestion(skill))}
              >
                Delete
              </Button>
              {admin && offersDeleteForEveryone(skill) && (
                <RemoveFromWorkspaceButton skillId={skill.id} onRemoved={removed} onError={setRemoveError} />
              )}
            </Stack>
          }
        />
        <Typography variant="body2" sx={{ color: "text.secondary", mt: 0.5 }}>
          Owned by you · updated <SkillWhen iso={skill.updated_at} />
        </Typography>
      </Box>

      <Stack spacing={1.5}>
        {/* Sharing is its own step, asked about and applied at once: it is not part of Save. */}
        <AccessSelect
          value={shared ? "read_only" : "private"}
          onChange={(level) => void handleAccessChange(level)}
          levels={ACCESS_LEVELS}
          optionLabels={ACCESS_LABELS}
          helpers={sharingOff && !shared ? { private: SHARING_OFF_REASON } : ACCESS_HELPERS}
          // Off, a private skill can't be shared; one already shared can
          // still be made private.
          disabled={accessBusy || (sharingOff && !shared)}
          sx={{ width: { xs: "100%", sm: 420 } }}
        />
        {accessError && <Alert severity="error">{accessError}</Alert>}
        {removeError && <Alert severity="error">{removeError}</Alert>}
        <SharingLoadErrors settingError={settingError} noticesError={noticesError} onRetry={reload} />
        {shared && sharingOff && <SkillCallout icon={Lock}>{SHARED_WHILE_OFF_TEXT}</SkillCallout>}
        {shared && !sharingOff && (
          <SkillCallout icon={Users}>
            {/* The Access helper above says who can see and change it; this is the rest. */}
            <strong>Changes you save reach their agents too</strong>
            {skill.has_scripts ? ", scripts included." : "."}
          </SkillCallout>
        )}
      </Stack>

      <form onSubmit={handleSave}>
        <Stack spacing={2.5}>
          {skill.delivery_warning && (
            <Alert severity="warning">{skill.delivery_warning}</Alert>
          )}
          {saveError && <Alert severity="error">{saveError}</Alert>}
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
              helperText={
                locked
                  ? "Locked while the skill is shared: it's the skill's name on other people's agents. Make it private to change it."
                  : (nameError ?? "Synced with frontmatter name (max 64 chars).")
              }
              required
              fullWidth
              slotProps={{ htmlInput: { readOnly: locked, style: { fontFamily: "monospace" } } }}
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
            error={mainTooBig || nameMismatch}
            helperText={
              nameMismatch ? (
                <>
                  The name in SKILL.md must stay{" "}
                  <Box component="code" sx={MONO_SX}>
                    {skill.slug}
                  </Box>{" "}
                  while the skill is shared.
                </>
              ) : mainTooBig
                ? `SKILL.md is ${formatSkillBytes(mainBytes)}. It can be up to ${formatSkillBytes(limits.maxSkillBytes)}: move some detail into another file.`
                : `Up to ${formatSkillBytes(limits.maxSkillBytes)}.`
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
            limits={limits}
            unchangedFiles={skill.files}
            disabled={saving}
            onChange={(next) => {
              setFileRows(next);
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
        <Typography variant="h6">Attached agents</Typography>
        <Typography variant="subtitle2">Yours</Typography>
        {skill.attached_agents.length === 0 ? (
          <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: "wrap", alignItems: "center" }}>
            <Typography variant="body2" sx={{ color: "text.secondary" }}>
              None of your agents yet.
            </Typography>
            {attachChip}
          </Stack>
        ) : (
          <SkillAgentChips agents={skill.attached_agents} trailing={attachChip} />
        )}
        {/* Counts only: other people's agents are not the owner's to see. */}
        {shared && (
          <Typography variant="body2" sx={{ color: "text.secondary" }}>
            {othersAgents(skill) > 0 ? (
              <>
                Other people&apos;s:{" "}
                <Box component="strong" sx={{ color: "text.primary" }}>
                  {othersText(skill, { other: false })}
                </Box>
              </>
            ) : (
              "No one else has attached it yet."
            )}
          </Typography>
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

      {asked && (
        <ConfirmDialog
          open={askOpen}
          title={asked.question.title}
          description={asked.question.description}
          confirmLabel={asked.question.confirmLabel}
          tone={asked.question.tone}
          onConfirm={handleAnswer}
          onClose={() => setAskOpen(false)}
        />
      )}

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

      {attachOpen && (
        <AttachSkillDialog
          skill={skill}
          onClose={() => setAttachOpen(false)}
          onDone={(result, message) => {
            setAttachOpen(false);
            if (result === "gone") {
              setDirty(false);
              navigate(SKILLS_PATH, {
                replace: true,
                state: { notice: message ?? "This skill was deleted." } satisfies SkillPageState,
              });
              return;
            }
            if (message) setNotice(message);
            void refreshAgents();
          }}
        />
      )}
      <SuccessSnackbar message={notice} onClose={() => setNotice(null)} />

      {reimportOpen && (
        <ImportSkillDialog
          open
          reimportTarget={{
            id: skill.id,
            title: skill.title,
            slug: skill.slug,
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
