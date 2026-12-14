import {
  Box,
  Button,
  Chip,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControlLabel,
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
import { useState, useEffect, useCallback } from "react";
import { useNavigate } from "react-router";
import {
  createTemplatesClient,
  templateSkillStatusMeta,
  type TemplateAgentSkillPlan,
} from "@switch-console/chat-ui/client/templates-client";
import { gatewayFetch } from "../../data/gatewayFetch";
import { fetchTemplateContent } from "../../data/api";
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
  const [loading, setLoading] = useState(true);
  const [running, setRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [templateContent, setTemplateContent] = useState("");
  const [params, setParams] = useState<ParamDef[]>([]);
  const [inputs, setInputs] = useState<Record<string, string | boolean>>({});
  const [skillPlan, setSkillPlan] = useState<TemplateAgentSkillPlan[]>([]);
  const [skillResolutions, setSkillResolutions] = useState<Record<string, string>>({});
  const [previewLoading, setPreviewLoading] = useState(true);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [previewWaitingForInputs, setPreviewWaitingForInputs] = useState(false);
  const [previewAttempt, setPreviewAttempt] = useState(0);
  const bridges = useBridges();
  const messagingApps = (bridges.data ?? []).filter((b) => b.status === "active");

  const buildNormalizedInputs = useCallback(
    (paramDefs: ParamDef[], rawInputs: Record<string, string | boolean>) => {
      const normalized: Record<string, string | boolean> = {};
      for (const [key, value] of Object.entries(rawInputs)) {
        const trimmed = typeof value === "string" ? value.trim() : value;
        if (trimmed !== "") normalized[key] = trimmed;
      }
      for (const param of paramDefs) {
        if (param.type === "boolean") {
          normalized[param.name] =
            typeof rawInputs[param.name] === "boolean"
              ? (rawInputs[param.name] as boolean)
              : param.default === "true";
        }
        if (param.type === "bridge") {
          normalized[param.name] ??= SWITCH_ROOMS;
        }
      }
      return normalized;
    },
    [],
  );

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    fetchTemplateContent(templateId)
      .then((content) => {
        if (cancelled) return;
        setTemplateContent(content);
        setParams(parseTemplateParams(content));
        setLoading(false);
      })
      .catch((err) => {
        if (cancelled) return;
        setError(err instanceof Error ? err.message : "Failed to load template");
        setLoading(false);
        setPreviewLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [templateId]);

  useEffect(() => {
    if (loading || !templateContent) return;
    let cancelled = false;
    setPreviewLoading(true);
    setPreviewError(null);
    setPreviewWaitingForInputs(false);
    const previewInputs = buildNormalizedInputs(params, inputs);
    templatesClient
      .previewTemplate(templateId, { inputs: previewInputs })
      .then((preview) => {
        if (cancelled) return;
        setPreviewWaitingForInputs(Boolean(preview.waitingForInputs));
        setSkillPlan(preview.skillPlan);
        setSkillResolutions((prev) => {
          const next: Record<string, string> = {};
          for (const group of preview.skillPlan) {
            for (const row of group.skills) {
              if (row.status === "clash") {
                const resKey = `${group.agentSlot}:${row.slug}`;
                next[resKey] = prev[resKey] ?? "suffix";
              }
            }
          }
          return next;
        });
        setPreviewLoading(false);
      })
      .catch((err) => {
        if (cancelled) return;
        setPreviewError(
          err instanceof Error ? err.message : "Could not check this template's skills.",
        );
        setPreviewLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [templateId, templateContent, loading, params, inputs, previewAttempt, buildNormalizedInputs]);

  const missingSkillSlugs = skillPlan.flatMap((group) =>
    group.skills.filter((row) => row.status === "not_found").map((row) => row.slug),
  );
  const missingSkillReason =
    missingSkillSlugs.length > 0 ? `${missingSkillSlugs[0]} isn't in your Library.` : null;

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
        skillResolutions,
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

              {previewWaitingForInputs && !previewError && (
                <Alert severity="info">Fill in the inputs to check skills.</Alert>
              )}

              {previewError && (
                <Alert
                  severity="warning"
                  action={
                    <Button
                      color="inherit"
                      size="small"
                      onClick={() => setPreviewAttempt((n) => n + 1)}
                    >
                      Retry
                    </Button>
                  }
                >
                  Could not check template skills: {previewError}
                </Alert>
              )}

              {skillPlan
                .filter((group) => group.skills.length > 0)
                .map((group) => (
                  <Box
                    key={group.agentSlot}
                    sx={{
                      border: 1,
                      borderColor: "divider",
                      borderRadius: 1,
                      p: 1.5,
                    }}
                  >
                    <Typography variant="subtitle2" sx={{ fontWeight: 400 }}>
                      <Box component="span" sx={{ fontWeight: 600 }}>
                        Skills
                      </Box>{" "}
                      · attached to {group.agentName}
                    </Typography>
                    <Typography
                      variant="caption"
                      sx={{ color: "text.secondary", display: "block", mb: 1 }}
                    >
                      Skills the template carries are copied into your Library.
                    </Typography>
                    <Stack spacing={1.25}>
                      {group.skills.map((row) => {
                        const resKey = `${group.agentSlot}:${row.slug}`;
                        const meta = templateSkillStatusMeta(row);
                        return (
                          <Box key={resKey}>
                            <Stack direction="row" spacing={1} sx={{ alignItems: "center" }}>
                              <Chip size="small" label={meta.label} color={meta.tone} />
                              <Typography
                                variant="body2"
                                sx={{ fontFamily: "monospace", fontWeight: 600 }}
                              >
                                {row.slug}
                              </Typography>
                            </Stack>
                            <Typography
                              variant="caption"
                              sx={{ color: "text.secondary", display: "block", mt: 0.25 }}
                            >
                              {meta.description}
                            </Typography>
                            {row.status === "clash" && (
                              <RadioGroup
                                value={skillResolutions[resKey] ?? "suffix"}
                                onChange={(e) =>
                                  setSkillResolutions((prev) => ({
                                    ...prev,
                                    [resKey]: e.target.value,
                                  }))
                                }
                                sx={{ pl: 1, mt: 0.25 }}
                              >
                                <FormControlLabel
                                  value="suffix"
                                  control={<Radio size="small" disabled={running} />}
                                  label={
                                    <Typography variant="caption">
                                      Add the template&apos;s as {row.suggestedSlug ?? row.slug}
                                    </Typography>
                                  }
                                />
                                <FormControlLabel
                                  value="use_existing"
                                  control={<Radio size="small" disabled={running} />}
                                  label={
                                    <Typography variant="caption">
                                      Use my existing {row.slug} instead
                                    </Typography>
                                  }
                                />
                              </RadioGroup>
                            )}
                          </Box>
                        );
                      })}
                    </Stack>
                  </Box>
                ))}
            </Stack>
          </>
        )}
      </DialogContent>
      <DialogActions>
        {missingSkillReason && (
          <Typography variant="caption" color="error" sx={{ mr: "auto", pl: 1 }}>
            {missingSkillReason}
          </Typography>
        )}
        <Button onClick={onClose} disabled={running || loading}>
          Cancel
        </Button>
        <Button
          onClick={handleRun}
          variant="contained"
          disabled={
            running ||
            loading ||
            previewLoading ||
            previewWaitingForInputs ||
            previewError !== null ||
            missingSkillReason !== null
          }
        >
          {running ? <CircularProgress size={20} /> : "Run template"}
        </Button>
      </DialogActions>
    </Dialog>
  );
}
