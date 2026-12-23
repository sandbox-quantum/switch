import { ExternalLink } from "lucide-react";
import {
  Alert,
  AlertTitle,
  Box,
  Button,
  Checkbox,
  CircularProgress,
  DialogActions,
  DialogContent,
  FormControlLabel,
  InputAdornment,
  Link,
  Radio,
  RadioGroup,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useEffect, useState } from "react";
import type { CurrentOrganization } from "@switch-console/switch-client/contracts/workspace";
import { workspaceClient } from "../../data/clients";
import type {
  ConnectorAppScope,
  CreatedGitHubApp,
} from "@switch-console/switch-client/contracts/connectors";
import { connectorsClient } from "../../data/clients";
import {
  githubAppName,
  githubAppNameTag,
  isGitHubLogin,
  manifestSummary,
  onlyOwnerName,
  organizationHint,
  ownerMismatch,
  TAKES_OVER_NOTE,
} from "./connectorApps";

/** Where a started manifest waits for GitHub to send the person back. */
const PENDING_KEY = "switch.github-app-manifest";

interface Pending {
  state: string;
  scope: ConnectorAppScope;
  service: string;
  organization: string | null;
  startedAt: number;
}

// GitHub's code lasts an hour; a setup older than that can't finish.
const PENDING_FOR_MS = 60 * 60_000;

/** The setup this tab started, if it is one that can still finish. */
function readPending(scope: ConnectorAppScope): Pending | null {
  const raw = window.sessionStorage.getItem(PENDING_KEY);
  if (raw === null) return null;
  let pending: Partial<Pending>;
  try {
    pending = JSON.parse(raw) as Partial<Pending>;
  } catch {
    window.sessionStorage.removeItem(PENDING_KEY);
    return null;
  }
  if (
    pending.scope !== scope ||
    typeof pending.state !== "string" ||
    typeof pending.service !== "string" ||
    typeof pending.startedAt !== "number" ||
    (pending.organization !== null && typeof pending.organization !== "string")
  )
    return null;
  window.sessionStorage.removeItem(PENDING_KEY);
  return Date.now() - pending.startedAt > PENDING_FOR_MS ? null : (pending as Pending);
}

function randomState(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(24));
  return btoa(String.fromCharCode(...bytes)).replace(/[+/=]/g, "");
}

/** Post the manifest to GitHub's form, leaving this page for GitHub's. */
function postToGitHub(action: string, state: string, manifest: Record<string, unknown>): void {
  const form = document.createElement("form");
  form.method = "post";
  form.action = `${action}?state=${encodeURIComponent(state)}`;
  const input = document.createElement("input");
  input.type = "hidden";
  input.name = "manifest";
  input.value = JSON.stringify(manifest);
  form.appendChild(input);
  document.body.appendChild(form);
  form.submit();
}

/** The address GitHub sends the person back to: this page, without a code from before. */
function returnAddress(): string {
  const url = new URL(window.location.href);
  // Coming back must not reopen the setup dialog it left from.
  for (const name of ["code", "state", "set_up", "setup", "app"]) url.searchParams.delete(name);
  url.hash = "";
  return url.toString();
}

/**
 * One-click setup's first screen: whose account the App goes on, and what
 * Switch asks GitHub for. The button leaves for GitHub's form, filled in.
 */
