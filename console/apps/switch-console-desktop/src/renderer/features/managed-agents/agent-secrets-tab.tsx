import { AgentSecretsTab as AgentSecretsPage } from '@switch-console/chat-ui/components/agent-secrets-tab';
import type { GiveAgentSecretInput } from '@switch-console/chat-ui/contracts/agent-secrets';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { observer } from 'mobx-react-lite';
import { chatsStore } from '@renderer/features/chats/stores/chats';
import { SealingKeyNote } from '@renderer/features/locations/components/add-agent-modal/give-machine-login';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { rpc } from '@renderer/lib/ipc';
import { useParams } from '@renderer/lib/layout/navigation-provider';
import { isCloudMachine, type ManagedAgentView } from '@shared/core/managed-agents/managed-agents';
import { managedAgentLabel } from './managed-agent-state';
import { rememberSecretRequests, requestsOwner } from './seen-secret-requests';
import { agentSecretsKey, MANAGED_AGENTS_KEY } from './use-managed-agents-key';

// No notice is about secrets: they are reread after the owner's own changes,
// and what the agent asks for or holds is watched while the section shows.
const SECRETS_STALE_MS = 60_000;
const WATCHED_MS = 30_000;

/** Whose requests on `serverId` this Console lists now: the signed-in person, in the workspace in scope. */
export function secretRequestsOwner(serverId: string): string | null {
  return requestsOwner(
    serverId,
    switchServersStore.statusFor(serverId)?.user?.id ?? null,
    workspacesStore.idOnServerInScope(serverId)
  );
}

/**
 * What the owner's agents asked for on a server; null when it takes no
 * requests. One query for the Secrets section and every request card in a
 * chat: `watch` reads it again on a timer, which only the section does.
 */
export function useAgentSecretRequests(serverId: string, watch: boolean) {
  return useQuery({
    queryKey: [...agentSecretsKey(serverId), 'requests'],
    queryFn: async () => {
      const requests = await rpc.managedAgents.agentSecretRequests(serverId);
      if (requests) rememberSecretRequests(secretRequestsOwner(serverId), requests);
      return requests;
    },
    retry: false,
    staleTime: WATCHED_MS,
    refetchInterval: watch ? WATCHED_MS : false,
  });
}

/**
 * Sealing the owner's secrets to `agent`'s machine and answering what it
 * asked, as the Secrets section and a chat's request card both do: the
 * machine's key, checked first and offered to trust when it changed, and
 * give and decline, each rereading the owner's secrets once it settles.
 */
export function useSecretAnswers(agent: ManagedAgentView) {
  const { serverId, agentId } = agent;
  const machine = agent.machine;
  const queryClient = useQueryClient();
  // Its own key: refused also where the machine cannot deliver secrets, which a login does not mind.
  const sealingKeyQueryKey = [MANAGED_AGENTS_KEY, serverId, 'secret-sealing-key', machine?.id];
  const sealingKey = useQuery({
    queryKey: sealingKeyQueryKey,
    queryFn: () => rpc.managedAgents.secretSealingKey({ serverId, machineId: machine!.id }),
    enabled: machine !== null,
    staleTime: 0,
  });
  const trust = useMutation({
    mutationFn: (fingerprint: string) =>
      rpc.managedAgents.trustMachineSealingKey({ serverId, machineId: machine!.id, fingerprint }),
    onSettled: () => void queryClient.invalidateQueries({ queryKey: sealingKeyQueryKey }),
  });
  const key = sealingKey.data;
  const sealTo =
    key && (key.state === 'verified' || key.state === 'first-use') ? key.fingerprint : null;
  const reread = () => queryClient.invalidateQueries({ queryKey: agentSecretsKey(serverId) });
  const name = managedAgentLabel(agent);
  return {
    reread,
    sealing: {
      ready: sealTo !== null,
      note: machine ? (
        <>
          <SealingKeyNote
            machineName={machine.name}
            cloud={isCloudMachine(machine)}
            sealingKey={key}
            error={sealingKey.error}
            trusting={trust.isPending}
            trustError={trust.error}
            onTrust={(fingerprint) => trust.mutate(fingerprint)}
          />
          {key?.state === 'refused' && (
            <p className="text-xs text-foreground-muted">
              Until then {machine.name} cannot open secrets, so none can be given to {name}.
            </p>
          )}
        </>
      ) : (
        <p className="text-xs text-foreground-muted">
          {name} runs on no machine, so there is no key to seal a secret to.
        </p>
      ),
    },
    give: async (secret: GiveAgentSecretInput) => {
      if (!machine || sealTo === null)
        throw new Error(`There is no key to seal ${name}’s secret to.`);
      try {
        return await rpc.managedAgents.giveAgentSecret({
          serverId,
          agentId,
          machineId: machine.id,
          fingerprint: sealTo,
          secret,
        });
      } catch (error) {
        // A refusal may be a key that changed since it was shown.
        void queryClient.invalidateQueries({ queryKey: sealingKeyQueryKey });
        throw error;
      } finally {
        await reread();
      }
    },
    decline: async (requestId: string) => {
      try {
        return await rpc.managedAgents.declineAgentSecretRequest({ serverId, requestId });
      } finally {
        await reread();
      }
    },
  };
}

