import {
  ConnectorReach,
  reachSummary,
} from '@switch-console/chat-ui/components/github-repositories';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { ExternalLink } from 'lucide-react';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { useGitHubConnection } from './connectors-queries';
import { SSO_HIDDEN_NOTE } from './github-access';
import { connectedGitHub } from './github-grant';

/**
 * What the Switch GitHub App reaches, under the connector's General facts:
 * the most any agent can be given. Chosen on GitHub, so the action goes
 * there, and re-read whenever the window regains focus.
 */
export function GitHubReach({ serverId, workspaceId }: { serverId: string; workspaceId: string }) {
  const github = useGitHubConnection(workspaceId, true);
  const reach = connectedGitHub(github.data);
  if (github.isPending)
    return (
      <p className="flex items-center gap-2 border-t border-border pt-4 text-sm">
        <Spinner /> Loading repository access…
      </p>
    );
  if (github.isError)
    return (
      <p role="alert" className="border-t border-border pt-4 text-sm text-destructive">
        {failureText(github.error, 'Could not load repository access.')}
      </p>
    );
  if (reach === null) return null;
  const installed = reach.installations.length > 0;
  return (
    <ConnectorReach
      summary={reachSummary(reach.installations)}
      note={(reach.sso_hidden_organizations?.length ?? 0) > 0 ? SSO_HIDDEN_NOTE : null}
      action={
        <Button
          variant="outline"
          size="sm"
          onClick={() => void rpc.switchServers.openGitHubInstallation(serverId)}
        >
          {installed ? 'Manage on GitHub' : 'Install on GitHub'}{' '}
          <ExternalLink className="size-3.5" />
        </Button>
      }
    />
  );
}
