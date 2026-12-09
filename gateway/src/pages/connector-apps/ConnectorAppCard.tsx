import { Ellipsis } from "lucide-react";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  DialogActions,
  DialogContent,
  DialogTitle,
  Drawer,
  IconButton,
  Menu,
  MenuItem,
  Paper,
  Stack,
  Typography,
} from "@mui/material";
import { useState } from "react";
import {
  type ConnectorApp,
  type ConnectorAppCheck,
  type SavedConnectorApp,
  checkConnectorApp,
  importConnectorApp,
} from "../../data/api";
import { formatDate } from "../../theme/format";
import {
  actionLabel,
  attention,
  type CardAction,
  cardState,
  type CardState,
  changeBlocked,
  configuredSentence,
  grantCoverage,
  type MenuAction,
  menuActions,
  menuLabel,
  moveChecklist,
  notSetUpSentence,
  primaryAction,
  ownAppsSentence,
  readOnlySentence,
  secretSummary,
  setUpLine,
  stateLabel,
  usedBy,
} from "./connectorApps";
import RemoveDialog from "./RemoveDialog";
import { StepCard, StepCards } from "./StepCards";
import { useConnectorAppScope } from "./scope";
import SetupDialog, { SIDE_PANEL_PAPER, type SetupMode } from "./SetupDialog";
import UpdateSecretDialog from "./UpdateSecretDialog";

const CHIP_COLOR: Record<CardState, "success" | "default" | "warning"> = {
  ready: "success",
  not_set_up: "default",
  configured: "success",
  attention: "warning",
};

