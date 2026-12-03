import { Alert } from "@mui/material";
import type { InstallReturn } from "../../data/installReturn";
import { platformLabel } from "../../theme/format";

/** What became of an install that came back to the messaging-apps page. */
export default function InstallReturnAlert({
  outcome,
  onClose,
}: {
  outcome: InstallReturn;
  onClose: () => void;
}) {
  const label = platformLabel(outcome.platform);
  switch (outcome.kind) {
    case "connected":
      return (
        <Alert severity="success" onClose={onClose} sx={{ mb: 3 }}>
          {label} is connected.
        </Alert>
      );
    case "cancelled":
      return (
        <Alert severity="info" onClose={onClose} sx={{ mb: 3 }}>
          The {label} install was cancelled on {label}’s page. Nothing was connected.
        </Alert>
      );
    case "failed":
      return (
        <Alert severity="error" onClose={onClose} sx={{ mb: 3, overflowWrap: "anywhere" }}>
          {label} was not connected: {outcome.message}
        </Alert>
      );
  }
}
