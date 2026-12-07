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
  FormControl,
  FormControlLabel,
  FormLabel,
  Link,
  MenuItem,
  Radio,
  RadioGroup,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { Fragment, type ReactNode, useState } from "react";
import { ApiError, finishManualSignIn, type ServiceConnection, startManualSignIn } from "../../data/api";
import { GET_SWITCH_CONSOLE_URL } from "../templates/OpenInConsoleDialog";
import { AllowListSteps } from "./AllowListSteps";
import { consoleConnectorsLink, initialChoices } from "./connectorProfile";

type Way = "manual" | "direct";

/** Where the manual step stands: choosing, waiting for the pasted address,
 * checking it. */
type Step = { at: "choose" } | { at: "paste"; id: string; url: string } | { at: "checking"; id: string; url: string };

// A manual sign-in waiting for its pasted address, kept for this tab so a
// reload comes back to the paste step rather than losing the sign-in.
const PENDING_KEY = "switch.manualSignIn";
// As long as Core keeps the sign-in open.
const PENDING_MS = 10 * 60 * 1000;

type Pending = { slug: string; id: string; url: string; startedAt: number };

/** The manual sign-in this tab started for `slug` and hasn't finished, while
 * it can still be finished. */
export function pendingManualSignIn(slug: string): Pending | null {
  let kept: Partial<Pending> | null;
  try {
    kept = JSON.parse(sessionStorage.getItem(PENDING_KEY) ?? "null") as Partial<Pending> | null;
  } catch {
    return null;
  }
  if (
    kept === null ||
    kept.slug !== slug ||
    typeof kept.id !== "string" ||
    typeof kept.url !== "string" ||
    typeof kept.startedAt !== "number" ||
    Date.now() - kept.startedAt > PENDING_MS
  ) {
    return null;
  }
  return kept as Pending;
}

function keepPending(pending: Pending | null): void {
  if (pending === null) sessionStorage.removeItem(PENDING_KEY);
  else sessionStorage.setItem(PENDING_KEY, JSON.stringify(pending));
}

/**
 * Connecting a service whose vendor sends a web sign-in back to Switch only
 * once its admin has approved Switch. The person picks the vendor's site
 * (where it asks) and how to sign in: with a manual step (the vendor sends the
 * browser to an address on this computer, which they paste back, needing no
 * admin), or directly (once their admin has approved Switch). The other ways
 * in sit below: the admin's steps, a token where the service takes one, and
 * Switch Console.
 */
