import {
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  TextField,
  CircularProgress,
  Alert,
  FormLabel,
  MenuItem,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
} from "@mui/material";
import { useState, useEffect } from "react";
import { useNavigate } from "react-router";
import { createTemplatesClient } from "@switch-console/chat-ui/client/templates-client";
import { gatewayFetch } from "../../data/gatewayFetch";
import { fetchTemplateContent } from "../../data/api";
import { useAuth } from "../../data/AuthContext";
import { WORKFLOWS } from "../../data/featureFlags";
import { importWorkflowYaml } from "../../data/workflowsApi";
import { useBridges } from "../../data/hooks";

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
  const auth = useAuth();
  const workflowsEnabled = auth?.capabilities?.features?.[WORKFLOWS] === true;
  const [loading, setLoading] = useState(true);
  const [running, setRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [templateContent, setTemplateContent] = useState("");
  const [params, setParams] = useState<ParamDef[]>([]);
  const [inputs, setInputs] = useState<Record<string, string | boolean>>({});
  const bridges = useBridges();
  const messagingApps = (bridges.data ?? []).filter((b) => b.status === "active");

  useEffect(() => {
    fetchTemplateContent(templateId)
      .then((content) => {
        setTemplateContent(content);
        const parsedParams = parseTemplateParams(content);
        setParams(parsedParams);
        setLoading(false);
      })
      .catch((err) => {
        setError(err instanceof Error ? err.message : "Failed to load template");
        setLoading(false);
      });
  }, [templateId]);

  const booleanValue = (param: ParamDef): boolean =>
    typeof inputs[param.name] === "boolean" ? (inputs[param.name] as boolean) : param.default === "true";

  const isWorkflowTemplate = templateContent.includes("# switch-workflow-spec-v1:");

  const handleOpenInWorkflowStudio = async () => {
    if (!templateContent) return;
    setRunning(true);
    setError(null);
    try {
      const created = await importWorkflowYaml(templateContent);
      onClose();
      navigate(`/workflows/${encodeURIComponent(created.id)}`);
    } catch (err) {
      setError(
        err instanceof Error ? err.message : "Could not open template in Workflow Studio",
      );
      setRunning(false);
    }
  };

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

      onClose();
      if (result.room) {
        navigate(`/rooms/${result.room.id}`);
      } else if (result.createdAgents.length > 0) {
        navigate(`/agents/${result.createdAgents[0].agentId}`);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to run template");
      setRunning(false);
    }
  };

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
            {workflowsEnabled && isWorkflowTemplate && (
              <Alert
                severity="info"
                sx={{
                  mb: 2,
                  alignItems: "center",
                  "& .MuiAlert-action": { alignItems: "center", pt: 0, pl: 1.5 },
                }}
                action={
                  <Button
                    color="inherit"
                    size="small"
                    variant="outlined"
                    disabled={running}
                    sx={{ whiteSpace: "nowrap", flexShrink: 0 }}
                    onClick={() => void handleOpenInWorkflowStudio()}
                  >
                    Open in Workflow Studio →
                  </Button>
                }
              >
                This is a Switch Workflow template — open it in Workflow Studio to test in Sandbox and pick connectors before going live.
              </Alert>
            )}
            {error && (
              <Alert severity="error" sx={{ mb: 2 }}>
                {error}
              </Alert>
            )}
            <Alert severity="info" sx={{ mb: 2 }}>
              Template running from the web is in early development. For full features including agent selection and configuration, use Switch Console.
            </Alert>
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
