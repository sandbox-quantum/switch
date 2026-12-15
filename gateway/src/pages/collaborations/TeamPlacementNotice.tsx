import { Alert, Button } from "@mui/material";

interface Props {
  displayName: string;
  // The server's words: Switch is in none of the organisation's teams yet, so
  // there is no default team to make a room's channel in.
  reason: string;
  // Null for someone who may not change the connection, who gets the reason alone.
  onManage: (() => void) | null;
}

/** Why a Teams connection cannot make channels yet, with the way to fix it.
 *  Its own banner rather than an `AttentionBanner`: approving the app again,
 *  which that one offers, does not put Switch in a team. */
export default function TeamPlacementNotice({ displayName, reason, onManage }: Props) {
  return (
    <Alert
      severity="info"
      sx={{ mb: 1 }}
      action={
        onManage ? (
          <Button color="inherit" size="small" onClick={onManage} sx={{ whiteSpace: "nowrap" }}>
            Manage Microsoft Teams…
          </Button>
        ) : undefined
      }
    >
      <strong>{displayName}:</strong> {reason}
    </Alert>
  );
}
