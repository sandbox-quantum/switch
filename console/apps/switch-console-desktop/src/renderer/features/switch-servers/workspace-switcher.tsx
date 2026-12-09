import {
  invitationSummary,
  joinableSummary,
  listedInvitations,
  listedJoinable,
} from "@switch-console/chat-ui/model/workspace-offers";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuGroup,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@switch-console/chat-ui/primitives/dropdown-menu";
import { Spinner } from "@switch-console/chat-ui/primitives/spinner";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Check,
  ChevronsUpDown,
  Cloud,
  ExternalLink,
  Plus,
  Search,
  Server,
  UserPlus,
} from "lucide-react";
import { observer } from "mobx-react-lite";
import { Fragment, type ReactNode, useEffect, useState } from "react";
import { ChatsOfflineNote } from "@renderer/features/chats/components/chats-offline-note";
import { startCloudOnboarding } from "@renderer/features/onboarding/start-cloud-onboarding";
import type { CreateTarget } from "@renderer/features/workspaces/create-workspace-modal";
import { inviteAccessFor } from "@renderer/features/workspaces/invite-access";
import { InviteNotAllowedTooltip } from "@renderer/features/workspaces/invite-not-allowed";
import {
  addWorkspaceThrough,
  type CreationAnswer,
  joinableRowName,
  type SwitcherSection,
  switcherSections,
} from "@renderer/features/workspaces/organization-groups";
import {
  InvitedBadge,
  joinableWorkspacesKey,
  pendingInvitationsKey,
  useJoinableWorkspaces,
  usePendingInvitations,
} from "@renderer/features/workspaces/pending-invitations";
import { WorkspaceAvatar } from "@renderer/features/workspaces/workspace-avatar";
import { workspaceDisplayName } from "@renderer/features/workspaces/workspace-title";
import {
  workspaceCreationKey,
  workspacesStore,
} from "@renderer/features/workspaces/workspaces-store";
import { failureText } from "@renderer/lib/errors/describe-failure";
import { useToast } from "@renderer/lib/hooks/use-toast";
import { useFeatureFlags } from "@renderer/lib/hooks/useFeatureFlags";
import { rpc } from "@renderer/lib/ipc";
import { useNavigate } from "@renderer/lib/layout/navigation-provider";
import { useShowModal } from "@renderer/lib/modal/modal-provider";
import { openExternalUrl } from "@renderer/lib/open-external";
import { cn } from "@renderer/utils/utils";
import type { SwitchServer } from "@shared/core/switch-servers/switch-servers";
import type {
  JoinableWorkspace,
  PendingInvitation,
} from "@shared/core/workspaces/invitations";
import {
  isWithdrawnWorkspace,
  type Workspace,
  type WorkspaceUnavailability,
  workspaceUnavailability,
} from "@shared/core/workspaces/workspaces";
import { SWITCH_CONSOLE_REPO_URL } from "@shared/urls";
import { localServerStore } from "./local-server-store";
import { ManagedServerDot } from "./managed-server-dot";
import { remoteServerStore } from "./remote-server-store";
import { serverAvailability } from "./server-availability";
import { serverIcon } from "./server-icon";
import {
  ServerDriftIndicator,
  ServerStatusDot,
  serverDrift,
  serverPlacementLabel,
  serverState,
  serverStatusLabel,
} from "./server-presentation";
import {
  cloudOnboardingDone,
  managedCloudServerId,
} from "./switch-cloud-origin";
import { isSwitchCloudServer, switchCloudStore } from "./switch-cloud-store";
import { switchServersStore } from "./switch-servers-store";

/**
 * A server this Console does not run, said only when something is wrong with
 * it: the switcher carries no status words, and a reachable server needs no
 * mark at all. Signed out or unreachable still shows, as a dot whose label
 * says which, since the menu is otherwise the only place it would be found.
 */
const ServerProblemDot = observer(function ServerProblemDot({
  server,
}: {
  server: SwitchServer;
}) {
  const state = serverState(server);
  if (state === "connected" || state === "running-local") return null;
  const label = serverStatusLabel(server);
  return (
    <span role="img" aria-label={label} title={label} className="flex shrink-0">
      <ServerStatusDot server={server} />
    </span>
  );
});

/**
 * The switcher at the top of the sidebar: the workspace the window is scoped
 * to, under the server hosting it. Workspaces are a server's, not Switch
 * Cloud's, so every build shows them, whether or not it can reach the Cloud.
 *
 * With nothing to switch between it collapses to the one action that leads
 * anywhere.
 */
export const WorkspaceSwitcher = observer(function WorkspaceSwitcher() {
  const store = switchServersStore;

  useEffect(() => {
    void store.init();
    void localServerStore.init();
    void remoteServerStore.init();
    const onFocus = () => void store.recoverStale();
    window.addEventListener("focus", onFocus);
    return () => {
      window.removeEventListener("focus", onFocus);
      localServerStore.dispose();
      remoteServerStore.dispose();
    };
  }, [store]);

  const active = workspacesStore.active;
  const activeServer = active ? store.serverById(active.serverId) : null;

  if (!active || !activeServer) return <NoServerYet />;

  return <WorkspaceMenu active={active} activeServer={activeServer} />;
});

