import { Copy, Plus, Snowflake } from "lucide-react";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  FormControl,
  Link as MuiLink,
  ListSubheader,
  MenuItem,
  Select,
  Stack,
  Typography,
} from "@mui/material";
import { useCallback, useEffect, useRef, useState } from "react";
import { Link as RouterLink, useLocation, useNavigate } from "react-router";
import ConfirmDialog from "../../components/ConfirmDialog";
import type { SkillSummary } from "@switch-console/switch-client/contracts/skills";
import { skillDeliveryLine, skillDeliveryNote } from "@switch-console/chat-ui/model/skill-delivery";
import { skillsClient } from "../../data/clients";
import { MONO_SX } from "../../theme/format";
import { statusEdge, statusTone } from "../../theme/theme";
import { formatSkillApiError } from "../resources/skillFiles";
import {
  REMOVED_BY_ADMIN,
  SHARING_OFF_LINE,
  SKILLS_PATH,
  SKILL_GONE_TEXT,
  type SkillPageState,
  canEdit,
  outdatedControllerNotice,
  duplicatedText,
  isSkillGone,
  keptRowText,
  removedOn,
  ownerAndUpdated,
  skillOwnerName,
  skillPath,
} from "../resources/skillSharing";
import {
  KeptChip,
  SkillAccessChip,
  SharingLoadErrors,
  detachKeptQuestion,
  useSkillSharingState,
} from "../resources/skillSharingParts";

interface ManagedAgentSkillsInfo {
  controller_id?: string | null;
  controller_name?: string | null;
  controller_kind?: string | null;
  controller_state?: string | null;
  controller_supports_skills?: boolean;
  /** What the agent's device says of its skills as a whole; absent from older servers. */
  skills_note?: string | null;
}

interface Props {
  agentId: string;
  /** What the agent is called, for the way back from a kept copy's page. */
  agentName?: string;
  managedAgent?: ManagedAgentSkillsInfo | null;
}

/** A skill in the picker: one of the same short name can't be attached twice. */
function SkillOption(skill: SkillSummary, taken: ReadonlySet<string>) {
  const clash = taken.has(skill.slug);
  return (
    <MenuItem key={skill.id} value={skill.id} disabled={clash}>
      {skill.title} ({skill.slug})
      {canEdit(skill)
        ? ""
        : ` · ${skillOwnerName(skill)}${skill.has_scripts ? " · includes scripts" : ""}`}
      {clash ? " · same name as an attached skill" : ""}
    </MenuItem>
  );
}

/**
 * An agent's Skills section: the Library skills attached to it, and a picker
 * to attach another, from the owner's own skills or the ones other people
 * share with the workspace. A copy the agent kept when a skill stopped being
 * shared is listed too, marked as no longer updated. System skills are left out.
 */
