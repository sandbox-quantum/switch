import { ArrowLeft, type LucideIcon, Snowflake, Trash2 } from "lucide-react";
import { Alert, Box, Button, Chip, Stack, useMediaQuery } from "@mui/material";
import { useTheme } from "@mui/material/styles";
import { type ReactNode, useCallback, useEffect, useState } from "react";
import { Link as RouterLink } from "react-router";
import { agentPath } from "../../data/agentPaths";
import ConfirmDialog from "../../components/ConfirmDialog";
import {
  type SkillAttachedAgent,
  type SkillRemovalNotice,
  type SkillSummary,
  dismissSkillRemovalNotice,
  loadSkillRemovalNotices,
  loadSkillSharingSetting,
  previewSkillRemoval,
  removeSkillFromWorkspace,
} from "../../data/api";
import { absoluteTitle } from "../../theme/format";
import { statusEdge, statusTone } from "../../theme/theme";
import {
  REMOVED_BY_ADMIN,
  DELETE_FOR_EVERYONE_LABEL,
  SKILLS_PATH,
  SKILL_GONE_TEXT,
  agentsText,
  othersAgents,
  othersText,
  removalNoticeText,
  removeQuestionText,
  removedPageText,
  removedText,
  skillWhen,
} from "./skillSharing";

/**
 * The pieces the skill screens share once skills can be shared: the chips,
 * the callouts, the agent chips and the questions asked before a skill's
 * reach changes.
 */

/** Whether the window is a phone's width, where a table's columns and a row of buttons don't fit. */
export function useNarrow(): boolean {
  return useMediaQuery(useTheme().breakpoints.down("sm"));
}

/** "Shared" for a skill everyone in the workspace can attach, "Private" for
 * one only its owner sees. Neutral, as every access chip is: it is a setting,
 * not a status. */
export function SkillAccessChip({ shared }: { shared: boolean }) {
  return (
    <Chip
      label={shared ? "Shared" : "Private"}
      size="small"
      color="default"
      variant={shared ? "filled" : "outlined"}
    />
  );
}

/** Marks a copy kept after its skill stopped being shared. */
export function KeptChip() {
  return (
    <Chip
      icon={<Snowflake size={13} />}
      label="No longer updated"
      size="small"
      color="warning"
      variant="outlined"
    />
  );
}

/** "2 hr ago", or the date once it is over a week old, with the full time on hover. */
export function SkillWhen({ iso }: { iso: string }) {
  return (
    <time dateTime={iso} title={absoluteTitle(iso)}>
      {skillWhen(iso)}
    </time>
  );
}

/** A note under a skill's heading about who can change it and what reaches agents. */
export function SkillCallout({
  icon: Icon,
  tone = "neutral",
  children,
}: {
  icon: LucideIcon;
  tone?: "neutral" | "warning";
  children: ReactNode;
}) {
  return (
    <Stack
      direction="row"
      spacing={1.25}
      role="note"
      sx={{
        alignItems: "flex-start",
        border: "1px solid",
        borderRadius: "6px",
        px: 1.75,
        py: 1.25,
        fontSize: "0.875rem",
        lineHeight: "20px",
        ...(tone === "warning"
          ? { borderColor: statusEdge("warning"), ...statusTone("warning") }
          : {
              borderColor: "var(--sw-border)",
              backgroundColor: "var(--sw-muted)",
              color: "var(--sw-foreground)",
            }),
      }}
    >
      <Box
        component="span"
        aria-hidden
        sx={{
          display: "flex",
          flexShrink: 0,
          pt: "2px",
          color: tone === "warning" ? "var(--mui-palette-warning-main)" : "var(--sw-muted-foreground)",
        }}
      >
        <Icon size={16} />
      </Box>
      <Box sx={{ minWidth: 0 }}>{children}</Box>
    </Stack>
  );
}