export function GitHubOneClick({
  service,
  scope,
  publicUrl,
  takesOver,
  onByHand,
  onCancel,
}: {
  service: string;
  scope: ConnectorAppScope;
  publicUrl: string;
  /** An organization's App replacing Switch's, which its people are connected through. */
  takesOver: boolean;
  onByHand: () => void;
  onCancel: () => void;
}) {
  const [owner, setOwner] = useState<"account" | "organization">("account");
  const [organization, setOrganization] = useState("");
  // A private App: ticked to start with for an organization, not for a person.
  const [onlyOwner, setOnlyOwner] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const orgName = organization.trim();
  // An organization's App is named for the Switch organization it is for.
  const [switchOrganization, setSwitchOrganization] = useState<CurrentOrganization | null>(null);
  useEffect(() => {
    if (scope !== "organization") return;
    workspaceClient.currentOrganization()
      .then(setSwitchOrganization)
      .catch((err) => setError(err instanceof Error ? err.message : String(err)));
  }, [scope]);
  // New for each App made: GitHub keeps a deleted App's name for a while.
  const [nameTag] = useState(githubAppNameTag);
  const appName =
    scope === "server"
      ? githubAppName(publicUrl, null, nameTag)
      : switchOrganization === null
        ? "…"
        : githubAppName(publicUrl, switchOrganization, nameTag);
  const ready = (owner === "account" || isGitHubLogin(orgName)) && (scope === "server" || switchOrganization !== null);

  const create = async () => {
    setBusy(true);
    setError(null);
    try {
      const state = randomState();
      const form = await connectorsClient.startGitHubAppManifest(scope, service, {
        redirect_url: returnAddress(),
        organization: owner === "organization" ? orgName : null,
        only_owner: onlyOwner,
        name_tag: nameTag,
      });
      const pending: Pending = {
        state,
        scope,
        service,
        organization: owner === "organization" ? orgName : null,
        startedAt: Date.now(),
      };
      window.sessionStorage.setItem(PENDING_KEY, JSON.stringify(pending));
      postToGitHub(form.action, state, form.manifest);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setBusy(false);
    }
  };

  return (
    <>
      <DialogContent>
        <Stack spacing={2} sx={{ pt: 1 }}>
          <Typography variant="body1" sx={{ color: "text.secondary" }}>
            Switch fills in GitHub&apos;s form for you. Check it there and click Create. Switch
            saves the keys itself.
          </Typography>
          <Box>
            <Typography variant="body2" sx={{ fontWeight: 600 }}>
              Who owns the App?
            </Typography>
            <RadioGroup
              value={owner}
              onChange={(_, value) => {
                setOwner(value as "account" | "organization");
                setOnlyOwner(value === "organization");
              }}
            >
              <FormControlLabel
                value="account"
                control={<Radio size="small" />}
                label="My GitHub account"
              />
              <FormControlLabel
                value="organization"
                control={<Radio size="small" />}
                label="An organization"
              />
            </RadioGroup>
            {owner === "organization" && (
              <Box sx={{ pl: 4, pt: 0.5 }}>
                <TextField
                  size="small"
                  fullWidth
                  placeholder="acme"
                  helperText={organizationHint(orgName)}
                  value={organization}
                  autoComplete="off"
                  error={orgName !== "" && !isGitHubLogin(orgName)}
                  onChange={(event) => setOrganization(event.target.value)}
                  slotProps={{
                    htmlInput: { "aria-label": "Organization", spellCheck: false },
                    input: {
                      startAdornment: (
                        <InputAdornment position="start" sx={{ mr: 0 }}>
                          github.com/
                        </InputAdornment>
                      ),
                    },
                    formHelperText: { sx: { mx: 0 } },
                  }}
                />
              </Box>
            )}
            <FormControlLabel
              sx={{ mt: 1 }}
              control={
                <Checkbox
                  size="small"
                  checked={onlyOwner}
                  onChange={(event) => setOnlyOwner(event.target.checked)}
                />
              }
              label={`${onlyOwnerName(owner, orgName)} can install it`}
            />
          </Box>
          <Box
            component="dl"
            sx={{ m: 0, border: 1, borderColor: "divider", borderRadius: 1.5, px: 1.5 }}
          >
            {manifestSummary(appName, onlyOwner ? onlyOwnerName(owner, orgName) : "Any account").map((row) => (
              <Box
                key={row.label}
                sx={{
                  display: "grid",
                  gridTemplateColumns: "10rem minmax(0, 1fr)",
                  columnGap: 1.5,
                  py: 1,
                  "& + &": { borderTop: 1, borderColor: "divider" },
                }}
              >
                <Typography component="dt" variant="body2" sx={{ color: "text.secondary" }}>
                  {row.label}
                </Typography>
                <Typography component="dd" variant="body2" sx={{ m: 0 }}>
                  {row.value}
                </Typography>
              </Box>
            ))}
          </Box>
          {takesOver && <Alert severity="warning">{TAKES_OVER_NOTE}</Alert>}
          {error && <Alert severity="error">{error}</Alert>}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Link component="button" type="button" onClick={onByHand} sx={{ mr: "auto", ml: 1 }}>
          Set up by hand instead
        </Link>
        <Button onClick={onCancel} disabled={busy}>
          Cancel
        </Button>
        <Button
          variant="contained"
          disabled={!ready || busy}
          onClick={() => void create()}
          endIcon={busy ? <CircularProgress size={16} /> : <ExternalLink size={16} />}
        >
          Create on GitHub
        </Button>
      </DialogActions>
    </>
  );
}