export default function AgentSkillsSection({ agentId, agentName, managedAgent }: Props) {
  const navigate = useNavigate();
  const location = useLocation();
  const [attached, setAttached] = useState<SkillSummary[] | null>(null);
  const [library, setLibrary] = useState<SkillSummary[]>([]);
  const [selectedId, setSelectedId] = useState("");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The kept copy being detached, asked about first: it can't be attached again.
  const [detachKept, setDetachKept] = useState<SkillSummary | null>(null);
  const [detachOpen, setDetachOpen] = useState(false);
  const [duplicatingId, setDuplicatingId] = useState<string | null>(null);

  const { sharingOff, settingError, notices, noticesError, dismissError, dismiss, retryDismiss, reload } =
    useSkillSharingState();
  const requestSeqRef = useRef(0);
  const listedOnce = useRef(false);

  /** Reload both lists. `notice` is what the reload leaves on screen: why it was needed. */
  const refresh = useCallback(async (notice: string | null = null) => {
    // The sharing switch and the notices are read again with the lists (the
    // first time, the hook has just read them).
    if (listedOnce.current) reload();
    listedOnce.current = true;
    const seq = ++requestSeqRef.current;
    setLoading(true);
    setError(notice);
    try {
      const [agentSkills, usable] = await Promise.all([skillsClient.agentSkills(agentId), skillsClient.list("all", false)]);
      if (seq !== requestSeqRef.current) return;
      setAttached(agentSkills);
      setLibrary(usable);
    } catch (err) {
      if (seq !== requestSeqRef.current) return;
      setError(err instanceof Error ? err.message : "Could not load skills.");
    } finally {
      if (seq === requestSeqRef.current) {
        setLoading(false);
      }
    }
  }, [agentId, reload]);

  useEffect(() => {
    setSelectedId("");
    setAttached(null);
    void refresh();
  }, [refresh]);

  const handleAttach = async () => {
    if (!selectedId) return;
    setBusy(true);
    setError(null);
    try {
      await skillsClient.attachToAgent(agentId, selectedId);
      setSelectedId("");
      await refresh();
    } catch (err) {
      if (isSkillGone(err)) {
        // Made private or deleted since the picker loaded: it shouldn't be offered any more.
        setSelectedId("");
        await refresh(SKILL_GONE_TEXT);
      } else {
        setError(formatSkillApiError(err, "Could not attach skill."));
      }
    } finally {
      setBusy(false);
    }
  };

  const handleDetach = async (skillId: string) => {
    setBusy(true);
    setError(null);
    try {
      await skillsClient.detachFromAgent(agentId, skillId);
      await refresh();
    } catch (err) {
      setError(formatSkillApiError(err, "Could not detach skill."));
    } finally {
      setBusy(false);
    }
  };

  /** Copy a kept skill into the owner's Library and open the copy. */
  const handleDuplicate = async (skill: SkillSummary) => {
    setDuplicatingId(skill.id);
    setError(null);
    try {
      const copy = await skillsClient.duplicate(skill.id);
      const state: SkillPageState = { notice: duplicatedText(copy, skill) };
      navigate(skillPath(copy.id), { state });
    } catch (err) {
      setError(formatSkillApiError(err, "Could not duplicate the skill."));
      setDuplicatingId(null);
    }
  };

  // Until a load has succeeded there is nothing to say about the agent's skills:
  // "none attached" would be a guess.
  const loaded = attached !== null;
  const attachedList = attached ?? [];
  // Skills a workspace admin removed from this agent: shown where they were.
  const removedHere = notices.filter((notice) => notice.agents.some((agent) => agent.id === agentId));
  const attachedIds = new Set(attachedList.map((s) => s.id));
  const attachedNames = new Set(attachedList.map((s) => s.slug));
  const available = library.filter((s) => !attachedIds.has(s.id));
  const mine = available.filter(canEdit);
  const theirs = available.filter((s) => !canEdit(s));
  // A kept copy is in no list, so its page leads back here.
  const fromHere: SkillPageState = {
    fromAgent: { name: agentName || "the agent", path: location.pathname + location.search },
  };
  const detachQuestion = detachKept ? detachKeptQuestion(detachKept) : null;
  const deliveryNote = skillDeliveryNote(managedAgent?.skills_note, "device");

  return (
    <Stack spacing={2} id="skills">
      <Typography variant="body2" sx={{ color: "text.secondary" }}>
        Skills attached here are installed only for Switch sessions. Changes reach the agent from
        its next message.
      </Typography>

      <SharingLoadErrors
        settingError={settingError}
        noticesError={noticesError}
        dismissError={dismissError}
        onRetry={reload}
        onRetryDismiss={retryDismiss}
      />
      {sharingOff && <Alert severity="info">{SHARING_OFF_LINE}</Alert>}

      {error && (
        <Alert
          severity="error"
          action={
            !loaded && !loading ? (
              <Button color="inherit" size="small" onClick={() => void refresh()}>
                Retry
              </Button>
            ) : undefined
          }
        >
          {error}
        </Alert>
      )}

      {!loading &&
      managedAgent?.controller_id &&
      managedAgent.controller_supports_skills === false ? (
        <Alert severity="warning">
          {outdatedControllerNotice(managedAgent, attachedList.length > 0)}
        </Alert>
      ) : (
        !loading &&
        attachedList.length > 0 &&
        managedAgent?.controller_state === "offline" && (
          <Alert severity="info">
            Waiting for {managedAgent.controller_name || "this agent's device"} to come online.
            Attached skills, and any updates to them, will reach the agent from its next message
            once it reconnects.
          </Alert>
        )
      )}
      {!loading && deliveryNote && <Alert severity="warning">{deliveryNote}</Alert>}

      {loading ? (
        <Box sx={{ py: 2 }}>
          <CircularProgress size={20} />
        </Box>
      ) : !loaded ? null : (
        <>
          {available.length > 0 ? (
            <Stack
              direction={{ xs: "column", sm: "row" }}
              spacing={1.5}
              sx={{ alignItems: { xs: "stretch", sm: "flex-end" } }}
            >
              <FormControl size="small" sx={{ minWidth: { xs: 0, sm: 260 }, flexGrow: 1 }}>
                <Select
                  displayEmpty
                  value={selectedId}
                  onChange={(e) => setSelectedId(e.target.value)}
                  inputProps={{ "aria-label": "Skill to attach" }}
                  renderValue={(value) => {
                    const chosen = available.find((skill) => skill.id === value);
                    return chosen ? (
                      `${chosen.title} (${chosen.slug})`
                    ) : (
                      <Box component="span" sx={{ color: "text.secondary" }}>
                        Choose a skill…
                      </Box>
                    );
                  }}
                >
                  {mine.length > 0 && <ListSubheader>Your skills</ListSubheader>}
                  {mine.map((skill) => SkillOption(skill, attachedNames))}
                  {theirs.length > 0 && <ListSubheader>Shared in the workspace</ListSubheader>}
                  {theirs.map((skill) => SkillOption(skill, attachedNames))}
                </Select>
              </FormControl>
              <Button
                variant="contained"
                size="small"
                startIcon={<Plus size="1em" />}
                disabled={!selectedId || busy}
                onClick={handleAttach}
                sx={{ height: 40, flexShrink: 0 }}
              >
                Attach skill
              </Button>
            </Stack>
          ) : (
            <Typography variant="body2" sx={{ color: "text.secondary" }}>
              {library.length === 0
                ? // A copy kept on the agent isn't in the picker: don't say there's nothing.
                  attachedList.length > 0
                  ? "No other skills to attach right now. "
                  : "No skills to attach yet. "
                : "Every skill you can use is already attached to this agent. "}
              <MuiLink component={RouterLink} to={SKILLS_PATH} underline="hover">
                Open Resources → Skills
              </MuiLink>
            </Typography>
          )}

          {attachedList.length === 0 && removedHere.length === 0 ? (
            <Typography variant="body2" sx={{ color: "text.secondary" }}>
              No skills attached.
            </Typography>
          ) : (
            <Stack
              divider={<Box sx={{ borderBottom: 1, borderColor: "divider" }} />}
              sx={{ border: 1, borderColor: "divider", borderRadius: 1, overflow: "hidden" }}
            >
              {removedHere.map((notice) => (
                <Stack
                  key={notice.id}
                  data-agent-skill="removed"
                  direction="row"
                  spacing={2}
                  sx={{ alignItems: "center", justifyContent: "space-between", px: 2, py: 1.25 }}
                >
                  <Typography variant="body2" sx={{ minWidth: 0 }}>
                    <Box component="span" sx={{ fontWeight: 500 }}>
                      {notice.skill_title}
                    </Box>
                    <Box component="span" sx={{ color: "text.secondary" }}>
                      {" · "}
                      {REMOVED_BY_ADMIN}
                      {removedOn(notice.removed_at) ? ` · ${removedOn(notice.removed_at)}` : ""}
                    </Box>
                  </Typography>
                  <Button size="small" onClick={() => dismiss(notice)}>
                    Dismiss
                  </Button>
                </Stack>
              ))}
              {attachedList.map((skill) => {
                const kept = skill.kept ?? null;
                const own = canEdit(skill);
                const delivery = skillDeliveryLine(skill, "device");
                return (
                  <Stack
                    key={skill.id}
                    data-agent-skill={kept ? "kept" : own ? "own" : "shared"}
                    // Narrow, the actions go under the text, which keeps the row's width.
                    direction={{ xs: "column", sm: "row" }}
                    spacing={{ xs: 1.25, sm: 2 }}
                    sx={{
                      alignItems: { xs: "stretch", sm: "center" },
                      justifyContent: "space-between",
                      px: 2,
                      py: 1.25,
                      ...(kept
                        ? { ...statusTone("warning"), boxShadow: `inset 0 0 0 1px ${statusEdge("warning")}` }
                        : { "&:hover": { bgcolor: "action.hover" } }),
                    }}
                  >
                    <MuiLink
                      component={RouterLink}
                      to={skillPath(skill.id)}
                      state={kept ? fromHere : undefined}
                      underline="none"
                      color="inherit"
                      sx={{ minWidth: 0, flexGrow: 1 }}
                    >
                      <Stack direction="row" spacing={1} useFlexGap sx={{ alignItems: "center", flexWrap: "wrap" }}>
                        {kept && (
                          <Box
                            component="span"
                            aria-hidden
                            sx={{ display: "flex", color: "var(--mui-palette-warning-main)" }}
                          >
                            <Snowflake size={14} />
                          </Box>
                        )}
                        <Typography variant="body2" sx={{ fontWeight: 500 }}>
                          {skill.title}
                        </Typography>
                        <Typography variant="caption" sx={{ ...MONO_SX, color: kept ? "inherit" : "text.secondary" }}>
                          {skill.slug}
                        </Typography>
                        {kept ? <KeptChip /> : !own && <SkillAccessChip shared />}
                      </Stack>
                      <Typography
                        variant="caption"
                        sx={{ color: kept ? "inherit" : "text.secondary", display: "block", mt: 0.25 }}
                      >
                        {kept
                          ? keptRowText(kept, skill.updated_at)
                          : own
                            ? "Yours"
                            : `By ${ownerAndUpdated(skill)}${skill.has_scripts ? " · includes scripts" : ""}`}
                      </Typography>
                      {skill.description && (
                        <Typography
                          variant="caption"
                          sx={{ color: kept ? "inherit" : "text.secondary", display: "block" }}
                        >
                          {skill.description}
                        </Typography>
                      )}
                      {delivery && (
                        <Typography
                          variant="caption"
                          data-skill-delivery={skill.status}
                          // A warning's tint, so a skill that didn't load stands out.
                          sx={{
                            color: kept ? "inherit" : "warning.dark",
                            '[data-mui-color-scheme="dark"] &': kept ? {} : { color: "warning.light" },
                            display: "block",
                            mt: 0.25,
                          }}
                        >
                          {delivery}
                        </Typography>
                      )}
                    </MuiLink>
                    <Stack
                      direction={kept ? { xs: "column", sm: "row" } : "row"}
                      spacing={1}
                      sx={{
                        flexShrink: 0,
                        alignItems: kept ? { xs: "stretch", sm: "center" } : "center",
                        justifyContent: "flex-end",
                      }}
                    >
                      {kept && (
                        <Button
                          size="small"
                          variant="outlined"
                          color="inherit"
                          startIcon={<Copy size="1em" />}
                          disabled={duplicatingId !== null}
                          onClick={() => void handleDuplicate(skill)}
                          // Narrow, the label takes two lines: the button grows to hold them.
                          sx={{ height: { xs: "auto", sm: 32 }, minHeight: 32, py: { xs: 0.75, sm: 0 } }}
                        >
                          {duplicatingId === skill.id ? "Duplicating…" : "Duplicate to my Library"}
                        </Button>
                      )}
                      <Button
                        size="small"
                        color="inherit"
                        aria-label={`Detach ${skill.title}`}
                        disabled={busy}
                        onClick={() => {
                          if (kept) {
                            setDetachKept(skill);
                            setDetachOpen(true);
                          } else {
                            void handleDetach(skill.id);
                          }
                        }}
                      >
                        Detach
                      </Button>
                    </Stack>
                  </Stack>
                );
              })}
            </Stack>
          )}
        </>
      )}

      {detachKept && detachQuestion && (
        <ConfirmDialog
          open={detachOpen}
          title={detachQuestion.title}
          description={detachQuestion.description}
          confirmLabel={detachQuestion.confirmLabel}
          tone={detachQuestion.tone}
          onConfirm={async () => {
            try {
              await skillsClient.detachFromAgent(agentId, detachKept.id);
            } catch (err) {
              throw new Error(formatSkillApiError(err, "Could not detach skill."));
            }
            void refresh();
          }}
          onClose={() => setDetachOpen(false)}
        />
      )}
    </Stack>
  );
}
