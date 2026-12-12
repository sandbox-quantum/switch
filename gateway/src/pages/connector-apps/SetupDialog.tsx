import { ChevronRight, Copy, Download, ExternalLink, ShieldCheck } from "lucide-react";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  Chip,
  CircularProgress,
  Collapse,
  DialogActions,
  DialogContent,
  DialogTitle,
  Drawer,
  FormControlLabel,
  IconButton,
  Link,
  Radio,
  RadioGroup,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { type ReactNode, useEffect, useState } from "react";
import {
  type ConnectorApp,
  type ConnectorAppField,
  type ConnectorAppImpact,
  ConnectorAppRefusal,
  fetchConnectorAppImpact,
  type SavedConnectorApp,
  saveConnectorApp,
} from "../../data/api";
import {
  type Audience,
  asksForOrgAddress,
  asksWhoConnects,
  confirmBeforeCheck,
  fitsChoice,
  type InstructionDownload,
  type ManualSetupFallback,
  manualSetupFallback,
  peopleIn,
  type SecretField,
  secretFields,
  type SetupField,
  setupInstructions,
  offersOneClick,
  switchWarning,
  createStepTitle,
  installFirst,
} from "./connectorApps";
import { GitHubOneClick } from "./GitHubManifest";
import { StageBar, StepCard, StepCards } from "./StepCards";
import { useConnectorAppScope } from "./scope";

export type SetupMode = "set_up" | "switch" | "enter_again";

const STAGES = ["Create the app", "Paste its values", "Check and save"];

function errorText(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

function Copyable({ value }: { value: string }) {
  return (
    <Stack
      direction="row"
      spacing={0.5}
      sx={{ alignItems: "center", px: 1.25, py: 0.5, bgcolor: "action.hover", borderRadius: 1.5 }}
    >
      <Typography
        variant="body2"
        sx={{ fontFamily: "monospace", wordBreak: "break-all", flexGrow: 1 }}
      >
        {value}
      </Typography>
      <Tooltip title="Copy">
        <IconButton
          size="small"
          aria-label={`Copy ${value}`}
          onClick={() => void navigator.clipboard?.writeText(value)}
        >
          <Copy size={18} />
        </IconButton>
      </Tooltip>
    </Stack>
  );
}

/** Locally generated manifest JSON download + inline preview/copy toggle. */
function ManifestDownload({ download }: { download: InstructionDownload }) {
  const [previewOpen, setPreviewOpen] = useState(false);
  const [copied, setCopied] = useState(false);

  const triggerDownload = () => {
    const blob = new Blob([`${download.content}\n`], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = download.filename;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    URL.revokeObjectURL(url);
  };

  const copyJson = () => {
    void navigator.clipboard?.writeText(download.content);
    setCopied(true);
    window.setTimeout(() => setCopied(false), 1800);
  };

  return (
    <Stack spacing={1} sx={{ mt: 0.25 }}>
      <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: "wrap" }}>
        <Button
          variant="contained"
          size="small"
          startIcon={<Download size={15} aria-hidden="true" />}
          onClick={triggerDownload}
        >
          {download.label}
        </Button>
        <Button
          variant="outlined"
          size="small"
          aria-expanded={previewOpen}
          onClick={() => setPreviewOpen((open) => !open)}
        >
          {previewOpen ? "Hide JSON" : "Preview / Copy JSON"}
        </Button>
      </Stack>
      {download.note && (
        <Stack direction="row" spacing={0.5} sx={{ alignItems: "center", color: "text.secondary" }}>
          <ShieldCheck size={14} aria-hidden="true" />
          <Typography variant="caption" sx={{ color: "text.secondary" }}>
            {download.note}
          </Typography>
        </Stack>
      )}
      <Collapse in={previewOpen} unmountOnExit>
        <Stack spacing={0.75} sx={{ pt: 0.5 }}>
          <Box
            component="pre"
            sx={{
              m: 0,
              p: 1.25,
              borderRadius: 1.5,
              border: "1px solid var(--sw-border)",
              bgcolor: "action.hover",
              fontFamily: "monospace",
              fontSize: 11.5,
              lineHeight: 1.45,
              maxHeight: 200,
              overflow: "auto",
              whiteSpace: "pre",
            }}
          >
            {download.content}
          </Box>
          <Box>
            <Button
              variant="outlined"
              size="small"
              startIcon={<Copy size={14} aria-hidden="true" />}
              onClick={copyJson}
            >
              {copied ? "Copied JSON" : "Copy full manifest JSON"}
            </Button>
          </Box>
        </Stack>
      </Collapse>
    </Stack>
  );
}

