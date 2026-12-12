import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormLabel,
  MenuItem,
  Stack,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import { useOptionalChatHost } from "@switch-console/chat-ui/host";
import { useState, useEffect, useCallback } from "react";
import { useNavigate } from "react-router";
import { createTemplatesClient } from "@switch-console/chat-ui/client/templates-client";
import { gatewayFetch } from "../../data/gatewayFetch";
import {
  type ServiceConnection,
  fetchServiceConnections,
  fetchTemplateContent,
} from "../../data/api";
import { useBridges } from "../../data/hooks";
import { WEB_SERVER_ID } from "../chats/webServer";

const templatesClient = createTemplatesClient({
  call: async (path, request) => {
    return gatewayFetch(`/gateway${path}`, {
      method: request.method ?? "GET",
      headers: request.body ? { "Content-Type": "application/json" } : undefined,
      body: request.body ? JSON.stringify(request.body) : undefined,
    });
  },
});

export interface TemplateRunDialogProps {
  templateId: string;
  templateName: string;
  onClose: () => void;
}

type ParamDef = {
  name: string;
  required: boolean;
  type: string | null;
  label: string | null;
  default: string | null;
};

export type RequiredConnector = {
  service: string;
  access: "read" | "write" | null;
};

type LaunchedSummary = {
  room: { id: string; name: string } | null;
  createdAgents: { agentId: string; name: string }[];
};

