import {
  Alert,
  Divider,
  FormControlLabel,
  Stack,
  Switch,
  Typography,
} from "@mui/material";
import { useState } from "react";
import type { AgentDetail } from "@switch-console/switch-client/contracts/agents";
import { agentDirectory } from "../../data/clients";
import { useAuth } from "../../data/AuthContext";

/**
 * The agent's "can manage agents" capability: with it on, the agent may list
 * its owner's machines and managed agents and create managed agents on those
 * machines, acting for the owner. Shown only where agent management runs,
 * since the capability does nothing elsewhere, and changeable only by the
 * agent's owner. Anyone else reads it in words about its owner.
 */
export default function AgentManagementSection({
  agent,
  ownedByViewer,
  canEdit,
  onUpdated,
}: {
  agent: AgentDetail;
  /** The signed-in person owns the agent, so it speaks of "your devices". */
  ownedByViewer: boolean;
  canEdit: boolean;
  onUpdated: () => void;
}) {
  const { capabilities } = useAuth();
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  if (!capabilities.features.agent_management) return null;

  const toggle = async (enabled: boolean) => {
    setSaving(true);
    setError(null);
    try {
      await agentDirectory.setCanManageAgents(agent.id, enabled);
      onUpdated();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  };

  return (
    <>
      <Divider />
      <Stack spacing={1}>
        <Typography variant="overline" sx={{ color: "text.secondary", display: "block" }}>
          Agent management
        </Typography>
        {error && <Alert severity="error">{error}</Alert>}
        <FormControlLabel
          control={
            <Switch
              checked={agent.can_manage_agents}
              disabled={!canEdit || saving}
              onChange={(e) => void toggle(e.target.checked)}
            />
          }
          label="Can manage agents"
        />
        <Typography variant="body2" sx={{ color: "text.secondary" }}>
          {ownedByViewer
            ? "Lets this agent see your devices and managed agents, and create new agents that run on your devices and belong to you."
            : "Lets this agent see its owner's devices and managed agents, and create new agents that run on its owner's devices and belong to its owner."}{" "}
          Agents it creates do not get this permission.
          {!canEdit && " Only the agent's owner can change this."}
        </Typography>
      </Stack>
    </>
  );
}
