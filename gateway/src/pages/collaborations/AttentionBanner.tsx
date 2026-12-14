import { Alert, Button, CircularProgress } from "@mui/material";

/** What the banner offers to do about it: a button, its label, and whether
 *  it is already under way. */
export interface AttentionAction {
  label: string;
  busy: boolean;
  onClick: () => void;
}

interface Props {
  displayName: string;
  message: string;
  // Only a connection on this deployment's own app can be fixed from here —
  // approved again (the distributed Teams app) or linked again (a phone
  // linked as a device). A registered app's credentials are the operator's to
  // fix, not a button Switch can click for them.
  action: AttentionAction | null;
}

/** Something only the platform's side can fix, found on a live connection —
 *  an approval withdrawn, the app blocked by an organisation admin. Shown for
 *  any bridge type: the message is the adapter's own words, and this component
 *  knows nothing about any particular platform. */
export default function AttentionBanner({ displayName, message, action }: Props) {
  return (
    <Alert
      severity="warning"
      sx={{ mb: 1 }}
      action={
        action ? (
          <Button
            color="inherit"
            size="small"
            onClick={action.onClick}
            disabled={action.busy}
            startIcon={action.busy ? <CircularProgress size={14} /> : undefined}
          >
            {action.label}
          </Button>
        ) : undefined
      }
    >
      <strong>{displayName}:</strong> {message}
    </Alert>
  );
}
