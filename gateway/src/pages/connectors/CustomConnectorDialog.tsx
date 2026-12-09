import { Eye, EyeOff, PencilLine } from "lucide-react";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  IconButton,
  InputAdornment,
  Radio,
  RadioGroup,
  Stack,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import { useEffect, useState } from "react";
import { CustomConnectorIcon } from "./ConnectorIcon";
import { pastedLasts } from "./connectorProfile";
import {
  type CustomAudience,
  type CustomConnector,
  type CustomSignIn,
  type CustomTool,
  SIGN_IN_LABEL,
  addCustomConnector,
  discoverSignIn,
  nameFromHost,
  serverHost,
  testConnection,
} from "./customConnectors";
import { useFavicon } from "./favicon";

const SIGN_IN_HELP: Record<CustomSignIn, (host: string) => string> = {
  oauth: () => "You sign in after adding it. Switch keeps the token encrypted.",
  api_key: () => "Switch sends the key with every request, keeps it encrypted, and never shows it back.",
  none: () => "Switch connects without credentials. Use this only for a public MCP server.",
};

/** A tool list as chips, the ones that change data marked. */
export function ToolChips({ tools }: { tools: CustomTool[] }) {
  return (
    <Stack direction="row" spacing={0.75} useFlexGap sx={{ flexWrap: "wrap" }} aria-label="Tools">
      {tools.map((tool) => (
        <Chip
          key={tool.name}
          size="small"
          variant="outlined"
          color={tool.changesData ? "warning" : "default"}
          icon={tool.changesData ? <PencilLine size={12} /> : undefined}
          title={tool.changesData ? "Changes data" : undefined}
          label={tool.name}
          sx={{ fontFamily: "monospace" }}
        />
      ))}
    </Stack>
  );
}

/** What a tool list says about the tools that change data. */
export function changesDataNote(tools: CustomTool[]): string | null {
  const writes = tools.filter((tool) => tool.changesData).length;
  if (writes === 0) return null;
  return writes === 1 ? "1 tool changes data." : `${writes} tools change data.`;
}

/**
 * Adding a custom connector: a remote MCP server the catalogue does not
 * list, by its address. The name and icon follow the address until the
 * name is edited; checking the server picks how it signs in; testing it
 * lists its tools, and only a server that passed can be added.
 */