const NoServerYet = observer(function NoServerYet() {
  const showAddServerModal = useShowModal("addServerModal");
  return (
    <div className="px-2">
      <LocalServerPendingButton />
      {localServerStore.phase === "stopped" && (
        <button
          type="button"
          onClick={() => showAddServerModal({})}
          className="flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-sm text-foreground-tertiary hover:bg-[var(--sel-soft)]"
        >
          <Plus className="size-4 shrink-0 text-foreground-muted" />
          Add a server
        </button>
      )}
    </div>
  );
});

// The workspace menu's rows, as one place to read the sizes off: workspace
// rows a little denser than the app's default menu row, action rows a fixed
// height, and the small buttons on a row light enough not to compete with it.
const WORKSPACE_ROW =
  "gap-2.5 rounded-[7px] px-[9px] py-[5px] text-[13px] focus:bg-[var(--sel-soft)]";
const ACTION_ROW =
  "h-[30px] gap-2.5 rounded-[7px] px-[9px] py-0 text-[13px] text-[var(--fg-action)] focus:bg-[var(--sel-soft)] [&_svg]:text-[var(--fg-icon)]";
const SERVER_HEADING =
  "flex items-center gap-1.5 px-[9px] pt-2.5 pb-1 text-[10.5px] font-semibold tracking-[0.06em] text-[var(--fg-passive)] uppercase";
const ROW_BUTTON =
  "inline-flex h-[22px] shrink-0 items-center gap-1 rounded-[6px] px-[9px] text-[11.5px] text-[var(--fg-action)] disabled:opacity-60";

/**
 * Workspaces listed under the server hosting them rather than in one flat
 * list. A workspace only means anything on its server — two servers can each
 * have a "Default" — and the server is also what carries reachability, so the
 * group heading is where it is said once instead of on every row.
 *
 * A search box at the top narrows the list by workspace or server name, for an
 * account in enough workspaces that scanning them stops being quick.
 */
const WorkspaceMenu = observer(function WorkspaceMenu({
  active,
  activeServer,
}: {
  active: Workspace;
  activeServer: SwitchServer;
}) {
  const store = switchServersStore;
  const showAddServerModal = useShowModal("addServerModal");
  const [query, setQuery] = useState("");

  const noWorkspaceYet =
    active.tenantId === null &&
    serverAvailability(activeServer.id) === "available" &&
    workspacesStore.hasNoMembership(activeServer.id);
  const activeName = workspaceDisplayName(active, activeServer);
  // Named after its server, the line under it says where the server runs instead.
  const serverLine =
    activeName === activeServer.name
      ? serverPlacementLabel(activeServer)
      : activeServer.name;
  const anyMatch =
    query.trim() === "" ||
    (cloudToSetUp() && matchesQuery(SWITCH_CLOUD_NAME, query)) ||
    store.servers.some(
      (server) =>
        matchesQuery(server.name, query) ||
        workspacesStore
          .onServer(server.id)
          .some((w) => workspaceMatches(w, query)),
    );

  return (
    <div className="px-2">
      <DropdownMenu onOpenChange={(open) => !open && setQuery("")}>
        <DropdownMenuTrigger
          render={
            <button
              type="button"
              aria-label="Switch workspace"
              className="flex w-full items-center gap-[10px] rounded-[9px] px-2 py-1.5 text-left hover:bg-[var(--sel-soft)] data-[popup-open]:bg-[var(--sel-soft)]"
            >
              <WorkspaceAvatar name={activeName} size="md" active />
              <span className="min-w-0 flex-1">
                <span
                  className="block truncate text-sm font-medium text-foreground"
                  title={noWorkspaceYet ? undefined : activeName}
                >
                  {noWorkspaceYet ? "No workspace yet" : activeName}
                </span>
                <span className="flex items-center gap-1.5 text-xs text-foreground-muted">
                  {serverLine && <span className="truncate">{serverLine}</span>}
                  {activeServer.managed ? (
                    <ManagedServerDot server={activeServer} size={6} />
                  ) : (
                    <ServerProblemDot server={activeServer} />
                  )}
                  <ChatsOfflineNote server={activeServer} />
                </span>
              </span>
              <PendingInvitationCount server={activeServer} />
              <ChevronsUpDown className="size-3.5 shrink-0 text-foreground-muted" />
            </button>
          }
        />
        <DropdownMenuContent
          align="start"
          className="w-80 rounded-[var(--radius-elevated)] bg-[var(--menu-surface)] p-1.5 shadow-[var(--menu-shadow)] ring-[0.5px] ring-[var(--hair)]"
        >
          <WorkspaceSearch value={query} onChange={setQuery} />
          <SwitchCloudToSetUp query={query} />
          {cloudFirst(store.servers).map((server) => (
            <ServerWorkspaceGroup
              key={server.id}
              server={server}
              query={query}
            />
          ))}
          {!anyMatch && (
            <div className="px-2 py-3 text-center text-xs text-foreground-muted">
              No workspace or server matches “{query.trim()}”.
            </div>
          )}
          <CloudConfigurationProblem />
          <DropdownMenuSeparator className="mx-1 my-1.5 h-[0.5px] bg-[var(--hair)]" />
          {/* Create organization and Invite live with the server and the
              workspace they act on, so only what belongs to no server is left
              here. */}
          <DropdownMenuItem
            className={ACTION_ROW}
            onClick={() => showAddServerModal({})}
          >
            <Server className="size-4" />
            Add server…
          </DropdownMenuItem>
          <DropdownMenuItem
            className={ACTION_ROW}
            onClick={() =>
              openExternalUrl(
                SWITCH_CONSOLE_REPO_URL,
                "Could not open the repository",
              )
            }
          >
            <ExternalLink className="size-4" />
            Switch on GitHub
          </DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>
    </div>
  );
});

