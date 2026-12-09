import { X } from "lucide-react";
import {
  Alert,
  AlertTitle,
  Box,
  Button,
  Checkbox,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  FormControlLabel,
  IconButton,
  TextField,
  Typography,
} from "@mui/material";
import { useEffect, useId, useRef, useState } from "react";
import { useAuth } from "../../data/AuthContext";
import {
  ApiError,
  type CloudKind,
  type OwnOrganization,
  accountDeletionCheck,
  deleteMyAccount,
  resetTestAccount,
} from "../../data/api";

/** How often a deletion or reset still removing the cloud machine is asked
 * again, by itself; when the dialog says it's taking longer than usual; and
 * when it stops asking and offers Try again, the account kept. */
export const WAIT_POLL_MS = 5_000;
export const WAIT_SLOW_MS = 3 * 60_000;
export const WAIT_LIMIT_MS = 10 * 60_000;

interface Props {
  open: boolean;
  email: string;
  /** `reset`: the test-server variant, which wipes everything the account owns, as Console's does. */
  mode: "delete" | "reset";
  onClose: () => void;
}

type Check =
  | { state: "checking" }
  | { state: "refused"; reason: string }
  | {
      state: "clear";
      cloud: CloudKind;
      cloudCount: number;
      movedRecently: boolean;
      /** Only this person is in them: offered to delete with the account. */
      organizations: OwnOrganization[];
      /** What each choice would be refused with, when one would. */
      refusalKeeping: string | null;
      refusalWithOrganizations: string | null;
    }
  // The check itself failed: the deletion still refuses whatever it would
  // have, so the form stays, saying the check didn't happen.
  | { state: "unchecked"; error: string };

/** Where confirming has got to. */
type Run =
  | { state: "idle" }
  // The cloud machine is being removed; the account goes once it has.
  | { state: "waiting"; slow: boolean }
  // Asked for too long without finishing: nothing more was deleted.
  | { state: "stopped" }
  // Gone; `endSessionUrl` is where the browser goes for WorkOS to end the
  // AuthKit session it stood on.
  | { state: "done"; endSessionUrl: string | null };

