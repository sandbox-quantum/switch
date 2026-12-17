import {
  Alert,
  Box,
  Button,
  Checkbox,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControlLabel,
  Stack,
  Typography,
} from "@mui/material";
import { useEffect, useState } from "react";
import { type SkillSummary, attachAgentSkill, loadAgentSkills } from "../../data/api";
import { type ManagedAgent, fetchManagedAgents } from "../../data/management";
import { formatSkillApiError } from "./skillFiles";
import { agentsText, attachBlock, isSkillGone, ownerAndUpdated, stoppedSharingText } from "./skillSharing";
import { useSkillLimits } from "./useSkillLimits";

/** `gone`: the skill stopped being shared while the dialog was open. */
export type AttachSkillResult = "attached" | "gone";

interface Props {
  skill: Pick<
    SkillSummary,
    "id" | "slug" | "title" | "owner_name" | "owner_in_workspace" | "updated_at" | "has_scripts"
  >;
  onClose: () => void;
  /** Called in place of `onClose` once something came of it. */
  onDone: (result: AttachSkillResult) => void;
}

const agentLabel = (agent: ManagedAgent) => agent.display_name || agent.name;

/**
 * Attach a skill someone shares to several of the viewer's agents at once. An
 * agent that can't take it is listed with the reason rather than left out, so
 * nobody wonders where it went. Mount it to open it.
 */