const SWITCH_CLOUD_NAME = "Switch Cloud";

/** `servers` with Switch Cloud's first, the rest in the order they were added. */
function cloudFirst(servers: readonly SwitchServer[]): SwitchServer[] {
  return [
    ...servers.filter((server) => isSwitchCloudServer(server)),
    ...servers.filter((server) => !isSwitchCloudServer(server)),
  ];
}

/** Whether this build can reach Switch Cloud and no entry for it is here yet. */
function cloudToSetUp(): boolean {
  void switchCloudStore.load();
  return (
    switchCloudStore.availability.kind === "open" &&
    managedCloudServerId() === null
  );
}

/**
 * Opening Switch Cloud's onboarding from the switcher: the first-run pages
 * from signing in, with a way back. A Cloud that cannot be reached is said in
 * a toast, and the app stays where it was.
 */
function useStartCloudOnboarding(): { starting: boolean; start: () => void } {
  const { toast } = useToast();
  const [starting, setStarting] = useState(false);
  const start = () => {
    setStarting(true);
    startCloudOnboarding()
      .catch((cause: unknown) => {
        toast({
          title: "Could not connect to Switch Cloud",
          description: failureText(cause, "The app stayed where it was."),
          variant: "destructive",
        });
      })
      .finally(() => setStarting(false));
  };
  return { starting, start };
}

/**
 * Switch Cloud where this build can reach it and no entry for it is here yet,
 * as a server heading of its own: Get started opens its onboarding.
 */
const SwitchCloudToSetUp = observer(function SwitchCloudToSetUp({
  query,
}: {
  query: string;
}) {
  const getStarted = useStartCloudOnboarding();
  if (!cloudToSetUp() || !matchesQuery(SWITCH_CLOUD_NAME, query)) return null;
  return (
    <DropdownMenuGroup>
      <DropdownMenuLabel className={SERVER_HEADING}>
        <Cloud aria-hidden className="size-3 shrink-0" />
        <span className="min-w-0 truncate">{SWITCH_CLOUD_NAME}</span>
      </DropdownMenuLabel>
      <ServerActionRow
        status={null}
        label={NOT_SET_UP}
        action={{
          label: getStarted.starting ? "Opening…" : "Get started",
          onClick: getStarted.start,
          disabled: getStarted.starting,
        }}
      />
    </DropdownMenuGroup>
  );
});

/** What a Switch Cloud entry never onboarded on says, in place of its status. */
const NOT_SET_UP = "Not set up yet";

/**
 * Said where the servers are listed when this build's Switch Cloud setting
 * cannot be read: the Cloud's server then shows as an ordinary one, with no
 * Cloud mark, and this is the only place that says why.
 */
const CloudConfigurationProblem = observer(
  function CloudConfigurationProblem() {
    void switchCloudStore.load();
    const cloud = switchCloudStore.availability;
    if (cloud.kind !== "failed") return null;
    return (
      <div
        role="alert"
        className="px-[9px] py-1.5 text-xs text-[var(--fg-dim)]"
      >
        <span className="font-medium text-foreground">{cloud.headline}</span>
        {cloud.detail && (
          <span className="mt-0.5 block break-words">{cloud.detail}</span>
        )}
      </div>
    );
  },
);

export function matchesQuery(name: string, query: string): boolean {
  const q = query.trim().toLowerCase();
  return q === "" || name.toLowerCase().includes(q);
}

/** Whether the search finds a workspace, by its own name or its organization's. */
function workspaceMatches(workspace: Workspace, query: string): boolean {
  return (
    matchesQuery(workspace.name, query) ||
    (!!workspace.organizationName &&
      matchesQuery(workspace.organizationName, query))
  );
}

/**
 * The search box at the top of the menu.
 *
 * The menu reads typed letters as a jump to the item starting with them, so
 * keys typed here are kept from reaching it — all but the ones that move
 * through or leave the menu.
 */
