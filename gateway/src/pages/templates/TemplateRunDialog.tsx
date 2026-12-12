import {
  Box,
  Button,
  Chip,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControlLabel,
  Paper,
  Radio,
  RadioGroup,
  TextField,
  CircularProgress,
  Alert,
  FormLabel,
  MenuItem,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import { useState, useEffect } from "react";
import { useNavigate } from "react-router";
import { createTemplatesClient } from "@switch-console/chat-ui/client/templates-client";
import { useAuth } from "../../data/AuthContext";
import { gatewayFetch } from "../../data/gatewayFetch";
import {
  fetchTemplateContent,
  previewTemplateSkills,
  type TemplateSkillPreviewPanel,
} from "../../data/api";
import { useBridges } from "../../data/hooks";
import { serverSupportsSkillSavedBy } from "../resources/skillFiles";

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

function resolveSkillPanelHeading(
  agentName: string,
  inputs: Record<string, string | boolean>,
): string {
  const resolved = agentName.replace(/\{([^{}]+)\}/g, (_, key: string) => {
    const val = inputs[key.trim()];
    return typeof val === "string" && val.trim() ? val.trim() : `{${key}}`;
  });
  if (!resolved.trim() || /\{[^{}]+\}/.test(resolved)) {
    return "Skills";
  }
  return `Skills · attached to ${resolved}`;
}

export default function TemplateRunDialog({
  templateId,
  templateName,
  onClose,
}: TemplateRunDialogProps) {
  const navigate = useNavigate();
  const { session } = useAuth();
  const canPreviewSkills = serverSupportsSkillSavedBy(session);
  const [loading, setLoading] = useState(true);
  const [running, setRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [templateContent, setTemplateContent] = useState("");
  const [params, setParams] = useState<ParamDef[]>([]);
  const [inputs, setInputs] = useState<Record<string, string | boolean>>({});
  const [skillPanels, setSkillPanels] = useState<TemplateSkillPreviewPanel[]>([]);
  const [skillPreviewError, setSkillPreviewError] = useState<string | null>(null);
  const [skillResolutions, setSkillResolutions] = useState<
    Record<string, "rename" | "use_existing">
  >({});
  const bridges = useBridges();
  const messagingApps = (bridges.data ?? []).filter((b) => b.status === "active");

  useEffect(() => {
    let active = true;
    fetchTemplateContent(templateId)
      .then(async (content) => {
        if (!active) return;
        setTemplateContent(content);
        const parsedParams = parseTemplateParams(content);
        setParams(parsedParams);
        if (canPreviewSkills) {
          try {
            const preview = await previewTemplateSkills(templateId);
            if (!active) return;
            setSkillPreviewError(null);
            const panels = preview?.skill_plan ?? [];
            setSkillPanels(panels);
            const defaults: Record<string, "rename" | "use_existing"> = {};
            for (const panel of panels) {
              for (const row of panel.skills) {
                if (row.status === "clash") defaults[row.name] = "rename";
              }
            }
            setSkillResolutions(defaults);
          } catch (previewErr) {
            if (!active) return;
            setSkillPanels([]);
            setSkillResolutions({});
            setSkillPreviewError(
              previewErr instanceof Error
                ? previewErr.message
                : "Could not preview skills for this template.",
            );
          }
        } else {
          setSkillPreviewError(null);
          setSkillPanels([]);
          setSkillResolutions({});
        }
        setLoading(false);
      })
      .catch((err) => {
        if (!active) return;
        setError(err instanceof Error ? err.message : "Failed to load template");
        setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [templateId, canPreviewSkills]);

  const missingSkill = skillPanels
    .flatMap((panel) => panel.skills)
    .find((row) => row.status === "not_found");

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
        ...(Object.keys(skillResolutions).length > 0 ? { skillResolutions } : {}),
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
              {skillPreviewError && (
                <Alert severity="warning">
                  Could not preview skills for this template: {skillPreviewError}
                </Alert>
              )}
              {skillPanels.map((panel) => (
                <Paper key={panel.slot} variant="outlined" sx={{ p: 2 }}>
                  <Typography variant="subtitle2">
                    {resolveSkillPanelHeading(panel.agent_name, inputs)}
                  </Typography>
                  <Typography variant="caption" sx={{ color: "text.secondary", display: "block", mb: 1.5 }}>
                    Skills the template carries are copied into your Library.
                  </Typography>
                  <Stack spacing={1.5}>
                    {panel.skills.map((row) => (
                      <Box key={row.name}>
                        <Stack direction="row" spacing={1} sx={{ alignItems: "center", flexWrap: "wrap" }}>
                          <Chip
                            size="small"
                            label={
                              row.status === "new"
                                ? "New"
                                : row.status === "clash"
                                  ? "Name in use"
                                  : row.status === "reused"
                                    ? row.will_update
                                      ? "Updated"
                                      : "Reused"
                                    : row.status === "built_in"
                                      ? "Built in"
                                      : "Not found"
                            }
                            color={
                              row.status === "new"
                                ? "success"
                                : row.status === "clash"
                                  ? "warning"
                                  : row.status === "reused"
                                    ? "info"
                                    : row.status === "not_found"
                                      ? "error"
                                      : "default"
                            }
                          />
                          <Typography variant="body2" sx={{ fontFamily: "monospace" }}>
                            {row.name}
                          </Typography>
                        </Stack>
                        <Typography variant="caption" sx={{ color: "text.secondary", display: "block", mt: 0.5 }}>
                          {row.status === "new"
                            ? "Added to your Library from this template."
                            : row.status === "clash"
                              ? "You already have a different skill with this name."
                              : row.status === "reused"
                                ? row.will_update
                                  ? "Updated in your Library from this template."
                                  : row.reused_from_template
                                    ? "Your copy from the last time you used this template."
                                    : "From your Library."
                                : row.status === "built_in"
                                  ? "Switch's own skill."
                                  : `This template needs a skill called ${row.name} that you don't have.`}
                        </Typography>
                        {row.status === "clash" && (
                          <RadioGroup
                            value={skillResolutions[row.name] ?? "rename"}
                            onChange={(e) =>
                              setSkillResolutions((prev) => ({
                                ...prev,
                                [row.name]: e.target.value as "rename" | "use_existing",
                              }))
                            }
                            sx={{ mt: 0.5, pl: 1 }}
                          >
                            <FormControlLabel
                              value="rename"
                              control={<Radio size="small" />}
                              label={`Add the template's as ${row.suggested_slug ?? `${row.name}-${templateName}`}`}
                            />
                            <FormControlLabel
                              value="use_existing"
                              control={<Radio size="small" />}
                              label={`Use my existing ${row.name} instead`}
                            />
                          </RadioGroup>
                        )}
                      </Box>
                    ))}
                  </Stack>
                </Paper>
              ))}
              {missingSkill && (
                <Alert severity="error">{`${missingSkill.name} isn't in your Library.`}</Alert>
              )}
            </Stack>
          </>
        )}
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} disabled={running || loading}>
          Cancel
        </Button>
        <Button
          onClick={handleRun}
          variant="contained"
          disabled={running || loading || missingSkill !== undefined}
        >
          {running ? <CircularProgress size={20} /> : "Run template"}
        </Button>
      </DialogActions>
    </Dialog>
  );
}
