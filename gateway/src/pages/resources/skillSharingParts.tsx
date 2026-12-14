import { ArrowLeft, type LucideIcon, Snowflake } from "lucide-react";
import { Alert, Box, Button, Chip, Stack, useMediaQuery } from "@mui/material";
import { useTheme } from "@mui/material/styles";
import type { ReactNode } from "react";
import { Link as RouterLink } from "react-router";
import { agentPath } from "../../data/agentPaths";
import type { SkillAttachedAgent, SkillSummary } from "../../data/api";
import { absoluteTitle } from "../../theme/format";
import { statusEdge, statusTone } from "../../theme/theme";
import { SKILLS_PATH, agentsText, othersAgents, othersText, skillWhen } from "./skillSharing";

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
export function SkillAgentChips({ agents }: { agents: readonly SkillAttachedAgent[] }) {
  return (
    <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: "wrap" }}>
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
    </Stack>
  );
}

/** Shown in place of a skill that was deleted or is no longer shared with the viewer. */
export function SkillUnavailable() {
  return (
    <Stack spacing={2}>
      <Button component={RouterLink} to={SKILLS_PATH} startIcon={<ArrowLeft size="1em" />} sx={{ alignSelf: "flex-start" }}>
        Back to skills
      </Button>
      <Alert severity="info">This skill isn&apos;t available. Its owner may have stopped sharing it.</Alert>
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