function WorkspaceSearch({
  value,
  onChange,
}: {
  value: string;
  onChange: (v: string) => void;
}) {
  return (
    <div className="relative px-1 pt-1 pb-1.5">
      <Search className="pointer-events-none absolute top-1/2 left-3.5 size-3.5 -translate-y-1/2 text-[var(--fg-dim)]" />
      <input
        autoFocus
        type="text"
        aria-label="Find a workspace"
        placeholder="Find a workspace…"
        value={value}
        onChange={(event) => onChange(event.target.value)}
        onKeyDown={(event) => {
          if (
            event.key !== "Escape" &&
            event.key !== "ArrowDown" &&
            event.key !== "Tab"
          ) {
            event.stopPropagation();
          }
        }}
        className="h-[30px] w-full rounded-[7px] border-[0.5px] border-[var(--hair)] bg-[var(--menu-field)] pr-2 pl-8 text-[13px] text-[var(--fg-name)] outline-none placeholder:text-[var(--fg-dim)] focus:border-[var(--hair-strong)]"
      />
    </div>
  );
}

/**
 * A managed local stack that is starting has no server record yet, so it would
 * otherwise be invisible until it is healthy — and a failed setup invisible
 * forever.
 */
const LocalServerPendingButton = observer(function LocalServerPendingButton() {
  const showAddServerModal = useShowModal("addServerModal");
  const phase = localServerStore.phase;
  if (phase === "stopped") return null;
  const failed = phase === "error";

  return (
    <button
      type="button"
      onClick={() => showAddServerModal({ mode: "local" })}
      className="flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-sm text-foreground-tertiary hover:bg-[var(--sel-soft)]"
    >
      <span className="min-w-0 flex-1 truncate text-left">
        {failed ? "Local server (setup failed)" : "Local Switch server"}
      </span>
      <span
        aria-hidden
        className={cn(
          "size-1.5 shrink-0 rounded-full",
          failed ? "bg-red-500" : "bg-amber-500",
        )}
      />
      {phase === "starting" && <Spinner className="size-3.5 shrink-0" />}
    </button>
  );
});

/** One server, as a heading over the workspaces the account has on it. */
const ServerWorkspaceGroup = observer(function ServerWorkspaceGroup({
  server,
  query,
}: {
  server: SwitchServer;
  query: string;
}) {
  // A server you are not signed in to cannot be asked about invitations, so
  // the hooks that ask only mount where it can.
  return serverAvailability(server.id) === "available" ? (
    <AvailableServerWorkspaceGroup server={server} query={query} />
  ) : (
    <ServerWorkspaceGroupBody
      server={server}
      query={query}
      creation={NO_CREATION}
      invitations={NO_OFFERS.invitations}
      joinable={NO_OFFERS.joinable}
      invitationsFailed={false}
      joinableFailed={false}
    />
  );
});

const NO_OFFERS: {
  invitations: PendingInvitation[];
  joinable: JoinableWorkspace[];
} = {
  invitations: [],
  joinable: [],
};

/**
 * What the switcher offers to create on a server.
 *
 * `answer` is the server's own, for the workspace it was asked about; null
 * until it has answered, or where it could not be asked.
 */
type Creation = {
  canCreate: boolean;
  organizations: boolean;
  /** The server keeps organizations in the account every Switch product
   * shares; false until it has said. */
  inDirectory: boolean;
  answer: CreationAnswer | null;
};

const NO_CREATION: Creation = {
  canCreate: false,
  organizations: false,
  inDirectory: false,
  answer: null,
};

function AvailableServerWorkspaceGroup({
  server,
  query,
}: {
  server: SwitchServer;
  query: string;
}) {
  const invitations = usePendingInvitations(server.id);
  const joinable = useJoinableWorkspaces(server.id);
  // The server's own answer, so Create organization is not offered where
  // creating one is refused: a deployment that keeps to one workspace,
  // invite-only sign-up, or a spent allowance. Offered until it has said no.
  // Keyed by the workspace the answer is for as well, so switching workspace on
  // the server asks again rather than reusing one given for another.
  const onServer = workspacesStore.onServer(server.id);
  const scoped =
    onServer.length === 1
      ? onServer[0]!.id
      : (onServer.find((w) => w.id === workspacesStore.activeId)?.id ?? null);
  const answer = useQuery({
    queryKey: workspaceCreationKey(server.id, scoped),
    queryFn: () => rpc.switchServers.workspaceCreation(server.id),
    staleTime: 60_000,
  });
  const creation: Creation = answer.data
    ? {
        canCreate: answer.data.canCreate,
        organizations: answer.data.organizations,
        inDirectory: answer.data.organizationsInDirectory,
        answer: answer.data,
      }
    : {
        canCreate: true,
        organizations: onServer.some((w) => w.organizationId !== null),
        inDirectory: false,
        answer: null,
      };
  return (
    <ServerWorkspaceGroupBody
      server={server}
      query={query}
      creation={creation}
      invitations={listedInvitations(invitations.data)}
      joinable={listedJoinable(joinable.data)}
      invitationsFailed={invitations.isError}
      joinableFailed={joinable.isError}
    />
  );
}

