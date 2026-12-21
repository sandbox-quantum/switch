import {
  SkillAgentsPanel,
  type SkillMenuAction,
  SkillPageHeader,
  SkillPageShell,
} from "@switch-console/chat-ui/components/skill-page-layout";
import type { SkillPanelAgent } from "@switch-console/chat-ui/model/skill-page";
import { Button as ChatButton } from "@switch-console/chat-ui/primitives/button";
import { Copy, Lock, Snowflake, Trash2 } from "lucide-react";
import { Alert, Stack, TextField, Typography } from "@mui/material";
import { useMemo, useRef, useState } from "react";
import { Link as RouterLink, useNavigate } from "react-router";
import ConfirmDialog from "../../components/ConfirmDialog";
import { agentPath } from "../../data/agentPaths";
import SuccessSnackbar from "../../components/SuccessSnackbar";
import type { SkillDetail } from "@switch-console/switch-client/contracts/skills";
import { skillsClient } from "../../data/clients";
import { MONO_SX } from "../../theme/format";
import { WEB_PARTICIPANT_MARKS } from "../chats/WebChatHost";
import { WEB_SERVER_ID } from "../chats/webServer";
import AttachSkillDialog from "./AttachSkillDialog";
import { ReadOnlyBanner } from "./detailParts";
import SkillFilesEditor, { webRowsFromFilesMap } from "./SkillFilesEditor";
import { formatSkillApiError } from "./skillFiles";
import {
  DELETE_FOR_EVERYONE_LABEL,
  HIDDEN_PAGE_TEXT,
  SKILLS_PATH,
  type SkillPageState,
  duplicatedText,
  isShared,
  isSkillGone,
  keptPageText,
  keptVersionText,
  readerDeliveryWarning,
  skillOwnerName,
  skillPath,
} from "./skillSharing";
import {
  detachKeptQuestion,
  removeFromAgentQuestion,
  SkillAccessChip,
  SkillCallout,
  SkillWhen,
  useRemoveFromWorkspace,
} from "./skillSharingParts";
import { useSkillLimits } from "./useSkillLimits";
import { useSkillPanelAgents } from "./useSkillPanelAgents";
import { useWebSkillRoomsTab } from "./useWebSkillRoomsTab";

interface Props {
  skill: SkillDetail;
  /** The agent a kept copy was opened from, to lead back to. */
  fromAgent?: SkillPageState["fromAgent"];
  /** The viewer administers the workspace: Delete for everyone on a shared skill. */
  admin?: boolean;
  /** The skill turned out to be deleted or no longer shared. */
  onGone: () => void;
  /** The viewer's agents that have it changed. */
  onChanged: () => void | Promise<void>;
  /** Why reading the skill again after such a change failed. */
  refreshError?: string | null;
}

const READ_ONLY = { htmlInput: { readOnly: true } };
const noChange = () => {};

/**
 * A skill the viewer can read but not change: one somebody shares with the
 * workspace, or the copy their agents kept when it stopped being shared. They
 * can attach the first to their agents, and duplicate either into their own
 * Library.
 */
