import { CirclePause, ExternalLink, TriangleAlert } from "lucide-react";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Link,
  Stack,
  Typography,
} from "@mui/material";
import { Link as RouterLink } from "react-router";
import { type ReactNode, useCallback, useEffect, useRef, useState } from "react";
import {
  checkServiceGrant,
  dropServiceGrantRepositories,
  type GrantReach,
  type GrantRepository,
  type MissingReason,
  type ServiceGrant,
} from "../../data/api";

/** The repositories shown on a card before "+N more". */
export const CHIPS_SHOWN = 2;

function repositoryLabel(repository: Pick<GrantRepository, "id" | "name">): string {
  return repository.name ?? `repository ${repository.id}`;
}

function ownerOf(repository: GrantRepository): string {
  return repository.name?.split("/")[0] ?? "its account";
}

/** The state chip's words; null for a grant that reaches all it chose. */
export function reachLabel(state: GrantReach["state"]): string | null {
  if (state === "partial") return "Partial access";
  if (state === "no_access") return "No access";
  return null;
}

/** Why a repository is missing, in a line its owner can act on. */
export function missingReasonLine(reason: MissingReason | null, owner: string): string {
  switch (reason) {
    case "not_in_installation":
      return `The App is installed on ${owner}, but not given this repository.`;
    case "app_not_installed":
      return `The App isn't installed on ${owner}.`;
    case "sso_hidden":
      return `${owner} uses single sign-on, and your GitHub sign-in isn't authorized for it.`;
    case "suspended":
      return `The App's installation on ${owner} is suspended.`;
    case "other_account":
      return "The App reaches it, but through another account's installation than the rest of this grant's repositories.";
    case "not_writable":
      return "You can no longer push to it, and this grant is for read and write.";
    case "unreachable":
      return "GitHub no longer shows it to you: it may have been deleted, renamed or made private, or your access removed.";
    default:
      return "The App doesn't reach it now.";
  }
}

/** What dropping a repository from a grant means, asked before it is done. */
export function dropNote(agentName: string, repository: string): string {
  return `Drop ${repository} from ${agentName}'s grant? You can grant it again later.`;
}

/** What to do about a missing repository on GitHub, where there is a page for it. */
export function fixLabel(reason: MissingReason | null): string | null {
  if (reason === "app_not_installed") return "Install on GitHub";
  if (reason === "not_in_installation") return "Add on GitHub";
  if (reason === "suspended") return "Open on GitHub";
  return null;
}

/** "app" for "acme/app": a chip's label, with the full name its title. */
export function shortName(name: string): string {
  const slash = name.indexOf("/");
  return slash === -1 ? name : name.slice(slash + 1);
}

/** A grant's repositories as chips: the first few, then "+N more", which
 * lists them all. A missing one is marked, and its full name is its title. */
export function RepositoryChips({ names, missing }: { names: string[]; missing: ReadonlySet<string> }) {
  const [all, setAll] = useState(false);
  const chip = (name: string) => (
    <Chip
      key={name}
      size="small"
      variant="outlined"
      // The repository's own name: an account's repositories share the
      // start, which a cut full name would show and nothing else.
      label={shortName(name)}
      title={missing.has(name) ? `${name} (not reached now)` : name}
      sx={{
        maxWidth: 170,
        minWidth: 0,
        flexShrink: 1,
        ...(missing.has(name) && { borderStyle: "dashed", color: "text.secondary" }),
      }}
    />
  );
  // Those not reached first, so a long list never hides them behind "+N more".
  const ordered = [...names.filter((name) => missing.has(name)), ...names.filter((name) => !missing.has(name))];
  const more = names.length - CHIPS_SHOWN;
  return (
    <>
      {/* One row, always: every card the same height, the rest behind "+N more". */}
      <Stack direction="row" spacing={0.5} useFlexGap sx={{ flexWrap: "nowrap", overflow: "hidden", mt: 0.5 }}>
        {ordered.slice(0, CHIPS_SHOWN).map(chip)}
        {more > 0 && (
          <Chip
            size="small"
            sx={{ flexShrink: 0 }}
            label={`+${more} more`}
            title={ordered.slice(CHIPS_SHOWN).join(", ")}
            onClick={() => setAll(true)}
            clickable
          />
        )}
      </Stack>
      {all && (
        <Dialog open onClose={() => setAll(false)} maxWidth="xs" fullWidth>
          <DialogTitle>{names.length} repositories</DialogTitle>
          <DialogContent>
            <Stack spacing={0.5}>
              {ordered.map((name) => (
                <Typography key={name} variant="body2" sx={{ wordBreak: "break-word" }}>
                  {name}
                  {missing.has(name) && (
                    <Typography component="span" variant="body2" sx={{
                      color: "text.secondary"
                    }}>
                      {" "}
                      (not reached now)
                    </Typography>
                  )}
                </Typography>
              ))}
            </Stack>
          </DialogContent>
          <DialogActions>
            <Button onClick={() => setAll(false)}>Close</Button>
          </DialogActions>
        </Dialog>
      )}
    </>
  );
}

