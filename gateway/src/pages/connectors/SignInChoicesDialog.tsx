import {
  Alert,
  Button,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  MenuItem,
  Stack,
  TextField,
} from "@mui/material";
import { useState } from "react";
import type { ServiceConnection } from "@switch-console/switch-client/contracts/connectors";
import { initialChoices } from "./connectorProfile";

/**
 * What a service asks before signing in (a vendor's site or region), each
 * from its list, then on to the vendor's sign-in. A sign-in that could not
 * start shows here.
 */
export default function SignInChoicesDialog({
  connection,
  onClose,
  onContinue,
}: {
  connection: ServiceConnection;
  onClose: () => void;
  onContinue: (choices: Record<string, string>) => Promise<void>;
}) {
  const fields = connection.sign_in_choices ?? [];
  const [choices, setChoices] = useState<Record<string, string>>(() => initialChoices(connection));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const vendor = connection.publisher ?? connection.name;
  const allPinned = fields.length > 0 && fields.every((field) => field.pinned);

  const proceed = async () => {
    setBusy(true);
    setError(null);
    try {
      await onContinue(choices);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setBusy(false);
    }
  };

  return (
    <Dialog open onClose={busy ? undefined : onClose} maxWidth="xs" fullWidth>
      <DialogTitle>Connect {connection.name}</DialogTitle>
      <DialogContent>
        <Stack spacing={2}>
          <DialogContentText>
            {allPinned
              ? `Your administrator set up where ${connection.name} signs in. Sign in at ${vendor} to connect.`
              : `Choose where your account is, then sign in at ${vendor}.`}
          </DialogContentText>
          {fields.map((field) =>
            field.pinned ? (
              <TextField
                key={field.name}
                label={field.label}
                helperText={field.help ?? undefined}
                value={choices[field.name] ?? ""}
                slotProps={{ input: { readOnly: true } }}
              />
            ) : (
              <TextField
                key={field.name}
                select
                label={field.label}
                helperText={field.help ?? undefined}
                value={choices[field.name] ?? ""}
                onChange={(event) => setChoices({ ...choices, [field.name]: event.target.value })}
              >
                {(field.choices ?? []).map((choice) => (
                  <MenuItem key={choice} value={choice}>
                    {choice}
                  </MenuItem>
                ))}
              </TextField>
            ),
          )}
          {error && <Alert severity="error">{error}</Alert>}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} disabled={busy}>
          Cancel
        </Button>
        <Button
          variant="contained"
          onClick={() => void proceed()}
          disabled={busy || !fields.every((field) => choices[field.name])}
          startIcon={busy ? <CircularProgress size={16} /> : undefined}
        >
          Sign in at {vendor}
        </Button>
      </DialogActions>
    </Dialog>
  );
}
