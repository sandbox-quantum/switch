import { ApiKeys } from '@switch-console/chat-ui/components/api-keys';
import type {
  ApiKeyRow,
  ApiKeysHost,
  ApiKeysState,
  ApiKeyWords,
} from '@switch-console/chat-ui/contracts/api-keys';
import { splitApiKeys } from '@switch-console/chat-ui/model/api-keys';
import { PageHeader } from '@switch-console/chat-ui/primitives/page-header';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { observer } from 'mobx-react-lite';
import { toast } from 'sonner';
import { describeFailure } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { type SwitchApiKey } from '@shared/core/switch-servers/switch-servers';
import { OnSignedInServer, settingsServer } from './settings-server';

/** Keyed on the person as well as the server, so one person's keys are never shown to the next to sign in. */
export const apiKeysQueryKey = (serverId: string, userId: string) => [
  'my-api-keys',
  serverId,
  userId,
];

const CONSOLE_API_KEY_WORDS: ApiKeyWords = {
  registrationTitle: 'Registration keys',
  registrationNote: null,
  createButton: 'Create registration key',
  labelPlaceholder: 'Label, such as the agent or machine it is for',
  noRegistrationKeys: 'You have no registration keys.',
  agentNote: 'Each of your agents signs in with its own key.',
  noAgentKeys: 'None of your agents has a key yet.',
  retiredNote: '',
  confirmDelete: () => 'Delete?',
};

/**
 * Your keys on the server: the registration keys you made to register agents
 * with, and your agents' own keys. Everyone's keys are the workspace's
 * business, in the gateway; these are only yours.
 */
export const ApiKeysSettingsPage = observer(function ApiKeysSettingsPage() {
  const { server } = settingsServer();
  return (
    <div className="space-y-8 pb-10">
      <PageHeader
        sticky
        title="API keys"
        description={`Manage registration tokens for connecting agents to ${server?.name ?? 'this Switch server'}.`}
      />
      <OnSignedInServer>
        {({ server, user }) => <ConsoleApiKeys serverId={server.id} userId={user.id} />}
      </OnSignedInServer>
    </div>
  );
});

/** Your key as the shared page lists it: yours to copy, and a registration key yours to delete. */
function keyRow(key: SwitchApiKey): ApiKeyRow {
  return {
    ...key,
    owner: null,
    heldBy: null,
    canCopy: true,
    canDelete: key.type === 'registration',
  };
}

function ConsoleApiKeys({ serverId, userId }: { serverId: string; userId: string }) {
  const queryClient = useQueryClient();
  const keys = useQuery({
    queryKey: apiKeysQueryKey(serverId, userId),
    queryFn: () => rpc.switchServers.listMyApiKeys(serverId),
  });
  const host: ApiKeysHost = {
    words: CONSOLE_API_KEY_WORDS,
    create: (label, lifetime) =>
      rpc.switchServers.createRegistrationKey({ serverId, label, lifetime }),
    reveal: (key) => rpc.switchServers.revealApiKey({ serverId, keyId: key.id }),
    remove: (key) => rpc.switchServers.deleteApiKey({ serverId, keyId: key.id }),
    failed: (error, fallback) => {
      const { headline, detail } = describeFailure(error, fallback);
      toast.error(headline, detail ? { description: detail } : undefined);
    },
    changed: () =>
      void queryClient.invalidateQueries({ queryKey: apiKeysQueryKey(serverId, userId) }),
  };
  let state: ApiKeysState;
  if (keys.isLoading) state = { kind: 'loading' };
  else if (keys.isError)
    state = {
      kind: 'failed',
      message: describeFailure(keys.error, 'Could not load your keys.').headline,
    };
  else {
    const { registration, agent } = splitApiKeys((keys.data ?? []).map(keyRow));
    state = { kind: 'loaded', keys: { registration, agent, retired: [] } };
  }
  return <ApiKeys state={state} host={host} />;
}