/** The viewer's agents that have a skill, as chips that open each agent. */
export function SkillAgentChips({
  agents,
  onDetach,
  trailing,
}: {
  agents: readonly SkillAttachedAgent[];
  /** Offer Detach on each agent: a kept copy's page, where that is all there is to do. */
  onDetach?: (agent: SkillAttachedAgent) => void;
  /** Optional trailing chip (e.g. "+ Attach") rendered at the end of the chip row. */
  trailing?: ReactNode;
}) {
  if (onDetach) {
    return (
      <Stack spacing={1}>
        {agents.map((agent) => (
          <Stack key={agent.id} direction="row" spacing={1} sx={{ alignItems: "center" }}>
            <Chip
              component={RouterLink}
              to={agentPath(agent.id)}
              clickable
              label={agent.display_name || agent.name}
              variant="outlined"
            />
            <Button
              size="small"
              color="error"
              aria-label={`Detach from ${agent.display_name || agent.name}`}
              onClick={() => onDetach(agent)}
            >
              Detach
            </Button>
          </Stack>
        ))}
      </Stack>
    );
  }
  return (
    <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: "wrap", alignItems: "center" }}>
      {agents.map((agent) => (
        <Chip
          key={agent.id}
          component={RouterLink}
          to={agentPath(agent.id)}
          clickable
          label={
            agent.controller_supports_skills === false
              ? `${agent.display_name || agent.name} · not active yet`
              : agent.display_name || agent.name
          }
          color={agent.controller_supports_skills === false ? "warning" : "default"}
          variant="outlined"
        />
      ))}
      {trailing}
    </Stack>
  );
}

/** Shown in place of a skill that was deleted or is no longer shared with the viewer. */
export function SkillUnavailable({ removedAt }: { removedAt?: string } = {}) {
  return (
    <Stack spacing={2}>
      <Button component={RouterLink} to={SKILLS_PATH} startIcon={<ArrowLeft size="1em" />} sx={{ alignSelf: "flex-start" }}>
        Back to skills
      </Button>
      {removedAt ? (
        <Alert severity="info">
          <strong>{REMOVED_BY_ADMIN}</strong>
          <br />
          {removedPageText(removedAt)}
        </Alert>
      ) : (
        <Alert severity="info">{SKILL_GONE_TEXT}</Alert>
      )}
    </Stack>
  );
}

export interface SkillQuestion {
  title: string;
  description: ReactNode;
  confirmLabel: string;
  tone: "destructive" | "plain";
}

type Asked = Pick<
  SkillSummary,
  "title" | "has_scripts" | "attached_agents_count" | "others_agents_count" | "others_people_count"
>;

const lines = (first: ReactNode, second: ReactNode) => (
  <Stack spacing={1.5}>
    <span>{first}</span>
    <span>{second}</span>
  </Stack>
);

/** Asked before a skill is shared: what everyone gets, and that later changes reach them. */
export function shareQuestion(skill: Asked): SkillQuestion {
  return {
    title: `Share "${skill.title}"?`,
    description: lines(
      "Everyone in the workspace will be able to see it and attach it to their agents. Only you can change it.",
      <>
        <strong>Every change you save reaches their agents</strong>
        {skill.has_scripts ? ", including its scripts." : "."}
      </>,
    ),
    confirmLabel: "Share",
    tone: "plain",
  };
}

/**
 * Asked before a skill other people's agents have is made private. Null when
 * nobody else has it: there is nothing to warn about, so it just switches.
 */
export function makePrivateQuestion(skill: Asked): SkillQuestion | null {
  if (othersAgents(skill) === 0) return null;
  return {
    title: `Make "${skill.title}" private?`,
    description: lines(
      <>
        It&apos;s on <strong>{othersText(skill)}</strong>. They keep the version they have now, but it
        stops getting your updates.
      </>,
      "Your own agents aren't affected.",
    ),
    confirmLabel: "Make private",
    tone: "plain",
  };
}

