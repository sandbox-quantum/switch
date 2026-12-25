import {
  Alert,
  Button,
  CircularProgress,
  Collapse,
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
} from "@mui/material";
import { ChevronDown } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router";
import {
  createTemplatesClient,
  type ProvisionedRooms,
} from "@switch-console/switch-client/client/templates-client";
import {
  bridgeCandidates,
  CONSOLE_ROOM,
  defaultsFor,
  extractParams,
  type FormOptions,
  formOptions,
  holds,
  isChain,
  isEmpty,
  type ParamSpec,
  paramLabel,
  parseTemplateYaml,
  resolveChain,
  type Values,
  valueProblem,
} from "@switch-console/switch-client/model/template-params";
import { gatewayFetch } from "../../data/gatewayFetch";
import { templateLibrary } from "../../data/clients";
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

type Loaded = { content: string; params: ParamSpec[]; form: FormOptions };

/** How the dashboard names `CONSOLE_ROOM` in its list of messaging apps. */
const HERE = "Switch Rooms (Here)";

/** The template's params read from its document, and how it lays out its form. */
function readTemplate(content: string): Loaded {
  const doc = parseTemplateYaml(content);
  return { content, params: extractParams(doc.params), form: formOptions(content) };
}

/**
 * Each input's value to start from: its default, and for a messaging app
 * whose default is a list, the first candidate the server has, `$first`
 * skipping apps whose connection is down. A messaging app with no default
 * starts in Switch. A chain of another type is left empty: the server
 * resolves it when the run is sent without it.
 */
function startingValues(params: ParamSpec[], apps: string[]): Values {
  const values = defaultsFor(params);
  for (const param of params) {
    if (param.type !== "bridge") continue;
    if (isChain(param)) values[param.name] = resolveChain(param, apps) ?? "";
    else if (isEmpty(values[param.name])) values[param.name] = CONSOLE_ROOM;
  }
  return values;
}

/** Where a run's rooms are seen: the room it made, or a group's first room.
 * A group none of whose rooms was made is seen among the room groups. */
function madePath(rooms: ProvisionedRooms): string {
  const [first] = rooms.rooms;
  return first ? `/chats/rooms/${first.id}` : "/settings/room-groups";
}

/** Whether an empty value is the person's to fill: a chain the dashboard did
 * not resolve is the server's to resolve, as it does for a run without it. */
function mustFill(param: ParamSpec): boolean {
  return param.required && !(isChain(param) && param.type !== "bridge");
}

export default function TemplateRunDialog({
  templateId,
  templateName,
  onClose,
}: TemplateRunDialogProps) {
  const navigate = useNavigate();
  const [loaded, setLoaded] = useState<Loaded | null>(null);
  const [loadFailed, setLoadFailed] = useState(false);
  const [running, setRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [values, setValues] = useState<Values | null>(null);
  const [foldOpen, setFoldOpen] = useState(false);
  // A group made with some of its rooms or links missing: what failed, and
  // where to see what was made. The dialog stays open to say so.
  const [partly, setPartly] = useState<{ path: string; problems: string[] } | null>(null);
  const bridges = useBridges();
  const apps = useMemo(
    () =>
      bridgeCandidates(
        (bridges.data ?? []).map((b) => ({
          displayName: b.display_name,
          status: b.status,
          isDefault: b.is_default,
          connected: b.connected,
        })),
        true,
      ),
    [bridges.data],
  );
  const bridgesSettled = !bridges.loading;

  useEffect(() => {
    templateLibrary
      .content(templateId)
      .then((content) => {
        const template = readTemplate(content);
        setLoaded(template);
        setFoldOpen(template.form.advanced.open);
      })
      .catch((err: unknown) => {
        setError(err instanceof Error ? err.message : "Failed to load template");
        setLoadFailed(true);
      });
  }, [templateId]);

  // The starting values wait for the messaging apps, so a list default
  // starts on the first one that is running.
  useEffect(() => {
    if (loaded && bridgesSettled && values === null) {
      setValues(startingValues(loaded.params, apps));
    }
  }, [loaded, bridgesSettled, apps, values]);

  const loading = !loadFailed && values === null;
  const current = values ?? {};
  const shown = (loaded?.params ?? []).filter((p) => holds(p.condition, current));
  const asked = shown.filter((p) => p.input === "ask");
  const folded = shown.filter((p) => p.input !== "ask");

  const set = (name: string, value: string | number | boolean) =>
    setValues((prev) => ({ ...(prev ?? {}), [name]: value }));

  const handleRun = async () => {
    if (!loaded) return;
    const inputs: Record<string, string | number | boolean> = {};
    for (const param of shown) {
      const raw = current[param.name];
      const value = typeof raw === "string" ? raw.trim() : raw;
      if (isEmpty(value)) {
        if (mustFill(param)) {
          setError(`${paramLabel(param)} is required`);
          return;
        }
        continue;
      }
      const given = param.type === "number" ? Number(value) : (value as string | boolean);
      const problem = valueProblem(param, given);
      if (problem) {
        setError(`${paramLabel(param)}: ${problem}`);
        return;
      }
      inputs[param.name] = given;
    }

    setRunning(true);
    setError(null);
    try {
      const result = await templatesClient.runTemplateDocument({
        template: loaded.content,
        inputs,
        filled: {},
        templateName,
        templateId,
      });

      if (result.kind === "refused") {
        setError(result.message);
        setRunning(false);
        return;
      }

      if (result.rooms && result.rooms.errors.length > 0) {
        setPartly({
          path: madePath(result.rooms),
          problems: result.rooms.errors.map((e) => (e.room ? `${e.room}: ${e.error}` : e.error)),
        });
        setRunning(false);
        return;
      }
      onClose();
      if (result.rooms) {
        navigate(madePath(result.rooms));
      } else if (result.createdAgents.length > 0) {
        navigate(`/agents/${result.createdAgents[0].agentId}`);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to run template");
      setRunning(false);
    }
  };

  const field = (param: ParamSpec) => (
    <ParamField
      key={param.name}
      param={param}
      value={current[param.name]}
      apps={apps}
      appsError={bridges.error}
      disabled={running || param.input === "fixed"}
      onChange={(value) => set(param.name, value)}
    />
  );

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
            {partly && (
              <Alert severity="warning" sx={{ mb: 2 }}>
                The template ran, but part of its group could not be made:
                <ul style={{ margin: 0, paddingLeft: 20 }}>
                  {partly.problems.map((problem) => (
                    <li key={problem}>{problem}</li>
                  ))}
                </ul>
              </Alert>
            )}
            <Stack spacing={2}>
              <TextField label="Template" value={templateName} disabled size="small" />
              {asked.map(field)}
              {folded.length > 0 && loaded && (
                <Stack spacing={2}>
                  <Button
                    variant="text"
                    size="small"
                    aria-expanded={foldOpen}
                    onClick={() => setFoldOpen((open) => !open)}
                    endIcon={
                      <ChevronDown
                        size={16}
                        style={{
                          transition: "transform 150ms",
                          transform: foldOpen ? "rotate(180deg)" : "none",
                        }}
                      />
                    }
                    sx={{ alignSelf: "flex-start" }}
                  >
                    {loaded.form.advanced.label}
                  </Button>
                  <Collapse in={foldOpen} unmountOnExit>
                    <Stack spacing={2} sx={{ pt: 1 }}>
                      {folded.map(field)}
                    </Stack>
                  </Collapse>
                </Stack>
              )}
            </Stack>
          </>
        )}
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} disabled={running}>
          {partly ? "Close" : "Cancel"}
        </Button>
        {partly ? (
          <Button
            variant="contained"
            onClick={() => {
              onClose();
              navigate(partly.path);
            }}
          >
            See what was made
          </Button>
        ) : (
          <Button onClick={handleRun} variant="contained" disabled={running || loading || !loaded}>
            {running ? <CircularProgress size={20} /> : "Run template"}
          </Button>
        )}
      </DialogActions>
    </Dialog>
  );
}

