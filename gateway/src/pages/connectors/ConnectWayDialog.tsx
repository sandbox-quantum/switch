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
  Divider,
  FormControl,
  FormControlLabel,
  FormLabel,
  IconButton,
  InputAdornment,
  Link,
  MenuItem,
  Radio,
  RadioGroup,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import {
  ArrowLeft,
  ArrowUpRight,
  Check,
  ClipboardPaste,
  Copy,
  ExternalLink,
  FileX,
  RotateCw,
  ShieldCheck,
  X,
} from "lucide-react";
import { Fragment, type ReactNode, useEffect, useRef, useState } from "react";
import type { ConnectLevel, ServiceConnection } from "@switch-console/switch-client/contracts/connectors";
import { connectorsClient } from "../../data/clients";
import { ApiError } from "../../data/gatewayCall";
import { GET_SWITCH_CONSOLE_URL } from "../templates/OpenInConsoleDialog";
import { AllowListSteps } from "./AllowListSteps";
import ConnectorIcon from "./ConnectorIcon";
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
  level,
  onClose,
  onDirect,
  onUseToken,
  onConnected,
}: {
  connection: ServiceConnection;
  workspaceId: string | null;
  /** The level to connect at, or null for the highest the service offers. */
  level: ConnectLevel | null;
  onClose: () => void;
  /** Leave for the vendor and come straight back to the connector's page. */
  onDirect: (choices: Record<string, string>) => Promise<void>;
  onUseToken: (() => void) | null;
  onConnected: () => void;
}) {
  const name = connection.name;
  const vendor = connection.publisher ?? name;
  const fields = connection.sign_in_choices ?? [];
  const manualOnly = connection.manual_sign_in && !connection.web_sign_in && fields.length === 0;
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
  const [openedVendor, setOpenedVendor] = useState(false);
  const autoStarted = useRef(false);
  const addressInputRef = useRef<HTMLInputElement | null>(null);

  const startManual = async () => {
    setBusy(true);
    setError(null);
    setStale(false);
    try {
      const started = await connectorsClient.startManualSignIn(connection.slug, choices, level);
      keepPending({ slug: connection.slug, ...started, startedAt: Date.now() });
      setAddress("");
      setStep({ at: "paste", ...started });
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  useEffect(() => {
    if (!manualOnly || step.at !== "choose" || autoStarted.current) return;
    autoStarted.current = true;
    void startManual();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [manualOnly, step.at]);

  const signIn = async () => {
    if (way === "direct") {
      setBusy(true);
      setError(null);
      setStale(false);
      try {
        await onDirect(choices);
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
      } finally {
        setBusy(false);
      }
      return;
    }
    await startManual();
  };

  const finish = async () => {
    if (step.at !== "paste") return;
    setStep({ ...step, at: "checking" });
    setError(null);
    try {
      await connectorsClient.finishManualSignIn(connection.slug, step.id, address);
      keepPending(null);
      onConnected();
    } catch (err) {
      setStep({ ...step, at: "paste" });
      if (err instanceof ApiError && (err.status === 404 || err.status === 410 || err.status >= 500)) {
        // This sign-in can't finish any more: only a new one can.
        keepPending(null);
        setStale(true);
        setError(
          err.status === 410 && err.message
            ? err.message
            : "This sign-in has ended. It expired, was declined, or a newer one replaced it. Start again.",
        );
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
      component="nav"
      aria-label="Other ways to connect"
      sx={{ flexWrap: "wrap", alignItems: "center", fontSize: 14 }}
    >
      {ways.map((way, index) => (
        <Fragment key={index}>
          {index > 0 && (
            <Typography component="span" aria-hidden="true" sx={{ color: "text.secondary" }}>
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
    const pasteFromClipboard = async () => {
      try {
        const text = await navigator.clipboard?.readText();
        if (text) setAddress(text.trim());
      } catch {
        addressInputRef.current?.focus();
      }
    };
    return (
      <Dialog open onClose={checking ? undefined : close} maxWidth="sm" fullWidth aria-labelledby="manual-title">
        <DialogTitle
          id="manual-title"
          sx={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 1.5, pb: 0.5 }}
        >
          <Box sx={{ display: "flex", alignItems: "center", gap: 1.5, minWidth: 0 }}>
            <ConnectorIcon slug={connection.slug} name={name} size="md" />
            <span>Connect {name}</span>
          </Box>
          <IconButton aria-label="Close" size="small" onClick={close} disabled={checking}>
            <X size={18} aria-hidden="true" />
          </IconButton>
        </DialogTitle>
        <DialogContent>
          <DialogContentText sx={{ mb: 2 }}>Complete these three steps to connect your account.</DialogContentText>
          <Stack component="ol" divider={<Divider component="li" aria-hidden="true" />} spacing={2} sx={{ m: 0, p: 0, listStyle: "none" }}>
            <StepItem
              number={1}
              active={!openedVendor}
              done={openedVendor}
              title={`Sign in to ${vendor}`}
              hint="Sign in and approve the requested permissions."
            >
              <Button
                variant={openedVendor ? "outlined" : "contained"}
                href={step.url}
                target="_blank"
                rel="noopener noreferrer"
                onClick={() => {
                  setOpenedVendor(true);
                  setTimeout(() => addressInputRef.current?.focus(), 0);
                }}
                endIcon={<ExternalLink size="0.9em" aria-hidden="true" />}
                sx={{ alignSelf: "flex-start" }}
              >
                Sign in to {vendor}
                <Typography component="span" sx={visuallyHidden}>
                  {" "}
                  (opens in a new tab)
                </Typography>
              </Button>
            </StepItem>
            <StepItem
              number={2}
              title="Copy the address"
              hint="After signing in, you'll see a page that doesn't load. This is expected. Copy the full address from your browser."
            >
              <BrowserExample />
            </StepItem>
            <StepItem number={3} active={openedVendor} title="Paste the address">
              <Stack spacing={1}>
                <TextField
                  inputRef={addressInputRef}
                  placeholder="http://127.0.0.1:…"
                  value={address}
                  onChange={(event) => setAddress(event.target.value)}
                  error={error !== null && !stale}
                  helperText={error && !stale ? error : undefined}
                  disabled={checking}
                  size="small"
                  fullWidth
                  slotProps={{
                    htmlInput: { "aria-label": "Paste the address" },
                    input: {
                      endAdornment: (
                        <InputAdornment position="end">
                          <Button
                            size="small"
                            disabled={checking}
                            onClick={() => void pasteFromClipboard()}
                            startIcon={<ClipboardPaste size={14} aria-hidden="true" />}
                            sx={{ minWidth: "auto", px: 1, py: 0.25 }}
                          >
                            Paste
                          </Button>
                        </InputAdornment>
                      ),
                    },
                  }}
                />
                <Stack direction="row" spacing={0.75} sx={{ alignItems: "flex-start" }}>
                  <ShieldCheck size={16} aria-hidden="true" style={{ flex: "none", marginTop: 2 }} />
                  <Typography variant="body2" sx={{ color: "text.secondary" }}>
                    Only paste an address from a sign-in you started here. Never send it to anyone, including other
                    Switch users. Valid for one use within 10 minutes.
                  </Typography>
                </Stack>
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
        {consoleLink && (
          <>
            <Divider />
            <Box sx={{ textAlign: "center", py: 1.5, px: 3 }}>
              <Typography variant="body2" sx={{ color: "text.secondary" }}>
                {connection.web_allow_list ? "Admin approval required?" : "Prefer 1-click sign-in?"}{" "}
                <Link href={consoleLink}>
                  Connect in Switch Console instead
                  <ArrowUpRight size="0.9em" aria-hidden="true" style={{ marginLeft: 2, verticalAlign: "-1px" }} />
                </Link>
                {" · "}
                <Link href={GET_SWITCH_CONSOLE_URL} target="_blank" rel="noreferrer">
                  Get Switch Console
                </Link>
              </Typography>
            </Box>
          </>
        )}
      </Dialog>
    );
  }

  if (manualOnly) {
    return (
      <Dialog open onClose={busy ? undefined : close} maxWidth="sm" fullWidth aria-labelledby="manual-start-title">
        <DialogTitle id="manual-start-title" sx={{ display: "flex", alignItems: "center", gap: 1.5 }}>
          <ConnectorIcon slug={connection.slug} name={name} size="md" />
          Connect {name}
        </DialogTitle>
        <DialogContent>
          {error ? (
            <Alert severity="error">{error}</Alert>
          ) : (
            <Stack direction="row" spacing={1.5} sx={{ alignItems: "center", py: 1 }}>
              <CircularProgress size={18} />
              <Typography variant="body2" sx={{ color: "text.secondary" }}>
                Preparing your {vendor} sign-in…
              </Typography>
            </Stack>
          )}
        </DialogContent>
        <DialogActions>
          <Button onClick={close} disabled={busy}>
            Cancel
          </Button>
          {error && (
            <Button variant="contained" onClick={() => void startManual()} disabled={busy}>
              Try again
            </Button>
          )}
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
                      <Typography sx={{ fontWeight: 600 }}>Sign in with a manual step</Typography>
                      <Typography variant="body2" sx={{ color: "text.secondary" }}>
                        No admin approval needed. Sign in, then copy one address back into Switch.
                      </Typography>
                    </Stack>
                  }
                />
              )}
              {connection.web_sign_in && (
                <FormControlLabel
                  value="direct"
                  sx={optionBox(way === "direct")}
                  control={<Radio sx={radioInBox} />}
                  label={
                    <Stack spacing={0.5}>
                      <Typography sx={{ fontWeight: 600 }}>Sign in directly</Typography>
                      <Typography variant="body2" sx={{ color: "text.secondary" }}>
                        {`Comes straight back here once your ${vendor} admin has approved Switch.`}
                      </Typography>
                    </Stack>
                  }
                />
              )}
            </RadioGroup>
          </FormControl>
          {otherWays}
          {showAdmin && connection.web_allow_list && (
            <Box sx={{ border: 1, borderColor: "divider", borderRadius: 1.25, p: 2 }}>
              <Typography sx={{ fontWeight: 600, mb: 1.5 }}>
                Send this to your {vendor} admin
              </Typography>
              <AllowListSteps name={name} allowList={connection.web_allow_list} workspaceId={null} />
            </Box>
          )}
          {consoleLink && (
            <Typography variant="body2" sx={{ color: "text.secondary" }}>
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

/** One numbered step of the manual sign-in: a short action, what it means,
 * and what to do there. */
function StepItem({
  number,
  active = false,
  done = false,
  title,
  hint,
  children,
}: {
  number: number;
  active?: boolean;
  done?: boolean;
  title: string;
  hint?: string;
  children: ReactNode;
}) {
  return (
    <Box component="li" sx={{ display: "flex", gap: 1.5 }}>
      <Box
        aria-hidden="true"
        sx={{
          flex: "none",
          width: 24,
          height: 24,
          borderRadius: "50%",
          bgcolor: done ? "success.main" : active ? "text.primary" : "action.hover",
          color: done ? "success.contrastText" : active ? "background.paper" : "text.primary",
          fontSize: 13,
          fontWeight: 600,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
        }}
      >
        {done ? <Check size={14} strokeWidth={2.5} /> : number}
      </Box>
      <Stack spacing={1} sx={{ flex: 1, minWidth: 0 }}>
        <Box>
          <Typography sx={{ fontWeight: 600 }}>{title}</Typography>
          {hint && (
            <Typography variant="body2" sx={{ color: "text.secondary" }}>
              {hint}
            </Typography>
          )}
        </Box>
        {children}
      </Stack>
    </Box>
  );
}

/** An example of the tab the vendor sends the browser to: its address bar,
 * marked, holding the address to copy, over the error the browser shows. */
function BrowserExample() {
  return (
    <Box aria-hidden="true" sx={{ border: 1, borderColor: "divider", borderRadius: 1.5, overflow: "hidden" }}>
      <Stack direction="row" spacing={1} sx={{ alignItems: "center", px: 1.25, py: 0.75, bgcolor: "action.hover" }}>
        <ArrowLeft size={14} />
        <RotateCw size={13} />
        <Box
          sx={{
            flex: 1,
            border: 1,
            borderColor: "warning.main",
            borderRadius: 1,
            bgcolor: "background.paper",
            px: 1,
            py: 0.25,
            fontSize: 13,
            fontFamily: "monospace",
          }}
        >
          http://127.0.0.1:…
        </Box>
        <Copy size={14} />
      </Stack>
      <Stack spacing={0.5} sx={{ alignItems: "center", py: 1.5, color: "text.secondary" }}>
        <FileX size={20} />
        <Typography variant="body2" sx={{ color: "text.secondary" }}>
          This site can't be reached
        </Typography>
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
