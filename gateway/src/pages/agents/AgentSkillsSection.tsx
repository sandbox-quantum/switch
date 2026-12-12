import { Plus, X } from "lucide-react";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  FormControl,
  IconButton,
  InputLabel,
  Link as MuiLink,
  MenuItem,
  Select,
  Stack,
  Typography,
} from "@mui/material";
import { useCallback, useEffect, useRef, useState } from "react";
import { Link as RouterLink } from "react-router";
import { useAuth } from "../../data/AuthContext";
import {
  type SkillSummary,
  attachAgentSkill,
  detachAgentSkill,
  loadAgentSkills,
  loadSkills,
} from "../../data/api";
import { MONO_SX } from "../../theme/format";
import { serverSupportsSkillsRev18 } from "../resources/skillFiles";
import { formatAgentSkillUsage } from "../resources/skillUsageFormat";

interface ManagedAgentSkillsInfo {
  controller_id?: string | null;
  controller_name?: string | null;
  controller_kind?: string | null;
  controller_state?: string | null;
  controller_supports_skills?: boolean;
}

interface Props {
  agentId: string;
  agentName?: string;
  managedAgent?: ManagedAgentSkillsInfo | null;
}

function outdatedControllerNotice(
  managedAgent: ManagedAgentSkillsInfo,
  hasAttached: boolean,
): string {
  const lead = hasAttached
    ? "Attached skills aren't reaching this agent yet"
    : "Skills attached here won't reach this agent yet";
  const machine = managedAgent.controller_name ? ` on ${managedAgent.controller_name}` : "";
  if (managedAgent.controller_kind === "console") {
    return `${lead}: Switch Console${machine} is too old to deliver them. Update Switch Console there, and they'll load from the agent's next message.`;
  }
  if (managedAgent.controller_kind === "ec2") {
    return `${lead}: your Switch Cloud device is still on an older version. It updates by itself, and skills will load from the agent's next message once it has. There's nothing you need to do.`;
  }
  return `${lead}: the agent controller${machine} is too old to deliver them. Update it, and they'll load from the agent's next message.`;
}

/**
 * Agent detail → Skills section (MVP, owner-only): lists Library skills
 * attached to this agent and lets the owner attach or detach their own skills.
 * System skills are intentionally omitted.
 */