/** Extract unique `{service, access}` pairs from a template's `connections:` blocks. */
export function parseTemplateConnectors(yaml: string): RequiredConnector[] {
  const seen = new Map<string, RequiredConnector>();
  const lines = yaml.split("\n");
  let inConnections = false;
  let connectionsIndent = 0;
  let pendingService: string | null = null;

  const record = (service: string, access: "read" | "write" | null) => {
    const slug = service.trim().toLowerCase();
    if (!slug) return;
    const prev = seen.get(slug);
    if (!prev || (prev.access !== "write" && access === "write")) {
      seen.set(slug, { service: slug, access });
    }
  };

  for (const line of lines) {
    if (!line.trim() || line.trim().startsWith("#")) continue;
    const indent = line.search(/\S/);
    const header = line.match(/^(\s*)connections:\s*$/);
    if (header) {
      inConnections = true;
      connectionsIndent = header[1].length;
      pendingService = null;
      continue;
    }
    if (inConnections && indent <= connectionsIndent) {
      inConnections = false;
      pendingService = null;
    }
    if (!inConnections) continue;

    // Inline mapping: `- {service: github, access: read, repos: ["{repo}"]}`
    const inlineMatch = line.match(/^\s*-\s*\{(.+)\}\s*$/);
    if (inlineMatch) {
      const body = inlineMatch[1];
      const svc = body.match(/\bservice:\s*["']?([a-zA-Z0-9_-]+)["']?/);
      const acc = body.match(/\baccess:\s*["']?(read|write)["']?/);
      if (svc) {
        record(svc[1], (acc?.[1] as "read" | "write" | undefined) ?? null);
      }
      pendingService = null;
      continue;
    }
    // Plain slug item: `- github`
    const slugMatch = line.match(/^\s*-\s*["']?([a-zA-Z0-9_-]+)["']?\s*$/);
    if (slugMatch) {
      record(slugMatch[1], null);
      pendingService = null;
      continue;
    }
    // Multi-line mapping item: `- service: github` / `access: read`
    const svcLine = line.match(/^\s*(?:-\s*)?service:\s*["']?([a-zA-Z0-9_-]+)["']?\s*$/);
    if (svcLine) {
      pendingService = svcLine[1];
      record(pendingService, null);
      continue;
    }
    const accLine = line.match(/^\s*access:\s*["']?(read|write)["']?\s*$/);
    if (accLine && pendingService) {
      record(pendingService, accLine[1] as "read" | "write");
    }
  }

  return [...seen.values()];
}

function connectorDisplayName(slug: string, catalog: ServiceConnection[] | null): string {
  return catalog?.find((c) => c.slug === slug)?.name ?? slug.replace(/[-_]+/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
}

/** The `bridge` value that puts the room in Switch rather than on a messaging
 * app, with the person running the template in it: core's `CONSOLE_ROOM`. */
const SWITCH_ROOMS = "Switch Console";

function labelOf(param: ParamDef): string {
  return param.label ?? param.name;
}

function parseTemplateParams(yaml: string): ParamDef[] {
  const params: ParamDef[] = [];
  const lines = yaml.split('\n');
  let inParams = false;
  let currentParam: string | null = null;

  for (const line of lines) {
    if (line.match(/^params:\s*$/)) {
      inParams = true;
      continue;
    }
    if (inParams) {
      if (line.match(/^\S/) && !line.startsWith('params')) {
        break;
      }
      const paramMatch = line.match(/^\s{2}(\w+):\s*$/);
      if (paramMatch) {
        currentParam = paramMatch[1];
        params.push({ name: currentParam, required: false, type: null, label: null, default: null });
        continue;
      }
      if (currentParam) {
        const field = line.match(/^\s{4}(type|label|default):\s*(.+?)\s*$/);
        if (field) {
          const param = params[params.length - 1];
          param[field[1] as "type" | "label" | "default"] = field[2].replace(/^(["'])(.*)\1$/, "$2");
        }
        const requiredMatch = line.match(/^\s{4}required:\s*(true|false)/);
        if (requiredMatch && requiredMatch[1] === 'true') {
          const param = params.find(p => p.name === currentParam);
          if (param) param.required = true;
        }
      }
    }
  }
  return params;
}

export default function TemplateRunDialog({
  templateId,
  templateName,
  onClose,
}: TemplateRunDialogProps) {
  const navigate = useNavigate();
  const chatHost = useOptionalChatHost();
  const askBuddy = chatHost?.useAskBuddy(WEB_SERVER_ID) ?? null;
  const [loading, setLoading] = useState(true);
  const [running, setRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [templateContent, setTemplateContent] = useState("");
  const [params, setParams] = useState<ParamDef[]>([]);
  const [requiredConnectors, setRequiredConnectors] = useState<RequiredConnector[]>([]);
  const [connections, setConnections] = useState<ServiceConnection[] | null>(null);
  const [launched, setLaunched] = useState<LaunchedSummary | null>(null);
  const [inputs, setInputs] = useState<Record<string, string | boolean>>({});
  const bridges = useBridges();
  const messagingApps = (bridges.data ?? []).filter((b) => b.status === "active");

  const refreshConnections = useCallback(() => {
    if (typeof fetchServiceConnections !== "function") return;
    Promise.resolve(fetchServiceConnections())
      .then((list) => {
        if (Array.isArray(list)) setConnections(list);
      })
      .catch(() => {
        // Non-blocking preflight: the server enforces connection checks on run.
      });
  }, []);

  useEffect(() => {
    fetchTemplateContent(templateId)
      .then((content) => {
        setTemplateContent(content);
        setParams(parseTemplateParams(content));
        const reqs = parseTemplateConnectors(content);
        setRequiredConnectors(reqs);
        if (reqs.length > 0) refreshConnections();
        setLoading(false);
      })
      .catch((err) => {
        setError(err instanceof Error ? err.message : "Failed to load template");
        setLoading(false);
      });
  }, [templateId, refreshConnections]);

  const booleanValue = (param: ParamDef): boolean =>
    typeof inputs[param.name] === "boolean" ? (inputs[param.name] as boolean) : param.default === "true";

  const handleRun = async () => {
    const trimmedInputs: Record<string, string | boolean> = {};
    for (const [key, value] of Object.entries(inputs)) {
      trimmedInputs[key] = typeof value === "string" ? value.trim() : value;
    }
    for (const param of params) {
      if (param.type === "boolean") trimmedInputs[param.name] = booleanValue(param);
      if (param.type === "bridge") trimmedInputs[param.name] ??= SWITCH_ROOMS;
    }

    for (const param of params) {
      if (param.required && (trimmedInputs[param.name] ?? '') === '') {
        setError(`${labelOf(param)} is required`);
        return;
      }
    }

    setRunning(true);
    setError(null);
    try {
      const result = await templatesClient.runTemplateDocument({
        template: templateContent,
        inputs: trimmedInputs,
        filled: {},
        templateName,
        templateId,
      });

      if (result.kind === "refused") {
        setError(result.message);
        setRunning(false);
        return;
      }

      if (result.room || requiredConnectors.length > 0) {
        setLaunched({
          room: result.room ? { id: result.room.id, name: result.room.name } : null,
          createdAgents: result.createdAgents.map((a) => ({
            agentId: a.agentId,
            name: a.name,
          })),
        });
        setRunning(false);
        return;
      }

      onClose();
      if (result.createdAgents.length > 0) {
        navigate(`/agents/${result.createdAgents[0].agentId}`);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to run template");
      setRunning(false);
    }
  };

  if (launched !== null) {
    return (
      <Dialog open onClose={onClose} maxWidth="sm" fullWidth>
        <DialogTitle>You’re live — {templateName}</DialogTitle>
        <DialogContent>
          <Stack spacing={2} sx={{ pt: 0.5 }}>
            <Alert severity="success">
              Switch finished setting up {templateName}. Your team can start using it right away.
            </Alert>
            <Stack spacing={1}>
              {launched.room && (
                <Typography variant="body2">
                  • Room ready: <strong>{launched.room.name}</strong>
                </Typography>
              )}
              {launched.createdAgents.length > 0 && (
                <Typography variant="body2">
                  • Agent{launched.createdAgents.length === 1 ? "" : "s"} active:{" "}
                  <strong>{launched.createdAgents.map((a) => `@${a.name}`).join(", ")}</strong>
                </Typography>
              )}
              {requiredConnectors.length > 0 && (
                <Typography variant="body2">
                  • Connectors wired:{" "}
                  <strong>
                    {requiredConnectors
                      .map(
                        (c) =>
                          `${connectorDisplayName(c.service, connections)} (${c.access === "write" ? "Read + Write" : "Read-only"})`,
                      )
                      .join(", ")}
                  </strong>
                </Typography>
              )}
            </Stack>
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button onClick={onClose}>Done</Button>
          {askBuddy && (
            <Button
              onClick={() => {
                const target = launched.room ? `room "${launched.room.name}"` : templateName;
                askBuddy(
                  `I just launched ${templateName} (${target}). Help me customize its review rules or protected paths.`,
                );
                onClose();
              }}
            >
              Customize with Switch Buddy
            </Button>
          )}
          {launched.room ? (
            <Button
              variant="contained"
              onClick={() => {
                onClose();
                navigate(`/rooms/${launched.room!.id}`);
              }}
            >
              Open room
            </Button>
          ) : launched.createdAgents.length > 0 ? (
            <Button
              variant="contained"
              onClick={() => {
                onClose();
                navigate(`/agents/${launched.createdAgents[0].agentId}`);
              }}
            >
              Open agent
            </Button>
          ) : null}
        </DialogActions>
      </Dialog>
    );
  }

  return (
    <Dialog open onClose={running ? undefined : onClose} maxWidth="sm" fullWidth>
      <DialogTitle>Use {templateName}</DialogTitle>
      <DialogContent>
        {loading ? (
          <Stack sx={{ alignItems: "center", py: 3 }}>
            <CircularProgress />
          </Stack>
        ) : (
          <>
            {error && (
              <Alert severity="error" sx={{ mb: 2 }}>
                {error}
              </Alert>
            )}
            <Alert severity="info" sx={{ mb: 2 }}>
              Template running from the web is in early development. For full features including agent selection and configuration, use Switch Console.
            </Alert>
            {requiredConnectors.length > 0 && (
              <Box
                sx={{
                  mb: 2,
                  p: 1.5,
                  borderRadius: 2,
                  border: 1,
                  borderColor: "divider",
                  backgroundColor: "action.hover",
                }}
              >
                <Stack direction="row" sx={{ alignItems: "center", justifyContent: "space-between", mb: 0.75 }}>
                  <Typography variant="subtitle2">Required connectors</Typography>
                  <Button size="small" onClick={refreshConnections} disabled={running}>
                    Recheck
                  </Button>
                </Stack>
                <Typography variant="caption" sx={{ color: "text.secondary", display: "block", mb: 1 }}>
                  Your sign-in sets the maximum access for each connection. This template only grants the narrow tier shown below (Destructive stays off).
                </Typography>
                <Stack spacing={1}>
                  {requiredConnectors.map((req) => {
                    const match = connections?.find((c) => c.slug === req.service) ?? null;
                    const label = connectorDisplayName(req.service, connections);
                    const tierLabel = req.access === "write" ? "Read + Write" : "Read only";
                    const active = match?.status === "active";
                    const needsReauth = match?.status === "needs_reauthorization";
                    return (
                      <Stack
                        key={req.service}
                        direction="row"
                        spacing={1}
                        sx={{ alignItems: "center", justifyContent: "space-between", flexWrap: "wrap" }}
                      >
                        <Stack direction="row" spacing={1} sx={{ alignItems: "center" }}>
                          <Typography variant="body2" sx={{ fontWeight: 600 }}>
                            {label}
                          </Typography>
                          <Chip label={tierLabel} size="small" variant="outlined" />
                        </Stack>
                        {match === null ? (
                          <Chip label="Checking…" size="small" />
                        ) : active ? (
                          <Chip label="Connected" size="small" color="success" />
                        ) : (
                          <Stack direction="row" spacing={1} sx={{ alignItems: "center" }}>
                            <Chip
                              label={needsReauth ? "Reconnect needed" : "Not connected"}
                              size="small"
                              color="warning"
                            />
                            <Button
                              size="small"
                              variant="outlined"
                              onClick={() => {
                                onClose();
                                navigate(`/connectors/${encodeURIComponent(req.service)}`);
                              }}
                            >
                              {needsReauth ? `Reconnect ${label}` : `Connect ${label}`}
                            </Button>
                          </Stack>
                        )}
                      </Stack>
                    );
                  })}
                </Stack>
              </Box>
            )}
            <Stack spacing={2}>
              <TextField
                label="Template"
                value={templateName}
                disabled
                size="small"
              />
              {params.map((param) =>
                param.type === "boolean" ? (
                  <Stack key={param.name} spacing={0.5}>
                    <FormLabel id={`param-${param.name}`}>{labelOf(param)}</FormLabel>
                    <ToggleButtonGroup
                      size="small"
                      exclusive
                      aria-labelledby={`param-${param.name}`}
                      value={booleanValue(param)}
                      onChange={(_, value: boolean | null) => {
                        if (value !== null) setInputs({ ...inputs, [param.name]: value });
                      }}
                      disabled={running}
                    >
                      <ToggleButton value={true}>Yes</ToggleButton>
                      <ToggleButton value={false}>No</ToggleButton>
                    </ToggleButtonGroup>
                  </Stack>
                ) : param.type === "bridge" ? (
                  <TextField
                    key={param.name}
                    select
                    label={param.label ?? "Messaging app"}
                    required={param.required}
                    value={inputs[param.name] ?? SWITCH_ROOMS}
                    onChange={(e) => setInputs({ ...inputs, [param.name]: e.target.value })}
                    helperText={bridges.error ? `Could not load messaging apps: ${bridges.error}` : undefined}
                    error={bridges.error !== null}
                    size="small"
                    disabled={running}
                  >
                    {messagingApps.map((app) => (
                      <MenuItem key={app.bridge_id} value={app.display_name}>
                        {app.display_name}
                      </MenuItem>
                    ))}
                    <MenuItem value={SWITCH_ROOMS}>Switch Rooms (Here)</MenuItem>
                  </TextField>
                ) : (
                  <TextField
                    key={param.name}
                    label={labelOf(param)}
                    required={param.required}
                    value={inputs[param.name] || ''}
                    onChange={(e) => setInputs({ ...inputs, [param.name]: e.target.value })}
                    size="small"
                    disabled={running}
                  />
                ),
              )}
            </Stack>
          </>
        )}
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} disabled={running || loading}>
          Cancel
        </Button>
        <Button onClick={handleRun} variant="contained" disabled={running || loading}>
          {running ? <CircularProgress size={20} /> : "Run template"}
        </Button>
      </DialogActions>
    </Dialog>
  );
}