/** What coming back from GitHub came to, for the panel of the app it was for. */
export type GitHubReturn = { service: string } & (
  | { kind: "saving" }
  | { kind: "done"; created: CreatedGitHubApp; asked: string | null }
  | { kind: "failed"; message: string }
);

// A setup this browser has no record of can only have been GitHub's.
const GITHUB_SERVICE = "github";

/**
 * Back from GitHub with a code: trade it for the App's keys and save them,
 * once, and say how that went. Only a code that comes back with the state
 * this browser sent is used, so nobody else's App can be slipped in.
 */
export function useGitHubManifestReturn(
  scope: ConnectorAppScope,
  onSaved: () => void,
): [GitHubReturn | null, () => void] {
  const [shown, setShown] = useState<GitHubReturn | null>(null);

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const code = params.get("code");
    const state = params.get("state");
    if (code === null || state === null) return;
    const pending = readPending(scope);
    window.history.replaceState(null, "", returnAddress());
    if (pending === null) {
      setShown({
        service: GITHUB_SERVICE,
        kind: "failed",
        message:
          "This setup was started in another tab or over an hour ago, so Switch can't save it. If GitHub made the App, delete it in GitHub's Developer settings and start again here.",
      });
      return;
    }
    const service = pending.service;
    if (pending.state !== state) {
      setShown({
        service,
        kind: "failed",
        message:
          "GitHub sent back a different setup from the one started here, so nothing was saved. Start again.",
      });
      return;
    }
    setShown({ service, kind: "saving" });
    connectorsClient.convertGitHubAppManifest(scope, service, code).then(
      ({ created }) => {
        setShown({ service, kind: "done", created, asked: pending.organization });
        onSaved();
      },
      (err: unknown) =>
        setShown({ service, kind: "failed", message: err instanceof Error ? err.message : String(err) }),
    );
  }, [scope, onSaved]);

  return [shown, () => setShown(null)];
}

/** How saving the App GitHub made went, at the top of its panel. */
export function GitHubReturnNotice({ shown }: { shown: GitHubReturn }) {
  if (shown.kind === "saving")
    return (
      <Alert severity="info" icon={<CircularProgress size={18} />} data-testid="github-return">
        Saving the App GitHub made…
      </Alert>
    );
  if (shown.kind === "failed")
    return (
      <Alert severity="error" data-testid="github-return">
        <AlertTitle>GitHub isn&apos;t set up</AlertTitle>
        {shown.message}
      </Alert>
    );
  const mismatch = ownerMismatch(shown.asked, shown.created.owner);
  return (
    <Stack spacing={1.5} data-testid="github-return">
      <Alert severity="success">
        <AlertTitle>GitHub is set up</AlertTitle>
        {shown.created.name} was created on {shown.created.owner} and saved. People can connect GitHub
        now.
        <Box sx={{ mt: 0.75 }}>
          <Link href={shown.created.html_url} target="_blank" rel="noreferrer">
            View on GitHub <ExternalLink size={12} style={{ verticalAlign: "middle" }} />
          </Link>
        </Box>
      </Alert>
      {mismatch && <Alert severity="warning">{mismatch}</Alert>}
    </Stack>
  );
}
