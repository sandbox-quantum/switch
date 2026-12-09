import { Check, ChevronDown, ChevronRight, Copy } from "lucide-react";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Collapse,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  IconButton,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { useEffect, useState } from "react";
import {
  createEnrollmentCode,
  type EnrollmentCode,
  enrollCommand,
  installCommand,
  MAX_MACHINE_DESCRIPTION,
  MAX_MACHINE_NAME,
} from "../../data/management";
import { MONO_SX, formatDate } from "../../theme/format";

function CopyBlock({ text, label }: { text: string; label: string }) {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    await navigator.clipboard.writeText(text);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  };
  return (
    <Stack
      direction="row"
      spacing={1}
      sx={{
        alignItems: "center",
        p: 1.5,
        borderRadius: 1,
        bgcolor: "action.hover"
      }}>
      <Typography component="code" sx={{ ...MONO_SX, flexGrow: 1, wordBreak: "break-all" }}>
        {text}
      </Typography>
      <Tooltip title={copied ? "Copied!" : label}>
        <IconButton size="small" aria-label={label} onClick={copy}>
          {copied ? <Check size={18} style={{ color: "var(--mui-palette-success-main)" }} /> : <Copy size={18} />}
        </IconButton>
      </Tooltip>
    </Stack>
  );
}

const START_COMMAND = "switch-agent-controller install-service";

/** Said when Switch refuses other devices without giving its reason. */
const NO_REMOTE_DEVICES = "Other devices can't reach this Switch, so none can be added here.";

/**
 * Adds a device in two steps: name it, then run the one command that installs
 * its agent controller and enrolls it. The one-time enrollment code is issued
 * when the dialog opens and shown once: closing discards it, and a new open
 * issues a new one. The name and description go into the commands, so the
 * device enrolls with them.
 *
 * Where Switch says no other device could reach it (Switch Console runs it,
 * or its public address is a loopback one), the dialog says why above both
 * steps.
 */
