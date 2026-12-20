import { Button } from '@switch-console/chat-ui/primitives/button';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import type { OrganizationWithoutWorkspace } from '@shared/core/switch-servers/onboarding';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';

const ROW =
  'flex items-center gap-3 rounded-[10px] border border-border bg-[var(--surface-2)] px-3.5 py-3 text-sm text-foreground';

/**
 * The organizations the account is still in on `server` though in none of
 * their workspaces, as the dashboard lists them on its organization step,
 * each with Leave: the only thing to do with one from here, since its admins
 * are who invite the person back. Nothing when there are none, and nothing on
 * a server older than the list; a list that could not be read says so.
 */
export function OrganizationsWithoutWorkspace({ server }: { server: SwitchServer }) {
  const query = useQuery({
    queryKey: ['organizations-without-workspace', server.id],
    queryFn: () => rpc.switchServers.listOrganizationsWithoutWorkspace(server.id),
  });
  const [confirming, setConfirming] = useState<OrganizationWithoutWorkspace | null>(null);
  const [leaving, setLeaving] = useState(false);
  const [leaveError, setLeaveError] = useState<string | null>(null);
  const [left, setLeft] = useState<string | null>(null);

  if (query.isError)
    return (
      <div className="flex items-center gap-3">
        <p role="alert" className="min-w-0 flex-1 text-sm text-destructive">
          {failureText(
            query.error,
            `Couldn’t check which organizations you’re still in on ${server.name}.`
          )}
        </p>
        <Button variant="outline" size="sm" onClick={() => void query.refetch()}>
          Retry
        </Button>
      </div>
    );
  const organizations = query.data?.kind === 'listed' ? query.data.organizations : [];
  if (organizations.length === 0 && left === null) return null;

  const leave = async (organization: OrganizationWithoutWorkspace) => {
    setLeaving(true);
    setLeaveError(null);
    try {
      await rpc.switchServers.leaveOrganization({
        serverId: server.id,
        organizationId: organization.id,
        // In none of its workspaces, the account owns nothing there to delete.
        deleteOwned: false,
      });
    } catch (cause) {
      setLeaveError(failureText(cause, `Couldn’t leave ${organization.name}.`));
      setLeaving(false);
      return;
    }
    setLeft(organization.name);
    setConfirming(null);
    setLeaving(false);
    await query.refetch();
  };

  return (
    <div className="flex flex-col gap-2" data-testid="organizations-without-workspace">
      {left !== null && (
        <p role="status" className="text-sm text-foreground-muted">
          You left {left}.
        </p>
      )}
      {organizations.map((organization) =>
        confirming?.id === organization.id ? (
          <div key={organization.id} className={`${ROW} flex-col items-stretch`}>
            <p>
              Leave {organization.name}? You’ll no longer be part of it. Its admins can invite you
              back.
            </p>
            {leaveError && <p className="text-xs text-destructive">{leaveError}</p>}
            <div className="flex justify-end gap-2">
              <Button
                variant="outline"
                size="sm"
                disabled={leaving}
                onClick={() => {
                  setConfirming(null);
                  setLeaveError(null);
                }}
              >
                Cancel
              </Button>
              <Button
                variant="destructive"
                size="sm"
                disabled={leaving}
                onClick={() => void leave(organization)}
              >
                {leaving && <Spinner className="size-3.5" />}
                Leave
              </Button>
            </div>
          </div>
        ) : (
          <div key={organization.id} className={ROW}>
            <p className="min-w-0 flex-1">
              You’re still in {organization.name}, though in none of its workspaces.
            </p>
            <Button
              variant="outline"
              size="sm"
              disabled={confirming !== null}
              onClick={() => setConfirming(organization)}
            >
              Leave
            </Button>
          </div>
        )
      )}
    </div>
  );
}
