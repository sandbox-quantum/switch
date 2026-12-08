import { Alert } from '@switch-console/chat-ui/primitives/alert';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { Checkbox } from '@switch-console/chat-ui/primitives/checkbox';
import {
  DialogContentArea,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@switch-console/chat-ui/primitives/dialog';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useState } from 'react';
import { toast } from 'sonner';
import { onboardingStore } from '@renderer/features/onboarding/onboarding-store';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { describeFailure, failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import type { BaseModalProps } from '@renderer/lib/modal/modal-provider';
import { appState } from '@renderer/lib/stores/app-state';
import type {
  LeaveOrganizationPreview,
  LeftOrganization,
} from '@shared/core/switch-servers/onboarding';
import { type Workspace, workspaceUnavailability } from '@shared/core/workspaces/workspaces';
import { leavePreviewKey, myOrganizationsKey } from './leave-organization-keys';
import { isSwitchCloudServer } from './switch-cloud-store';
import { switchServersStore } from './switch-servers-store';

type Args = {
  serverId: string;
  serverName: string;
  organization: { id: string; name: string };
};

/**
 * Leaving an organization, from Settings → Account. Shows what the server
 * says leaving does before anything changes, as the dashboard's dialog does:
 * the workspaces left and who receives what the person owns in each, what is
 * deleted, that they leave the organization in Switch Trust too where it
 * shares its members, and the refusal that stops it now, with Leave held shut.
 * Deleting agents, devices or a Cloud machine is confirmed on its own. Once
 * left, the window goes to a workspace still open on the server, or to the
 * first-run picker when none is.
 */
export function LeaveOrganizationModal({
  serverId,
  serverName,
  organization,
  onSuccess,
  onClose,
}: Args & BaseModalProps<LeftOrganization>) {
  const queryClient = useQueryClient();
  const preview = useQuery({
    queryKey: leavePreviewKey(serverId, organization.id),
    queryFn: () => rpc.switchServers.leavePreview({ serverId, organizationId: organization.id }),
    // What leaving does now, not what it did when the dialog was last open.
    staleTime: 0,
    gcTime: 0,
  });
  const [deleteConfirmed, setDeleteConfirmed] = useState(false);
  const [leaving, setLeaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [leftWithWarning, setLeftWithWarning] = useState<LeftOrganization | null>(null);

  const shown = preview.data?.kind === 'preview' ? preview.data.preview : null;
  const deletes = shown !== null && somethingToDelete(shown);
  const refused = shown?.refusal ?? null;
  const ready = preview.isSuccess && refused === null && (!deletes || deleteConfirmed);

  const leave = async () => {
    if (!ready || leaving) return;
    setLeaving(true);
    setError(null);
    let left: LeftOrganization;
    try {
      left = await rpc.switchServers.leaveOrganization({
        serverId,
        organizationId: organization.id,
        deleteOwned: deletes && deleteConfirmed,
      });
    } catch (cause) {
      // Whatever went wrong, what leaving would do may have changed (an agent
      // added, an admin gone, something ticked already deleted before the
      // directory failed): untick, and ask again so the dialog shows what
      // stands now. The server's own message already says what changed.
      setDeleteConfirmed(false);
      const failed = leaveFailureText(cause, `Couldn’t leave ${organization.name}.`);
      const reread = await preview.refetch();
      setError(
        reread.isError
          ? `${failed} What leaving would do now couldn’t be read again: ${failureText(
              reread.error,
              'the server did not answer.'
            )}`
          : failed
      );
      setLeaving(false);
      return;
    }
    await afterLeaving(queryClient, serverId);
    setLeaving(false);
    if (left.warning !== null) {
      setLeftWithWarning(left);
      return;
    }
    toast.success(`You left ${organization.name}`);
    onSuccess(left);
    landAfterLeaving(serverId);
  };

  if (leftWithWarning !== null)
    return (
      <>
        <DialogHeader>
          <DialogTitle>You left {organization.name}</DialogTitle>
        </DialogHeader>
        <DialogContentArea className="pt-0">
          <p role="status" className="text-sm text-amber-600 dark:text-amber-500">
            {leftWithWarning.warning}
          </p>
        </DialogContentArea>
        <DialogFooter>
          <Button
            onClick={() => {
              onSuccess(leftWithWarning);
              landAfterLeaving(serverId);
            }}
          >
            Done
          </Button>
        </DialogFooter>
      </>
    );

  return (
    <>
      <DialogHeader>
        <DialogTitle>Leave {organization.name}?</DialogTitle>
      </DialogHeader>
      <DialogContentArea className="gap-4 pt-0">
        {preview.isPending ? (
          <div role="status" className="flex items-center gap-2 text-sm text-foreground-muted">
            <Spinner className="size-4" />
            Checking what leaving {organization.name} does…
          </div>
        ) : preview.isError ? (
          <div className="flex items-center gap-3">
            <p role="alert" className="min-w-0 flex-1 text-sm text-destructive">
              {failureText(
                preview.error,
                `Couldn’t check what leaving ${organization.name} does on ${serverName}.`
              )}
            </p>
            <Button variant="outline" size="sm" onClick={() => void preview.refetch()}>
              Retry
            </Button>
          </div>
        ) : shown === null ? (
          <p className="text-sm text-foreground-muted">
            You’ll no longer be part of {organization.name}. Its admins can invite you back.
          </p>
        ) : (
          <PreviewBody
            preview={shown}
            deletes={deletes}
            deleteConfirmed={deleteConfirmed}
            onDeleteConfirmed={setDeleteConfirmed}
            disabled={leaving}
          />
        )}
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
      </DialogContentArea>
      <DialogFooter>
        <Button variant="outline" onClick={onClose} disabled={leaving}>
          Cancel
        </Button>
        <Button variant="destructive" onClick={() => void leave()} disabled={!ready || leaving}>
          {leaving && <Spinner className="size-3.5" />}
          {leaving ? 'Leaving…' : 'Leave'}
        </Button>
      </DialogFooter>
    </>
  );
}

function PreviewBody({
  preview,
  deletes,
  deleteConfirmed,
  onDeleteConfirmed,
  disabled,
}: {
  preview: LeaveOrganizationPreview;
  deletes: boolean;
  deleteConfirmed: boolean;
  onDeleteConfirmed: (confirmed: boolean) => void;
  disabled: boolean;
}) {
  const name = preview.organization.name;
  // Said only where someone receives it: with no heir anywhere it stays yours.
  const handedOver = preview.workspaces.some((w) => w.handedOverTo !== null)
    ? handedOverText(preview.belongings.handedOver)
    : '';
  const connections = preview.belongings.serviceConnections;
  const roomsKept = preview.belongings.roomsKept;
  const deleted = deletedItems(preview.belongings);
  return (
    <>
      {preview.refusal !== null && (
        <Alert variant="warning" data-testid="leave-refusal">
          {preview.refusal}
        </Alert>
      )}
      <div className="space-y-2 text-sm text-foreground-muted">
        {preview.workspaces.length === 0 ? (
          <p>You’re in none of its workspaces.</p>
        ) : (
          <>
            <p>
              You leave {preview.workspaces.length === 1 ? 'its workspace' : 'its workspaces'}
              {handedOver ? `, and what you own there (${handedOver}) is handed over` : ''}:
            </p>
            <ul className="list-disc space-y-1 pl-5" data-testid="leave-workspaces">
              {preview.workspaces.map((workspace) => (
                <li key={workspace.id}>
                  <span className="text-foreground">{workspace.name}</span>
                  {workspace.handedOverTo === null ? (
                    ': no admin is left there to receive what you own, so it stays yours.'
                  ) : (
                    <>
                      : what you own there goes to{' '}
                      <span className="text-foreground">{workspace.handedOverTo.name}</span> (
                      {workspace.handedOverTo.email}).
                    </>
                  )}
                </li>
              ))}
            </ul>
          </>
        )}
        {roomsKept > 0 && (
          <p>
            {roomsKept === 1
              ? 'A room you started stays as it is, with the people in it; the organization’s admins can manage it.'
              : `${roomsKept} rooms you started stay as they are, with the people in them; the organization’s admins can manage them.`}
          </p>
        )}
        {connections > 0 && (
          <p>
            Your {connections === 1 ? 'service connection' : `${connections} service connections`}{' '}
            there {connections === 1 ? 'is' : 'are'} disconnected, and your API keys there stop
            working.
          </p>
        )}
        {preview.linked && <p>You’re also removed from {name} in Switch Trust.</p>}
        <p>Its admins can invite you back.</p>
      </div>
      {deletes && (
        <label className="group/field flex cursor-pointer items-start gap-2.5">
          <Checkbox
            checked={deleteConfirmed}
            disabled={disabled || preview.refusal !== null}
            onCheckedChange={(checked) => onDeleteConfirmed(checked === true)}
            className="mt-0.5"
          />
          <span className="flex flex-col gap-0.5">
            <span className="text-sm font-medium">Also delete {listed(deleted)}</span>
            <span className="text-xs text-foreground-muted">
              Leaving deletes {deleted.length === 1 ? 'it' : 'them'}. This can’t be undone.
            </span>
          </span>
        </label>
      )}
    </>
  );
}

/** Whether leaving deletes anything: agents, devices or a Cloud machine. */
function somethingToDelete(preview: LeaveOrganizationPreview): boolean {
  const { agents, machines, cloudBoxes } = preview.belongings;
  return agents.length > 0 || machines > 0 || cloudBoxes > 0;
}

/** What leaving deletes, as the checkbox names it: agents by name, the rest by count. */
function deletedItems(belongings: LeaveOrganizationPreview['belongings']): string[] {
  const items = [...belongings.agents];
  if (belongings.machines > 0)
    items.push(belongings.machines === 1 ? 'your device' : `your ${belongings.machines} devices`);
  if (belongings.cloudBoxes > 0)
    items.push(
      belongings.cloudBoxes === 1
        ? 'your Cloud machine'
        : `your ${belongings.cloudBoxes} Cloud machines`
    );
  return items;
}

/**
 * A failed leave as the dialog says it: the server's own sentence (which
 * already says whether anything changed), or the fallback with what came
 * back, then that it can be tried again.
 */
function leaveFailureText(cause: unknown, fallback: string): string {
  const { headline, detail } = describeFailure(cause, fallback);
  const said = headline === fallback && detail ? `${headline} (${detail})` : headline;
  return `${said} You can try again.`;
}

/** `a`, `a and b`, `a, b and c`. */
function listed(items: string[]): string {
  if (items.length <= 1) return items.join('');
  return `${items.slice(0, -1).join(', ')} and ${items.at(-1)}`;
}

/** How many of each kind go to the heir, as `2 rooms and 1 document`; empty for none. */
function handedOverText(handedOver: Record<string, number>): string {
  const parts = Object.entries(handedOver)
    .filter(([, count]) => count > 0)
    .map(([kind, count]) => {
      const plural = kind.replace(/_/g, ' ');
      const one = plural.endsWith('s') ? plural.slice(0, -1) : plural;
      return `${count} ${count === 1 ? one : plural}`;
    });
  return listed(parts);
}

/**
 * Read again what leaving changed: the lists of the account's organizations
 * on the server, and its workspaces, which the main process matched again
 * after the leave and moved the window off.
 */
async function afterLeaving(
  queryClient: ReturnType<typeof useQueryClient>,
  serverId: string
): Promise<void> {
  await Promise.all([
    workspacesStore.refresh(),
    queryClient.invalidateQueries({ queryKey: myOrganizationsKey(serverId) }),
    queryClient.invalidateQueries({ queryKey: ['organizations-without-workspace', serverId] }),
  ]);
}

/**
 * Where the window goes once the account has left: the workspace still open
 * to it on the server, which the main process has already moved the window
 * to, or else the first-run picker on that server, where it joins or sets up
 * another. Opened from the app, with a way back, only when a workspace on
 * another server is open to return to (the main process has moved the window
 * there); with none anywhere it opens as a first run, since a way back would
 * land on the workspace just left.
 */
export function landAfterLeaving(serverId: string): void {
  const onServer = workspacesStore.onServer(serverId);
  if (onServer.some((workspace) => openable(workspace))) {
    appState.navigation.navigate('server', { serverId });
    return;
  }
  const server = switchServersStore.serverById(serverId);
  if (server === null) {
    appState.navigation.navigate('noServer');
    return;
  }
  const via = isSwitchCloudServer(server) ? 'cloud' : 'external';
  const elsewhere =
    workspacesStore.workspaces.find(
      (workspace) => workspace.serverId !== serverId && openable(workspace)
    ) ?? null;
  if (elsewhere !== null) {
    onboardingStore.startFromApp(server, via, true, elsewhere.id);
  } else {
    onboardingStore.reset();
    onboardingStore.connected(server, via, true);
  }
  appState.navigation.navigate('noServer');
}

/** A workspace the account can open: matched to a membership it still holds. */
function openable(workspace: Workspace): boolean {
  return (
    workspace.tenantId !== null &&
    workspaceUnavailability(workspace, workspacesStore.onServer(workspace.serverId).length) === null
  );
}