export default function SkillReadOnlyView({
  skill,
  fromAgent,
  admin = false,
  onGone,
  onChanged,
  refreshError = null,
}: Props) {
  const navigate = useNavigate();
  const limits = useSkillLimits();
  const panelRef = useRef<HTMLElement>(null);
  const [attachOpen, setAttachOpen] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [duplicating, setDuplicating] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The agent whose kept copy the viewer is being asked about detaching.
  const [detaching, setDetaching] = useState<SkillPanelAgent | null>(null);
  const [removingAgentId, setRemovingAgentId] = useState<string | null>(null);
  const [removeAgentError, setRemoveAgentError] = useState<string | null>(null);
  const roomsTab = useWebSkillRoomsTab(skill, () => void onChanged());
  const kept = skill.kept ?? null;
  // Seen only because the viewer is an admin and sharing is off: Remove is all.
  const hidden = skill.hidden_by_sharing_off === true;
  const owner = skillOwnerName(kept ?? skill);
  const { agents: panelAgents, detailsError } = useSkillPanelAgents(skill.attached_agents);
  const files = useMemo(() => webRowsFromFilesMap(skill.files ?? {}), [skill.files]);
  const back = kept && fromAgent ? fromAgent : null;

  const removeFromWorkspace = useRemoveFromWorkspace({
    skillId: skill.id,
    onRemoved: (message) => {
      const state: SkillPageState = { notice: message };
      navigate(SKILLS_PATH, { replace: true, state });
    },
    onError: setError,
  });

  const duplicate = async () => {
    setDuplicating(true);
    setError(null);
    try {
      const copy = await skillsClient.duplicate(skill.id);
      const state: SkillPageState = { notice: duplicatedText(copy, skill) };
      navigate(skillPath(copy.id), { state });
    } catch (err) {
      if (isSkillGone(err)) onGone();
      else setError(formatSkillApiError(err, "Could not duplicate the skill."));
      setDuplicating(false);
    }
  };

  const handleDetachAgent = async (agent: SkillPanelAgent) => {
    setRemoveAgentError(null);
    setRemovingAgentId(agent.id);
    try {
      await skillsClient.detachFromAgent(agent.id, skill.id);
      await onChanged();
    } catch (err) {
      setRemoveAgentError(formatSkillApiError(err, `Could not remove from ${agent.name}.`));
    } finally {
      setRemovingAgentId(null);
    }
  };

  const menuActions: SkillMenuAction[] =
    admin && !kept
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
      : [];

  return (
    <>
      <SkillPageShell
        header={
          <SkillPageHeader
            backLabel={back ? `Back to ${back.name}` : "Skills"}
            onBack={() => navigate(back ? back.path : SKILLS_PATH)}
            title={skill.title}
            slug={skill.slug}
            badges={!kept ? <SkillAccessChip shared={isShared(skill)} /> : undefined}
            meta={
              kept ? (
                <span>{keptVersionText(kept, skill.updated_at)}</span>
              ) : (
                <span>
                  By {owner} · updated <SkillWhen iso={skill.updated_at} />
                  {skill.has_scripts && (
                    <>
                      {" · "}
                      <strong className="font-medium text-foreground">includes scripts</strong>
                    </>
                  )}
                </span>
              )
            }
            attachedCount={panelAgents.length}
            attachedRooms={roomsTab?.count}
            onJumpToAgents={() =>
              panelRef.current?.scrollIntoView?.({ behavior: "smooth", block: "start" })
            }
            actions={
              !hidden ? (
                <ChatButton
                  type="button"
                  variant={kept ? "default" : "outline"}
                  size="sm"
                  disabled={duplicating}
                  onClick={() => void duplicate()}
                >
                  <Copy className="size-3.5" />
                  {duplicating ? "Duplicating…" : "Duplicate to my Library"}
                </ChatButton>
              ) : undefined
            }
            menuActions={menuActions}
          />
        }
        details={
          <Stack spacing={2.5}>
            {hidden ? (
              <SkillCallout icon={Lock}>{HIDDEN_PAGE_TEXT}</SkillCallout>
            ) : kept ? (
              <SkillCallout icon={Snowflake} tone="warning">
                <strong>No longer updated.</strong> {keptPageText(kept)}
              </SkillCallout>
            ) : (
              <ReadOnlyBanner
                whose={`Only ${owner} can change this skill. Your agents get the updates automatically. To make your own version, duplicate it.`}
              />
            )}
            {error && <Alert severity="error">{error}</Alert>}
            {refreshError && <Alert severity="error">{refreshError}</Alert>}
            {/* The viewer can't fix it, but it is why their agent may not load the skill. */}
            {skill.delivery_warning && <Alert severity="warning">{readerDeliveryWarning(skill)}</Alert>}
            <Stack direction={{ xs: "column", sm: "row" }} spacing={2}>
              <TextField label="Title" value={skill.title} fullWidth slotProps={READ_ONLY} />
              <TextField
                label="Short name"
                value={skill.slug}
                fullWidth
                slotProps={{ htmlInput: { readOnly: true, style: { fontFamily: "monospace" } } }}
              />
            </Stack>
            <TextField
              label="When should an agent use this skill?"
              value={skill.description}
              fullWidth
              slotProps={READ_ONLY}
            />
            <TextField
              label="SKILL.md"
              value={skill.content}
              multiline
              rows={14}
              fullWidth
              slotProps={READ_ONLY}
              sx={{ "& textarea": MONO_SX }}
            />
            {files.length > 0 && (
              <SkillFilesEditor
                rows={files}
                mainContent={skill.content}
                limits={limits}
                unchangedFiles={skill.files}
                readOnly
                note={
                  skill.has_scripts && (
                    <Typography variant="body2" sx={{ color: "text.secondary" }}>
                      Includes scripts that run on agents it&apos;s attached to.
                    </Typography>
                  )
                }
                onChange={noChange}
              />
            )}
          </Stack>
        }
        panel={
          <SkillAgentsPanel
            panelRef={panelRef}
            heading={kept ? "Your agents with this version" : "Agents with this skill"}
            agents={panelAgents}
            canAttach={!kept && !hidden}
            onOpenAttach={() => setAttachOpen(true)}
            onRemoveAgent={setDetaching}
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
            emptyText={
              kept || hidden
                ? "None of your agents have this skill."
                : `None of your agents have this skill yet. Attach it and they get ${owner}'s updates automatically.`
            }
            serverId={WEB_SERVER_ID}
            vocabulary="device"
            marks={WEB_PARTICIPANT_MARKS}
            roomsTab={roomsTab}
          />
        }
      />

      {removeFromWorkspace.dialog}

      {detaching && (
        <ConfirmDialog
          open
          {...(kept
            ? detachKeptQuestion({ ...skill, attached_agents_count: skill.attached_agents.length })
            : removeFromAgentQuestion(skill, detaching.name))}
          onConfirm={async () => {
            const target = detaching;
            if (kept) {
              await skillsClient.detachFromAgent(target.id, skill.id);
              setDetaching(null);
              // Off its last agent the copy is gone, and so is this page.
              if (skill.attached_agents.length <= 1) navigate(SKILLS_PATH, { replace: true });
              else onChanged();
            } else {
              setDetaching(null);
              await handleDetachAgent(target);
            }
          }}
          onClose={() => setDetaching(null)}
        />
      )}
      {attachOpen && (
        <AttachSkillDialog
          skill={skill}
          onClose={() => setAttachOpen(false)}
          onDone={(result, message) => {
            setAttachOpen(false);
            if (result === "gone") {
              onGone();
              return;
            }
            setRemoveAgentError(null);
            if (message) setNotice(message);
            void onChanged();
          }}
        />
      )}
      <SuccessSnackbar message={notice} onClose={() => setNotice(null)} />
    </>
  );
}