const ServerWorkspaceGroupBody = observer(function ServerWorkspaceGroupBody({
  server,
  query,
  creation,
  invitations,
  joinable,
  invitationsFailed,
  joinableFailed,
}: {
  server: SwitchServer;
  query: string;
  creation: Creation;
  invitations: PendingInvitation[];
  joinable: JoinableWorkspace[];
  invitationsFailed: boolean;
  joinableFailed: boolean;
}) {
  const { navigate } = useNavigate();
  const { toast } = useToast();
  const showCreateWorkspaceModal = useShowModal("createWorkspaceModal");
  const flags = useFeatureFlags(server.id);
  // The Cloud's mark also for a server that says it is Switch Cloud while
  // this build names another, or none.
  const Icon = flags.switch_cloud ? Cloud : serverIcon(server);
  const drift = serverDrift(server);
  const searching = query.trim() !== "";
  // A search for the server's own name keeps all of its rows, since that is
  // the quickest way to say "the ones on that server".
  const whole = !searching || matchesQuery(server.name, query);
  const all = workspacesStore.onServer(server.id);
  const availability = serverAvailability(server.id);
  const signedOut = availability === "signed-out";
  const noMembership =
    availability === "available" && workspacesStore.hasNoMembership(server.id);
  // The row a server is registered with names no workspace until sign-in
  // matches it to one. Signed out, or signed in to an account that belongs to
  // none, it would read as a workspace called after the server that does not
  // exist there, so it gives way to what can actually be done.
  const placeholder = all.find((w) => w.tenantId === null) ?? null;
  const hidePlaceholder = signedOut || noMembership;
  // A workspace the user is no longer a member of is left out (its agents
  // stay on this computer), unless it is still the open one.
  const listed = all.filter(
    (w) =>
      !(hidePlaceholder && w.tenantId === null) &&
      !(isWithdrawnWorkspace(w) && w.id !== workspacesStore.activeId),
  );
  // Grouped before the search narrows them, so a row keeps the name and the
  // heading it has in the whole list.
  const sections: SwitcherSection[] = switcherSections(listed)
    .map((section) =>
      whole
        ? section
        : {
            ...section,
            rows: section.rows.filter((r) =>
              workspaceMatches(r.workspace, query),
            ),
          },
    )
    .filter((section) => section.rows.length > 0);
  const shownWorkspaces = sections.reduce(
    (count, section) => count + section.rows.length,
    0,
  );
  const signInTarget = placeholder ?? all[0] ?? null;
  // Never onboarded on, Switch Cloud offers its onboarding rather than a
  // sign-in: there is no account behind it here to sign back in to.
  const cloudNeverOnboarded =
    isSwitchCloudServer(server) && !cloudOnboardingDone(all);
  const getStarted = useStartCloudOnboarding();
  const openForSignIn = () => {
    if (!signInTarget) return;
    void workspacesStore
      .setActive(signInTarget.id)
      .then(() => navigate("server", { serverId: server.id }))
      .catch(() => {
        toast({
          title: `Could not open ${server.name}`,
          description: "The app stayed where it was.",
          variant: "destructive",
        });
      });
  };
  const shownInvitations = whole
    ? invitations
    : invitations.filter((i) => matchesQuery(i.workspaceName, query));
  const shownJoinable = whole
    ? joinable
    : joinable.filter(
        (j) =>
          matchesQuery(j.workspaceName, query) ||
          (!!j.organizationName && matchesQuery(j.organizationName, query)),
      );
  const extraRows = (signedOut && signInTarget) || noMembership;
  const dormant = server.managed && availability === "dormant";
  // Collapsed to one row, a server not usable here is found by its own name.
  if (searching && !whole && availability !== "available" && !dormant)
    return null;
  if (
    searching &&
    !(whole && extraRows) &&
    shownWorkspaces + shownInvitations.length + shownJoinable.length === 0
  ) {
    return null;
  }
  const available = availability === "available";
  const create = (target: CreateTarget) =>
    showCreateWorkspaceModal({
      serverId: server.id,
      target,
      onSuccess: (workspace) =>
        navigate("server", { serverId: workspace.serverId }),
    });
  const sectionRows = (dimmed: boolean) =>
    sections.map((section) => {
      const through =
        whole && !dimmed
          ? addWorkspaceThrough(section.group, all, creation.answer)
          : null;
      return (
        <Fragment key={section.group.organizationId ?? "none"}>
          {section.heading !== null && (
            <div
              data-org-heading
              className="truncate px-[9px] pt-1.5 pb-0.5 text-[11px] font-medium text-[var(--fg-dim)]"
            >
              {section.heading}
            </div>
          )}
          {section.rows.map((row) => (
            <WorkspaceMenuItem
              key={row.workspace.id}
              workspace={row.workspace}
              name={row.name}
              server={server}
              onServerCount={all.length}
              dormant={dimmed}
              inDirectory={creation.inDirectory}
            />
          ))}
          {through && (
            <DropdownMenuItem
              onClick={() =>
                create({
                  kind: "organization-workspace",
                  through: through.id,
                  organizationName: section.group.name,
                })
              }
              className={cn(ACTION_ROW, "text-[var(--fg-dim)]")}
            >
              <Plus className="size-4" />
              {section.heading !== null || section.group.name === null
                ? "Add workspace"
                : `Add workspace to ${section.group.name}`}
            </DropdownMenuItem>
          )}
        </Fragment>
      );
    });

  return (
    <DropdownMenuGroup>
      <DropdownMenuLabel className={SERVER_HEADING}>
        <Icon className="size-3 shrink-0" />
        <span className="min-w-0 truncate">{server.name}</span>
        {server.managed ? (
          <ManagedServerDot server={server} size={6} />
        ) : (
          drift && <ServerDriftIndicator drift={drift} />
        )}
      </DropdownMenuLabel>
      {/* A server this window cannot use right now collapses to one row that
          says why and offers the one thing that changes it: its workspaces
          cannot be opened from here until then, so listing them would only
          offer clicks that fail. */}
      {dormant ? (
        // Workspaces on a server this Console runs stay listed while it is not
        // running — dimmed, and opening onto the server's page, where it can be
        // started.
        sectionRows(true)
      ) : !available ? (
        whole && (
          <UnavailableServerRow
            server={server}
            onSignIn={signInTarget ? openForSignIn : null}
            getStarted={cloudNeverOnboarded ? getStarted : null}
          />
        )
      ) : (
        <>
          {noMembership && whole && (
            <div className="px-2 py-1.5 text-xs text-foreground-muted">
              {creation.inDirectory
                ? // Its invitation email is the way in there, not an invitation listed here.
                  creation.canCreate
                  ? "No workspace yet — create an organization, or ask an admin of your organization to invite you."
                  : "No workspace yet — ask an admin of your organization to invite you."
                : creation.canCreate
                  ? creation.organizations
                    ? "No workspace yet — create an organization, or accept an invitation below."
                    : "No workspace yet — create one, or accept an invitation below."
                  : "No workspace yet — accept an invitation below."}
            </div>
          )}
          {all.length === 0 ? (
            // Registering a server is what creates its first workspace, so a
            // server with none did not finish being registered. Saying so beats
            // an empty heading, which reads as a rendering fault.
            <div className="px-2 py-1.5 text-xs text-foreground-muted">
              No workspace yet — this server has not finished being set up.
            </div>
          ) : (
            sectionRows(false)
          )}
          {invitationsFailed && (
            <div className="px-2 py-1.5 text-xs text-foreground-muted">
              Could not check for invitations to your address.
            </div>
          )}
          {shownInvitations.map((invitation) => (
            <PendingInvitationMenuItem
              key={invitation.id}
              invitation={invitation}
              server={server}
            />
          ))}
          {joinableFailed && (
            <div className="px-2 py-1.5 text-xs text-foreground-muted">
              Could not check for workspaces open to your e-mail domain.
            </div>
          )}
          {shownJoinable.map((offer) => (
            <JoinableWorkspaceMenuItem
              key={offer.tenantId}
              offer={offer}
              name={joinableRowName(offer, joinable, listed)}
              server={server}
            />
          ))}
          {whole && creation.canCreate && (
            <DropdownMenuItem
              onClick={() =>
                create({
                  kind: creation.organizations ? "organization" : "workspace",
                })
              }
              className={cn(ACTION_ROW, "text-[var(--fg-dim)]")}
            >
              <Plus className="size-4" />
              {creation.organizations ? "Create organization" : "New workspace"}
            </DropdownMenuItem>
          )}
        </>
      )}
    </DropdownMenuGroup>
  );
});