export default function ConnectWayDialog({
  connection,
  workspaceId,
  onClose,
  onDirect,
  onUseToken,
  onConnected,
}: {
  connection: ServiceConnection;
  workspaceId: string | null;
  onClose: () => void;
  /** Leave for the vendor and come straight back to the connector's page. */
  onDirect: (choices: Record<string, string>) => Promise<void>;
  onUseToken: (() => void) | null;
  onConnected: () => void;
}) {
  const name = connection.name;
  const vendor = connection.publisher ?? name;
  const fields = connection.sign_in_choices ?? [];
  const [choices, setChoices] = useState<Record<string, string>>(() => initialChoices(connection));
  const [way, setWay] = useState<Way>(connection.manual_sign_in ? "manual" : "direct");
  const [step, setStep] = useState<Step>(() => {
    const pending = pendingManualSignIn(connection.slug);
    return pending === null ? { at: "choose" } : { at: "paste", id: pending.id, url: pending.url };
  });
  const [showAdmin, setShowAdmin] = useState(false);
  const [address, setAddress] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The sign-in is gone (expired, or replaced by a newer one): only a new
  // one can go on.
  const [stale, setStale] = useState(false);

  const signIn = async () => {
    setBusy(true);
    setError(null);
    setStale(false);
    try {
      if (way === "direct") {
        await onDirect(choices);
        return;
      }
      const started = await startManualSignIn(connection.slug, choices);
      keepPending({ slug: connection.slug, ...started, startedAt: Date.now() });
      setAddress("");
      setStep({ at: "paste", ...started });
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const finish = async () => {
    if (step.at !== "paste") return;
    setStep({ ...step, at: "checking" });
    setError(null);
    try {
      await finishManualSignIn(connection.slug, step.id, address);
      keepPending(null);
      onConnected();
    } catch (err) {
      setStep({ ...step, at: "paste" });
      if (err instanceof ApiError && (err.status === 404 || err.status === 410)) {
        keepPending(null);
        setStale(true);
        setError("That sign-in has expired, or a newer one replaced it. Start again.");
      } else {
        setError(err instanceof Error ? err.message : String(err));
      }
    }
  };

  const close = () => {
    keepPending(null);
    onClose();
  };

  const consoleLink = workspaceId ? consoleConnectorsLink(workspaceId, window.location.origin) : null;
  const ways: ReactNode[] = [];
  if (connection.web_allow_list)
    ways.push(
      <Link key="admin" component="button" type="button" aria-expanded={showAdmin} onClick={() => setShowAdmin(!showAdmin)}>
        Admin approval instructions
      </Link>,
    );
  if (onUseToken)
    ways.push(
      <Link key="token" component="button" type="button" onClick={onUseToken}>
        Use a token instead
      </Link>,
    );
  if (consoleLink)
    ways.push(
      <Link key="console" href={consoleLink}>
        Connect in Switch Console
      </Link>,
    );
  const otherWays = (
    <Stack
      direction="row"
      spacing={1.25}
      useFlexGap
      flexWrap="wrap"
      alignItems="center"
      component="nav"
      aria-label="Other ways to connect"
      sx={{ fontSize: 14 }}
    >
      {ways.map((way, index) => (
        <Fragment key={index}>
          {index > 0 && (
            <Typography component="span" color="text.secondary" aria-hidden="true">
              ·
            </Typography>
          )}
          {way}
        </Fragment>
      ))}
    </Stack>
  );

  if (step.at !== "choose") {
    const checking = step.at === "checking";
    return (
      <Dialog open onClose={checking ? undefined : close} maxWidth="sm" fullWidth>
        <DialogTitle>Sign in with a manual step</DialogTitle>
        <DialogContent>
          <Stack spacing={2.5} component="ol" sx={{ m: 0, p: 0, listStyle: "none" }}>
            <StepItem number={1}>
              <Stack spacing={1.25}>
                <DialogContentText>Sign in at {vendor} and allow what Switch asks for.</DialogContentText>
                <Button
                  variant="contained"
                  href={step.url}
                  target="_blank"
                  rel="noopener noreferrer"
                  sx={{ alignSelf: "flex-start", minHeight: 44 }}
                >
                  Open {vendor} sign-in
                  <Typography component="span" sx={visuallyHidden}>
                    {" "}
                    (opens in a new tab)
                  </Typography>
                </Button>
                {consoleLink && (
                  <Typography variant="body2" color="text.secondary">
                    {vendor} says your admin hasn't approved Switch? <Link href={consoleLink}>Connect in Switch Console</Link>{" "}
                    instead.
                  </Typography>
                )}
              </Stack>
            </StepItem>
            <StepItem number={2}>
              <Stack direction="row" spacing={2} alignItems="flex-start">
                <DialogContentText sx={{ flex: 1 }}>
                  Afterwards that tab shows a page that won't load, at an address starting 127.0.0.1. That's expected.
                  Copy the whole address from the address bar.
                </DialogContentText>
                <PageThatWontLoad />
              </Stack>
            </StepItem>
            <StepItem number={3}>
              <Stack spacing={1}>
                <TextField
                  label="Paste the address here"
                  value={address}
                  onChange={(event) => setAddress(event.target.value)}
                  error={error !== null && !stale}
                  helperText={
                    error && !stale
                      ? error
                      : "Only paste an address from a sign-in you started here just now. Switch will never ask you to send it to anyone. It works once, for 10 minutes."
                  }
                  disabled={checking}
                  fullWidth
                  autoFocus
                />
                {stale && error && (
                  <Alert
                    severity="warning"
                    action={
                      <Button color="inherit" size="small" onClick={() => void signIn()}>
                        Start again
                      </Button>
                    }
                  >
                    {error}
                  </Alert>
                )}
              </Stack>
            </StepItem>
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button onClick={close} disabled={checking}>
            Cancel
          </Button>
          <Button variant="contained" onClick={() => void finish()} disabled={checking || address.trim() === ""}>
            {checking && <CircularProgress size={16} sx={{ mr: 1 }} />}
            {checking ? `Connecting ${name}…` : "Connect"}
          </Button>
        </DialogActions>
      </Dialog>
    );
  }

  return (
    <Dialog open onClose={busy ? undefined : onClose} maxWidth="sm" fullWidth>
      <DialogTitle>Connect {name}</DialogTitle>
      <DialogContent>
        <Stack spacing={2.5}>
          <DialogContentText>Choose how to connect your {vendor} account.</DialogContentText>
          {fields.map((field) => (
            <TextField
              key={field.name}
              select
              label={field.label}
              helperText={field.help ?? undefined}
              value={choices[field.name] ?? ""}
              onChange={(event) => setChoices({ ...choices, [field.name]: event.target.value })}
            >
              {(field.choices ?? []).map((choice) => (
                <MenuItem key={choice} value={choice}>
                  {choice}
                </MenuItem>
              ))}
            </TextField>
          ))}
          <FormControl>
            <FormLabel id="connect-way" sx={{ mb: 1.25, color: "text.primary", fontWeight: 500 }}>
              How to sign in
            </FormLabel>
            <RadioGroup
              aria-labelledby="connect-way"
              value={way}
              onChange={(event) => setWay(event.target.value as Way)}
              sx={{ gap: 1.25 }}
            >
              {connection.manual_sign_in && (
                <FormControlLabel
                  value="manual"
                  sx={optionBox(way === "manual")}
                  control={<Radio sx={radioInBox} />}
                  label={
                    <Stack spacing={0.5}>
                      <Typography fontWeight={600}>Sign in with a manual step</Typography>
                      <Typography variant="body2" color="text.secondary">
                        No admin approval needed. Sign in, then copy one address back into Switch.
                      </Typography>
                    </Stack>
                  }
                />
              )}
              <FormControlLabel
                value="direct"
                disabled={!connection.web_sign_in}
                sx={optionBox(way === "direct")}
                control={<Radio sx={radioInBox} />}
                label={
                  <Stack spacing={0.5}>
                    <Typography fontWeight={600}>Sign in directly</Typography>
                    <Typography variant="body2" color="text.secondary">
                      {connection.web_sign_in
                        ? `Comes straight back here once your ${vendor} admin has approved Switch.`
                        : "Not available on this server."}
                    </Typography>
                  </Stack>
                }
              />
            </RadioGroup>
          </FormControl>
          {otherWays}
          {showAdmin && connection.web_allow_list && (
            <Box sx={{ border: 1, borderColor: "divider", borderRadius: 1.25, p: 2 }}>
              <Typography fontWeight={600} sx={{ mb: 1.5 }}>
                Send this to your {vendor} admin
              </Typography>
              <AllowListSteps name={name} allowList={connection.web_allow_list} workspaceId={null} />
            </Box>
          )}
          {consoleLink && (
            <Typography variant="body2" color="text.secondary">
              Don't have Switch Console?{" "}
              <Link href={GET_SWITCH_CONSOLE_URL} target="_blank" rel="noreferrer">
                Get Switch Console
              </Link>
            </Typography>
          )}
          {error && <Alert severity="error">{error}</Alert>}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} disabled={busy}>
          Cancel
        </Button>
        <Button variant="contained" onClick={() => void signIn()} disabled={busy}>
          {busy && <CircularProgress size={16} sx={{ mr: 1 }} />}
          Sign in at {vendor}
        </Button>
      </DialogActions>
    </Dialog>
  );
}

/** A sign-in way to pick, drawn as a box: outlined darker when picked. The
 * border width changes, so the padding makes up for it and nothing moves. */
function optionBox(picked: boolean) {
  return {
    m: 0,
    alignItems: "flex-start",
    border: picked ? 2 : 1,
    borderColor: picked ? "text.primary" : "divider",
    borderRadius: 1.25,
    p: picked ? "13px 15px" : "14px 16px",
    "&.Mui-disabled": { opacity: 0.6 },
  } as const;
}

const radioInBox = { p: 0, mt: "2px", mr: 1.5 } as const;

/** One numbered step of the manual sign-in. */
function StepItem({ number, children }: { number: number; children: ReactNode }) {
  return (
    <Box component="li" sx={{ display: "flex", gap: 1.75 }}>
      <Box
        aria-hidden="true"
        sx={{
          flex: "none",
          width: 28,
          height: 28,
          borderRadius: "50%",
          bgcolor: "text.primary",
          color: "background.paper",
          fontSize: 14,
          fontWeight: 600,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
        }}
      >
        {number}
      </Box>
      <Box sx={{ flex: 1, minWidth: 0 }}>{children}</Box>
    </Box>
  );
}

/** A small picture of the browser tab that won't load, its address bar
 * marked: what to copy from. */
function PageThatWontLoad() {
  return (
    <Box
      aria-hidden="true"
      sx={{ flex: "none", width: 150, border: 1, borderColor: "divider", borderRadius: 1, overflow: "hidden", bgcolor: "background.paper" }}
    >
      <Box sx={{ height: 18, bgcolor: "action.hover", display: "flex", alignItems: "center", px: 0.75 }}>
        <Box sx={{ flex: 1, height: 10, borderRadius: 999, border: 2, borderColor: "warning.main" }} />
      </Box>
      <Stack spacing={0.75} sx={{ p: 1.25 }}>
        <Box sx={{ height: 8, width: "70%", bgcolor: "action.selected", borderRadius: 0.5 }} />
        <Box sx={{ height: 6, width: "50%", bgcolor: "action.hover", borderRadius: 0.5 }} />
      </Stack>
    </Box>
  );
}

const visuallyHidden = {
  position: "absolute",
  width: 1,
  height: 1,
  overflow: "hidden",
  clip: "rect(0 0 0 0)",
  whiteSpace: "nowrap",
} as const;