export default function AgentSkillsSection({ agentId, agentName, managedAgent }: Props) {
  const { session } = useAuth();
  const canShowUsage = serverSupportsSkillsRev18(session);
  const [attached, setAttached] = useState<SkillSummary[] | null>(null);
  const [library, setLibrary] = useState<SkillSummary[]>([]);
  const [selectedId, setSelectedId] = useState("");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const requestSeqRef = useRef(0);

  const refresh = useCallback(async () => {
    const seq = ++requestSeqRef.current;
    setLoading(true);
    setError(null);
    try {
      const [agentSkills, mySkills] = await Promise.all([
        loadAgentSkills(agentId),
        loadSkills(),
      ]);
      if (seq !== requestSeqRef.current) return;
      setAttached(agentSkills);
      setLibrary(mySkills);
    } catch (err) {
      if (seq !== requestSeqRef.current) return;
      setError(err instanceof Error ? err.message : "Could not load skills.");
    } finally {
      if (seq === requestSeqRef.current) {
        setLoading(false);
      }
    }
  }, [agentId]);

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
      await attachAgentSkill(agentId, selectedId);
      setSelectedId("");
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not attach skill.");
    } finally {
      setBusy(false);
    }
  };

  const handleDetach = async (skillId: string) => {
    setBusy(true);
    setError(null);
    try {
      await detachAgentSkill(agentId, skillId);
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not detach skill.");
    } finally {
      setBusy(false);
    }
  };

  const attachedList = attached ?? [];
  const attachedIds = new Set(attachedList.map((s) => s.id));
  const available = library.filter((s) => !attachedIds.has(s.id));

  return (
    <Stack spacing={2} id="skills">
      <Typography variant="body2" sx={{ color: "text.secondary" }}>
        Skills attached here reach the agent from its next message.
      </Typography>

      {error && <Alert severity="error">{error}</Alert>}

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
            Attached skills will load from the agent&apos;s next message once it reconnects.
          </Alert>
        )
      )}

      {loading ? (
        <Box sx={{ py: 2 }}>
          <CircularProgress size={20} />
        </Box>
      ) : (
        <>
          {available.length > 0 ? (
            <Stack
              direction={{ xs: "column", sm: "row" }}
              spacing={1.5}
              sx={{ alignItems: { xs: "stretch", sm: "flex-end" } }}
            >
              <FormControl size="small" sx={{ minWidth: 260, flexGrow: 1 }}>
                <InputLabel id="attach-skill-label">Choose a skill from your Library</InputLabel>
                <Select
                  labelId="attach-skill-label"
                  label="Choose a skill from your Library"
                  value={selectedId}
                  onChange={(e) => setSelectedId(e.target.value)}
                >
                  {available.map((skill) => (
                    <MenuItem key={skill.id} value={skill.id}>
                      {skill.title} ({skill.slug})
                    </MenuItem>
                  ))}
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
                ? "You have no skills in your Library yet. "
                : "All of your Library skills are attached to this agent. "}
              <MuiLink component={RouterLink} to="/resources?tab=skills" underline="hover">
                Open Resources → Skills
              </MuiLink>
            </Typography>
          )}

          {attachedList.length === 0 ? (
            <Typography variant="body2" sx={{ color: "text.secondary" }}>
              No skills attached.
            </Typography>
          ) : (
            <Stack
              divider={<Box sx={{ borderBottom: 1, borderColor: "divider" }} />}
              sx={{ border: 1, borderColor: "divider", borderRadius: 1 }}
            >
              {attachedList.map((skill) => (
                <Stack
                  key={skill.id}
                  direction="row"
                  spacing={2}
                  sx={{
                    alignItems: "center",
                    justifyContent: "space-between",
                    px: 2,
                    py: 1.25,
                    "&:hover": { bgcolor: "action.hover" },
                  }}
                >
                  <MuiLink
                    component={RouterLink}
                    to={`/resources/skills/${skill.id}`}
                    underline="none"
                    color="inherit"
                    sx={{ minWidth: 0, flexGrow: 1 }}
                  >
                    <Stack direction="row" spacing={1} sx={{ alignItems: "baseline" }}>
                      <Typography variant="body2" sx={{ fontWeight: 500 }}>
                        {skill.title}
                      </Typography>
                      <Typography variant="caption" sx={{ ...MONO_SX, color: "text.secondary" }}>
                        {skill.slug}
                      </Typography>
                    </Stack>
                    {skill.description && (
                      <Typography variant="caption" sx={{ color: "text.secondary", display: "block" }}>
                        {skill.description}
                      </Typography>
                    )}
                    {canShowUsage &&
                      (skill.usage_tracked === false || typeof skill.usage_30d_count === "number") &&
                      (() => {
                        const usage = formatAgentSkillUsage(
                          skill.usage_30d_count ?? 0,
                          skill.last_used_at,
                          skill.attached_at,
                          skill.created_at,
                          agentName || "this agent",
                          undefined,
                          skill.usage_counted_since,
                          skill.usage_tracked,
                        );
                        return (
                          <Typography
                            variant="caption"
                            sx={{
                              display: "block",
                              mt: 0.25,
                              color: usage.tone === "amber" ? "warning.main" : "text.secondary",
                            }}
                          >
                            {usage.text}
                          </Typography>
                        );
                      })()}
                  </MuiLink>
                  <IconButton
                    size="small"
                    aria-label={`Detach ${skill.title}`}
                    disabled={busy}
                    onClick={() => handleDetach(skill.id)}
                  >
                    <X size={16} />
                  </IconButton>
                </Stack>
              ))}
            </Stack>
          )}
        </>
      )}
    </Stack>
  );
}
