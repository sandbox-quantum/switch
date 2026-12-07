import {
  Alert,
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
import { useState } from "react";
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
  const otherWays = (
    <Stack direction="row" spacing={1.5} useFlexGap flexWrap="wrap" component="nav" aria-label="Other ways to connect">
      {connection.web_allow_list && (
        <Link component="button" type="button" onClick={() => setShowAdmin(!showAdmin)}>
          Admin approval instructions
        </Link>
      )}
      {onUseToken && (
        <Link component="button" type="button" onClick={onUseToken}>
          Use a token instead
        </Link>
      )}
      {consoleLink && <Link href={consoleLink}>Connect in Switch Console</Link>}
    </Stack>
  );

  if (step.at !== "choose") {
    const checking = step.at === "checking";
    return (
      <Dialog open onClose={checking ? undefined : close} maxWidth="sm" fullWidth>
        <DialogTitle>Sign in with a manual step</DialogTitle>
        <DialogContent>
          <Stack spacing={2.5} component="ol" sx={{ m: 0, pl: 2.5 }}>
            <li>
              <Stack spacing={1}>
                <DialogContentText>
                  Sign in at {vendor} and allow what Switch asks for.
                </DialogContentText>
                <Button
                  variant="contained"
                  href={step.url}
                  target="_blank"
                  rel="noopener noreferrer"
                  sx={{ alignSelf: "flex-start" }}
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
            </li>
            <li>
              <DialogContentText>
                Afterwards that tab shows a page that won't load, at an address starting 127.0.0.1. That's expected.
                Copy the whole address from the address bar.
              </DialogContentText>
            </li>
            <li>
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
            </li>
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
            <FormLabel id="connect-way">How to sign in</FormLabel>
            <RadioGroup aria-labelledby="connect-way" value={way} onChange={(event) => setWay(event.target.value as Way)}>
              {connection.manual_sign_in && (
                <FormControlLabel
                  value="manual"
                  control={<Radio />}
                  label={
                    <Stack sx={{ py: 0.75 }}>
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
                control={<Radio />}
                label={
                  <Stack sx={{ py: 0.75 }}>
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
            <AllowListSteps name={name} allowList={connection.web_allow_list} workspaceId={null} />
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

const visuallyHidden = {
  position: "absolute",
  width: 1,
  height: 1,
  overflow: "hidden",
  clip: "rect(0 0 0 0)",
  whiteSpace: "nowrap",
} as const;