function messageOf(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

/** "Acme", "Acme and Beta", "Acme, Beta and Gamma". */
function listed(names: string[]): string {
  if (names.length <= 1) return names.join("");
  return `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
}

/** The person's own word for what they have: a v2 box, or a v1 device (the
 * dashboard's word for a machine). */
function cloudWord(cloud: CloudKind): string | null {
  if (cloud === "box") return "Switch Cloud box";
  if (cloud === "cloud_machine") return "cloud device";
  return null;
}

/** Deleting your own account, confirmed by typing its email, since an
 * account made through single sign-on has no password to ask for. Whatever
 * the deletion would refuse with, the dialog says on opening, in place of the
 * form; anything that changes in between, the deletion still refuses, and its
 * reason shows the same way.
 *
 * The account's cloud machine goes first, and the account only once it has:
 * while it is being removed the dialog asks again by itself, with no second
 * press and no Cancel (it can't be stopped half-way), and after
 * `WAIT_LIMIT_MS` it stops, says the account is kept, and offers Try again.
 * Once the account is gone this browser is signed out like any other
 * sign-out. */
export default function DeleteAccountDialog({ open, email, mode, onClose }: Props) {
  const reset = mode === "reset";
  const { finishSignOut } = useAuth();
  const descriptionId = useId();
  const closeRef = useRef<HTMLButtonElement>(null);
  const [check, setCheck] = useState<Check>({ state: "checking" });
  const [typed, setTyped] = useState("");
  const [sendingNow, setSendingNow] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [run, setRun] = useState<Run>({ state: "idle" });
  // Ticked by default: an organization left with no members has nobody to run it.
  const [withOrganizations, setWithOrganizations] = useState(true);
  // Read by `confirm` itself, so two presses before a render cannot both send.
  const sending = useRef(false);
  // The dialog stays open while it waits; a closed one stops asking.
  const stillOpen = useRef(open);
  stillOpen.current = open;

  // Asked afresh on every opening: becoming the last admin, or no longer
  // being it, happens elsewhere.
  useEffect(() => {
    if (!open) return;
    let current = true;
    setCheck({ state: "checking" });
    setTyped("");
    setError(null);
    setRun({ state: "idle" });
    setWithOrganizations(true);
    accountDeletionCheck(mode)
      .then((found) => {
        if (!current) return;
        const offered = reset ? [] : found.organizations;
        // Refused only when no choice would go ahead; otherwise the form
        // stays and says which choice is refused, and why.
        const refused =
          offered.length === 0
            ? found.refusal
            : found.refusal !== null && found.refusalWithOrganizations !== null
              ? found.refusalWithOrganizations
              : null;
        setCheck(
          refused === null
            ? {
                state: "clear",
                cloud: found.cloud,
                cloudCount: found.cloudCount,
                movedRecently: found.movedRecently,
                organizations: offered,
                refusalKeeping: offered.length === 0 ? null : found.refusal,
                refusalWithOrganizations: found.refusalWithOrganizations,
              }
            : { state: "refused", reason: refused },
        );
      })
      .catch((err) => {
        if (current) setCheck({ state: "unchecked", error: messageOf(err) });
      });
    return () => {
      current = false;
    };
  }, [open, mode, reset]);

  const machine = check.state === "clear" ? cloudWord(check.cloud) : null;
  // A box in each workspace they use: then the copy speaks of all of them.
  const several = check.state === "clear" && check.cloud === "box" && check.cloudCount > 1;
  const busy = sendingNow || run.state === "waiting";
  const matches = typed.trim().toLowerCase() === email.toLowerCase();
  const organizations = check.state === "clear" ? check.organizations : [];
  const offered = organizations.length > 0;
  const deletingOrganizations = offered && withOrganizations;
  // What the chosen way would be refused with, said beside the choice.
  const choiceRefusal =
    check.state !== "clear" || !offered
      ? null
      : withOrganizations
        ? check.refusalWithOrganizations
        : check.refusalKeeping;
  const canConfirm =
    (check.state === "clear" || check.state === "unchecked") &&
    choiceRefusal === null &&
    matches &&
    !busy;

  const confirm = async () => {
    if (!canConfirm || sending.current) return;
    sending.current = true;
    setSendingNow(true);
    setError(null);
    const confirmed = typed.trim();
    const started = Date.now();
    let removing = false;
    try {
      for (;;) {
        const progress = reset
          ? await resetTestAccount(confirmed)
          : await deleteMyAccount(confirmed, deletingOrganizations);
        if (progress.finished) {
          setRun({ state: "done", endSessionUrl: progress.endSessionUrl });
          return;
        }
        const waited = Date.now() - started;
        if (waited >= WAIT_LIMIT_MS) {
          setRun({ state: "stopped" });
          return;
        }
        removing = true;
        setRun({ state: "waiting", slow: waited >= WAIT_SLOW_MS });
        await new Promise((resolve) => setTimeout(resolve, WAIT_POLL_MS));
        if (!stillOpen.current) return;
      }
    } catch (err) {
      // A refusal, something that changed since the dialog opened, takes the
      // form's place as the check's would; anything else shows under it.
      if (err instanceof ApiError && err.status === 409) {
        setRun({ state: "idle" });
        setCheck({ state: "refused", reason: err.message });
      } else if (removing) {
        // Lost touch while it waited: the account is kept, and Try again
        // carries on from where it got to.
        setRun({ state: "stopped" });
      } else {
        setRun({ state: "idle" });
        setError(messageOf(err));
      }
    } finally {
      sending.current = false;
      setSendingNow(false);
    }
  };

  const close = () => {
    if (busy) return;
    if (run.state === "done") {
      // The account and its cookie are already gone: only what the browser
      // holds is left to clear, and the AuthKit session to end at WorkOS.
      finishSignOut({ endSessionUrl: run.endSessionUrl, notice: null });
      return;
    }
    onClose();
  };

  const title =
    run.state === "done"
      ? reset
        ? "Your test account is reset"
        : "Your account has been deleted"
      : run.state === "waiting"
        ? reset
          ? "Resetting your test account…"
          : "Deleting your account…"
        : run.state === "stopped"
          ? reset
            ? "We couldn't finish resetting your test account"
            : "We couldn't finish deleting your account"
          : reset
            ? "Reset your test account"
            : "Delete your account?";
  const yourMachine = several ? "cloud boxes" : (machine ?? "Switch Cloud");

  return (
    <Dialog
      open={open}
      onClose={close}
      maxWidth="xs"
      fullWidth
      aria-describedby={descriptionId}
      slotProps={{
        // Back to "checking" once closed, so reopening never shows the last
        // answer before the new one arrives.
        transition: {
          onEntering: () => closeRef.current?.focus(),
          onExited: () => setCheck({ state: "checking" }),
        },
        paper: { sx: { borderRadius: "16px" } },
      }}
    >
      {/* The design system's modal, as `ConfirmDialog` draws it. */}
      <DialogTitle sx={{ fontSize: "1.0625rem", fontWeight: 600, pt: 3, pr: 8, pb: 0.5 }}>
        {title}
      </DialogTitle>
      <IconButton
        ref={closeRef}
        aria-label="Close"
        onClick={close}
        disabled={busy}
        sx={{ position: "absolute", top: 16, right: 16, width: 36, height: 36 }}
      >
        <X size={18} />
      </IconButton>
      <DialogContent sx={{ pb: 3 }}>
        {run.state === "done" ? (
          <DialogContentText id={descriptionId} sx={{ fontSize: "0.875rem", lineHeight: "20px" }}>
            {reset
              ? `${email} no longer has an account. Closing this signs you out.`
              : `${machine ? `Your ${several ? "cloud boxes" : machine} and files have been removed. ` : ""}Thanks for using Switch. Closing this signs you out.`}
          </DialogContentText>
        ) : run.state === "waiting" ? (
          <Box
            id={descriptionId}
            role="status"
            sx={{ display: "flex", alignItems: "flex-start", gap: 1.5, py: 1 }}
          >
            <CircularProgress size={18} sx={{ flexShrink: 0, mt: 0.25 }} />
            <Typography variant="body2" sx={{
              color: "text.secondary"
            }}>
              {run.slow
                ? `Still removing your ${yourMachine}. This can take a few minutes. Nothing else is deleted until ${several ? "they're" : "it's"} gone.`
                : `Removing your ${yourMachine} and files first. This usually takes about a minute. You can keep this window open.`}
            </Typography>
          </Box>
        ) : run.state === "stopped" ? (
          <DialogContentText id={descriptionId} sx={{ fontSize: "0.875rem", lineHeight: "20px" }}>
            {`Your account hasn't been ${reset ? "reset" : "deleted"} yet, because your ${yourMachine} ${several ? "aren't" : "isn't"} fully removed. Try again to finish. If it keeps happening, contact support.`}
          </DialogContentText>
        ) : check.state === "checking" ? (
          <Box
            id={descriptionId}
            role="status"
            sx={{ display: "flex", alignItems: "center", gap: 1.5, py: 1 }}
          >
            <CircularProgress size={18} />
            <Typography variant="body2" sx={{
              color: "text.secondary"
            }}>
              Checking whether your account can be deleted…
            </Typography>
          </Box>
        ) : check.state === "refused" ? (
          <Alert id={descriptionId} severity="warning" sx={{ mt: 1, overflowWrap: "anywhere" }}>
            <AlertTitle>You can't delete your account yet</AlertTitle>
            {check.reason}
          </Alert>
        ) : (
          <>
            <Box id={descriptionId}>
              {reset ? (
                <DialogContentText sx={{ fontSize: "0.875rem", lineHeight: "20px" }}>
                  {`For test accounts only. Everything ${email} has here is wiped: messaging app installs are disconnected, and its agents, devices, rooms, workspaces and organization are deleted, then the account itself. Signing in again with it starts as someone new. This can't be undone.`}
                </DialogContentText>
              ) : (
                <>
                  <DialogContentText sx={{ fontSize: "0.875rem", lineHeight: "20px" }}>
                    This permanently deletes your Switch account.
                  </DialogContentText>
                  {machine ? (
                    <>
                      <DialogContentText sx={{ fontSize: "0.875rem", lineHeight: "20px", mt: 1.5 }}>
                        <strong>
                          {several
                            ? "Your cloud boxes in all your workspaces, and all their files, will be removed,"
                            : `Your ${machine} and all its files will be removed,`}
                        </strong>{" "}
                        along with your agents and their AI sign-ins. This can't be undone.
                      </DialogContentText>
                      {check.state === "clear" && check.movedRecently && (
                        <DialogContentText
                          sx={{ fontSize: "0.875rem", lineHeight: "20px", mt: 1.5 }}
                        >
                          A copy of your files kept from before your move to a cloud box is deleted
                          soon after.
                        </DialogContentText>
                      )}
                      <DialogContentText sx={{ fontSize: "0.875rem", lineHeight: "20px", mt: 1.5 }}>
                        Save anything you want to keep first, for example to GitHub.
                      </DialogContentText>
                    </>
                  ) : (
                    <DialogContentText sx={{ fontSize: "0.875rem", lineHeight: "20px", mt: 1.5 }}>
                      This can't be undone.
                    </DialogContentText>
                  )}
                </>
              )}
            </Box>
            {offered && (
              <OrganizationChoice
                organizations={organizations}
                checked={withOrganizations}
                disabled={busy}
                onChange={setWithOrganizations}
                refusal={choiceRefusal}
              />
            )}
            {check.state === "unchecked" && (
              <Alert severity="warning" sx={{ mt: 2, overflowWrap: "anywhere" }}>
                Couldn't check beforehand whether your account can be deleted ({check.error}). If
                something stands in the way, deleting it will say what.
              </Alert>
            )}
            <TextField
              fullWidth
              size="small"
              label={`Type ${email} to confirm`}
              value={typed}
              onChange={(e) => setTyped(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.nativeEvent.isComposing) void confirm();
              }}
              disabled={busy}
              autoComplete="off"
              sx={{ mt: 2.5 }}
            />
            {error && (
              <Alert severity="error" sx={{ mt: 2, overflowWrap: "anywhere" }}>
                {error}
              </Alert>
            )}
          </>
        )}
      </DialogContent>
      {/* No buttons while it waits: it can't be stopped half-way. */}
      {run.state !== "waiting" && (
        <DialogActions sx={{ px: 3, py: 2, borderTop: "1px solid var(--sw-border)" }}>
          {/* Named apart from the close icon, which is "Close". */}
          {run.state === "done" || check.state === "refused" ? (
            <Button variant="outlined" onClick={close}>
              {run.state === "done" ? "Done" : "OK"}
            </Button>
          ) : run.state === "stopped" ? (
            <>
              <Button variant="outlined" onClick={close}>
                Close
              </Button>
              <Button
                variant="contained"
                onClick={() => {
                  setRun({ state: "idle" });
                  void confirm();
                }}
              >
                Try again
              </Button>
            </>
          ) : (
            <>
              <Button variant="outlined" onClick={close} disabled={busy}>
                Cancel
              </Button>
              <Button
                variant="contained"
                color="error"
                onClick={() => void confirm()}
                disabled={!canConfirm}
                loading={sendingNow}
                // Busy, the button keeps its colour, as in `ConfirmDialog`.
                sx={{
                  "&.MuiButton-loading": {
                    backgroundColor: "var(--sw-destructive)",
                    color: "var(--sw-destructive-foreground)",
                    opacity: 0.85,
                  },
                }}
              >
                {reset ? "Reset test account" : "Delete account"}
              </Button>
            </>
          )}
        </DialogActions>
      )}
    </Dialog>
  );
}

