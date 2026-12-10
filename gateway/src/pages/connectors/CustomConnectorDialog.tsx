import { ChevronDown, ChevronRight, Eye, EyeOff } from "lucide-react";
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
  IconButton,
  InputAdornment,
  Stack,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import type { CustomConnectorFacts } from "@switch-console/chat-ui/contracts/connectors";
import { useEffect, useState } from "react";
import {
  type CustomConnectorAuth,
  type CustomInspection,
  type CustomTool,
  type ServiceConnection,
  createCustomConnector,
  fetchCustomConnectorIcon,
  inspectCustomConnector,
  testCustomConnector,
} from "../../data/api";
import { CustomConnectorIcon } from "./ConnectorIcon";
import { pastedLasts } from "./connectorProfile";
import {
  AudienceChoice,
  CategoryField,
  IconControls,
  LinkFields,
  ToolChips,
  changesDataNote,
  linksValid,
} from "./CustomConnectorFields";
import { type CustomSignIn, NO_LINKS, SIGN_IN_LABEL, linksPayload, nameFromHost, serverHost } from "./customConnectors";

const SIGN_IN_HELP: Record<CustomSignIn, string> = {
  oauth: "You sign in after adding it. Switch keeps the token encrypted.",
  api_key: "Switch sends the key with every request, keeps it encrypted, and never shows it back.",
  none: "Switch connects without credentials. Use this only for a public MCP server.",
};

/** What checking the server found out about how it signs in. */
function checkedLine(host: string, found: CustomInspection["auth_type"]): string {
  if (found === "oauth") return `${host} asks you to sign in. `;
  if (found === "none") return `${host} needs no sign-in. `;
  return `Switch couldn't tell how ${host} signs in; it likely takes an API key. `;
}

