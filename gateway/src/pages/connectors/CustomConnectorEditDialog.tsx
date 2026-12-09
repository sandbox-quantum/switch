import {
  Autocomplete,
  Box,
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Stack,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import { useState } from "react";
import { CustomConnectorIcon } from "./ConnectorIcon";
import { AudienceChoice, LinkFields, linksValid } from "./CustomConnectorFields";
import { type CustomConnector, type CustomEdit, signInLine, updateCustomConnector } from "./customConnectors";

/**
 * Editing a custom connector, for whoever added it and workspace admins:
 * how it reads (name, description, category, icon, links), and for an
 * admin who can use it. Its address and sign-in are fixed: changing either
 * is a different connector, so it is removed and added again.
 */
export default function CustomConnectorEditDialog({
  connector,
  admin,
  workspaceName,
  categories,
  onClose,
  onSaved,
}: {
  connector: CustomConnector;
  admin: boolean;
  workspaceName: string;
  /** The catalogue's categories, offered as choices. */
  categories: string[];
  onClose: () => void;
  onSaved: () => void;
}) {
  const [edit, setEdit] = useState<CustomEdit>({
    name: connector.name,
    description: connector.description,
    category: connector.category,
    iconUrl: connector.iconUrl,
    links: connector.links,
    audience: connector.audience,
  });
  const set = (patch: Partial<CustomEdit>) => setEdit({ ...edit, ...patch });
  const complete = edit.name.trim() !== "" && edit.category.trim() !== "" && linksValid(edit.links);

  const save = () => {
    updateCustomConnector(connector.slug, {
      ...edit,
      name: edit.name.trim(),
      description: edit.description.trim(),
      category: edit.category.trim(),
      links: Object.fromEntries(Object.entries(edit.links).map(([field, link]) => [field, link.trim()])) as CustomEdit["links"],
    });
    onSaved();
  };

  return (
    <Dialog open onClose={onClose} maxWidth="sm" fullWidth>
      <DialogTitle>Edit {connector.name}</DialogTitle>
      <DialogContent>
        <Stack spacing={2.5} sx={{ pt: 0.5 }}>
          <Stack direction="row" spacing={1.5} sx={{ alignItems: "flex-start" }}>
            <Box sx={{ pt: 0.25 }}>
              <CustomConnectorIcon slug={connector.slug} name={edit.name} size={40} iconUrl={edit.iconUrl} />
            </Box>
            <TextField label="Name" required fullWidth value={edit.name} onChange={(event) => set({ name: event.target.value })} />
          </Stack>
          <TextField
            label="Description"
            fullWidth
            placeholder="What your agents use it for"
            value={edit.description}
            onChange={(event) => set({ description: event.target.value })}
          />
          <Stack direction="row" spacing={1.5} sx={{ alignItems: "flex-start" }}>
            <Autocomplete
              freeSolo
              fullWidth
              options={categories}
              inputValue={edit.category}
              onInputChange={(_event, value) => set({ category: value })}
              renderInput={(params) => <TextField {...params} label="Category" required />}
            />
            <Stack spacing={0.75} sx={{ flexShrink: 0 }}>
              <Typography variant="body2" sx={{ fontWeight: 500 }}>
                Icon
              </Typography>
              <ToggleButtonGroup
                size="small"
                exclusive
                value={edit.iconUrl === null ? "plug" : "found"}
                onChange={(_event, next: "found" | "plug" | null) => {
                  if (next) set({ iconUrl: next === "plug" ? null : connector.foundIconUrl });
                }}
                aria-label="Icon"
              >
                <ToggleButton value="found" disabled={connector.foundIconUrl === null}>
                  Site icon
                </ToggleButton>
                <ToggleButton value="plug">Plug</ToggleButton>
              </ToggleButtonGroup>
            </Stack>
          </Stack>

          <Stack spacing={1} component="section" aria-label="Links">
            <Typography variant="subtitle2" component="h3">
              More info
            </Typography>
            <LinkFields links={edit.links} onChange={(links) => set({ links })} />
          </Stack>

          <Stack spacing={1.5} component="section" aria-label="Connector URL and sign-in">
            <Stack direction="row" spacing={1.5}>
              <TextField label="Connector URL" fullWidth disabled value={connector.url} />
              <TextField label="Sign-in" fullWidth disabled value={signInLine(connector)} />
            </Stack>
            <Typography variant="caption" color="text.secondary">
              To change the URL or sign-in, remove the connector and add it again.
            </Typography>
          </Stack>

          {admin ? (
            <AudienceChoice admin workspaceName={workspaceName} value={edit.audience} onChange={(audience) => set({ audience })} />
          ) : (
            <Stack spacing={0.5} component="section" aria-label="Who can use it">
              <Typography variant="subtitle2" component="h3">
                Who can use it
              </Typography>
              <Typography variant="body2">{edit.audience === "workspace" ? `Everyone in ${workspaceName}` : "Only me"}</Typography>
              <Typography variant="caption" color="text.secondary">
                Only workspace admins can share a connector with everyone.
              </Typography>
            </Stack>
          )}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose}>Cancel</Button>
        <Button variant="contained" disabled={!complete} onClick={save}>
          Save
        </Button>
      </DialogActions>
    </Dialog>
  );
}