function ParamField({
  param,
  value,
  apps,
  appsError,
  disabled,
  onChange,
}: {
  param: ParamSpec;
  value: string | number | boolean | undefined;
  apps: string[];
  appsError: string | null;
  disabled: boolean;
  onChange: (value: string | number | boolean) => void;
}) {
  const label = paramLabel(param);
  const help = param.description ?? undefined;
  if (param.type === "boolean") {
    const id = `param-${param.name}`;
    return (
      <Stack spacing={0.5}>
        <FormLabel id={id}>{label}</FormLabel>
        <ToggleButtonGroup
          size="small"
          exclusive
          aria-labelledby={id}
          value={value === true}
          onChange={(_, next: boolean | null) => {
            if (next !== null) onChange(next);
          }}
          disabled={disabled}
        >
          <ToggleButton value={true}>Yes</ToggleButton>
          <ToggleButton value={false}>No</ToggleButton>
        </ToggleButtonGroup>
      </Stack>
    );
  }
  const choices =
    param.type === "bridge"
      ? apps.map((app) => ({ value: app, label: app === CONSOLE_ROOM ? HERE : app }))
      : param.type === "enum" && param.enum
        ? param.enum.map((option) => ({ value: option, label: option }))
        : null;
  if (choices) {
    // A value the list does not have (a default naming an app that is down)
    // is still shown, so the form says what it will send.
    const text = typeof value === "string" ? value : String(value ?? "");
    const options =
      text && !choices.some((c) => c.value === text)
        ? [...choices, { value: text, label: text }]
        : choices;
    const bridgeProblem = param.type === "bridge" && appsError !== null;
    return (
      <TextField
        select
        label={label}
        required={mustFill(param)}
        value={text}
        onChange={(e) => onChange(e.target.value)}
        helperText={bridgeProblem ? `Could not load messaging apps: ${appsError}` : help}
        error={bridgeProblem}
        size="small"
        disabled={disabled}
      >
        {!mustFill(param) && (
          <MenuItem value="">
            <em>None</em>
          </MenuItem>
        )}
        {options.map((option) => (
          <MenuItem key={option.value} value={option.value}>
            {option.label}
          </MenuItem>
        ))}
      </TextField>
    );
  }
  const chainHelp =
    isChain(param) && isEmpty(value) ? "Left empty, Switch picks the first one it has." : undefined;
  return (
    <TextField
      label={label}
      required={mustFill(param)}
      value={value === undefined ? "" : String(value)}
      onChange={(e) => onChange(e.target.value)}
      helperText={help ?? chainHelp}
      type={param.type === "number" ? "number" : "text"}
      slotProps={
        param.type === "number"
          ? { htmlInput: { min: param.min ?? undefined, max: param.max ?? undefined } }
          : undefined
      }
      multiline={param.multiline}
      minRows={param.multiline ? 3 : undefined}
      size="small"
      disabled={disabled}
    />
  );
}
