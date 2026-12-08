import { Button } from '@switch-console/chat-ui/primitives/button';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '@switch-console/chat-ui/primitives/dropdown-menu';
import { useQueryClient } from '@tanstack/react-query';
import {
  ExternalLink,
  House,
  MoreHorizontal,
  Pencil,
  RefreshCw,
  Trash2,
  Unplug,
  UserPlus,
} from 'lucide-react';
import { observer } from 'mobx-react-lite';
import { useState } from 'react';
import { agentsStore } from '@renderer/features/locations/stores/agents-store';
import { useWorkspaceInvite } from '@renderer/features/workspaces/invite-access';
import { InviteNotAllowedTooltip } from '@renderer/features/workspaces/invite-not-allowed';
import { WorkspaceAvatar } from '@renderer/features/workspaces/workspace-avatar';
import { breadcrumbTitle } from '@renderer/features/workspaces/workspace-title';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { TitlebarBreadcrumb } from '@renderer/lib/components/titlebar/titlebar-breadcrumb';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { toast } from '@renderer/lib/hooks/use-toast';
import { useShowModal } from '@renderer/lib/modal/modal-provider';
import { cn } from '@renderer/utils/utils';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';
import { navigateHome } from '../home-target';
import { ServerStatusPill } from '../server-presentation';
import { switchRoomsStore } from '../switch-rooms-store';
import { switchServersStore } from '../switch-servers-store';
import { myIdentitiesQueryKey } from '../use-my-identities';

/** How long Refresh keeps spinning at minimum. Long enough to be seen as a
 * response to the click, short enough not to feel like waiting. */
const MIN_REFRESH_FEEDBACK_MS = 600;

/**
 * Home's one header row: the workspace / Home trail every workspace page
 * keeps, then how the connection is doing and the server's own actions.
 */
export const HomeHeader = observer(function HomeHeader({
  server,
  canRefresh,
}: {
  server: SwitchServer;
  /** False while there is nothing to re-read, such as a server that is not running. */
  canRefresh: boolean;
}) {
  const serverId = server.id;
  const queryClient = useQueryClient();
  const showEditServerModal = useShowModal('addServerModal');
  const showRenameServerModal = useShowModal('renameServerModal');
  const showDeleteServerModal = useShowModal('deleteServerModal');
  const [refreshingPage, setRefreshingPage] = useState(false);
  const { access: inviteAccess, invite } = useWorkspaceInvite(
    workspacesStore.onServerInScope(serverId)
  );

  /**
   * Everything the page goes by, re-read: the connection, and the lists the
   * switch-buddy suggestions are picked from.
   *
   * Held on screen for a moment even when the reads come back instantly. A
   * spinner that appears and vanishes inside one frame reads as a button that
   * did nothing, which is the opposite of what it did.
   *
   * Every read runs to the end, so one failing does not leave the rest
   * half-done behind a spinner that has stopped; a failure is then said.
   */
  const refreshEverything = async (): Promise<void> => {
    setRefreshingPage(true);
    // These caches are keyed by workspace, so a server id would invalidate nothing.
    const workspaceId = workspacesStore.idOnServerInScope(serverId);
    const results = await Promise.allSettled([
      switchServersStore.refreshServer(serverId),
      queryClient.invalidateQueries({ queryKey: ['remote-bridges', workspaceId] }),
      queryClient.invalidateQueries({ queryKey: myIdentitiesQueryKey(workspaceId) }),
      queryClient.invalidateQueries({ queryKey: ['owns-owner-addressed-agent', workspaceId] }),
      switchRoomsStore.refreshRoomState(),
      agentsStore.load(),
      new Promise((resolve) => setTimeout(resolve, MIN_REFRESH_FEEDBACK_MS)),
    ]);
    setRefreshingPage(false);
    const failed = results.find(
      (result): result is PromiseRejectedResult => result.status === 'rejected'
    );
    if (failed) {
      toast({
        title: 'Could not refresh everything',
        description: failureText(failed.reason, 'Some of this page may be out of date.'),
        variant: 'destructive',
      });
    }
  };

  // A background status poll spins the button too: it is the same reading the
  // button asks for, so the page should not look idle while one is in flight.
  const busy = refreshingPage || switchServersStore.refreshing.has(serverId);
  const title = breadcrumbTitle(server);

  return (
    <div className="flex min-w-0 items-center gap-2 text-sm">
      <TitlebarBreadcrumb
        crumbs={[
          {
            key: 'server',
            icon: <WorkspaceAvatar name={title} size="sm" active />,
            label: title,
            maxWidthClassName: 'max-w-40',
          },
          { key: 'section', icon: <House className="size-3.5 shrink-0" />, label: 'Home' },
        ]}
      />
      <ServerStatusPill server={server} />
      <div className="ml-2 flex shrink-0 items-center gap-0.5">
        {canRefresh && (
          <Button
            variant="ghost"
            size="icon-sm"
            aria-label="Refresh"
            title="Refresh"
            disabled={busy}
            onClick={() => void refreshEverything()}
          >
            <RefreshCw className={cn('size-4', busy && 'animate-spin')} />
          </Button>
        )}
        <DropdownMenu>
          <DropdownMenuTrigger
            render={
              <Button variant="ghost" size="icon-sm" aria-label="Server actions">
                <MoreHorizontal className="size-4" />
              </Button>
            }
          />
          <DropdownMenuContent align="start">
            <DropdownMenuItem
              onClick={() => showRenameServerModal({ serverId, currentName: server.name })}
            >
              <Pencil className="size-4" />
              Rename…
            </DropdownMenuItem>
            {!server.managed && (
              <DropdownMenuItem
                onClick={() =>
                  showEditServerModal({
                    serverId,
                    initialName: server.name,
                    initialUrl: server.url,
                  })
                }
              >
                <ExternalLink className="size-4" />
                Edit connection…
              </DropdownMenuItem>
            )}
            {inviteAccess.kind === 'allowed' && (
              <DropdownMenuItem onClick={invite}>
                <UserPlus className="size-4" />
                Invite members…
              </DropdownMenuItem>
            )}
            {inviteAccess.kind === 'not-allowed' && (
              <InviteNotAllowedTooltip reason={inviteAccess.reason}>
                <DropdownMenuItem disabled className="w-full">
                  <UserPlus className="size-4" />
                  Invite members…
                </DropdownMenuItem>
              </InviteNotAllowedTooltip>
            )}
            <DropdownMenuSeparator />
            {/* Only a server Switch Console runs is one it can delete; for
                anyone else's, all we can do is let go of it. A remote one
                offers both, since its host is shared. All stay red: either
                way every agent pointed at this server loses it. */}
            <DropdownMenuItem
              variant="destructive"
              onClick={() => showDeleteServerModal({ serverId, onSuccess: navigateHome })}
            >
              {server.managed && server.managementKind !== 'remote' ? (
                <Trash2 className="size-4" />
              ) : (
                <Unplug className="size-4" />
              )}
              {!server.managed
                ? 'Disconnect from server…'
                : server.managementKind === 'remote'
                  ? 'Disconnect or delete…'
                  : 'Delete server…'}
            </DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
      </div>
    </div>
  );
});
