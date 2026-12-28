import {
  Alert,
  Autocomplete,
  type AutocompleteRenderInputParams,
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
import { useAuth } from "../../data/AuthContext";
import { gatewayFetch } from "../../data/gatewayFetch";
import {
  agentDirectory,
  managementClient,
  templateLibrary,
  workspaceClient,
} from "../../data/clients";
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

/** One thing a param can name, as its input offers it. */
type Choice = { value: string; label: string; detail?: string };

type ChoiceList = { options: Choice[] | null; error: string | null };

/** The choices for each param type the server knows: workspace members by
 * user id, the caller's devices by id, the providers Switch runs, the agents
 * the caller sees by name. Keyed by the template's type names. */
const LOADERS = {
  person: async (tenantId: string | undefined): Promise<Choice[]> => {
    if (!tenantId) throw new Error("no workspace is selected");
    const members = await workspaceClient.members(tenantId);
    return members
      .filter((m) => !m.service_account)
      .map((m) => ({ value: m.user_id, label: m.name, detail: m.email }));
  },
  machine: async (): Promise<Choice[]> => {
    const devices = await managementClient.controllers();
    return devices
      .filter((d) => d.revoked_at === null)
      .sort((a, b) => Number(b.state === "online") - Number(a.state === "online"))
      .map((d) => ({
        value: d.id,
        label: d.state === "online" ? d.name : `${d.name} (${d.state})`,
      }));
  },
  provider: async (): Promise<Choice[]> =>
    (await managementClient.providers()).map((p) => ({ value: p.id, label: p.label })),
  agent: async (): Promise<Choice[]> =>
    (await agentDirectory.listAgents())
      .map((a) => ({ value: a.name, label: a.name }))
      .sort((a, b) => a.label.localeCompare(b.label)),
} satisfies Record<string, (tenantId: string | undefined) => Promise<Choice[]>>;
type Listed = keyof typeof LOADERS;
type ChoiceLists = Partial<Record<Listed, ChoiceList>>;

function isListed(type: string): type is Listed {
  return Object.hasOwn(LOADERS, type);
}

function loadChoices(type: Listed, tenantId: string | undefined): Promise<Choice[]> {
  return LOADERS[type](tenantId);
}

/** The choices for each listed type the template's params use, loaded once
 * it is read; a list that could not be loaded says why. */
function useChoiceLists(params: ParamSpec[] | null): ChoiceLists {
  const { session } = useAuth();
  const tenantId = session?.tenant?.id;
  const [lists, setLists] = useState<ChoiceLists>({});
  const wanted = useMemo(
    () => [...new Set((params ?? []).map((p) => p.type).filter(isListed))],
    [params],
  );
  useEffect(() => {
    let cancelled = false;
    for (const type of wanted) {
      setLists((prev) => ({ ...prev, [type]: { options: null, error: null } }));
      loadChoices(type, tenantId).then(
        (options) => {
          if (!cancelled) setLists((prev) => ({ ...prev, [type]: { options, error: null } }));
        },
        (e: unknown) => {
          if (!cancelled)
            setLists((prev) => ({
              ...prev,
              [type]: { options: null, error: e instanceof Error ? e.message : String(e) },
            }));
        },
      );
    }
    return () => {
      cancelled = true;
    };
  }, [wanted, tenantId]);
  return lists;
}

/** What each list is called when it could not be loaded. */
const LIST_NAMES: Record<Listed, string> = {
  person: "workspace members",
  machine: "your devices",
  provider: "providers",
  agent: "agents",
};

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
  // The values of `multiple` params, which are lists.
  const [lists, setListValues] = useState<Record<string, string[]>>({});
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
  const choices = useChoiceLists(loaded?.params ?? null);

  useEffect(() => {
    templateLibrary
      .content(templateId)
      .then((content) => {
        const template = readTemplate(content);
        setLoaded(template);
        setListValues(
          Object.fromEntries(
            template.params
              .filter((p) => p.multiple)
              .map((p) => [p.name, Array.isArray(p.default) ? p.default : []]),
          ),
        );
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
    const inputs: Record<string, string | number | boolean | string[]> = {};
    for (const param of shown) {
      if (param.multiple) {
        const picked = lists[param.name] ?? [];
        if (picked.length > 0) inputs[param.name] = picked;
        else if (mustFill(param)) {
          setError(`${paramLabel(param)} is required`);
          return;
        }
        continue;
      }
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
      listValue={lists[param.name] ?? []}
      apps={apps}
      appsError={bridges.error}
      choices={isListed(param.type) ? choices[param.type] : undefined}
      disabled={running || param.input === "fixed"}
      onChange={(value) => set(param.name, value)}
      onListChange={(value) => setListValues((prev) => ({ ...prev, [param.name]: value }))}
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
  listValue,
  apps,
  appsError,
  choices,
  disabled,
  onChange,
  onListChange,
}: {
  param: ParamSpec;
  value: string | number | boolean | undefined;
  listValue: string[];
  apps: string[];
  appsError: string | null;
  choices: ChoiceList | undefined;
  disabled: boolean;
  onChange: (value: string | number | boolean) => void;
  onListChange: (value: string[]) => void;
}) {
  const label = paramLabel(param);
  const help = param.description ?? undefined;
  if (choices && param.type in LIST_NAMES) {
    const listed = param.type as Listed;
    if (choices.error !== null) {
      // Disclosed: the list could not be read, so the value is typed.
      const failed = `Could not load ${LIST_NAMES[listed]}: ${choices.error}`;
      if (!param.multiple) {
        return (
          <TextField
            label={label}
            required={mustFill(param)}
            value={value === undefined ? "" : String(value)}
            onChange={(e) => onChange(e.target.value)}
            helperText={failed}
            error
            size="small"
            disabled={disabled}
          />
        );
      }
    }
    if (listed === "person" || param.multiple) {
      return (
        <ChoicePicker
          param={param}
          label={label}
          help={help ?? (choices.error ? `Could not load ${LIST_NAMES[listed]}: ${choices.error}` : undefined)}
          options={choices.options}
          value={param.multiple ? listValue : String(value ?? "")}
          disabled={disabled}
          onChange={(next) =>
            Array.isArray(next) ? onListChange(next) : onChange(next)
          }
        />
      );
    }
  }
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
  const options: Choice[] | null =
    param.type === "bridge"
      ? apps.map((app) => ({ value: app, label: app === CONSOLE_ROOM ? HERE : app }))
      : param.type === "enum" && param.enum
        ? param.enum.map((option) => ({ value: option, label: option }))
        : choices
          ? (choices.options ?? [])
          : null;
  if (options) {
    // A value the list does not have (a default naming an app that is down)
    // is still shown, so the form says what it will send.
    const text = typeof value === "string" ? value : String(value ?? "");
    const shownOptions =
      text && !options.some((c) => c.value === text)
        ? [...options, { value: text, label: text }]
        : options;
    const loadingList = choices !== undefined && choices.options === null;
    const bridgeProblem = param.type === "bridge" && appsError !== null;
    return (
      <TextField
        select
        label={label}
        required={mustFill(param)}
        value={text}
        onChange={(e) => onChange(e.target.value)}
        helperText={
          bridgeProblem
            ? `Could not load messaging apps: ${appsError}`
            : loadingList
              ? "Loading…"
              : help
        }
        error={bridgeProblem}
        size="small"
        disabled={disabled}
      >
        {!mustFill(param) && (
          <MenuItem value="">
            <em>{isChain(param) ? "Picked by Switch" : "None"}</em>
          </MenuItem>
        )}
        {shownOptions.map((option) => (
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


/** A searchable pick over listed choices, by label or detail (a member's
 * name or email), storing each one's value: one, or for a `multiple` param
 * a list. A value the list does not have is still shown as itself. */
function ChoicePicker({
  param,
  label,
  help,
  options,
  value,
  disabled,
  onChange,
}: {
  param: ParamSpec;
  label: string;
  help: string | undefined;
  options: Choice[] | null;
  value: string | string[];
  disabled: boolean;
  onChange: (value: string | string[]) => void;
}) {
  const known = options ?? [];
  const byValue = (v: string): Choice => known.find((c) => c.value === v) ?? { value: v, label: v };
  const common = {
    options: known,
    loading: options === null,
    disabled,
    size: "small" as const,
    getOptionLabel: (c: Choice) => c.label,
    isOptionEqualToValue: (a: Choice, b: Choice) => a.value === b.value,
    filterOptions: (list: Choice[], state: { inputValue: string }) => {
      const query = state.inputValue.trim().toLowerCase();
      return query
        ? list.filter((c) => `${c.label} ${c.detail ?? ""}`.toLowerCase().includes(query))
        : list;
    },
    renderOption: (props: React.HTMLAttributes<HTMLLIElement> & { key: React.Key }, c: Choice) => {
      const { key: _key, ...rest } = props;
      return (
        <li {...rest} key={c.value}>
          <Stack>
            <span>{c.label}</span>
            {c.detail && (
              <span style={{ fontSize: "0.8em", opacity: 0.7 }}>{c.detail}</span>
            )}
          </Stack>
        </li>
      );
    },
    renderInput: (params: AutocompleteRenderInputParams) => (
      <TextField
        {...params}
        label={label}
        required={mustFill(param)}
        helperText={options === null && !help ? "Loading…" : help}
      />
    ),
  };
  if (Array.isArray(value)) {
    return (
      <Autocomplete
        multiple
        {...common}
        value={value.map(byValue)}
        onChange={(_, picked: Choice[]) => onChange(picked.map((c) => c.value))}
      />
    );
  }
  return (
    <Autocomplete
      {...common}
      value={value ? byValue(value) : null}
      onChange={(_, picked: Choice | null) => onChange(picked?.value ?? "")}
    />
  );
}
