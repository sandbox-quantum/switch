import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import {
  type CustomConnectorFacts,
  audienceLabel,
  customSignInLabel,
} from "@switch-console/chat-ui/contracts/connectors";
import { useState } from "react";
import { type ServiceConnection, fetchCustomConnectorIcon, updateCustomConnector } from "../../data/api";
import { CustomConnectorIcon } from "./ConnectorIcon";
import { AudienceChoice, CategoryField, IconControls, LinkFields, linksValid } from "./CustomConnectorFields";
import { linkFields, linksPayload } from "./customConnectors";

/**
 * Editing a custom connector, for whoever added it and workspace admins:
 * how it reads (name, description, category, icon, links), and for an
 * admin who can use it. Its address and sign-in are fixed: changing either
 * is a different connector, so it is removed and added again.
 */
export default function CustomConnectorEditDialog({
  connection,
  custom,
  workspaceName,
  onClose,
  onSaved,
}: {
  connection: ServiceConnection;
  custom: CustomConnectorFacts;
  workspaceName: string;
  onClose: () => void;
  onSaved: () => void;
}) {
  const [name, setName] = useState(connection.name);
  const [description, setDescription] = useState(connection.description);
  const [category, setCategory] = useState(connection.category);
  const [icon, setIcon] = useState(custom.icon_data_url);
  const [links, setLinks] = useState(() => linkFields(connection.links));
  const [audience, setAudience] = useState(custom.audience);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const complete = name.trim() !== "" && description.trim() !== "" && category !== "" && linksValid(links);

  const save = async () => {
    setSaving(true);
    setError(null);
    try {
      await updateCustomConnector(connection.slug, {
        name: name.trim(),
        description: description.trim(),
        category,
        links: linksPayload(links),
        icon_data_url: icon,
        ...(custom.can_change_audience && { audience }),
      });
      onSaved();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setSaving(false);
    }
  };

  return (
    <Dialog open onClose={saving ? undefined : onClose} maxWidth="sm" fullWidth>
      <DialogTitle>Edit {connection.name}</DialogTitle>
      <DialogContent>
        <Stack spacing={2.5} sx={{ pt: 0.5 }}>
          <Stack direction="row" spacing={1.5} sx={{ alignItems: "flex-start" }}>
            <Box sx={{ pt: 0.25 }}>
              <CustomConnectorIcon slug={connection.slug} name={name} size={40} iconUrl={icon} />
            </Box>
            <Stack spacing={1} sx={{ flex: 1 }}>
              <TextField label="Name" required fullWidth value={name} onChange={(event) => setName(event.target.value)} />
              <IconControls
                hasIcon={icon !== null}
                siteIcon={async () => (await fetchCustomConnectorIcon(custom.url)).icon_data_url}
                onIcon={setIcon}
              />
            </Stack>
          </Stack>
          <TextField
            label="Description"
            required
            fullWidth
            placeholder="What your agents use it for"
            value={description}
            onChange={(event) => setDescription(event.target.value)}
          />
          <CategoryField value={category} onChange={setCategory} />

          <Stack spacing={1} component="section" aria-label="Links">
            <Typography variant="subtitle2" component="h3">
              More info
            </Typography>
            <LinkFields links={links} onChange={setLinks} />
          </Stack>

          <Stack spacing={1.5} component="section" aria-label="Connector URL and sign-in">
            <Stack direction="row" spacing={1.5}>
              <TextField label="Connector URL" fullWidth disabled value={custom.url} />
              <TextField label="Sign-in" fullWidth disabled value={customSignInLabel(connection.auth_type, custom)} />
            </Stack>
            <Typography variant="caption" color="text.secondary">
              To change the URL or sign-in, remove the connector and add it again.
            </Typography>
          </Stack>

          {custom.can_change_audience ? (
            <AudienceChoice admin workspaceName={workspaceName} value={audience} onChange={setAudience} />
          ) : (
            <Stack spacing={0.5} component="section" aria-label="Who can use it">
              <Typography variant="subtitle2" component="h3">
                Who can use it
              </Typography>
              <Typography variant="body2">{audienceLabel(custom, workspaceName)}</Typography>
              <Typography variant="caption" color="text.secondary">
                Only workspace admins can share a connector with everyone.
              </Typography>
            </Stack>
          )}
          {error && <Alert severity="error">{error}</Alert>}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} disabled={saving}>
          Cancel
        </Button>
        <Button
          variant="contained"
          disabled={!complete || saving}
          onClick={() => void save()}
          startIcon={saving ? <CircularProgress size={16} /> : undefined}
        >
          Save
        </Button>
      </DialogActions>
    </Dialog>
  );
}