/** Asked before a skill is deleted: which agents lose it, and whose keep a copy. */
export function deleteQuestion(skill: Asked): SkillQuestion {
  const own = skill.attached_agents_count;
  const base = { confirmLabel: "Delete", tone: "destructive" } as const;
  if (othersAgents(skill) === 0) {
    return {
      ...base,
      title: "Delete skill",
      description:
        own > 0
          ? `Delete "${skill.title}" and detach it from ${agentsText(own)}?`
          : `Delete "${skill.title}"? This cannot be undone.`,
    };
  }
  return {
    ...base,
    title: `Delete "${skill.title}"?`,
    description: lines(
      own > 0 ? (
        <>
          It will be removed from your <strong>{agentsText(own)}</strong> and deleted.
        </>
      ) : (
        "It will be deleted."
      ),
      <>
        <strong>{othersText(skill)}</strong>{" "}
        {othersAgents(skill) === 1 ? "keeps the version it has now." : "keep the version they have now."} It
        won&apos;t get updates.
      </>,
    ),
  };
}

/**
 * Asked before a kept copy is detached. Unlike a shared skill it can't be
 * attached again, so this is the one detach that asks first.
 */
export function detachKeptQuestion(skill: Pick<SkillSummary, "title" | "attached_agents_count">): SkillQuestion {
  const first =
    "It's no longer shared, so you won't be able to attach it again. Duplicate it first if you want to keep a copy.";
  return {
    title: `Detach "${skill.title}"?`,
    description:
      skill.attached_agents_count > 1 ? lines(first, "Your other agents that have it keep it.") : first,
    confirmLabel: "Detach",
    tone: "destructive",
  };
}

/** Whether the workspace has sharing off, and the viewer's notices of skills a
 * workspace admin removed. A failed read is said, never taken for "sharing
 * on" or "no notices". `reload` reads both again. */
export function useSkillSharingState(): {
  sharingOff: boolean;
  settingError: string | null;
  notices: SkillRemovalNotice[];
  noticesError: string | null;
  /** Why the last dismiss failed; the notice is shown again. */
  dismissError: string | null;
  dismiss: (notice: SkillRemovalNotice) => void;
  /** Tries the failed dismiss again. */
  retryDismiss: () => void;
  reload: () => void;
} {
  const [sharingOff, setSharingOff] = useState(false);
  const [settingError, setSettingError] = useState<string | null>(null);
  const [notices, setNotices] = useState<SkillRemovalNotice[]>([]);
  const [noticesError, setNoticesError] = useState<string | null>(null);
  const [dismissError, setDismissError] = useState<string | null>(null);
  const [failedDismiss, setFailedDismiss] = useState<SkillRemovalNotice | null>(null);
  const [round, setRound] = useState(0);
  useEffect(() => {
    let current = true;
    const failed = (err: unknown, fallback: string) => (err instanceof Error ? err.message : fallback);
    loadSkillSharingSetting().then(
      (setting) => {
        if (!current) return;
        setSharingOff(setting.members_can_share_skills === false);
        setSettingError(null);
      },
      (err: unknown) => {
        if (current) setSettingError(failed(err, "Could not check whether skill sharing is on."));
      },
    );
    loadSkillRemovalNotices().then(
      (rows) => {
        if (!current) return;
        setNotices(rows);
        setNoticesError(null);
      },
      (err: unknown) => {
        if (current) setNoticesError(failed(err, "Could not load the notices of removed skills."));
      },
    );
    return () => {
      current = false;
    };
  }, [round]);
  const reload = useCallback(() => setRound((n) => n + 1), []);
  const dismiss = useCallback((notice: SkillRemovalNotice) => {
    setDismissError(null);
    setFailedDismiss(null);
    setNotices((rows) => rows.filter((row) => row.id !== notice.id));
    dismissSkillRemovalNotice(notice.id).catch((err: unknown) => {
      // Said, and the notice comes back, rather than quietly reappearing.
      setDismissError(err instanceof Error ? err.message : "Could not dismiss the notice.");
      setFailedDismiss(notice);
      setRound((n) => n + 1);
    });
  }, []);
  const retryDismiss = useCallback(() => {
    if (failedDismiss) dismiss(failedDismiss);
  }, [dismiss, failedDismiss]);
  return { sharingOff, settingError, notices, noticesError, dismissError, dismiss, retryDismiss, reload };
}