export default function AttachSkillDialog({ skill, onClose, onDone }: Props) {
  const limits = useSkillLimits();
  const [agents, setAgents] = useState<ManagedAgent[] | null>(null);
  // The Library skills each agent already has; absent while unknown.
  const [attachedTo, setAttachedTo] = useState<Readonly<Record<string, SkillSummary[]>>>({});
  const [loadError, setLoadError] = useState<string | null>(null);
  const [chosen, setChosen] = useState<ReadonlySet<string>>(new Set());
  // What each attempt came to: true once attached here, else why it failed.
  const [outcome, setOutcome] = useState<Readonly<Record<string, true | string>>>({});
  const [busy, setBusy] = useState(false);
  // The agents that got the skill before it stopped being shared, once it has.
  const [goneAfter, setGoneAfter] = useState<readonly string[] | null>(null);
  const attachedAny = Object.values(outcome).some((each) => each === true);
  const failedAny = Object.values(outcome).some((each) => each !== true);

  useEffect(() => {
    let current = true;
    void (async () => {
      try {
        const mine = (await fetchManagedAgents())
          .filter((agent) => agent.can_edit !== false)
          .sort((a, b) => agentLabel(a).localeCompare(agentLabel(b)));
        if (!current) return;
        setAgents(mine);
        await Promise.all(
          mine.map(async (agent) => {
            // An agent whose skills can't be read is still offered: attaching
            // is refused where it can't be done, with the reason.
            const has = await loadAgentSkills(agent.agent_id).catch(() => []);
            if (current) setAttachedTo((prev) => ({ ...prev, [agent.agent_id]: has }));
          }),
        );
      } catch (err) {
        if (current) setLoadError(formatSkillApiError(err, "Could not read your agents."));
      }
    })();
    return () => {
      current = false;
    };
  }, []);

  const toggle = (agentId: string, on: boolean) => {
    const next = new Set(chosen);
    if (on) next.add(agentId);
    else next.delete(agentId);
    setChosen(next);
  };

  const attach = async () => {
    setBusy(true);
    const next: Record<string, true | string> = { ...outcome };
    let gone = false;
    for (const agentId of chosen) {
      try {
        await attachAgentSkill(agentId, skill.id);
        next[agentId] = true;
      } catch (err) {
        if (isSkillGone(err)) {
          gone = true;
          break;
        }
        next[agentId] = formatSkillApiError(err, "Could not attach the skill.");
      }
    }
    if (gone) {
      const got = (agents ?? []).filter((agent) => next[agent.agent_id] === true).map(agentLabel);
      if (got.length === 0) {
        onDone("gone");
        return;
      }
      // Those agents hold a copy now; say which rather than drop them silently.
      setGoneAfter(got);
      setBusy(false);
      return;
    }
    if (Object.values(next).every((each) => each === true)) {
      onDone("attached");
      return;
    }
    // The ones that failed stay listed with why; ticking one again retries it.
    setOutcome(next);
    setChosen(new Set());
    setBusy(false);
  };

  // Once the skill is gone only "Done" closes it, so the page behind always learns.
  const close = () => {
    if (busy || goneAfter !== null) return;
    if (attachedAny) onDone("attached");
    else onClose();
  };
  const none = agents !== null && agents.length === 0;

  return (
    <Dialog open onClose={close} maxWidth="xs" fullWidth slotProps={{ paper: { sx: { borderRadius: "16px" } } }}>
      <DialogTitle sx={{ fontSize: "1.0625rem", fontWeight: 600, pt: 3, pb: 0.5 }}>
        Attach &quot;{skill.title}&quot;
      </DialogTitle>
      <DialogContent sx={{ pb: 2 }}>
        <Typography variant="body2" sx={{ color: "text.secondary", mb: 2 }}>
          By {ownerAndUpdated(skill)}
          {skill.has_scripts ? " · includes scripts" : ""}. Updates reach these agents automatically.
        </Typography>
        {goneAfter !== null ? (
          <Alert severity="info">{stoppedSharingText(goneAfter)}</Alert>
        ) : loadError ? (
          <Alert severity="error">{loadError}</Alert>
        ) : agents === null ? (
          <Box sx={{ display: "flex", justifyContent: "center", py: 2 }}>
            <CircularProgress size={20} aria-label="Loading your agents" />
          </Box>
        ) : none ? (
          <Typography variant="body2" sx={{ color: "text.secondary" }}>
            You have no managed agents yet.
          </Typography>
        ) : (
          <Stack component="ul" aria-label="Your agents" sx={{ m: 0, p: 0 }}>
            {agents.map((agent) => {
              const has = attachedTo[agent.agent_id];
              const result = outcome[agent.agent_id];
              const block =
                result === true
                  ? { kind: "attached" as const, text: "attached" }
                  : attachBlock({
                      skill,
                      controllerSupportsSkills: agent.controller_supports_skills,
                      attached: has ?? [],
                      maxSkillsPerAgent: limits.maxSkillsPerAgent,
                    });
              return (
                <Box component="li" key={agent.agent_id} sx={{ listStyle: "none" }}>
                  <FormControlLabel
                    sx={{ mr: 0, alignItems: "flex-start", "& .MuiFormControlLabel-label": { pt: "7px" } }}
                    control={
                      <Checkbox
                        size="small"
                        checked={block?.kind === "attached" || chosen.has(agent.agent_id)}
                        disabled={busy || block !== null || has === undefined}
                        onChange={(event) => toggle(agent.agent_id, event.target.checked)}
                      />
                    }
                    label={
                      // The reason follows the name, or drops under it whole where the two don't fit.
                      <Box component="span" sx={{ display: "flex", flexWrap: "wrap", alignItems: "baseline", columnGap: 1 }}>
                        <Typography variant="body2" component="span" sx={{ overflowWrap: "anywhere" }}>
                          {agentLabel(agent)}
                        </Typography>
                        {block && (
                          <Typography variant="caption" component="span" sx={{ color: "text.secondary" }}>
                            {block.text}
                          </Typography>
                        )}
                      </Box>
                    }
                  />
                  {typeof result === "string" && (
                    <Typography variant="caption" role="alert" sx={{ display: "block", color: "error.main", pl: "34px" }}>
                      {result}
                    </Typography>
                  )}
                </Box>
              );
            })}
          </Stack>
        )}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2.5 }}>
        {goneAfter !== null ? (
          <Button variant="contained" onClick={() => onDone("gone")}>
            Done
          </Button>
        ) : none || loadError ? (
          <Button onClick={close}>Close</Button>
        ) : (
          <>
            <Button onClick={close} disabled={busy}>
              Cancel
            </Button>
            {failedAny && chosen.size === 0 ? (
              <Button variant="contained" onClick={close}>
                Done
              </Button>
            ) : (
              <Button variant="contained" disabled={chosen.size === 0} loading={busy} onClick={() => void attach()}>
                {chosen.size === 0 ? "Attach" : `Attach to ${agentsText(chosen.size)}`}
              </Button>
            )}
          </>
        )}
      </DialogActions>
    </Dialog>
  );
}
