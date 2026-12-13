import { AgentSecretsTab as AgentSecretsPage } from '@switch-console/chat-ui/components/agent-secrets-tab';
import { addressingModeOf } from '@switch-console/chat-ui/model/owner-policy';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { SealingKeyNote } from '@renderer/features/locations/components/add-agent-modal/give-machine-login';
import { rpc } from '@renderer/lib/ipc';
import { isCloudMachine, type ManagedAgentView } from '@shared/core/managed-agents/managed-agents';
import { managedAgentLabel } from './managed-agent-state';
import { agentSecretsKey, MANAGED_AGENTS_KEY } from './use-managed-agents-key';

// No notice is about secrets: they are reread after the owner's own changes,
// and what the agent asks for or holds is watched while the section shows.
const SECRETS_STALE_MS = 60_000;
const WATCHED_MS = 30_000;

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
 * (`giveAgentSecret`), with the key's fingerprint shown and checked first.
 */
export function AgentSecretsTab({ agent }: { agent: ManagedAgentView }) {
  const { serverId, workspaceId, agentId } = agent;
  const machine = agent.machine;
  const queryClient = useQueryClient();
  const secrets = useAgentSecrets(serverId);
  const deliveries = useQuery({
    queryKey: [...agentSecretsKey(serverId), 'deliveries'],
    queryFn: () => rpc.managedAgents.agentSecretDeliveries(serverId),
    retry: false,
    staleTime: WATCHED_MS,
    refetchInterval: WATCHED_MS,
  });
  const requests = useQuery({
    queryKey: [...agentSecretsKey(serverId), 'requests'],
    queryFn: () => rpc.managedAgents.agentSecretRequests(serverId),
    retry: false,
    staleTime: WATCHED_MS,
    refetchInterval: WATCHED_MS,
  });
  const addressing = useQuery({
    queryKey: ['agent-addressing-policy', workspaceId, agentId],
    queryFn: () => rpc.workspaces.getAddressingPolicy({ workspaceId, agentId }),
  });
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

  return (
    <AgentSecretsPage
      agentId={agentId}
      agentName={name}
      machineName={machine?.name ?? null}
      cloud={machine !== null && isCloudMachine(machine)}
      // Unknown until read, and warned of until then: a warning too many beats one missed.
      addressingOpen={addressingModeOf(addressing.data?.policy ?? null) !== 'owner'}
      secrets={secrets}
      deliveries={deliveries}
      requests={requests}
      sealing={{
        ready: sealTo !== null,
        note: machine && (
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
        ),
      }}
      checkName={(candidate) => rpc.managedAgents.secretNameProblem(candidate)}
      give={async (secret) => {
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
      }}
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
      declineRequest={async (requestId) => {
        try {
          return await rpc.managedAgents.declineAgentSecretRequest({ serverId, requestId });
        } finally {
          await reread();
        }
      }}
      deleteSecret={async (secretId) => {
        await rpc.managedAgents.deleteAgentSecret({ serverId, secretId });
        await reread();
      }}
    />
  );
}
