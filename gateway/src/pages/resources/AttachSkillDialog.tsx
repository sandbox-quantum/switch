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
import { Plus } from "lucide-react";
import { useState } from "react";
import { Link as RouterLink } from "react-router";
import type { SkillSummary } from "@switch-console/switch-client/contracts/skills";
import { skillsClient } from "../../data/clients";
import { formatSkillApiError } from "./skillFiles";
import {
  agentsText,
  attachSuccessNotice,
  canEdit,
  isSkillGone,
  ownerAndUpdated,
  stoppedSharingText,
} from "./skillSharing";
import { managedAgentLabel, useAttachTargets } from "./useAttachTargets";

/** `gone`: the skill stopped being shared (or was deleted) while the dialog was open. */
export type AttachSkillResult = "attached" | "gone";

interface Props {
  skill: Pick<
    SkillSummary,
    "id" | "slug" | "title" | "can_edit" | "owner_name" | "owner_in_workspace" | "updated_at" | "has_scripts"
  >;
  onClose: () => void;
  /** Called in place of `onClose` once something came of it. */
  onDone: (result: AttachSkillResult, notice?: string) => void;
}

/**
 * Attach a skill (own or shared) to several of the viewer's agents at once. An
 * agent that can't take it is listed with the reason rather than left out, so
 * nobody wonders where it went. Mount it to open it.
 */