/**
 * A server whose workspaces cannot be opened from here right now, as one row:
 * its state, and the button that changes it — Start for a stack this Console
 * runs that is stopped, Sign in for a server it is signed out of, and Get
 * started for Switch Cloud signed out of and never onboarded on.
 */
const UnavailableServerRow = observer(function UnavailableServerRow({
  server,
  onSignIn,
  getStarted,
}: {
  server: SwitchServer;
  onSignIn: (() => void) | null;
  /** Switch Cloud's onboarding, where it was never done on this entry. */
  getStarted: { starting: boolean; start: () => void } | null;
}) {
  const state = serverState(server);
  const remoteHost = server.managementKind === "remote" ? server.sshHost : null;
  const starting = remoteHost
    ? remoteServerStore.isTransitioning(remoteHost)
    : localServerStore.isTransitioning;
  const start = () =>
    void (remoteHost
      ? remoteServerStore.start(remoteHost, server.name)
      : localServerStore.start());
  const action =
    state === "not-running"
      ? {
          label: starting ? "Starting…" : "Start",
          onClick: start,
          disabled: starting,
        }
      : state === "signed-out" && getStarted
        ? {
            label: getStarted.starting ? "Opening…" : "Get started",
            onClick: getStarted.start,
            disabled: getStarted.starting,
          }
        : state === "signed-out" && onSignIn
          ? { label: "Sign in", onClick: onSignIn, disabled: false }
          : null;

  return (
    <ServerActionRow
      status={<ServerStatusDot server={server} />}
      label={
        state === "signed-out" && getStarted
          ? NOT_SET_UP
          : serverStatusLabel(server)
      }
      action={action}
    />
  );
});