export default function AddMachineDialog({
  open,
  onClose,
}: {
  open: boolean;
  onClose: () => void;
}) {
  const [enrollment, setEnrollment] = useState<EnrollmentCode | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [step, setStep] = useState<"name" | "install">("name");
  const [otherWays, setOtherWays] = useState(false);
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");

  const nameError =
    name.trim().length > MAX_MACHINE_NAME ? `At most ${MAX_MACHINE_NAME} characters.` : null;
  const descriptionError =
    description.trim().length > MAX_MACHINE_DESCRIPTION
      ? `At most ${MAX_MACHINE_DESCRIPTION} characters.`
      : null;

  // A server from before `remote_devices` says nothing, and gets the commands.
  const refusal =
    enrollment?.remote_devices?.supported === false ? enrollment.remote_devices : null;

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    setEnrollment(null);
    setError(null);
    setStep("name");
    setOtherWays(false);
    setName("");
    setDescription("");
    createEnrollmentCode()
      .then((issued) => {
        if (!cancelled) setEnrollment(issued);
      })
      .catch((err: unknown) => {
        if (!cancelled) setError(err instanceof Error ? err.message : String(err));
      });
    return () => {
      cancelled = true;
    };
  }, [open]);

  const machine = { name, description };

  return (
    <Dialog open={open} onClose={onClose} maxWidth="sm" fullWidth>
      <DialogTitle>
        Add a device
        <Typography variant="body2" sx={{
          color: "text.secondary"
        }}>
          {step === "name" ? "Step 1 of 2 · Name it" : "Step 2 of 2 · Install it"}
        </Typography>
      </DialogTitle>
      <DialogContent>
        <Stack spacing={2}>
          {error && <Alert severity="error">Could not issue an enrollment code: {error}</Alert>}
          {refusal && <Alert severity="warning">{refusal.reason ?? NO_REMOTE_DEVICES}</Alert>}
          {step === "name" ? (
            <>
              <DialogContentText>
                Add a computer or VM to run your agents on. Your devices connect to
                Switch via the agent controller CLI.
              </DialogContentText>
              <TextField
                label="Name (optional)"
                value={name}
                onChange={(e) => setName(e.target.value)}
                error={nameError !== null}
                helperText={nameError ?? "Defaults to the device's host name."}
                size="small"
                fullWidth
                autoFocus
              />
              <TextField
                label="Description (optional)"
                value={description}
                onChange={(e) => setDescription(e.target.value)}
                error={descriptionError !== null}
                helperText={descriptionError ?? "What the device is for, e.g. the build box in the office."}
                size="small"
                fullWidth
              />
            </>
          ) : !enrollment ? (
            !error && <CircularProgress size={24} />
          ) : (
            <>
              {enrollment.server_url ? (
                <Box>
                  <DialogContentText sx={{ mb: 1.5 }}>
                    Paste this in a terminal on the device you&apos;re adding.
                  </DialogContentText>
                  <Typography variant="subtitle2" gutterBottom>
                    Install CLI, enroll and start
                  </Typography>
                  <CopyBlock
                    text={installCommand(enrollment.server_url, enrollment.code, machine)}
                    label="Copy install command"
                  />
                  <Typography variant="caption" sx={{
                    color: "text.secondary"
                  }}>
                    Installs the controller and runs it as a background service. Needs Linux or
                    macOS and Node 22.13+.
                  </Typography>
                </Box>
              ) : (
                <Alert severity="warning">
                  Switch does not say where its API is, so no enrollment command can be
                  shown. Set <code>GATEWAY_PUBLIC_URL</code> in Switch&apos;s configuration to its
                  API address, or enroll with{" "}
                  <code>switch-agent-controller enroll --server &lt;Switch API URL&gt; --code</code>{" "}
                  and the code below. This page&apos;s address is not it.
                </Alert>
              )}
              <Box>
                {enrollment.server_url && (
                  <Button
                    size="small"
                    onClick={() => setOtherWays((shown) => !shown)}
                    aria-expanded={otherWays}
                    startIcon={otherWays ? <ChevronDown size={16} /> : <ChevronRight size={16} />}
                  >
                    Other ways to enroll
                  </Button>
                )}
                <Collapse in={otherWays || !enrollment.server_url} unmountOnExit>
                  <Stack spacing={2} sx={{ mt: 1 }}>
                    {enrollment.server_url && (
                      <Box>
                        <Typography variant="subtitle2" gutterBottom>
                          CLI already installed
                        </Typography>
                        <CopyBlock
                          text={enrollCommand(enrollment.server_url, enrollment.code, machine)}
                          label="Copy enroll command"
                        />
                        <Typography
                          variant="caption"
                          component="p"
                          sx={{
                            color: "text.secondary",
                            my: 0.5
                          }}>
                          Then start it:
                        </Typography>
                        <CopyBlock text={START_COMMAND} label="Copy start command" />
                        <Typography variant="caption" sx={{
                          color: "text.secondary"
                        }}>
                          If the device reaches Switch at another address, change{" "}
                          <code>--server</code>.
                        </Typography>
                      </Box>
                    )}
                    <Box>
                      <Typography variant="subtitle2" gutterBottom>
                        Code only
                      </Typography>
                      <CopyBlock text={enrollment.code} label="Copy code" />
                    </Box>
                  </Stack>
                </Collapse>
              </Box>
              <Typography variant="caption" sx={{
                color: "text.secondary"
              }}>
                The code works once, until {formatDate(enrollment.expires_at)}. Device not showing
                up? Run <code>switch-agent-controller doctor</code> on it.
              </Typography>
            </>
          )}
        </Stack>
      </DialogContent>
      <DialogActions>
        {step === "name" ? (
          <>
            <Button onClick={onClose}>Cancel</Button>
            <Button
              variant="contained"
              disabled={nameError !== null || descriptionError !== null}
              onClick={() => setStep("install")}
            >
              Continue
            </Button>
          </>
        ) : (
          <>
            <Button onClick={() => setStep("name")}>Back</Button>
            <Button variant="contained" onClick={onClose}>
              Done
            </Button>
          </>
        )}
      </DialogActions>
    </Dialog>
  );
}
