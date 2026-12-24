import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  Link,
  Typography,
} from "@mui/material";
import { useState } from "react";
import type { ConnectorApp } from "@switch-console/switch-client/contracts/connectors";
import { connectorsClient } from "../../data/clients";
import { removeImpact } from "./connectorApps";
import { useConnectorAppScope } from "./scope";

export default function RemoveDialog({
  app,
  open,
  onClose,
  onRemoved,
}: {
  app: ConnectorApp;
  open: boolean;
  onClose: () => void;
  onRemoved: () => void;
}) {
  const scope = useConnectorAppScope();
  const impact = removeImpact(app, scope);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const remove = async () => {
    setBusy(true);
    setError(null);
    try {
      await connectorsClient.removeConnectorApp(scope, app.slug);
      onRemoved();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={open} onClose={busy ? undefined : onClose}>
      <DialogTitle>Remove the {app.name} app?</DialogTitle>
      <DialogContent>
        <DialogContentText>{impact.lead}</DialogContentText>
        <Typography variant="overline" component="p" sx={{ color: "text.secondary", mt: 2 }}>
          What this affects
        </Typography>
        <Box component="ul" sx={{ m: 0, pl: 2.5 }}>
          {impact.lines.map((line) => (
            <Typography key={line} component="li" variant="body2" sx={{ mt: 0.5 }}>
              {line}
            </Typography>
          ))}
        </Box>
        {impact.onGitHub && (
          <Alert severity="info" sx={{ mt: 2 }}>
            The App stays on GitHub, still installed where it was, and its name stays taken. To delete it, open{" "}
            <Link href={impact.onGitHub} target="_blank" rel="noopener noreferrer">
              the App on GitHub
            </Link>
            , then its settings, Advanced, Delete GitHub App.
          </Alert>
        )}
        {error && (
          <Alert severity="error" sx={{ mt: 2 }}>
            {error}
          </Alert>
        )}
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} disabled={busy}>
          Cancel
        </Button>
        <Button
          variant="contained"
          color="error"
          disabled={busy}
          onClick={() => void remove()}
          startIcon={busy ? <CircularProgress size={16} /> : undefined}
        >
          Remove app
        </Button>
      </DialogActions>
    </Dialog>
  );
}