/** Deleting the organizations only this person is in along with the account,
 * ticked by default. Left unticked, each stays with no members, for support
 * to delete later. */
function OrganizationChoice({
  organizations,
  checked,
  disabled,
  onChange,
  refusal,
}: {
  organizations: OwnOrganization[];
  checked: boolean;
  disabled: boolean;
  onChange: (checked: boolean) => void;
  refusal: string | null;
}) {
  const names = organizations.map((o) => o.name);
  const one = organizations.length === 1;
  const workspaces = organizations.flatMap((o) => o.workspaces);
  return (
    <Box
      sx={{
        mt: 2,
        p: 1.5,
        border: "1px solid var(--sw-border)",
        borderRadius: "12px",
      }}
    >
      <FormControlLabel
        sx={{ alignItems: "flex-start", m: 0 }}
        control={
          <Checkbox
            checked={checked}
            disabled={disabled}
            onChange={(e) => onChange(e.target.checked)}
            size="small"
            sx={{ p: 0, mr: 1.25, mt: "1px" }}
          />
        }
        label={
          <Typography variant="body2" sx={{ fontWeight: 600 }}>
            {one ? `Also delete ${names[0]}` : `Also delete ${listed(names)}`}
          </Typography>
        }
      />
      <Typography
        variant="body2"
        sx={{
          color: "text.secondary",
          mt: 0.75,
          pl: 3.5
        }}>
        {checked
          ? `You're the only member of ${one ? "this organization" : "these organizations"}. ${
              workspaces.length > 0
                ? `${workspaces.length === 1 ? "Its workspace" : "Their workspaces"} (${listed(workspaces)}), `
                : ""
            }rooms, agents and messaging apps are deleted too, along with ${
              one ? "its" : "their"
            } sign-in. If you use ${one ? "it" : "them"} with Switch Trust, ${
              one ? "it's" : "they're"
            } removed there as well.`
          : `${listed(names)} ${one ? "stays" : "stay"}, with no members and nobody to manage ${
              one ? "it" : "them"
            }. Contact support to delete ${one ? "it" : "them"} later.`}
      </Typography>
      {refusal !== null && (
        <Alert severity="warning" sx={{ mt: 1.5, overflowWrap: "anywhere" }}>
          {refusal}
        </Alert>
      )}
    </Box>
  );
}