/** Why a grant made for another account gives no access, in the Fix access dialog. */
export function accountChangedIntro(agentName: string, service: string, login: string | null): string {
  const now = login ? `You're connected as ${login} now` : `Another ${service} account is connected now`;
  return `${agentName} was granted as another ${service} account. ${now}, so it has no access.`;
}

/** One way out of a grant made for another account: what it does, and its button. */
function AccountChoice({
  title,
  detail,
  action,
  first,
}: {
  title: string;
  detail: string;
  action: ReactNode;
  first: boolean;
}) {
  return (
    <Stack
      direction="row"
      spacing={1.5}
      sx={{ alignItems: "center", px: 1.75, py: 1.5, borderTop: first ? "none" : "1px solid var(--sw-border)" }}
    >
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Typography variant="body2" sx={{ fontWeight: 500 }}>
          {title}
        </Typography>
        <Typography variant="caption" component="p" sx={{
          color: "text.secondary"
        }}>
          {detail}
        </Typography>
      </Box>
      {action}
    </Stack>
  );
}

/**
 * Fixing a grant made for another account than the one connected now: sign
 * in as that account again, which brings back every grant made as it, or
 * keep this account and grant it again. Nothing changes until one is picked.
 */
export function AccountChangedDialog({
  agentName,
  service,
  login,
  busy,
  onReconnect,
  regrantLabel,
  onRegrant,
  onRemove,
  onClose,
}: {
  agentName: string;
  service: string;
  /** The account connected now; null where Switch doesn't know its name. */
  login: string | null;
  busy: boolean;
  /** Sign in again, or the page where that is done; null where it is done only in Switch Console. */
  onReconnect: (() => void) | string | null;
  /** "Choose repositories" for GitHub, "Grant again" for a connector granted whole. */
  regrantLabel: string;
  onRegrant: () => void;
  onRemove: () => void;
  onClose: () => void;
}) {
  const account = login ?? `the ${service} account connected now`;
  return (
    <Dialog open onClose={busy ? undefined : onClose} maxWidth="sm" fullWidth>
      <DialogTitle>
        Fix {agentName}&apos;s {service} access
      </DialogTitle>
      <DialogContent>
        <Stack spacing={2}>
          <Typography variant="body2" data-testid="account-changed-intro" sx={{
            color: "text.secondary"
          }}>
            {accountChangedIntro(agentName, service, login)}
          </Typography>
          <Box sx={{ border: "1px solid var(--sw-border)", borderRadius: "10px" }}>
            <AccountChoice
              first
              title="Reconnect as that account"
              detail={
                onReconnect
                  ? `${agentName}'s grant works again, with any others made as that account.`
                  : `${agentName}'s grant works again. Reconnect in Switch Console, under Connectors.`
              }
              action={
                typeof onReconnect === "string" ? (
                  <Button size="small" variant="outlined" component={RouterLink} to={onReconnect} disabled={busy}>
                    Reconnect
                  </Button>
                ) : (
                  onReconnect && (
                    <Button size="small" variant="outlined" onClick={onReconnect} disabled={busy}>
                      Reconnect
                    </Button>
                  )
                )
              }
            />
            <AccountChoice
              first={false}
              title={`Keep ${account}`}
              detail={
                regrantLabel === "Choose repositories"
                  ? `Choose which of ${account}'s repositories ${agentName} gets.`
                  : `${agentName} uses ${account} from now on.`
              }
              action={
                <Button size="small" variant="outlined" onClick={onRegrant} disabled={busy}>
                  {regrantLabel}
                </Button>
              }
            />
          </Box>
        </Stack>
      </DialogContent>
      <DialogActions sx={{ justifyContent: "space-between" }}>
        <Button color="error" onClick={onRemove} disabled={busy}>
          Remove access
        </Button>
        <Button onClick={onClose} disabled={busy}>
          Cancel
        </Button>
      </DialogActions>
    </Dialog>
  );
}

