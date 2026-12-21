import { Box, Stack, Typography } from "@mui/material";
import ConfirmDialog from "../../../components/ConfirmDialog";
import type { OwnedBelongings } from "@switch-console/switch-client/contracts/workspace";
import { handedOverSummary } from "../../workspace/memberRemoval";

interface Props {
  name: string;
  self: boolean;
  /** Where they are removed from: the organization's or a workspace's name. */
  scope: string;
  owned: OwnedBelongings;
  /** The removal again, asking for what they own to be deleted. */
  onConfirm: () => Promise<void>;
  onClose: () => void;
}

function counted(count: number, one: string, many: string): string {
  return `${count} ${count === 1 ? one : many}`;
}

/** The lines of what removing the person deletes or takes away, as the
 * server listed it when it refused the removal. */
export function deletedLines(owned: OwnedBelongings, self: boolean): string[] {
  const their = self ? "your" : "their";
  const lines = [`${counted(owned.agents.length, "agent", "agents")}: ${owned.agents.join(", ")}`];
  if (owned.machines > 0) {
    lines.push(`${counted(owned.machines, "connected device", "connected devices")}, disconnected`);
  }
  if (owned.cloud_boxes === 1) {
    lines.push(`${self ? "Your" : "Their"} cloud box and its files`);
  } else if (owned.cloud_boxes > 1) {
    lines.push(`${owned.cloud_boxes} cloud boxes and their files`);
  }
  if (owned.service_connections > 0) {
    lines.push(
      `${counted(owned.service_connections, "connected service", "connected services")}, and the access ${their} agents had through them`,
    );
  }
  return lines;
}

/** The second, stronger confirmation for removing someone who owns agents:
 * what goes with them, which can't be brought back, before the removal is
 * asked again with their things deleted. Mounted only while open. */
export default function DeleteOwnedDialog({ name, self, scope, owned, onConfirm, onClose }: Props) {
  const handed = handedOverSummary(owned.handed_over);
  return (
    <ConfirmDialog
      open
      title={self ? "Leave and delete everything of yours here?" : `Remove ${name} and delete everything of theirs here?`}
      description={
        <Stack spacing={1.5} sx={{ pt: 0.5 }}>
          <Typography variant="body2">
            {self ? `You own agents in ${scope}.` : `${name} owns agents in ${scope}.`}{" "}
            {self ? "Leaving" : "Removing them"} also deletes:
          </Typography>
          <Box component="ul" sx={{ m: 0, pl: 2.5 }}>
            {deletedLines(owned, self).map((line) => (
              <Typography component="li" variant="body2" key={line}>
                {line}
              </Typography>
            ))}
          </Box>
          {handed && (
            <Typography variant="body2">
              {self
                ? `What else you own there (${handed}) passes to another admin of the workspace.`
                : `What else they own there (${handed}) passes to you, or to another admin of a workspace you're not in.`}
            </Typography>
          )}
          <Typography variant="body2" sx={{ fontWeight: 600 }}>
            This can't be undone.
          </Typography>
        </Stack>
      }
      confirmLabel={self ? "Delete and leave" : "Delete and remove"}
      tone="destructive"
      onConfirm={onConfirm}
      onClose={onClose}
    />
  );
}