/** What the skill screens say when sharing state or notices couldn't be read. */
export function SharingLoadErrors({
  settingError,
  noticesError,
  dismissError = null,
  onRetry,
  onRetryDismiss,
}: {
  settingError: string | null;
  noticesError: string | null;
  dismissError?: string | null;
  onRetry: () => void;
  /** Retry on the dismiss line tries that dismiss again. */
  onRetryDismiss?: () => void;
}) {
  const errors = [
    settingError && { text: `Couldn't check whether skill sharing is on: ${settingError}`, retry: onRetry },
    noticesError && { text: `Couldn't load the notices of removed skills: ${noticesError}`, retry: onRetry },
    dismissError && { text: `Couldn't dismiss the notice: ${dismissError}`, retry: onRetryDismiss ?? onRetry },
  ].filter((error): error is { text: string; retry: () => void } => Boolean(error));
  if (errors.length === 0) return null;
  return (
    <Stack spacing={1}>
      {errors.map(({ text, retry }) => (
        <Alert
          key={text}
          severity="error"
          action={
            <Button color="inherit" size="small" onClick={retry}>
              Retry
            </Button>
          }
        >
          {text}
        </Alert>
      ))}
    </Stack>
  );
}

/** The viewer's notices of skills a workspace admin removed, each with Dismiss. */
export function RemovalNoticeLines({
  notices,
  onDismiss,
}: {
  notices: readonly SkillRemovalNotice[];
  onDismiss: (notice: SkillRemovalNotice) => void;
}) {
  if (notices.length === 0) return null;
  return (
    <Stack spacing={1} component="ul" aria-label="Removed skills" sx={{ m: 0, p: 0 }}>
      {notices.map((notice) => (
        <Alert
          key={notice.id}
          component="li"
          severity="info"
          sx={{ listStyle: "none" }}
          action={
            <Button color="inherit" size="small" onClick={() => onDismiss(notice)}>
              Dismiss
            </Button>
          }
        >
          {removalNoticeText(notice)}
        </Alert>
      ))}
    </Stack>
  );
}

/**
 * "Delete for everyone…" for a workspace admin: reads the counts, asks with
 * them, removes, and says what happened. `onRemoved` gets the sentence to show.
 */
/** Hook backing "Delete for everyone…" from either a button or an overflow menu item. */
export function useRemoveFromWorkspace({
  skillId,
  onRemoved,
  onError,
}: {
  skillId: string;
  onRemoved: (message: string) => void;
  onError: (message: string | null) => void;
}) {
  const [question, setQuestion] = useState<{ title: string; body: string; name: string } | null>(null);
  const [loading, setLoading] = useState(false);
  const open = async () => {
    onError(null);
    setLoading(true);
    try {
      const preview = await previewSkillRemoval(skillId);
      setQuestion({
        ...removeQuestionText(preview.title, preview.agents_count, preview.people_count),
        name: preview.title,
      });
    } catch (err) {
      onError(err instanceof Error ? err.message : "Could not delete the skill.");
    } finally {
      setLoading(false);
    }
  };
  const dialog = question && (
    <ConfirmDialog
      open
      title={question.title}
      description={question.body}
      confirmLabel="Delete for everyone"
      tone="destructive"
      onConfirm={async () => {
        const result = await removeSkillFromWorkspace(skillId);
        onRemoved(removedText(question.name, result));
      }}
      onClose={() => setQuestion(null)}
    />
  );
  return { open, loading, dialog };
}

export function RemoveFromWorkspaceButton({
  skillId,
  fullWidth = false,
  onRemoved,
  onError,
}: {
  skillId: string;
  fullWidth?: boolean;
  onRemoved: (message: string) => void;
  /** Why the counts couldn't be read (null to clear): said in the page's own
   * alert area, since the button sits in a row of header actions. */
  onError: (message: string | null) => void;
}) {
  const { open, loading, dialog } = useRemoveFromWorkspace({ skillId, onRemoved, onError });
  return (
    <>
      <Button
        color="error"
        variant="outlined"
        startIcon={<Trash2 size="1em" />}
        loading={loading}
        fullWidth={fullWidth}
        onClick={() => void open()}
      >
        {DELETE_FOR_EVERYONE_LABEL}
      </Button>
      {dialog}
    </>
  );
}
