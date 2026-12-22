import "@switch-console/chat-ui/theme.css";
import {
  SkillAgentsPanel,
  type SkillMenuAction,
  SkillPageHeader,
  SkillPageShell,
  SkillSaveBar,
} from "@switch-console/chat-ui/components/skill-page-layout";
import type { SkillPanelAgent } from "@switch-console/chat-ui/model/skill-page";
import { SegmentedControl } from "@switch-console/chat-ui/primitives/segmented-control";
import { ArrowLeft, Lock, RefreshCw, Trash2, Users } from "lucide-react";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useCallback, useEffect, useRef, useState } from "react";
import { Link as RouterLink, useBlocker, useLocation, useNavigate, useParams } from "react-router";
import ConfirmDialog from "../../components/ConfirmDialog";
import { agentPath } from "../../data/agentPaths";
import { useAuth } from "../../data/AuthContext";
import SuccessSnackbar from "../../components/SuccessSnackbar";
import type { SkillDetail } from "@switch-console/switch-client/contracts/skills";
import { skillsClient } from "../../data/clients";
import { MONO_SX } from "../../theme/format";
import {
  parseSkillFrontmatter,
  setFrontmatterKeyInPlace,
  validateSkillDescriptionInput,
  validateSkillNameInput,
} from "@switch-console/chat-ui/model/skill-frontmatter";
import { WEB_PARTICIPANT_MARKS } from "../chats/WebChatHost";
import { WEB_SERVER_ID } from "../chats/webServer";
import AttachSkillDialog from "./AttachSkillDialog";
import ImportSkillDialog from "./ImportSkillDialog";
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
import { useWebSkillRoomsTab } from "./useWebSkillRoomsTab";
import {
  DELETE_FOR_EVERYONE_LABEL,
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
  SkillAccessChip,
  SkillCallout,
  type SkillQuestion,
  SkillUnavailable,
  SharingLoadErrors,
  SkillWhen,
  deleteQuestion,
  makePrivateQuestion,
  removeFromAgentQuestion,
  shareQuestion,
  useRemoveFromWorkspace,
  useSkillSharingState,
} from "./skillSharingParts";
import { useSkillLimits } from "./useSkillLimits";
import { useSkillPanelAgents } from "./useSkillPanelAgents";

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
  const roomsTab = useWebSkillRoomsTab(skill, () => void refreshAgents(skill?.id));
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
  const [removingAgentId, setRemovingAgentId] = useState<string | null>(null);
  const [removeAgentError, setRemoveAgentError] = useState<string | null>(null);
  const [removingConfirm, setRemovingConfirm] = useState<SkillPanelAgent | null>(null);
  const [discardOpen, setDiscardOpen] = useState(false);
  const panelRef = useRef<HTMLElement>(null);
  const currentIdRef = useRef(id);
  currentIdRef.current = id;
  const { agents: panelAgents, detailsError } = useSkillPanelAgents(skill?.attached_agents ?? []);
  const removeFromWorkspace = useRemoveFromWorkspace({
    skillId: id ?? "",
    onRemoved: (message) => {
      setDirty(false);
      navigate(SKILLS_PATH, { replace: true, state: { notice: message } satisfies SkillPageState });
    },
    onError: setRemoveError,
  });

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
    setDiscardOpen(false);
    setRemoveAgentError(null);
    setRemovingAgentId(null);
    setRemovingConfirm(null);
    void fetchDetail();
  }, [fetchDetail]);

  /** Refresh skill detail and attached agents after an attach/detach without clobbering
   * a concurrent save, an unsaved draft, a route change to another skill, or a newer refresh. */
  const refreshAgents = async (targetId: string | undefined = id) => {
    if (!targetId || targetId !== currentIdRef.current) return;
    const seq = ++requestSeqRef.current;
    const saveSeq = saveSeqRef.current;
    try {
      const data = await skillsClient.get(targetId);
      if (seq !== requestSeqRef.current || targetId !== currentIdRef.current || data.id !== currentIdRef.current) {
        return;
      }
      setRefreshError(null);
      if (saveSeq !== saveSeqRef.current || dirtyRef.current) {
        setSkill((prev) =>
          prev
            ? {
                ...prev,
                attached_agents: data.attached_agents,
                attached_agents_count: data.attached_agents_count,
                rooms: data.rooms,
                rooms_count: data.rooms_count,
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
      if (seq !== requestSeqRef.current || targetId !== currentIdRef.current) return;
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
  const saveDisabledReason =
    nameError ??
    (nameMismatch
      ? `The name in SKILL.md must stay ${skill.slug} while the skill is shared.`
      : null) ??
    descriptionError ??
    (!content.trim() ? "SKILL.md cannot be empty." : null) ??
    (mainTooBig ? `SKILL.md exceeds the ${formatSkillBytes(limits.maxSkillBytes)} limit.` : null) ??
    (filesHaveErrors ? "Fix the file errors above before saving." : null);
  const activeFileRows = fileRows.filter((r) => !r.removed);
  const baselineFiles = skill?.files ?? {};
  const hasFileNetChanges =
    activeFileRows.some((r) => !r.path.trim()) ||
    activeFileRows.length !== Object.keys(baselineFiles).length ||
    !filesMapsEqual(webFilesMapFromRows(fileRows), baselineFiles);
  const hasNetChanges =
    skill !== null &&
    (title !== skill.title ||
      slug !== skill.slug ||
      description !== skill.description ||
      content !== skill.content ||
      hasFileNetChanges);
  useEffect(() => {
    setDirty(hasNetChanges);
    if (!hasNetChanges) setSaveError(null);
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

  const resetEdits = () => {
    if (!skill) return;
    setTitle(skill.title);
    setSlug(skill.slug);
    setDescription(skill.description);
    setContent(skill.content);
    setFileRows(webRowsFromFilesMap(skill.files ?? {}));
    setDirty(false);
    setSaveError(null);
    setSaved(false);
  };

  const handleDiscard = () => {
    if (!skill) return;
    setDiscardOpen(true);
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
      setRemoveAgentError(null);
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
    setRemoveAgentError(null);
    // Unlocked again, the short name follows the SKILL.md header as it does for any private skill.
    if (!isShared(updated)) setSlug(parseSkillFrontmatter(content).name ?? updated.slug);
  };

  const handleVisibilityChange = async (next: "private" | "public") => {
    if (!skill || !id) return;
    const share = next === "public";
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

  const handleDetachAgent = async (agent: SkillPanelAgent) => {
    if (!skill) return;
    const targetSkillId = skill.id;
    setRemoveAgentError(null);
    setRemovingAgentId(agent.id);
    try {
      await skillsClient.detachFromAgent(agent.id, targetSkillId);
      await refreshAgents(targetSkillId);
    } catch (err) {
      if (targetSkillId === currentIdRef.current) {
        setRemoveAgentError(formatSkillApiError(err, `Could not remove from ${agent.name}.`));
      }
    } finally {
      if (targetSkillId === currentIdRef.current) {
        setRemovingAgentId(null);
      }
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
        onChanged={() => refreshAgents(skill.id)}
        refreshError={refreshError}
      />
    );
  }

  const shared = isShared(skill);
  const menuActions: SkillMenuAction[] = [
    {
      id: "reimport",
      label: "Re-import…",
      icon: <RefreshCw className="size-4" />,
      onSelect: () => {
        if (dirty) setReimportUnsavedOpen(true);
        else setReimportOpen(true);
      },
    },
    {
      id: "delete",
      label: "Delete skill",
      icon: <Trash2 className="size-4" />,
      destructive: true,
      separatorBefore: true,
      onSelect: () => ask("delete", deleteQuestion(skill)),
    },
    ...(admin && offersDeleteForEveryone(skill)
      ? [
          {
            id: "remove-everyone",
            label: DELETE_FOR_EVERYONE_LABEL,
            icon: <Trash2 className="size-4" />,
            destructive: true,
            disabled: removeFromWorkspace.loading,
            onSelect: () => void removeFromWorkspace.open(),
          },
        ]
      : []),
  ];

  return (
    <>
      <SkillPageShell
        header={
          <SkillPageHeader
            backLabel="Skills"
            onBack={handleBack}
            title={skill.title}
            slug={skill.slug}
            badges={shared ? <SkillAccessChip shared /> : undefined}
            meta={
              <span>
                Owned by you · updated <SkillWhen iso={skill.updated_at} />
                {skill.has_scripts && (
                  <>
                    {" · "}
                    <strong className="font-medium text-foreground">includes scripts</strong>
                  </>
                )}
              </span>
            }
            attachedCount={panelAgents.length}
            attachedRooms={roomsTab?.count}
            onJumpToAgents={() =>
              panelRef.current?.scrollIntoView?.({ behavior: "smooth", block: "start" })
            }
            actions={
              <SegmentedControl
                ariaLabel="Who can use this skill"
                value={shared ? "public" : "private"}
                onChange={(next) => void handleVisibilityChange(next)}
                options={[
                  {
                    value: "private",
                    label: "Private",
                    icon: Lock,
                    disabled: accessBusy,
                  },
                  {
                    value: "public",
                    label: "Shared",
                    icon: Users,
                    disabled: accessBusy || (sharingOff && !shared),
                  },
                ]}
              />
            }
            menuActions={menuActions}
          />
        }
        details={
          <Stack spacing={2.5}>
            {accessError && <Alert severity="error">{accessError}</Alert>}
            {removeError && <Alert severity="error">{removeError}</Alert>}
            {refreshError && <Alert severity="error">{refreshError}</Alert>}
            <SharingLoadErrors settingError={settingError} noticesError={noticesError} onRetry={reload} />
            {shared && sharingOff && <SkillCallout icon={Lock}>{SHARED_WHILE_OFF_TEXT}</SkillCallout>}
            {shared && !sharingOff && (
              <SkillCallout icon={Users}>
                Everyone in the workspace can see this skill and attach it to their agents. Only you
                and your agents can change it. <strong>Changes you save reach their agents too</strong>
                {skill.has_scripts ? ", scripts included." : "."}
              </SkillCallout>
            )}
            {!shared && sharingOff && (
              <Typography variant="caption" sx={{ color: "text.secondary" }}>
                {SHARING_OFF_REASON}
              </Typography>
            )}

            <form onSubmit={handleSave}>
              <Stack spacing={2.5}>
                {skill.delivery_warning && (
                  <Alert severity="warning">{skill.delivery_warning}</Alert>
                )}
                <Stack direction={{ xs: "column", sm: "row" }} spacing={2}>
                  <TextField
                    label="Title (optional)"
                    value={title}
                    disabled={saving}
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
                    disabled={saving}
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
                  label="Description"
                  value={description}
                  disabled={saving}
                  onChange={(e) => handleDescriptionChange(e.target.value)}
                  error={Boolean(descriptionError)}
                  helperText={
                    descriptionError ??
                    "This is the only text an agent reads to decide whether to use this skill, so say when it should be used. Synced with frontmatter description (max 1024 chars)."
                  }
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
                  rows={14}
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
                <SkillSaveBar
                  dirty={dirty}
                  saving={saving}
                  saved={saved}
                  canSave={formValid && dirty}
                  disabledReason={saveDisabledReason}
                  error={saveError}
                  onDiscard={handleDiscard}
                />
              </Stack>
            </form>
          </Stack>
        }
        panel={
          <SkillAgentsPanel
            panelRef={panelRef}
            agents={panelAgents}
            canAttach
            onOpenAttach={() => setAttachOpen(true)}
            onRemoveAgent={setRemovingConfirm}
            renderAgentName={(agent) => (
              <RouterLink
                to={agentPath(agent.id)}
                className="truncate text-[13.5px] text-foreground hover:underline"
              >
                {agent.name}
              </RouterLink>
            )}
            removingAgentId={removingAgentId}
            removeError={removeAgentError}
            detailsError={detailsError}
            emptyText="None of your agents have this skill yet."
            othersFooter={
              shared ? (
                othersAgents(skill) > 0 ? (
                  <>
                    Other people&apos;s agents:{" "}
                    <strong className="font-medium text-foreground">
                      {othersText(skill, { other: false })}
                    </strong>
                  </>
                ) : (
                  "No one else has attached it yet."
                )
              ) : undefined
            }
            serverId={WEB_SERVER_ID}
            vocabulary="device"
            marks={WEB_PARTICIPANT_MARKS}
            roomsTab={roomsTab}
          />
        }
      />

      {removeFromWorkspace.dialog}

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

      {removingConfirm && (
        <ConfirmDialog
          open
          {...removeFromAgentQuestion(skill, removingConfirm.name)}
          onConfirm={async () => {
            const target = removingConfirm;
            setRemovingConfirm(null);
            await handleDetachAgent(target);
          }}
          onClose={() => setRemovingConfirm(null)}
        />
      )}

      <Dialog
        open={discardOpen}
        onClose={() => setDiscardOpen(false)}
        maxWidth="xs"
        fullWidth
      >
        <DialogTitle>Discard unsaved changes?</DialogTitle>
        <DialogContent>
          <Typography variant="body2">
            Your unsaved changes to this skill will be lost.
          </Typography>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setDiscardOpen(false)}>Stay</Button>
          <Button
            color="error"
            variant="contained"
            onClick={() => {
              setDiscardOpen(false);
              resetEdits();
            }}
          >
            Discard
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
            setRemoveAgentError(null);
            void refreshAgents(skill.id);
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
    </>
  );
}