function errorText(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

function Row({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <Stack direction="row" spacing={2}>
      <Typography
        variant="body2"
        sx={{
          color: "text.secondary",
          width: 90,
          flexShrink: 0
        }}>
        {label}
      </Typography>
      <Typography variant="body2" sx={{ wordBreak: "break-all" }}>
        {children}
      </Typography>
    </Stack>
  );
}

/** Moving off configuration: copy in, remove the variable, restart. */
function ManageHereDialog({
  app,
  open,
  onClose,
  onImported,
}: {
  app: ConnectorApp;
  open: boolean;
  onClose: () => void;
  onImported: (imported: ConnectorApp) => void;
}) {
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const items = moveChecklist(app);

  const copy = async () => {
    setBusy(true);
    setError(null);
    try {
      onImported(await importConnectorApp(app.slug));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const firstOpen = items.findIndex((item) => !item.done);
  return (
    <Drawer anchor="right" open={open} onClose={onClose} slotProps={{ paper: { sx: SIDE_PANEL_PAPER } }}>
      <Box
        role="region"
        aria-label={`Move ${app.name} into Switch`}
        sx={{ display: "flex", flexDirection: "column", minHeight: "100%" }}
      >
        <DialogTitle>Move {app.name} into Switch</DialogTitle>
        <DialogContent>
          <Stack spacing={2}>
            <Typography variant="body2">
              It&apos;s the same app, kept in Switch instead of the configuration, so nobody is
              disconnected while you move it.
            </Typography>
            <StepCards>
              {items.map((item, index) => (
                <StepCard
                  key={item.title}
                  number={index + 1}
                  title={item.title}
                  state={item.done ? "done" : index === firstOpen ? "current" : "later"}
                  tag={item.onServer ? "Outside Switch" : null}
                >
                  <Typography variant="body2" sx={{
                    color: "text.secondary"
                  }}>
                    {item.text}
                  </Typography>
                  {index === 0 && !item.done && (
                    <Box>
                      <Button
                        size="small"
                        variant="contained"
                        disabled={busy}
                        onClick={() => void copy()}
                        startIcon={busy ? <CircularProgress size={14} /> : undefined}
                      >
                        Copy into Switch
                      </Button>
                    </Box>
                  )}
                </StepCard>
              ))}
            </StepCards>
            {error && <Alert severity="error">{error}</Alert>}
          </Stack>
        </DialogContent>
        <DialogActions sx={{ mt: "auto", borderTop: "1px solid var(--sw-border)" }}>
          <Button onClick={onClose}>Close</Button>
        </DialogActions>
      </Box>
    </Drawer>
  );
}

/**
 * One connector's app: is it working, and what to do next, with one obvious
 * button. Changes that disconnect people are apart from those that don't.
 */
export default function ConnectorAppCard({
  app,
  publicUrl,
  checkFailure,
  savedChecks,
  onCheckFailure,
  onChecked,
  onChanged,
}: {
  app: ConnectorApp;
  /** GATEWAY_PUBLIC_URL; while it is unset the vendor has nowhere to send people back. */
  publicUrl: string | null;
  checkFailure: string | null;
  /** What the checks said when the app was just saved from outside the card. */
  savedChecks: ConnectorAppCheck[] | null;
  onCheckFailure: (message: string | null) => void;
  /** After a check: the server keeps what the vendor said of the app, so the apps are read again. */
  onChecked: () => void;
  onChanged: (message: string) => void;
}) {
  const scope = useConnectorAppScope();
  const [menu, setMenu] = useState<HTMLElement | null>(null);
  const [setup, setSetup] = useState<SetupMode | null>(null);
  const [updating, setUpdating] = useState(false);
  const [removing, setRemoving] = useState(false);
  const [managing, setManaging] = useState(false);
  const [checks, setChecks] = useState<ConnectorAppCheck[] | null>(savedChecks);
  const [checking, setChecking] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const state = cardState(app, checkFailure);
  const needs = attention(app, checkFailure);
  const primary = primaryAction(app, checkFailure);
  const actions = menuActions(app);
  const summary = secretSummary(app);
  const blocked = changeBlocked(app, publicUrl);
  const setUp = setUpLine(app, formatDate);
  const readOnly = readOnlySentence(app);

  const check = async () => {
    setChecking(true);
    setError(null);
    try {
      const result = await checkConnectorApp(scope, app.slug);
      setChecks(result.checks);
      onCheckFailure(result.ok ? null : (result.checks.find((c) => !c.ok)?.message ?? null));
      onChecked();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setChecking(false);
    }
  };

  const run = (action: CardAction) => {
    if (action === "check") void check();
    else if (action === "set_up") setSetup("set_up");
    else if (action === "enter_again") setSetup("enter_again");
    else if (action === "manage_here") setManaging(true);
    else setUpdating(true);
  };

  const choose = (action: MenuAction) => {
    setMenu(null);
    if (action === "update_secret") setUpdating(true);
    else if (action === "switch_app") setSetup("switch");
    else setRemoving(true);
  };

  const saved = (message: string, result: SavedConnectorApp) => {
    setSetup(null);
    setUpdating(false);
    setChecks(result.checks.length > 0 ? result.checks : null);
    onCheckFailure(null);
    onChanged(message);
  };

  return (
    <Paper variant="outlined" sx={{ p: 2 }} data-testid={`connector-app-${app.slug}`}>
      <Stack spacing={1.25}>
        <Stack direction="row" spacing={1} sx={{
          alignItems: "center"
        }}>
          <Typography variant="subtitle1" sx={{ flexGrow: 1, fontWeight: 600 }}>
            {app.name}
          </Typography>
          <Chip
            size="small"
            color={CHIP_COLOR[state]}
            label={
              state === "not_set_up" && app.server_app === true
                ? "Using Switch's app"
                : stateLabel(state)
            }
          />
        </Stack>

        {state === "not_set_up" && (
          <Typography variant="body2" sx={{
            color: "text.secondary"
          }}>
            {notSetUpSentence(app)}
          </Typography>
        )}
        {app.source === "configuration" && (
          <Typography variant="body2" sx={{
            color: "text.secondary"
          }}>
            {configuredSentence(app)}
            {app.setup_blocked ? ` ${app.setup_blocked}` : ""}
          </Typography>
        )}
        {needs && <Alert severity={needs.cause === "stale" ? "info" : "warning"}>{needs.sentence}</Alert>}
        {readOnly && <Alert severity="warning">{readOnly}</Alert>}
        {needs?.cause === "saved_ignored" && app.saved_client_id && (
          <Row label="Saved here">{app.saved_client_id}</Row>
        )}

        {app.client_id && <Row label="Client ID">{app.client_id}</Row>}
        {app.fields.slug && <Row label="App">{app.fields.slug}</Row>}
        {summary && <Row label="Secret">{summary}</Row>}
        {setUp && (
          <Typography variant="body2" sx={{
            color: "text.secondary"
          }}>
            {setUp}
          </Typography>
        )}
        {app.source !== "none" && (
          <Typography variant="body2" sx={{
            color: "text.secondary"
          }}>
            {usedBy(app)}
          </Typography>
        )}
        {app.kind === "github_app" && grantCoverage(app) && (
          <Typography variant="body2" data-testid="github-grant-coverage" sx={{
            color: "text.secondary"
          }}>
            Agents&apos; grants name repositories on {grantCoverage(app)}. Wherever this App is
            installed with them, they work.
          </Typography>
        )}
        {ownAppsSentence(app) && (
          <Typography variant="body2" sx={{
            color: "text.secondary"
          }}>
            {ownAppsSentence(app)}
          </Typography>
        )}
        {app.install_url && state !== "not_set_up" && (
          <Typography variant="body2" sx={{
            color: "text.secondary"
          }}>
            People install the App at {app.install_url}
          </Typography>
        )}

        {checks && (
          <Stack spacing={0.5}>
            {checks.map((c) => (
              <Alert key={c.name} severity={c.ok ? "success" : "error"} variant="outlined">
                {c.message}
                {c.note && (
                  <Typography variant="body2" sx={{ mt: 0.5 }}>
                    <strong>Note:</strong> {c.note}
                  </Typography>
                )}
              </Alert>
            ))}
          </Stack>
        )}
        {error && <Alert severity="error">{error}</Alert>}

        <Stack direction="row" spacing={1} sx={{
          justifyContent: "flex-end"
        }}>
          {primary && (
            <Button
              variant={primary === "check" ? "outlined" : "contained"}
              disabled={checking || (blocked && primary !== "check")}
              onClick={() => run(primary)}
              startIcon={checking ? <CircularProgress size={16} /> : undefined}
            >
              {actionLabel(app, primary)}
            </Button>
          )}
          {actions.length > 0 && (
            <IconButton aria-label={`More for ${app.name}`} onClick={(e) => setMenu(e.currentTarget)}>
              <Ellipsis size="1em" />
            </IconButton>
          )}
        </Stack>
      </Stack>

      <Menu anchorEl={menu} open={menu !== null} onClose={() => setMenu(null)}>
        {actions.map((action) => (
          <MenuItem
            key={action}
            disabled={blocked && action !== "remove"}
            onClick={() => choose(action)}
            sx={action === "remove" ? { color: "error.main" } : undefined}
          >
            {menuLabel(app, action)}
          </MenuItem>
        ))}
      </Menu>

      {setup && (
        <SetupDialog
          app={app}
          publicUrl={publicUrl}
          mode={setup}
          open
          onClose={() => setSetup(null)}
          onSaved={(result) => saved(`${app.name} is ready.`, result)}
          notice={null}
        />
      )}
      {updating && (
        <UpdateSecretDialog
          app={app}
          open
          onClose={() => setUpdating(false)}
          onSaved={(result) =>
            saved(`${app.name}'s secret is updated. Nobody was disconnected.`, result)
          }
        />
      )}
      {removing && (
        <RemoveDialog
          app={app}
          open
          onClose={() => setRemoving(false)}
          onRemoved={() => {
            setRemoving(false);
            onChanged(`${app.name}'s app is removed.`);
          }}
        />
      )}
      {managing && (
        <ManageHereDialog
          app={app}
          open
          onClose={() => setManaging(false)}
          onImported={() => onChanged(`${app.name} is copied into Switch.`)}
        />
      )}
    </Paper>
  );
}
