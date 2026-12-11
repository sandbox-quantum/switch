import { Button } from '@switch-console/chat-ui/primitives/button';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { useQuery } from '@tanstack/react-query';
import { myOrganizationsKey } from '@renderer/features/switch-servers/leave-organization-keys';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { useShowModal } from '@renderer/lib/modal/modal-provider';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';

/**
 * The organizations the account belongs to on `server`, each with Leave, as
 * the dashboard's Account page lists them: those of the workspaces it may
 * enter and those it is in none of the workspaces of. Leave opens a dialog
 * showing what leaving does before anything changes. Nothing on a server
 * older than organizations; a list that could not be read says so.
 */
export function YourOrganizations({ server }: { server: SwitchServer }) {
  const showLeave = useShowModal('leaveOrganizationModal');
  const query = useQuery({
    queryKey: myOrganizationsKey(server.id),
    queryFn: () => rpc.switchServers.listMyOrganizations(server.id),
  });

  if (query.data?.kind === 'unsupported') return null;

  return (
    <section
      className="space-y-3 rounded-lg border border-border p-4"
      aria-label="Your organizations"
    >
      <div className="space-y-0.5">
        <p className="text-sm text-foreground">Your organizations</p>
        <p className="text-sm text-foreground-muted">
          The organizations you belong to on {server.name}. Leaving one takes you out of its
          workspaces; its admins can invite you back.
        </p>
      </div>
      {query.isPending ? (
        <div role="status" className="flex items-center gap-2 text-sm text-foreground-muted">
          <Spinner className="size-4" />
          Loading your organizations…
        </div>
      ) : query.isError ? (
        <div className="flex items-center gap-3">
          <p role="alert" className="min-w-0 flex-1 text-sm text-destructive">
            {failureText(query.error, `Couldn’t read your organizations on ${server.name}.`)}
          </p>
          <Button variant="outline" size="sm" onClick={() => void query.refetch()}>
            Retry
          </Button>
        </div>
      ) : query.data.organizations.length === 0 ? (
        <p className="text-sm text-foreground-muted">
          You’re not in any organization on {server.name}.
        </p>
      ) : (
        <ul className="divide-y divide-border" data-testid="your-organizations">
          {query.data.organizations.map((organization) => (
            <li key={organization.id} className="flex items-center gap-3 py-2 first:pt-0 last:pb-0">
              <div className="min-w-0 flex-1">
                <p className="truncate text-sm text-foreground">{organization.name}</p>
                {!organization.inWorkspace && (
                  <p className="text-xs text-foreground-muted">In none of its workspaces</p>
                )}
              </div>
              <Button
                variant="outline"
                size="sm"
                aria-label={`Leave ${organization.name}`}
                onClick={() =>
                  showLeave({
                    serverId: server.id,
                    serverName: server.name,
                    organization: { id: organization.id, name: organization.name },
                  })
                }
              >
                Leave
              </Button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