/** Collapsible manual fallback tucked beneath manifest setup steps. */
function ManualSetupDropdown({ fallback }: { fallback: ManualSetupFallback }) {
  const [expanded, setExpanded] = useState(false);
  const [scopeQuery, setScopeQuery] = useState("");
  const [copiedAll, setCopiedAll] = useState(false);

  const normalized = scopeQuery.trim().toLowerCase();
  const visibleScopes = normalized
    ? fallback.scopes.filter((scope) => scope.toLowerCase().includes(normalized))
    : fallback.scopes;

  const copyAllScopes = () => {
    void navigator.clipboard?.writeText(fallback.scopes.join("\n"));
    setCopiedAll(true);
    window.setTimeout(() => setCopiedAll(false), 1800);
  };

  return (
    <Box
      sx={{
        border: "1px solid var(--sw-border)",
        borderRadius: "12px",
        overflow: "hidden",
      }}
    >
      <Box
        component="button"
        type="button"
        aria-expanded={expanded}
        onClick={() => setExpanded((open) => !open)}
        sx={{
          width: "100%",
          border: 0,
          bgcolor: "transparent",
          color: "text.primary",
          px: 1.75,
          py: 1.25,
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 1,
          cursor: "pointer",
          textAlign: "left",
          fontFamily: "inherit",
          "&:hover": { bgcolor: "action.hover" },
        }}
      >
        <Stack direction="row" spacing={0.75} sx={{ alignItems: "center", minWidth: 0 }}>
          <ChevronRight
            size={16}
            aria-hidden="true"
            style={{
              flexShrink: 0,
              transform: expanded ? "rotate(90deg)" : "none",
              transition: "transform 0.15s ease",
            }}
          />
          <Typography variant="body2" sx={{ fontWeight: 500 }}>
            {fallback.title}
          </Typography>
        </Stack>
        <Typography variant="caption" sx={{ color: "text.secondary", flexShrink: 0 }}>
          {fallback.meta}
        </Typography>
      </Box>
      <Collapse in={expanded} unmountOnExit>
        <Stack
          spacing={1.75}
          sx={{
            px: 1.75,
            py: 1.5,
            borderTop: "1px solid var(--sw-border)",
          }}
        >
          <Stack spacing={0.75}>
            <Typography variant="caption" sx={{ fontWeight: 600, color: "text.primary" }}>
              {fallback.redirectHeading}
            </Typography>
            <Typography variant="caption" sx={{ color: "text.secondary" }}>
              {fallback.redirectText}
            </Typography>
            {fallback.redirectUris.map((uri) => (
              <Copyable key={uri} value={uri} />
            ))}
          </Stack>
          {fallback.scopes.length > 0 && (
            <Stack spacing={0.75}>
              <Stack direction="row" sx={{ alignItems: "center", justifyContent: "space-between", gap: 1 }}>
                <Typography variant="caption" sx={{ fontWeight: 600, color: "text.primary" }}>
                  {fallback.scopesHeading}
                </Typography>
                <Button size="small" variant="text" onClick={copyAllScopes} sx={{ minWidth: 0, py: 0.25 }}>
                  {copiedAll ? "Copied all" : "Copy all"}
                </Button>
              </Stack>
              <Typography variant="caption" sx={{ color: "text.secondary" }}>
                {fallback.scopesText}
              </Typography>
              <TextField
                size="small"
                placeholder={`Filter ${fallback.scopes.length} scopes…`}
                value={scopeQuery}
                onChange={(event) => setScopeQuery(event.target.value)}
                slotProps={{ htmlInput: { "aria-label": "Filter scopes" } }}
              />
              {visibleScopes.length === 0 ? (
                <Typography variant="caption" sx={{ color: "text.secondary" }}>
                  No scopes match &ldquo;{scopeQuery}&rdquo;.
                </Typography>
              ) : (
                <Box
                  component="ul"
                  sx={{
                    m: 0,
                    p: 0,
                    listStyle: "none",
                    display: "flex",
                    flexWrap: "wrap",
                    gap: 0.625,
                    maxHeight: 168,
                    overflowY: "auto",
                  }}
                >
                  {visibleScopes.map((scope) => (
                    <Box
                      component="li"
                      key={scope}
                      sx={{
                        fontFamily: "monospace",
                        fontSize: 11.5,
                        px: 0.875,
                        py: 0.375,
                        borderRadius: 1,
                        bgcolor: "action.hover",
                        border: "1px solid var(--sw-border)",
                      }}
                    >
                      {scope}
                    </Box>
                  ))}
                </Box>
              )}
            </Stack>
          )}
        </Stack>
      </Collapse>
    </Box>
  );
}