function errorText(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

/**
 * Adding a custom connector: a remote MCP server the catalogue does not
 * list, by its address. The name follows the address until it is edited, and
 * the icon is the server's own, as Switch fetches it, until one is chosen.
 * Checking the server picks how it signs in; testing it lists its tools, or
 * for a sign-in finds where it starts, and only a server that passed can be
 * added. Switch connects the person adding it with the key they typed, or
 * with nothing for a server that takes none; a sign-in is the caller's next
 * step.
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
  onAdded: (connection: ServiceConnection) => void;
}) {
  const [url, setUrl] = useState("");
  const [urlTouched, setUrlTouched] = useState(false);
  const [name, setName] = useState("");
  const [nameEdited, setNameEdited] = useState(false);
  const [description, setDescription] = useState("");
  const [category, setCategory] = useState("");
  const [icon, setIcon] = useState<string | null>(null);
  const [iconChosen, setIconChosen] = useState(false);
  const [signIn, setSignIn] = useState<CustomSignIn>("oauth");
  const [checking, setChecking] = useState(false);
  const [checked, setChecked] = useState<CustomInspection | null>(null);
  const [headerName, setHeaderName] = useState("Authorization");
  const [prefix, setPrefix] = useState("Bearer");
  const [key, setKey] = useState("");
  const [showKey, setShowKey] = useState(false);
  const [audience, setAudience] = useState<CustomConnectorFacts["audience"]>("personal");
  const [testing, setTesting] = useState(false);
  // A test's result, with the inputs it was for: it counts only while they are still these.
  const [testResult, setTested] = useState<{
    for: string;
    tools: CustomTool[] | null;
    sign_in_ready: boolean | null;
    error?: string;
  } | null>(null);
  const [adding, setAdding] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [showLinks, setShowLinks] = useState(false);
  const [links, setLinks] = useState(NO_LINKS);

  const address = url.trim();
  const host = serverHost(url);
  const busy = checking || testing || adding;

  // The server's own icon, fetched by Switch once typing pauses, until the person picks one.
  useEffect(() => {
    if (host === null || iconChosen) return;
    let current = true;
    const timer = setTimeout(() => {
      fetchCustomConnectorIcon(address).then(
        // A miss leaves what checking the server found, if anything: a new address cleared it.
        (found) => current && found.icon_data_url && setIcon(found.icon_data_url),
        (err: unknown) => console.warn("Could not fetch the server's icon", err),
      );
    }, 400);
    return () => {
      current = false;
      clearTimeout(timer);
    };
  }, [address, host, iconChosen]);

  const auth: CustomConnectorAuth = {
    url: address,
    auth_type: signIn,
    header_name: signIn === "api_key" ? headerName.trim() : null,
    header_prefix: signIn === "api_key" && prefix.trim() !== "" ? `${prefix.trim()} ` : null,
    api_key: signIn === "api_key" ? key.trim() : null,
  };
  const tried = JSON.stringify(auth);
  const tested = testResult?.for === tried ? testResult : null;
  const urlError = urlTouched && address !== "" && host === null;
  const complete =
    host !== null &&
    name.trim() !== "" &&
    description.trim() !== "" &&
    category !== "" &&
    (signIn !== "api_key" || (key.trim() !== "" && headerName.trim() !== "")) &&
    linksValid(links);
  const passed = tested !== null && (signIn === "oauth" ? tested.sign_in_ready === true : tested.tools !== null);

  // Anything the test depended on changing makes it stale.
  const untested = () => {
    setTested(null);
    setError(null);
  };

  const changeUrl = (next: string) => {
    setUrl(next);
    setChecked(null);
    untested();
    if (!iconChosen) setIcon(null);
    const nextHost = serverHost(next);
    if (!nameEdited) setName(nextHost ? nameFromHost(nextHost) : "");
  };

  const check = async () => {
    setChecking(true);
    setError(null);
    try {
      const found = await inspectCustomConnector(address);
      setChecked(found);
      setSignIn(found.auth_type ?? "api_key");
      setTested(null);
      if (!nameEdited && found.suggested_name) setName(found.suggested_name);
      if (!iconChosen && found.icon_data_url) setIcon(found.icon_data_url);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setChecking(false);
    }
  };

  const test = async () => {
    setTesting(true);
    setError(null);
    try {
      setTested({ for: tried, ...(await testCustomConnector(auth)) });
    } catch (err) {
      setTested({ for: tried, tools: null, sign_in_ready: null, error: errorText(err) });
    } finally {
      setTesting(false);
    }
  };

  const add = async () => {
    setAdding(true);
    setError(null);
    try {
      onAdded(
        await createCustomConnector({
          ...auth,
          name: name.trim(),
          description: description.trim(),
          category,
          links: linksPayload(links),
          icon_data_url: icon,
          audience,
        }),
      );
    } catch (err) {
      setError(errorText(err));
      setAdding(false);
    }
  };

  const writes = tested?.tools ? changesDataNote(tested.tools) : null;

  return (
    <Dialog open onClose={busy ? undefined : onClose} maxWidth="sm" fullWidth>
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
              disabled={host === null || busy}
              onClick={() => void check()}
              startIcon={checking ? <CircularProgress size={16} /> : undefined}
              sx={{ flexShrink: 0, height: 36, mt: "24px" }}
            >
              Check MCP server
            </Button>
          </Stack>
          <Stack direction="row" spacing={1.5} sx={{ alignItems: "flex-start" }}>
            <Box sx={{ pt: 0.25 }} data-testid="custom-connector-icon">
              <CustomConnectorIcon slug="custom-preview" name={name} size={40} iconUrl={icon} />
            </Box>
            <Stack spacing={1} sx={{ flex: 1 }}>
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
              <IconControls
                hasIcon={icon !== null}
                siteIcon={host === null ? null : async () => (await fetchCustomConnectorIcon(address)).icon_data_url}
                onIcon={(next) => {
                  setIcon(next);
                  setIconChosen(true);
                }}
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

          <Box>
            <Button
              size="small"
              onClick={() => setShowLinks(!showLinks)}
              startIcon={showLinks ? <ChevronDown size={16} /> : <ChevronRight size={16} />}
              aria-expanded={showLinks}
              sx={{ ml: -1 }}
            >
              More info (optional)
            </Button>
            {showLinks && (
              <Box sx={{ pt: 1.5 }}>
                <LinkFields links={links} onChange={setLinks} />
              </Box>
            )}
          </Box>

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
                  untested();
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
              {checked && host && checkedLine(host, checked.auth_type)}
              {SIGN_IN_HELP[signIn]}
            </Typography>
            {signIn === "api_key" && (
              <Stack spacing={1} sx={{ pt: 1 }}>
                <Stack direction="row" spacing={1.5}>
                  <TextField
                    label="Header"
                    required
                    sx={{ width: 180, flexShrink: 0 }}
                    value={headerName}
                    onChange={(event) => {
                      setHeaderName(event.target.value);
                      untested();
                    }}
                  />
                  <TextField
                    label="Prefix"
                    sx={{ width: 110, flexShrink: 0 }}
                    value={prefix}
                    onChange={(event) => {
                      setPrefix(event.target.value);
                      untested();
                    }}
                  />
                  <TextField
                    label="API key"
                    required
                    fullWidth
                    type={showKey ? "text" : "password"}
                    autoComplete="off"
                    value={key}
                    onChange={(event) => {
                      setKey(event.target.value);
                      untested();
                    }}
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

          <AudienceChoice admin={admin} workspaceName={workspaceName} value={audience} onChange={setAudience} />

          <Stack spacing={1.25} component="section" aria-label="Test connector">
            <Stack direction="row" spacing={1.5} sx={{ alignItems: "center" }}>
              <Button
                variant="outlined"
                disabled={!complete || busy}
                onClick={() => void test()}
                startIcon={testing ? <CircularProgress size={16} /> : undefined}
              >
                Test connector
              </Button>
              {!passed && (
                <Typography variant="caption" color="text.secondary">
                  Test it before you add it.
                </Typography>
              )}
            </Stack>
            {tested?.tools && (
              <>
                <Alert severity="success">
                  Connector works. {tested.tools.length} tools.
                  {writes && ` ${writes}`}
                </Alert>
                <ToolChips tools={tested.tools} />
              </>
            )}
            {signIn === "oauth" && tested?.sign_in_ready === true && (
              <Alert severity="success">Sign-in is ready. You sign in to {host} once it is added.</Alert>
            )}
            {signIn === "oauth" && tested?.sign_in_ready === false && (
              <Alert severity="error">{host} doesn't offer a sign-in Switch can use.</Alert>
            )}
            {tested?.error && <Alert severity="error">{tested.error}</Alert>}
            {error && <Alert severity="error">{error}</Alert>}
          </Stack>
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} disabled={busy}>
          Cancel
        </Button>
        <Button
          variant="contained"
          disabled={!complete || !passed || busy}
          onClick={() => void add()}
          startIcon={adding ? <CircularProgress size={16} /> : undefined}
        >
          Add connector
        </Button>
      </DialogActions>
    </Dialog>
  );
}