/** The owner's secrets on a server; null when it keeps none. */
export function useAgentSecrets(serverId: string) {
  return useQuery({
    queryKey: agentSecretsKey(serverId),
    queryFn: () => rpc.managedAgents.agentSecrets(serverId),
    retry: false,
    staleTime: SECRETS_STALE_MS,
  });
}

/**
 * A managed agent's Secrets section: its owner's secrets given to it, sealed
 * in the main process to its machine's key as a provider login is
 * (`giveAgentSecret`), with the key checked first.
 */
export const AgentSecretsTab = observer(function AgentSecretsTab({
  agent,
}: {
  agent: ManagedAgentView;
}) {
  const { serverId, agentId } = agent;
  const machine = agent.machine;
  const { setParams } = useParams('managedAgent');
  const secrets = useAgentSecrets(serverId);
  const deliveries = useQuery({
    queryKey: [...agentSecretsKey(serverId), 'deliveries'],
    queryFn: () => rpc.managedAgents.agentSecretDeliveries(serverId),
    retry: false,
    staleTime: WATCHED_MS,
    refetchInterval: WATCHED_MS,
  });
  const requests = useAgentSecretRequests(serverId, true);
  const { reread, sealing, give, decline } = useSecretAnswers(agent);
  const name = managedAgentLabel(agent);
  // Read here so this observer redraws as chats load; the store holds only the window's server's.
  const chatTitles = new Map<string, string>();
  if (chatsStore.serverId === serverId)
    for (const { room_id } of deliveries.data ?? []) {
      const chat = room_id === null ? undefined : chatsStore.chat(room_id);
      if (chat) chatTitles.set(chat.roomId, chat.name);
    }

  return (
    <AgentSecretsPage
      agentId={agentId}
      agentName={name}
      machineName={machine?.name ?? null}
      secrets={secrets}
      deliveries={deliveries}
      requests={requests}
      chatOf={(roomId) => {
        const title = chatTitles.get(roomId);
        return title === undefined
          ? null
          : { title, open: () => setParams({ roomId, section: undefined, room: undefined }) };
      }}
      sealing={sealing}
      checkName={(candidate) => rpc.managedAgents.secretNameProblem(candidate)}
      give={give}
      revoke={async (secretId) => {
        await rpc.managedAgents.revokeAgentSecret({ serverId, secretId, agentId });
        await reread();
      }}
      setNote={async (secretId, note) => {
        await rpc.managedAgents.setAgentSecretNote({ serverId, secretId, note });
        await reread();
      }}
      setExpiry={async (secretId, expiresAt) => {
        const changed = await rpc.managedAgents.setAgentSecretExpiry({
          serverId,
          secretId,
          expiresAt,
        });
        await reread();
        return changed;
      }}
      declineRequest={decline}
      deleteSecret={async (secretId) => {
        await rpc.managedAgents.deleteAgentSecret({ serverId, secretId });
        await reread();
      }}
    />
  );
});