/** Fields to fill in at the vendor, one row each: its label, then what goes in it. */
function SetupFields({ fields }: { fields: SetupField[] }) {
  return (
    <Box
      component="dl"
      sx={{ m: 0, mt: 1, border: 1, borderColor: "divider", borderRadius: 1.5, overflow: "hidden" }}
    >
      {fields.map((field) => (
        <Box
          key={field.label}
          sx={{
            display: "grid",
            rowGap: 0.5,
            px: 1.5,
            py: 1,
            "& + &": { borderTop: 1, borderColor: "divider" },
          }}
        >
          <Typography component="dt" variant="body2" sx={{ color: "text.secondary" }}>
            {field.label}
          </Typography>
          <Box component="dd" sx={{ m: 0, minWidth: 0 }}>
            {field.copy ? (
              field.values.map((value) => <Copyable key={value} value={value} />)
            ) : field.values.length === 1 ? (
              <Typography variant="body2" sx={{ fontWeight: 600 }}>
                {field.values[0]}
              </Typography>
            ) : (
              <Box component="ul" sx={{ pl: 2, m: 0 }}>
                {field.values.map((value) => (
                  <Typography component="li" key={value} variant="body2" sx={{ fontWeight: 600 }}>
                    {value}
                  </Typography>
                ))}
              </Box>
            )}
          </Box>
        </Box>
      ))}
    </Box>
  );
}

/**
 * The secret inputs, labelled as the vendor labels them: empty, masked, and
 * a private key read from its file in the browser and never shown.
 */
export function SecretInputs({
  fields,
  values,
  onChange,
  highlighted,
}: {
  fields: SecretField[];
  values: Record<string, string>;
  onChange: (name: string, value: string) => void;
  highlighted: ConnectorAppField | null;
}) {
  const [fileNames, setFileNames] = useState<Record<string, string>>({});
  return (
    <>
      {fields.map((field) =>
        field.file ? (
          <Box key={field.name}>
            <Button variant="outlined" component="label" color={highlighted === field.name ? "error" : "primary"}>
              {fileNames[field.name] ? `${field.label}: ${fileNames[field.name]}` : `Choose the ${field.label.toLowerCase()} (.pem)`}
              <input
                hidden
                type="file"
                accept=".pem"
                aria-label={field.label}
                onChange={(event) => {
                  const file = event.target.files?.[0];
                  if (!file) return;
                  void file.text().then((text) => {
                    setFileNames((names) => ({ ...names, [field.name]: file.name }));
                    onChange(field.name, text);
                  });
                }}
              />
            </Button>
            <Typography variant="caption" sx={{ color: "text.secondary", display: "block" }}>
              Read here in your browser and sent only to Switch; never shown.
            </Typography>
          </Box>
        ) : (
          <TextField
            key={field.name}
            label={field.label}
            type="password"
            autoComplete="off"
            value={values[field.name] ?? ""}
            error={highlighted === field.name}
            onChange={(event) => onChange(field.name, event.target.value)}
          />
        ),
      )}
    </>
  );
}

/** The same width and white background as an app's own side panel, so both read as one. */
export const SIDE_PANEL_PAPER = {
  width: { xs: "100%", sm: 480 },
  backgroundColor: "var(--sw-card)",
} as const;

/** The setup's side panel, beside the list it was opened from. */
function Surface({
  open,
  onClose,
  children,
}: {
  open: boolean;
  onClose: (() => void) | undefined;
  children: ReactNode;
}) {
  return (
    <Drawer anchor="right" open={open} onClose={onClose} slotProps={{ paper: { sx: SIDE_PANEL_PAPER } }}>
      <Box role="region" aria-label="App setup" sx={{ display: "flex", flexDirection: "column", minHeight: "100%" }}>
        {children}
      </Box>
    </Drawer>
  );
}

