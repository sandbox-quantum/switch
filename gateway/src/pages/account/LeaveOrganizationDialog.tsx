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
  Typography,
} from "@mui/material";
import { useEffect, useId, useRef, useState } from "react";
import { useNavigate } from "react-router";
import { useAuth } from "../../data/AuthContext";
import type { LeavePreview, LeaveWorkspace } from "@switch-console/switch-client/contracts/account";
import { type OwnedBelongings, ownedRefusal } from "@switch-console/switch-client/contracts/workspace";
import { accountClient } from "../../data/clients";
import { ApiError } from "../../data/gatewayCall";
import { handedOverSummary } from "../workspace/memberRemoval";

interface Props {
  organization: { id: string; name: string };
  /** After leaving, once the page has followed the session: the
   * organization's name, for the page to say so. */
  onLeft: (organizationName: string) => void;
  onClose: () => void;
}

type Preview =
  | { state: "loading" }
  | { state: "failed"; error: string }
  | { state: "ready"; preview: LeavePreview };

/** Where confirming has got to. `left`: gone from the organization, with a
 * warning to read before the page moves on. */
type Run = { state: "idle" } | { state: "sending" } | { state: "left"; warning: string };

function messageOf(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

/** "a", "a and b", "a, b and c". */
function listed(names: string[]): string {
  if (names.length <= 1) return names.join("");
  return `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
}

function counted(count: number, one: string, many: string): string {
  return `${count} ${count === 1 ? one : many}`;
}

/** What leaving deletes, which needs its own confirmation; nothing when the
 * person owns none of it. */
export function deletedParts(owned: OwnedBelongings): string[] {
  const parts: string[] = [];
  if (owned.agents.length > 0) {
    parts.push(
      `your ${owned.agents.length === 1 ? "agent" : "agents"} ${listed(owned.agents)}`,
    );
  }
  if (owned.machines > 0) {
    parts.push(counted(owned.machines, "connected device", "connected devices"));
  }
  if (owned.cloud_boxes === 1) parts.push("your Switch Cloud box and its files");
  else if (owned.cloud_boxes > 1) {
    parts.push(`your ${owned.cloud_boxes} Switch Cloud boxes and their files`);
  }
  return parts;
}

function WorkspaceLine({ workspace }: { workspace: LeaveWorkspace }) {
  const heir = workspace.handed_over_to;
  return (
    <Typography component="li" variant="body2">
      <strong>{workspace.name}</strong>
      {heir === null
        ? ": no admin is left there to receive what you own, so it stays yours."
        : `: what you own there passes to ${heir.name} (${heir.email}).`}
    </Typography>
  );
}

/** Leaving an organization you belong to, from the Account page or your own
 * row on its Users page. On opening it reads what leaving would do now (the
 * workspaces you leave and who receives what you own in each, what would be
 * deleted, and whether leaving is refused) and shows only that answer.
 * Anything to delete needs its own tick before Leave can be pressed. Once
 * left, the session the server moved is read again, and the page follows it:
 * leaving the organization you're in takes you to wherever the session now
 * stands, another organization's workspace or onboarding. Mounted only while
 * open. */
export default function LeaveOrganizationDialog({ organization, onLeft, onClose }: Props) {
  const { session, refresh } = useAuth();
  const navigate = useNavigate();
  const descriptionId = useId();
  const closeRef = useRef<HTMLButtonElement>(null);
  const [preview, setPreview] = useState<Preview>({ state: "loading" });
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [run, setRun] = useState<Run>({ state: "idle" });
  // Read by `confirm` itself, so two presses before a render cannot both send.
  const sending = useRef(false);
  // Whether the session stood in this organization before leaving; read
  // before the session is read again.
  const wasCurrent = useRef(false);

  useEffect(() => {
    let current = true;
    accountClient.leavePreview(organization.id)
      .then((found) => current && setPreview({ state: "ready", preview: found }))
      .catch((err) => current && setPreview({ state: "failed", error: messageOf(err) }));
    return () => {
      current = false;
    };
  }, [organization.id]);

  const ready = preview.state === "ready" ? preview.preview : null;
  const toDelete = ready === null ? [] : deletedParts(ready.belongings);
  const needsDeletion = toDelete.length > 0;
  const busy = run.state === "sending";
  const canConfirm =
    ready !== null && ready.refusal === null && (!needsDeletion || deleting) && !busy;

  const follow = () => {
    if (wasCurrent.current) navigate("/");
    onLeft(organization.name);
  };

  const confirm = async () => {
    if (!canConfirm || sending.current) return;
    sending.current = true;
    setRun({ state: "sending" });
    setError(null);
    wasCurrent.current = session?.tenant?.organization_id === organization.id;
    try {
      const result = await accountClient.leaveOrganization(organization.id, needsDeletion && deleting);
      await refresh();
      if (result.warning !== null) {
        setRun({ state: "left", warning: result.warning });
        return;
      }
      follow();
    } catch (err) {
      setRun({ state: "idle" });
      const owned = ownedRefusal(err);
      if (owned !== null && ready !== null) {
        // What they own changed since the dialog opened: the list follows,
        // and the deletion is asked for again.
        setPreview({ state: "ready", preview: { ...ready, belongings: owned } });
        setDeleting(false);
        setError(messageOf(err));
      } else if (err instanceof ApiError && err.status === 409 && ready !== null) {
        setPreview({ state: "ready", preview: { ...ready, refusal: messageOf(err) } });
      } else {
        setError(`${messageOf(err)} You can try again.`);
        // Something confirmed for deletion may already be gone: what stands
        // now is read again, and the deletion asked for again if still due.
        setDeleting(false);
        accountClient.leavePreview(organization.id)
          .then((found) => setPreview({ state: "ready", preview: found }))
          .catch((reread) =>
            setError(
              (said) =>
                `${said ?? ""} What leaving would do now couldn't be read again: ${messageOf(reread)}`,
            ),
          );
      }
    } finally {
      sending.current = false;
    }
  };

  const close = () => {
    if (busy) return;
    if (run.state === "left") {
      follow();
      return;
    }
    onClose();
  };

  // Said only where someone receives it: with no heir anywhere it stays yours.
  const anyHeir = ready?.workspaces.some((w) => w.handed_over_to !== null) ?? false;
  const handed = ready === null || !anyHeir ? "" : handedOverSummary(ready.belongings.handed_over);
  const connections = ready?.belongings.service_connections ?? 0;
  const kept = ready?.belongings.rooms_kept ?? 0;

  return (
    <Dialog
      open
      onClose={close}
      maxWidth="xs"
      fullWidth
      aria-describedby={descriptionId}
      slotProps={{
        transition: { onEntering: () => closeRef.current?.focus() },
        paper: { sx: { borderRadius: "16px" } },
      }}
    >
      {/* The design system's modal, as `ConfirmDialog` draws it. */}
      <DialogTitle sx={{ fontSize: "1.0625rem", fontWeight: 600, pt: 3, pr: 8, pb: 0.5 }}>
        {run.state === "left" ? `You left ${organization.name}` : `Leave ${organization.name}?`}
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
        {run.state === "left" ? (
          <Alert id={descriptionId} severity="warning" sx={{ mt: 1, overflowWrap: "anywhere" }}>
            {run.warning}
          </Alert>
        ) : preview.state === "loading" ? (
          <Box
            id={descriptionId}
            role="status"
            sx={{ display: "flex", alignItems: "center", gap: 1.5, py: 1 }}
          >
            <CircularProgress size={18} />
            <Typography variant="body2" sx={{ color: "text.secondary" }}>
              Checking what leaving would do…
            </Typography>
          </Box>
        ) : preview.state === "failed" ? (
          <Alert id={descriptionId} severity="error" sx={{ mt: 1, overflowWrap: "anywhere" }}>
            Couldn't check what leaving {organization.name} would do: {preview.error}
          </Alert>
        ) : (
          <>
            <Box id={descriptionId}>
              <DialogContentText sx={{ fontSize: "0.875rem", lineHeight: "20px" }}>
                You'll no longer be part of {organization.name}. Its admins can invite you back.
              </DialogContentText>
              {preview.preview.workspaces.length > 0 && (
                <>
                  <DialogContentText sx={{ fontSize: "0.875rem", lineHeight: "20px", mt: 1.5 }}>
                    You also leave its workspaces, and lose your API keys and connector sign-ins
                    there:
                  </DialogContentText>
                  <Box component="ul" sx={{ m: 0, mt: 0.5, pl: 2.5 }}>
                    {preview.preview.workspaces.map((workspace) => (
                      <WorkspaceLine key={workspace.id} workspace={workspace} />
                    ))}
                  </Box>
                </>
              )}
              {(handed !== "" || connections > 0) && (
                <DialogContentText sx={{ fontSize: "0.875rem", lineHeight: "20px", mt: 1.5 }}>
                  {handed !== "" && `What passes on: ${handed}.`}
                  {handed !== "" && connections > 0 && " "}
                  {connections > 0 &&
                    `${counted(connections, "connected service is", "connected services are")} disconnected.`}
                </DialogContentText>
              )}
              {kept > 0 && (
                <DialogContentText sx={{ fontSize: "0.875rem", lineHeight: "20px", mt: 1.5 }}>
                  {kept === 1
                    ? "A room you started stays as it is, with the people in it; the organization's admins can manage it."
                    : `${kept} rooms you started stay as they are, with the people in them; the organization's admins can manage them.`}
                </DialogContentText>
              )}
              {preview.preview.linked && (
                <DialogContentText sx={{ fontSize: "0.875rem", lineHeight: "20px", mt: 1.5 }}>
                  If you use {organization.name} with Switch Trust, you're removed from it there as
                  well.
                </DialogContentText>
              )}
            </Box>
            {needsDeletion && preview.preview.refusal === null && (
              <Box sx={{ mt: 2, p: 1.5, border: "1px solid var(--sw-border)", borderRadius: "12px" }}>
                <FormControlLabel
                  sx={{ alignItems: "flex-start", m: 0 }}
                  control={
                    <Checkbox
                      checked={deleting}
                      disabled={busy}
                      onChange={(e) => setDeleting(e.target.checked)}
                      size="small"
                      sx={{ p: 0, mr: 1.25, mt: "1px" }}
                    />
                  }
                  label={
                    <Typography variant="body2" sx={{ fontWeight: 600 }}>
                      Also delete {listed(toDelete)}
                    </Typography>
                  }
                />
                <Typography variant="body2" sx={{ color: "text.secondary", mt: 0.75, pl: 3.5 }}>
                  {toDelete.length === 1
                    ? "It can't stay once you've left, so leaving deletes it. This can't be undone."
                    : "They can't stay once you've left, so leaving deletes them. This can't be undone."}
                </Typography>
              </Box>
            )}
            {preview.preview.refusal !== null && (
              <Alert severity="warning" sx={{ mt: 2, overflowWrap: "anywhere" }}>
                <AlertTitle>You can't leave {organization.name} yet</AlertTitle>
                {preview.preview.refusal}
              </Alert>
            )}
            {error && (
              <Alert severity="error" sx={{ mt: 2, overflowWrap: "anywhere" }}>
                {error}
              </Alert>
            )}
          </>
        )}
      </DialogContent>
      <DialogActions sx={{ px: 3, py: 2, borderTop: "1px solid var(--sw-border)" }}>
        {run.state === "left" ? (
          <Button variant="outlined" onClick={close}>
            Continue
          </Button>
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
              loading={busy}
              // Busy, the button keeps its colour, as in `ConfirmDialog`.
              sx={{
                "&.MuiButton-loading": {
                  backgroundColor: "var(--sw-destructive)",
                  color: "var(--sw-destructive-foreground)",
                  opacity: 0.85,
                },
              }}
            >
              Leave
            </Button>
          </>
        )}
      </DialogActions>
    </Dialog>
  );
}