export default function AttachSkillDialog({ skill, onClose, onDone }: Props) {
  const own = canEdit(skill);
  const targets = useAttachTargets(skill);
  const { agents, loadError } = targets;
  const [chosen, setChosen] = useState<ReadonlySet<string>>(new Set());
  // What each attempt came to: true once attached here, else why it failed.
  const [outcome, setOutcome] = useState<Readonly<Record<string, true | string>>>({});
  const [busy, setBusy] = useState(false);
  // The agents that got the skill before it stopped being shared, once it has.
  const [goneAfter, setGoneAfter] = useState<readonly string[] | null>(null);
  const attachedAny = Object.values(outcome).some((each) => each === true);
  const failedAny = Object.values(outcome).some((each) => each !== true);

  const rows = targets.rows.map((row) => {
    const result = outcome[row.agent.agent_id];
    const block = result === true ? { kind: "attached" as const, text: "attached" } : row.block;
    const warning = block === null ? row.warning : null;
    return { ...row, result, block, warning };
  });

  const allAlreadyAttached =
    rows.length > 0 &&
    !attachedAny &&
    !failedAny &&
    rows.every((row) => !row.isPending && row.block?.kind === "attached");

  const toggle = (agentId: string, on: boolean) => {
    const next = new Set(chosen);
    if (on) next.add(agentId);
    else next.delete(agentId);
    setChosen(next);
  };

  const attach = async () => {
    setBusy(true);
    const next: Record<string, true | string> = { ...outcome };
    const newlyAttachedIds: string[] = [];
    let gone = false;
    for (const agentId of chosen) {
      try {
        await skillsClient.attachToAgent(agentId, skill.id);
        next[agentId] = true;
        newlyAttachedIds.push(agentId);
      } catch (err) {
        if (isSkillGone(err)) {
          gone = true;
          break;
        }
        next[agentId] = formatSkillApiError(err, "Could not attach the skill.");
      }
    }
    if (gone) {
      if (own) {
        onDone("gone", "This skill was deleted.");
        return;
      }
      const got = (agents ?? []).filter((agent) => next[agent.agent_id] === true).map(managedAgentLabel);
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
      const attachedAgents = (agents ?? [])
        .filter((agent) => newlyAttachedIds.includes(agent.agent_id))
        .map((agent) => ({
          label: managedAgentLabel(agent),
          controller_supports_skills: agent.controller_supports_skills,
          controller_kind: agent.controller_kind,
          controller_name: agent.controller_name,
        }));
      onDone("attached", attachedAgents.length > 0 ? attachSuccessNotice(attachedAgents) : undefined);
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
    if (attachedAny) {
      const succeeded = (agents ?? [])
        .filter((agent) => outcome[agent.agent_id] === true)
        .map((agent) => ({
          label: managedAgentLabel(agent),
          controller_supports_skills: agent.controller_supports_skills,
          controller_kind: agent.controller_kind,
          controller_name: agent.controller_name,
        }));
      onDone("attached", succeeded.length > 0 ? attachSuccessNotice(succeeded) : undefined);
    } else {
      onClose();
    }
  };
  const none = agents !== null && agents.length === 0;

  return (
    <Dialog open onClose={close} maxWidth="xs" fullWidth slotProps={{ paper: { sx: { borderRadius: "16px" } } }}>
      <DialogTitle sx={{ fontSize: "1.0625rem", fontWeight: 600, pt: 3, pb: 0.5 }}>
        Attach &quot;{skill.title}&quot;
      </DialogTitle>
      <DialogContent sx={{ pb: 2 }}>
        <Typography variant="body2" sx={{ color: "text.secondary", mb: 2 }}>
          {own ? (
            <>
              Yours
              {skill.has_scripts && (
                <>
                  {" · "}
                  <strong>includes scripts</strong>
                </>
              )}
              . Changes you save reach these agents automatically.
            </>
          ) : (
            <>
              By {ownerAndUpdated(skill)}
              {skill.has_scripts && (
                <>
                  {" · "}
                  <strong>includes scripts</strong>
                </>
              )}
              . Updates reach these agents automatically.
            </>
          )}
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
          <Stack
            spacing={1.5}
            sx={{
              alignItems: "center",
              textAlign: "center",
              border: "1px dashed",
              borderColor: "divider",
              borderRadius: "10px",
              p: 3,
            }}
          >
            <Typography variant="body2" sx={{ color: "text.secondary" }}>
              You don&apos;t have any agents in this workspace yet.
            </Typography>
            <Button
              component={RouterLink}
              to="/agents"
              size="small"
              variant="contained"
              startIcon={<Plus size="0.9em" />}
              onClick={close}
            >
              New agent
            </Button>
          </Stack>
        ) : (
          <Stack spacing={1}>
            {allAlreadyAttached && (
              <Typography variant="body2" sx={{ color: "text.secondary" }}>
                All your agents already have this skill.
              </Typography>
            )}
            <Stack component="ul" aria-label="Your agents" sx={{ m: 0, p: 0 }}>
              {rows.map(({ agent, label, isPending, result, block, warning }) => (
                <Box component="li" key={agent.agent_id} sx={{ listStyle: "none" }}>
                  <FormControlLabel
                    sx={{ mr: 0, alignItems: "flex-start", "& .MuiFormControlLabel-label": { pt: "7px" } }}
                    control={
                      <Checkbox
                        size="small"
                        checked={block?.kind === "attached" || chosen.has(agent.agent_id)}
                        disabled={busy || block !== null || isPending}
                        onChange={(event) => toggle(agent.agent_id, event.target.checked)}
                      />
                    }
                    label={
                      // The reason follows the name, or drops under it whole where the two don't fit.
                      <Box component="span" sx={{ display: "flex", flexWrap: "wrap", alignItems: "baseline", columnGap: 1 }}>
                        <Typography variant="body2" component="span" sx={{ overflowWrap: "anywhere" }}>
                          {label}
                        </Typography>
                        {block && (
                          <Typography variant="caption" component="span" sx={{ color: "text.secondary" }}>
                            {block.text}
                          </Typography>
                        )}
                      </Box>
                    }
                  />
                  {warning && (
                    <Typography variant="caption" sx={{ display: "block", color: "warning.dark", pl: "34px" }}>
                      {warning}
                    </Typography>
                  )}
                  {typeof result === "string" && (
                    <Typography variant="caption" role="alert" sx={{ display: "block", color: "error.main", pl: "34px" }}>
                      {result}
                    </Typography>
                  )}
                </Box>
              ))}
            </Stack>
          </Stack>
        )}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2.5 }}>
        {goneAfter !== null ? (
          <Button variant="contained" onClick={() => onDone("gone")}>
            Done
          </Button>
        ) : none || loadError || allAlreadyAttached ? (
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