/** One row standing for a server: its state, and the button that changes it. */
function ServerActionRow({
  status,
  label,
  action,
}: {
  /** The server's status dot, or null where there is no server yet. */
  status: ReactNode;
  label: string;
  action: { label: string; onClick: () => void; disabled: boolean } | null;
}) {
  return (
    <div className="flex h-[30px] items-center rounded-[7px] bg-[var(--menu-faint)] pr-1 text-[12.5px] text-[var(--fg-dim)]">
      <span
        className={cn("flex shrink-0 items-center", status ? "mx-2" : "ml-2.5")}
      >
        {status}
      </span>
      <span className="min-w-0 flex-1 truncate">{label}</span>
      {action && (
        <button
          type="button"
          className={cn(
            ROW_BUTTON,
            "border-[0.5px] border-[var(--hair-strong)] bg-transparent",
          )}
          disabled={action.disabled}
          onClick={(event) => {
            event.stopPropagation();
            action.onClick();
          }}
        >
          {action.label}
        </button>
      )}
    </div>
  );
}

const UNAVAILABLE_BADGE: Record<WorkspaceUnavailability, string> = {
  withdrawn: "No longer a member",
  unmatched: "Not matched",
};

/**
 * What to do about a workspace that cannot be opened — said on the row rather
 * than after the click, since the app already knows.
 *
 * The unmatched case deliberately does not say "sign in again": signing in
 * re-runs the reconcile, which is what left the row unmatched, and would do so
 * again. The row only survives because it holds agents, so the way out is the
 * workspace beside it plus adding those agents there.
 */
const UNAVAILABLE_REASON: Record<
  WorkspaceUnavailability,
  (name: string) => string
> = {
  withdrawn: (name) =>
    `This account is no longer a member of ${name}, so it can’t be opened. Its agents on this computer are still here; an admin can invite you back.`,
  unmatched: (name) =>
    `${name} was never matched to a workspace on this server, so there is no way to tell which one to ask for. Open one of the others; the agents left here have to be added again in the workspace they belong to.`,
};

const WorkspaceMenuItem = observer(function WorkspaceMenuItem({
  workspace,
  name,
  server,
  onServerCount,
  dormant,
  inDirectory,
}: {
  workspace: Workspace;
  /** What its row is called: its organization's name or its own (`switcherSections`). */
  name: string;
  server: SwitchServer;
  onServerCount: number;
  /** Its server is managed here and not running: dimmed, and opens the
   * server's page rather than the workspace's home. */
  dormant: boolean;
  /** Its server keeps organizations in the account every Switch product
   * shares, where only an Org Admin invites anyone, as on the dashboard. */
  inDirectory: boolean;
}) {
  const { navigate } = useNavigate();
  const { toast } = useToast();
  const showInvitePeopleModal = useShowModal("invitePeopleModal");
  const isActive = workspacesStore.activeId === workspace.id;
  // Disabled, because the gateway refuses every call scoped to it: offering it
  // would turn a fact the app already knows into an error after the click.
  const unavailable = workspaceUnavailability(workspace, onServerCount);
  const invite = inviteAccessFor(workspace, inDirectory);

  return (
    <DropdownMenuItem
      // The active workspace is filled and ticked, so the row you are on reads
      // at a glance. `aria-current` carries the same fact for anything that
      // cannot see either.
      aria-current={isActive ? "true" : undefined}
      className={cn(
        "group/ws",
        WORKSPACE_ROW,
        isActive && "bg-[var(--sel-soft)]",
      )}
      disabled={unavailable !== null}
      title={unavailable ? UNAVAILABLE_REASON[unavailable](name) : undefined}
      onClick={() => {
        void workspacesStore
          .setActive(workspace.id)
          .then(() =>
            navigate(dormant ? "managedServer" : "server", {
              serverId: server.id,
            }),
          )
          .catch(() => {
            // Said out loud rather than swallowed: the sidebar would otherwise
            // keep showing the workspace you left, under the name of the one
            // you picked.
            toast({
              title: "Could not switch workspace",
              description: `${name} is still there; the app stayed where it was.`,
              variant: "destructive",
            });
          });
      }}
    >
      <span className={cn("flex shrink-0", dormant && "opacity-50")}>
        <WorkspaceAvatar
          name={name}
          size="tile"
          active={isActive && !dormant}
        />
      </span>
      <span
        data-row-name
        className={cn(
          "min-w-0 flex-1 truncate",
          dormant ? "text-[var(--fg-dim)]" : "text-[var(--fg-name)]",
        )}
      >
        {name}
      </span>
      {unavailable && (
        <span className="shrink-0 rounded bg-background-tertiary px-1 py-px text-[10px] font-medium tracking-wide text-foreground-muted uppercase">
          {UNAVAILABLE_BADGE[unavailable]}
        </span>
      )}
      {/* Always on the open workspace, and on the row under the pointer;
          greyed out with the reason for someone the gateway would refuse. */}
      {invite.kind !== "hidden" && (
        <WorkspaceInviteButton
          active={isActive}
          notAllowedReason={
            invite.kind === "not-allowed" ? invite.reason : null
          }
          onInvite={() => showInvitePeopleModal({ workspaceId: workspace.id })}
        />
      )}
      {isActive && (
        <Check className="size-3.5 shrink-0 text-[var(--fg-icon)]" />
      )}
    </DropdownMenuItem>
  );
});