export default function CustomConnectorDialog({
  admin,
  workspaceName,
  onClose,
  onAdded,
}: {
  /** Whether the person may share it with everyone in the workspace. */
  admin: boolean;
  workspaceName: string;
  onClose: () => void;
  onAdded: (connector: CustomConnector) => void;
}) {
  const [url, setUrl] = useState("");
  const [urlTouched, setUrlTouched] = useState(false);
  const [name, setName] = useState("");
  const [nameEdited, setNameEdited] = useState(false);
  const [description, setDescription] = useState("");
  const [signIn, setSignIn] = useState<CustomSignIn>("oauth");
  const [checking, setChecking] = useState(false);
  const [checked, setChecked] = useState<CustomSignIn | null>(null);
  const [headerName, setHeaderName] = useState("Authorization");
  const [prefix, setPrefix] = useState("Bearer");
  const [key, setKey] = useState("");
  const [showKey, setShowKey] = useState(false);
  const [audience, setAudience] = useState<CustomAudience>("me");
  const [testing, setTesting] = useState(false);
  const [tools, setTools] = useState<CustomTool[] | null>(null);

  const host = serverHost(url);
  const [iconHost, setIconHost] = useState<string | null>(null);
  useEffect(() => {
    const timer = setTimeout(() => setIconHost(host), 400);
    return () => clearTimeout(timer);
  }, [host]);
  const iconUrl = useFavicon(iconHost);

  const urlError = urlTouched && url.trim() !== "" && host === null;
  const complete = host !== null && name.trim() !== "" && (signIn !== "api_key" || key.trim() !== "");

  const changeUrl = (next: string) => {
    setUrl(next);
    setChecked(null);
    setTools(null);
    const nextHost = serverHost(next);
    if (!nameEdited) setName(nextHost ? nameFromHost(nextHost) : "");
  };

  const check = async () => {
    setChecking(true);
    const found = await discoverSignIn(url);
    setSignIn(found);
    setChecked(found);
    setChecking(false);
  };

  const test = async () => {
    setTesting(true);
    setTools(await testConnection());
    setTesting(false);
  };

  const add = () =>
    onAdded(
      addCustomConnector({
        name: name.trim(),
        description: description.trim(),
        url: url.trim(),
        iconUrl,
        signIn,
        header: signIn === "api_key" ? { name: headerName.trim(), prefix: prefix.trim() } : null,
        audience,
        tools: tools ?? [],
      }),
    );

  const audiences: { value: CustomAudience; label: string; description: string }[] = [
    { value: "me", label: "Only me", description: "For the agents you choose." },
    ...(admin
      ? [
          {
            value: "workspace" as const,
            label: `Everyone in ${workspaceName}`,
            description: "Anyone here can connect it.",
          },
        ]
      : []),
  ];

  return (
    <Dialog open onClose={checking || testing ? undefined : onClose} maxWidth="sm" fullWidth>
      <DialogTitle>Add a custom connector</DialogTitle>
      <DialogContent>
        <Stack spacing={2.5} sx={{ pt: 0.5 }}>
          <DialogContentText>
            Connect a remote MCP server that the catalogue does not list. Only the agents you choose can use it.
          </DialogContentText>
          <Stack direction="row" spacing={1} useFlexGap sx={{ alignItems: "flex-start" }}>
            <TextField
              label="Connector URL"
              required
              fullWidth
              autoFocus
              autoComplete="off"
              placeholder="https://mcp.example.com/mcp"
              value={url}
              error={urlError}
              helperText={urlError ? "Use an https:// address." : undefined}
              onChange={(event) => changeUrl(event.target.value)}
              onBlur={() => setUrlTouched(true)}
            />
            <Button
              variant="outlined"
              disabled={host === null || checking}
              onClick={() => void check()}
              startIcon={checking ? <CircularProgress size={16} /> : undefined}
              sx={{ flexShrink: 0, height: 36, mt: "24px" }}
            >
              Check MCP server
            </Button>
          </Stack>
          <Stack direction="row" spacing={1.5} sx={{ alignItems: "flex-start" }}>
            <Box sx={{ pt: 0.25 }} data-testid="custom-connector-icon">
              <CustomConnectorIcon slug="custom-preview" name={name} size={40} iconUrl={iconUrl} />
            </Box>
            <TextField
              label="Name"
              required
              fullWidth
              value={name}
              onChange={(event) => {
                setName(event.target.value);
                setNameEdited(true);
              }}
            />
          </Stack>
          <TextField
            label="Description"
            fullWidth
            placeholder="What your agents use it for"
            value={description}
            onChange={(event) => setDescription(event.target.value)}
          />

          <Stack spacing={1} component="section" aria-label="Sign-in">
            <Typography variant="subtitle2" component="h3">
              Sign-in
            </Typography>
            <ToggleButtonGroup
              size="small"
              exclusive
              value={signIn}
              onChange={(_event, next: CustomSignIn | null) => {
                if (next) {
                  setSignIn(next);
                  setTools(null);
                }
              }}
              aria-label="How to sign in"
            >
              {(["oauth", "api_key", "none"] as const).map((way) => (
                <ToggleButton key={way} value={way}>
                  {SIGN_IN_LABEL[way]}
                </ToggleButton>
              ))}
            </ToggleButtonGroup>
            <Typography variant="caption" color="text.secondary">
              {checked && (checked === "oauth" ? `${host} asks you to sign in. ` : `${host} asks for an API key. `)}
              {SIGN_IN_HELP[signIn](host ?? "the MCP server")}
            </Typography>
            {signIn === "api_key" && (
              <Stack spacing={1} sx={{ pt: 1 }}>
                <Stack direction="row" spacing={1.5}>
                  <TextField
                    label="Header"
                    sx={{ width: 180, flexShrink: 0 }}
                    value={headerName}
                    onChange={(event) => setHeaderName(event.target.value)}
                  />
                  <TextField
                    label="Prefix"
                    sx={{ width: 110, flexShrink: 0 }}
                    value={prefix}
                    onChange={(event) => setPrefix(event.target.value)}
                  />
                  <TextField
                    label="API key"
                    required
                    fullWidth
                    type={showKey ? "text" : "password"}
                    autoComplete="off"
                    value={key}
                    onChange={(event) => setKey(event.target.value)}
                    slotProps={{
                      input: {
                        endAdornment: (
                          <InputAdornment position="end">
                            <IconButton
                              size="small"
                              aria-label={showKey ? "Hide key" : "Show key"}
                              onClick={() => setShowKey(!showKey)}
                            >
                              {showKey ? <EyeOff size={16} /> : <Eye size={16} />}
                            </IconButton>
                          </InputAdornment>
                        ),
                      },
                    }}
                  />
                </Stack>
                <Typography variant="caption" color="text.secondary">
                  {pastedLasts(name.trim() || "the MCP server", "never")} Switch keeps it until you remove the connector.
                </Typography>
              </Stack>
            )}
          </Stack>

          <Stack spacing={1} component="section" aria-label="Who can use it">
            <Typography variant="subtitle2" component="h3">
              Who can use it
            </Typography>
            <RadioGroup
              aria-label="Who can use it"
              value={audience}
              onChange={(event) => setAudience(event.target.value as CustomAudience)}
            >
              <Stack direction="row" spacing={1} sx={{ width: "100%" }}>
                {audiences.map((option) => {
                  const selected = option.value === audience;
                  return (
                    <Box
                      key={option.value}
                      component="label"
                      sx={{
                        flex: 1,
                        display: "flex",
                        gap: 1,
                        alignItems: "flex-start",
                        p: 1.5,
                        borderRadius: "12px",
                        cursor: "pointer",
                        border: "1px solid",
                        borderColor: selected ? "var(--sw-foreground)" : "var(--sw-border)",
                        backgroundColor: selected ? "var(--sw-muted)" : "transparent",
                      }}
                    >
                      <Radio value={option.value} size="small" sx={{ p: 0.25, mt: "1px" }} />
                      <Box>
                        <Typography variant="body2" sx={{ fontWeight: 500 }}>
                          {option.label}
                        </Typography>
                        <Typography variant="caption" color="text.secondary">
                          {option.description}
                        </Typography>
                      </Box>
                    </Box>
                  );
                })}
              </Stack>
            </RadioGroup>
          </Stack>

          <Stack spacing={1.25} component="section" aria-label="Test connector">
            <Stack direction="row" spacing={1.5} sx={{ alignItems: "center" }}>
              <Button
                variant="outlined"
                disabled={!complete || testing}
                onClick={() => void test()}
                startIcon={testing ? <CircularProgress size={16} /> : undefined}
              >
                Test connector
              </Button>
              {!tools && (
                <Typography variant="caption" color="text.secondary">
                  Test it before you add it.
                </Typography>
              )}
            </Stack>
            {tools && (
              <>
                <Alert severity="success">
                  Connector works. {tools.length} tools.
                  {changesDataNote(tools) && ` ${changesDataNote(tools)}`}
                </Alert>
                <ToolChips tools={tools} />
              </>
            )}
          </Stack>
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} disabled={checking || testing}>
          Cancel
        </Button>
        <Button variant="contained" disabled={!complete || !tools} onClick={add}>
          Add connector
        </Button>
      </DialogActions>
    </Dialog>
  );
}