/**
 * Setting up an app, entering it again, or switching to a different one:
 * create it at the vendor, paste its values, and check and save in one
 * click. Switching starts with what it does to the people connected.
 */
export default function SetupDialog({
  app,
  publicUrl,
  mode,
  open,
  onClose,
  onSaved,
  notice,
}: {
  app: ConnectorApp;
  publicUrl: string | null;
  mode: SetupMode;
  open: boolean;
  onClose: () => void;
  onSaved: (saved: SavedConnectorApp) => void;
  /** What just happened to the app, above the steps. */
  notice: ReactNode;
}) {
  const scope = useConnectorAppScope();
  const first = mode === "switch" ? 0 : 1;
  const [step, setStep] = useState(first);
  const [audience, setAudience] = useState<Audience>("internal");
  const [orgAddress, setOrgAddress] = useState("");
  const [clientId, setClientId] = useState(mode === "enter_again" ? (app.saved_client_id ?? "") : "");
  const [secrets, setSecrets] = useState<Record<string, string>>({});
  const [choices, setChoices] = useState<Record<string, string>>(app.choices ?? {});
  const [error, setError] = useState<string | null>(null);
  const [field, setField] = useState<ConnectorAppField | null>(null);
  const [busy, setBusy] = useState(false);
  const [impact, setImpact] = useState<ConnectorAppImpact | null>(null);
  const [confirmed, setConfirmed] = useState(false);
  const [byHand, setByHand] = useState(false);

  useEffect(() => {
    if (!open) return;
    setStep(first);
    setByHand(false);
    setConfirmed(false);
    setClientId(mode === "enter_again" ? (app.saved_client_id ?? "") : "");
    setSecrets({});
    setChoices(app.choices ?? {});
    setError(null);
    setField(null);
    setImpact(null);
  }, [open, first, mode, app.saved_client_id, app.choices]);

  const fields = secretFields(app);
  const choiceFields = app.choice_fields ?? [];
  const confirmation = confirmBeforeCheck(app);
  const complete =
    clientId.trim() !== "" &&
    fields.every((f) => (secrets[f.name] ?? "") !== "") &&
    choiceFields.every((f) => fitsChoice(f, (choices[f.name] ?? "").trim())) &&
    (confirmation === null || confirmed);
  const replacing = app.saved_client_id !== null && clientId.trim() !== app.saved_client_id;
  // An organization taking its own app over from the server's moves everyone
  // connected through that, as switching does.
  // Another pinned account or server ends every connection made for the saved one.
  const pinsChanged = choiceFields.some((f) => {
    const saved = app.choices?.[f.name] ?? "";
    return saved !== "" && saved !== (choices[f.name] ?? "").trim();
  });
  const movesPeople =
    mode === "switch" || (mode === "set_up" && app.server_app === true) || pinsChanged;
  // On the last stage once nothing is left to check but saving.
  const saving = impact !== null || (busy && !movesPeople);

  const save = async () => {
    setBusy(true);
    setError(null);
    setField(null);
    try {
      if (movesPeople && impact === null) {
        setImpact(await fetchConnectorAppImpact(scope, app.slug, clientId.trim(), pinsChanged));
        setBusy(false);
        return;
      }
      const saved = await saveConnectorApp(scope, app.slug, {
        client_id: clientId.trim(),
        ...secrets,
        replace: mode === "switch" || pinsChanged,
        ...(choiceFields.length > 0
          ? {
              choices: Object.fromEntries(
                choiceFields.map((f) => [f.name, (choices[f.name] ?? "").trim()]),
              ),
            }
          : {}),
      });
      onSaved(saved);
    } catch (err) {
      setError(errorText(err));
      setField(err instanceof ConnectorAppRefusal ? err.field : null);
      setStep(2);
    } finally {
      setBusy(false);
    }
  };

  const title =
    mode === "switch"
      ? "Use a different app"
      : mode === "enter_again"
        ? `Enter ${app.name}'s app again`
        : `Set up ${app.kind === "github_app" ? "GitHub" : app.name}`;

  if (offersOneClick(app, mode) && publicUrl !== null && !byHand)
    return (
      <Surface open={open} onClose={onClose}>
        <DialogTitle>{title}</DialogTitle>
        {notice && <Box sx={{ px: 3 }}>{notice}</Box>}
        <GitHubOneClick
          service={app.slug}
          scope={scope}
          publicUrl={publicUrl}
          takesOver={app.server_app === true}
          onByHand={() => setByHand(true)}
          onCancel={onClose}
        />
      </Surface>
    );

  return (
    <Surface open={open} onClose={busy ? undefined : onClose}>
      <DialogTitle>{title}</DialogTitle>
      {step > 0 && (
        <Box sx={{ px: 3, pb: 2, borderBottom: "1px solid var(--sw-border)" }}>
          <StageBar stages={STAGES} current={saving ? 3 : step} />
        </Box>
      )}
      <DialogContent>
        <Stack spacing={2} sx={{ pt: 1 }}>
          {notice}
          {step === 0 && (
            <Alert severity="warning">
              {switchWarning(app, app).map((line) => (
                <Typography key={line} variant="body2" sx={{ mb: 0.5 }}>
                  {line}
                </Typography>
              ))}
            </Alert>
          )}

          {step === 1 && (
            <>
              <Typography variant="subtitle1" sx={{ fontWeight: 600 }}>
                Step 1 of 3 · {createStepTitle(app)}
              </Typography>
              {(app.serves ?? []).length > 0 && (
                <Box data-testid="setup-serves">
                  <Typography variant="body2" sx={{ color: "text.secondary" }}>
                    This app also signs people in to these connectors, so setting it up here sets up all of them:
                  </Typography>
                  <Stack direction="row" useFlexGap spacing={0.75} sx={{ flexWrap: "wrap", mt: 0.75 }}>
                    {(app.serves ?? []).map((name) => (
                      <Chip key={name} size="small" variant="outlined" label={name} />
                    ))}
                  </Stack>
                </Box>
              )}
              {asksWhoConnects(app) && (
                <Box>
                  <Typography variant="body1" sx={{ fontWeight: 600 }}>
                    Who can connect?
                  </Typography>
                  <RadioGroup
                    value={audience}
                    onChange={(_, value) => setAudience(value as Audience)}
                  >
                    <FormControlLabel
                      value="internal"
                      control={<Radio size="small" />}
                      label="Your Google organization (recommended)"
                    />
                    <FormControlLabel
                      value="external"
                      control={<Radio size="small" />}
                      label="Anyone with a Google account"
                    />
                  </RadioGroup>
                </Box>
              )}
              {asksForOrgAddress(app) && (
                <TextField
                  label="Your Salesforce address (optional)"
                  placeholder="acme.my.salesforce.com"
                  helperText="Paste any address from your Salesforce tab and the steps below link straight to its Setup pages."
                  value={orgAddress}
                  autoComplete="off"
                  onChange={(event) => setOrgAddress(event.target.value)}
                />
              )}
              <StepCards>
                {setupInstructions(app, audience, publicUrl, orgAddress).map((instruction, index) => (
                  <StepCard
                    key={instruction.text}
                    number={index + 1}
                    title={instruction.title ?? null}
                    state="todo"
                    tag={instruction.tag ?? null}
                  >
                    <Typography variant="body2" sx={{ color: instruction.title ? "text.secondary" : "text.primary" }}>
                      {instruction.text}
                    </Typography>
                    {instruction.download && (
                      <ManifestDownload key={`${app.slug}-${String(open)}`} download={instruction.download} />
                    )}
                    {instruction.link && (
                      <Link
                        href={instruction.link.href}
                        target="_blank"
                        rel="noreferrer"
                        variant="body2"
                        sx={{ display: "inline-flex", alignItems: "center", gap: 0.5, alignSelf: "flex-start" }}
                      >
                        {instruction.link.label}
                        <ExternalLink size="0.9em" aria-hidden="true" />
                      </Link>
                    )}
                    {instruction.items.length > 0 && (
                      <Box component="ul" sx={{ pl: 2.5, my: 0 }}>
                        {instruction.items.map((item) => (
                          <Typography
                            component="li"
                            key={item}
                            variant="body2"
                            sx={{ fontFamily: "monospace" }}
                          >
                            {item}
                          </Typography>
                        ))}
                      </Box>
                    )}
                    {instruction.copy.map((value) => (
                      <Copyable key={value} value={value} />
                    ))}
                    {instruction.fields.length > 0 && <SetupFields fields={instruction.fields} />}
                    {instruction.after && (
                      <Typography variant="body2" sx={{ color: "text.secondary" }}>
                        {instruction.after}
                      </Typography>
                    )}
                  </StepCard>
                ))}
              </StepCards>
              {(() => {
                const fallback = manualSetupFallback(app);
                return fallback ? (
                  <ManualSetupDropdown key={`${app.slug}-${String(open)}`} fallback={fallback} />
                ) : null;
              })()}
            </>
          )}

          {step === 2 && (
            <>
              <Typography variant="subtitle1" sx={{ fontWeight: 600 }}>
                {saving ? "Step 3 of 3 · Check and save" : "Step 2 of 3 · Paste its values"}
              </Typography>
              {choiceFields.map((choice) => {
                const value = choices[choice.name] ?? "";
                const wrong = value.trim() !== "" && !fitsChoice(choice, value.trim());
                return (
                  <TextField
                    key={choice.name}
                    label={choice.label}
                    value={value}
                    autoComplete="off"
                    error={wrong || field === "choices"}
                    helperText={wrong ? `${choice.label} is not in the form ${app.name} uses.` : choice.help}
                    onChange={(event) => {
                      setChoices((current) => ({ ...current, [choice.name]: event.target.value }));
                    }}
                  />
                );
              })}
              <TextField
                label="Client ID"
                value={clientId}
                autoComplete="off"
                error={field === "client_id"}
                onChange={(event) => {
                  setClientId(event.target.value);
                  setImpact(null);
                }}
              />
              <SecretInputs
                fields={fields}
                values={secrets}
                highlighted={field}
                onChange={(name, value) => setSecrets((current) => ({ ...current, [name]: value }))}
              />
              {app.kind === "github_app" && (
                <Typography variant="caption" sx={{ color: "text.secondary" }}>
                  The App&apos;s name is read from GitHub when Switch checks it.
                </Typography>
              )}
              {confirmation && (
                <FormControlLabel
                  sx={{ alignItems: "flex-start" }}
                  control={
                    <Checkbox
                      size="small"
                      checked={confirmed}
                      onChange={(event) => setConfirmed(event.target.checked)}
                    />
                  }
                  label={
                    <Box sx={{ pt: 0.75 }}>
                      <Typography variant="body2" sx={{ fontWeight: 500 }}>
                        {confirmation.label}
                      </Typography>
                      <Typography variant="caption" sx={{ color: "text.secondary" }}>
                        {confirmation.why}
                      </Typography>
                    </Box>
                  }
                />
              )}
              {error && <Alert severity="error">{error}</Alert>}
              {mode === "enter_again" && replacing && (
                <Alert severity="warning">
                  This is a different client ID from the one saved. Use a different app to
                  switch on purpose.
                </Alert>
              )}
              {impact && (
                <Alert severity={impact.connected_members === 0 ? "info" : "warning"}>
                  {impact.connected_members === 0
                    ? "Nobody is connected through the current app."
                    : `${peopleIn(impact)} will need to reconnect.`}
                  {app.kind === "github_app" && installFirst(impact) && ` ${installFirst(impact)}`}
                </Alert>
              )}
            </>
          )}
        </Stack>
      </DialogContent>
      <DialogActions sx={{ borderTop: "1px solid var(--sw-border)" }}>
        <Button onClick={onClose} disabled={busy}>
          Cancel
        </Button>
        {step > first && (
          <Button onClick={() => setStep(step - 1)} disabled={busy}>
            Back
          </Button>
        )}
        {step < 2 ? (
          <Button variant="contained" onClick={() => setStep(step + 1)}>
            {step === 0 ? "Continue" : "Next"}
          </Button>
        ) : (
          <Button
            variant="contained"
            color={mode === "switch" ? "warning" : "primary"}
            disabled={!complete || busy || (mode === "enter_again" && replacing)}
            onClick={() => void save()}
            startIcon={busy ? <CircularProgress size={16} /> : undefined}
          >
            {busy
              ? "Checking…"
              : movesPeople
                ? impact
                  ? mode === "switch"
                    ? "Switch app"
                    : "Check and save"
                  : "Check who reconnects"
                : "Check and save"}
          </Button>
        )}
      </DialogActions>
    </Surface>
  );
}