function WorkspaceInviteButton({
  active,
  notAllowedReason,
  onInvite,
}: {
  active: boolean;
  notAllowedReason: string | null;
  onInvite: () => void;
}) {
  // `aria-disabled` rather than `disabled`: a disabled button takes the row
  // style's `disabled:` opacity, which would show it on every row, not only
  // the open one and the one under the pointer.
  const button = (
    <button
      type="button"
      aria-disabled={notAllowedReason !== null || undefined}
      className={cn(
        ROW_BUTTON,
        "bg-[var(--menu-pill)]",
        notAllowedReason !== null && "cursor-not-allowed text-[var(--fg-dim)]",
        !active &&
          "opacity-0 group-hover/ws:opacity-100 group-data-[highlighted]/ws:opacity-100 focus-visible:opacity-100",
      )}
      onClick={(event) => {
        event.stopPropagation();
        if (notAllowedReason === null) onInvite();
      }}
    >
      <UserPlus className="size-3" />
      Invite
    </button>
  );
  if (notAllowedReason === null) return button;
  return (
    <InviteNotAllowedTooltip reason={notAllowedReason}>
      {button}
    </InviteNotAllowedTooltip>
  );
}

/**
 * How many invitations are waiting on the server you are in, on the switcher
 * button itself — the rows are behind the menu, and nothing else would say
 * they are there.
 */
const PendingInvitationCount = observer(function PendingInvitationCount({
  server,
}: {
  server: SwitchServer;
}) {
  if (serverAvailability(server.id) !== "available") return null;
  return <PendingInvitationCountBadge serverId={server.id} />;
});

function PendingInvitationCountBadge({ serverId }: { serverId: string }) {
  const invitations = usePendingInvitations(serverId).data;
  const count = listedInvitations(invitations).length;
  if (count === 0) return null;
  return (
    <span
      aria-label={
        count === 1 ? "1 invitation waiting" : `${count} invitations waiting`
      }
      className="bg-primary text-primary-foreground flex h-4 min-w-4 shrink-0 items-center justify-center rounded-full px-1 text-[10px] font-semibold"
    >
      {count}
    </span>
  );
}

function PendingInvitationMenuItem({
  invitation,
  server,
}: {
  invitation: PendingInvitation;
  server: SwitchServer;
}) {
  const { navigate } = useNavigate();
  const { toast } = useToast();
  const queryClient = useQueryClient();

  return (
    <DropdownMenuItem
      title={invitationSummary(invitation.invitedBy, invitation.role)}
      className={WORKSPACE_ROW}
      data-testid="pending-invitation-item"
      onClick={() => {
        void workspacesStore
          .acceptPendingInvitation(server.id, invitation)
          .then((workspace) => workspacesStore.setActive(workspace.id))
          .then(() => navigate("server", { serverId: server.id }))
          .catch((cause: unknown) => {
            toast({
              title: `Could not join ${invitation.workspaceName}`,
              description: failureText(
                cause,
                "The invitation is still waiting.",
              ),
              variant: "destructive",
            });
          })
          .finally(
            () =>
              void queryClient.invalidateQueries({
                queryKey: pendingInvitationsKey(server.id),
              }),
          );
      }}
    >
      <WorkspaceAvatar name={invitation.workspaceName} size="tile" />
      <span
        data-row-name
        className="min-w-0 flex-1 truncate text-[var(--fg-name)]"
      >
        {invitation.workspaceName}
      </span>
      <InvitedBadge />
    </DropdownMenuItem>
  );
}

function JoinableWorkspaceMenuItem({
  offer,
  name,
  server,
}: {
  offer: JoinableWorkspace;
  /** What its row is called (`joinableRowName`). */
  name: string;
  server: SwitchServer;
}) {
  const { navigate } = useNavigate();
  const { toast } = useToast();
  const queryClient = useQueryClient();

  return (
    <DropdownMenuItem
      title={joinableSummary(offer.domain)}
      className={WORKSPACE_ROW}
      data-testid="joinable-workspace-item"
      onClick={() => {
        void workspacesStore
          .joinByDomain(server.id, offer)
          .then((workspace) => workspacesStore.setActive(workspace.id))
          .then(() => navigate("server", { serverId: server.id }))
          .catch((cause: unknown) => {
            toast({
              title: `Could not join ${name}`,
              description: failureText(cause, "Joining failed."),
              variant: "destructive",
            });
          })
          .finally(
            () =>
              void queryClient.invalidateQueries({
                queryKey: joinableWorkspacesKey(server.id),
              }),
          );
      }}
    >
      <WorkspaceAvatar name={name} size="tile" />
      <span
        data-row-name
        className="min-w-0 flex-1 truncate text-[var(--fg-name)]"
      >
        {name}
      </span>
      <span className="shrink-0 text-xs font-medium text-foreground-muted">
        Join
      </span>
    </DropdownMenuItem>
  );
}