/** Partial access or No access; nothing for a grant that reaches all it chose. */
export function ReachChip({ reach }: { reach: GrantReach | null }) {
  const label = reach ? reachLabel(reach.state) : null;
  if (!reach || !label) return null;
  return (
    <Chip
      size="small"
      color={reach.state === "no_access" ? "error" : "warning"}
      label={label}
      data-testid="grant-reach-state"
    />
  );
}

/** The repository names a grant's card shows, and which of them are missing. */
export function reachNames(reach: GrantReach): { names: string[]; missing: Set<string> } {
  const names = reach.repositories.map(repositoryLabel);
  const missing = new Set(reach.repositories.filter((r) => r.state === "missing").map(repositoryLabel));
  return { names, missing };
}

/**
 * Fixing a grant that no longer reaches every repository its owner chose:
 * each missing one with why, where on GitHub it is fixed, and Drop. It is
 * checked again on opening and whenever the window comes back into focus, as
 * the owner returns from GitHub; Switch asks GitHub at most every 30 seconds.
 */
export function FixAccessDialog({
  agentId,
  agentName,
  grant,
  onReconnect,
  onClose,
  onChanged,
}: {
  agentId: string;
  agentName: string;
  grant: ServiceGrant;
  /** Sign in to GitHub again, for single sign-on; null where it can't be done from here. */
  onReconnect: (() => void) | null;
  onClose: () => void;
  onChanged: (grant: ServiceGrant) => void;
}) {
  const [current, setCurrent] = useState(grant);
  const [busy, setBusy] = useState(false);
  const [checking, setChecking] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The repository whose Drop waits on a second press.
  const [dropping, setDropping] = useState<number | null>(null);
  // The page reads itself again on a change, handing a new callback: the
  // latest one is called, and checking doesn't start over for it.
  const changed = useRef(onChanged);
  useEffect(() => {
    changed.current = onChanged;
  }, [onChanged]);

  const check = useCallback(async () => {
    setChecking(true);
    setError(null);
    try {
      const { grant: checked } = await checkServiceGrant(agentId, grant.service);
      setCurrent(checked);
      changed.current(checked);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setChecking(false);
    }
  }, [agentId, grant.service]);

  useEffect(() => {
    void check();
    const onFocus = () => void check();
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, [check]);

  const drop = async (repository: GrantRepository) => {
    setBusy(true);
    setError(null);
    try {
      const { grant: dropped } = await dropServiceGrantRepositories(agentId, grant.service, [repository.id]);
      setDropping(null);
      setCurrent(dropped);
      changed.current(dropped);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const reach = current.reach;
  const missing = reach?.repositories.filter((r) => r.state === "missing") ?? [];
  const total = reach?.repositories.length ?? 0;
  return (
    <Dialog open onClose={busy ? undefined : onClose} maxWidth="sm" fullWidth>
      <DialogTitle>Fix {agentName}&apos;s GitHub access</DialogTitle>
      <DialogContent>
        <Stack spacing={1.5} sx={{ pt: 1 }}>
          {missing.length === 0 ? (
            <Alert severity="success">{agentName} reaches every repository it was granted.</Alert>
          ) : (
            <Typography variant="body2" sx={{
              color: "text.secondary"
            }}>
              {agentName} reaches {total - missing.length} of its {total} repositories. Fix the rest on GitHub,
              or drop them from the grant. Switch checks again when you come back.
            </Typography>
          )}
          {missing.length > 0 && (
            <Box sx={{ border: "1px solid var(--sw-border)", borderRadius: "10px" }}>
              {missing.map((repository, index) => {
                const fix = fixLabel(repository.reason);
                const reconnect = repository.reason === "sso_hidden" ? onReconnect : null;
                const confirming = dropping === repository.id;
                return (
                  <Stack
                    key={repository.id}
                    direction="row"
                    spacing={1.5}
                    sx={{ alignItems: "center", px: 1.75, py: 1.5, borderTop: index === 0 ? "none" : "1px solid var(--sw-border)" }}
                    data-testid={`missing-repository-${repository.id}`}
                  >
                    <Box sx={{ flex: 1, minWidth: 0 }}>
                      <Typography variant="body2" sx={{ fontWeight: 500 }} noWrap title={repositoryLabel(repository)}>
                        {repositoryLabel(repository)}
                      </Typography>
                      <Typography variant="caption" component="p" sx={{
                        color: "text.secondary"
                      }}>
                        {confirming
                          ? dropNote(agentName, "it")
                          : missingReasonLine(repository.reason, ownerOf(repository))}
                      </Typography>
                    </Box>
                    {confirming ? (
                      <Stack direction="row" spacing={0.5} sx={{ flexShrink: 0 }}>
                        <Button size="small" disabled={busy} onClick={() => setDropping(null)}>
                          Cancel
                        </Button>
                        <Button size="small" variant="outlined" color="error" disabled={busy} onClick={() => void drop(repository)}>
                          Drop
                        </Button>
                      </Stack>
                    ) : (
                      <Stack direction="row" spacing={0.5} sx={{ flexShrink: 0 }}>
                        {fix && repository.fix_url && (
                          <Button
                            size="small"
                            variant="outlined"
                            component={Link}
                            href={repository.fix_url}
                            target="_blank"
                            rel="noopener noreferrer"
                            endIcon={<ExternalLink size={12} />}
                          >
                            {fix}
                          </Button>
                        )}
                        {reconnect && (
                          <Button size="small" variant="outlined" onClick={reconnect}>
                            Reconnect and authorize
                          </Button>
                        )}
                        <Button
                          size="small"
                          disabled={busy || total <= 1}
                          title={total <= 1 ? "A grant keeps at least one repository: remove the grant instead." : undefined}
                          onClick={() => setDropping(repository.id)}
                          sx={{ color: "text.secondary" }}
                        >
                          Drop
                        </Button>
                      </Stack>
                    )}
                  </Stack>
                );
              })}
            </Box>
          )}
          {error && <Alert severity="error">{error}</Alert>}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button
          onClick={() => void check()}
          disabled={checking || busy}
          startIcon={checking ? <CircularProgress size={14} /> : undefined}
        >
          Check again
        </Button>
        <Button variant="contained" onClick={onClose} disabled={busy}>
          Done
        </Button>
      </DialogActions>
    </Dialog>
  );
}

/** What a card or panel says of a grant short of what was chosen: a warning,
 * or a pause where nothing is wrong with the grant itself. */
export type GrantTone = "warning" | "paused";

/** A grant's state in one short line under the agent: a small icon, and words
 * in the muted text colour, so a page of cards stays calm. */
export function GrantStatus({ tone, text }: { tone: GrantTone; text: string }) {
  const Icon = tone === "paused" ? CirclePause : TriangleAlert;
  return (
    <Stack direction="row" spacing={0.75} sx={{ alignItems: "center", minWidth: 0 }} data-testid="grant-status">
      <Box
        aria-hidden
        sx={{ display: "inline-flex", flexShrink: 0, color: tone === "paused" ? "text.secondary" : "var(--sw-warning)" }}
      >
        <Icon size={14} />
      </Box>
      <Typography variant="body2" noWrap title={text} sx={{
        color: "text.secondary"
      }}>
        {text}
      </Typography>
    </Stack>
  );
}
