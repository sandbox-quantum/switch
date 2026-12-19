import type { ManagedAgent } from "@switch-console/switch-client/contracts/management";
import { AgentSecretsTab } from "@switch-console/chat-ui/components/agent-secrets-tab";
import type { GiveAgentSecretInput, SecretAnswerResult } from "@switch-console/chat-ui/contracts/agent-secrets";
import { sealingKeyId } from "@switch-console/chat-ui/model/seal-login";
import { type SecretScope, sealAgentSecret } from "@switch-console/chat-ui/model/seal-secret";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { connectorsClient } from "../../data/clients";
import type { Controller } from "@switch-console/switch-client/contracts/management";
import { managementClient } from "../../data/clients";

const fetchAgentSecretDeliveries = (...args: Parameters<typeof connectorsClient.agentSecretDeliveries>) => connectorsClient.agentSecretDeliveries(...args);
const fetchAgentSecretRequests = (...args: Parameters<typeof connectorsClient.agentSecretRequests>) => connectorsClient.agentSecretRequests(...args);
const fetchAgentSecrets = (...args: Parameters<typeof connectorsClient.agentSecrets>) => connectorsClient.agentSecrets(...args);

const SECRETS_KEY = ["agent-secrets"];
/** How often what the person's agents ask for and hold is read again while the section shows, as in Console. */
const WATCHED_MS = 30_000;
/** How often while a request waits, so one answered elsewhere stops showing. */
const PENDING_MS = 5_000;

const CANNOT_DELIVER_SECRETS = "This device's agent controller is too old to deliver secrets; update it.";

/**
 * Why `name` cannot carry a secret, or null.
 * shortcut: Switch's own rule (`secret_name_problem`), not Console's fuller
 * reserved list, which lives in a Node-only package; the machine refuses a
 * reserved name when it opens the secret. Share the list if it moves to a
 * browser-safe module.
 */
function secretNameProblem(name: string): string | null {
  if (name.length > 128) return "is longer than 128 characters";
  if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(name))
    return "is not a variable name (letters, digits and _, not starting with a digit)";
  if (name.toUpperCase().startsWith("SWITCH_")) return "is reserved for Switch";
  return null;
}

type SealingKey = { key: string; controllerId: string } | { refused: string };

/** The key Switch reports for the agent's machine, refused where Console's controller refuses it. */
async function sealingKeyOf(controller: Controller | undefined, agentName: string): Promise<SealingKey> {
  if (!controller) return { refused: `${agentName} runs on no device of yours, so there is no key to seal a secret to.` };
  const offered = controller.public_key;
  if (offered?.alg !== "X25519")
    return { refused: `${controller.name} cannot be given a secret: its controller has no key for one. Update the controller on it.` };
  if ((await sealingKeyId(offered.key)) !== offered.key_id)
    return { refused: `Switch sent a key for ${controller.name} that does not match its id.` };
  if (!controller.status?.controller.features?.includes("agent.secrets")) return { refused: CANNOT_DELIVER_SECRETS };
  return { key: offered.key, controllerId: controller.id };
}

/**
 * What the person's agents asked for, waiting for an answer: one query for the
 * Secrets section and every request card in a chat. `watch` reads it again on
 * a timer, which only the section does; while any request waits, every reader
 * reads it more often, as in Console.
 */
export function useAgentSecretRequests(watch: boolean) {
  return useQuery({
    queryKey: [...SECRETS_KEY, "requests"],
    queryFn: fetchAgentSecretRequests,
    retry: false,
    staleTime: WATCHED_MS,
    refetchInterval: (query) => (query.state.data?.length ? PENDING_MS : watch ? WATCHED_MS : false),
  });
}

/**
 * Sealing the person's secrets to `managedAgent`'s machine and answering what
 * it asked, as the Secrets section and a chat's request card both do: the
 * machine's key as Switch reports it, and give and decline, each rereading the
 * person's secrets once it settles.
 */
export function useSecretAnswers(managedAgent: ManagedAgent) {
  const agentId = managedAgent.agent_id;
  const name = managedAgent.display_name || managedAgent.name;
  const queryClient = useQueryClient();
  const sealingKey = useQuery({
    queryKey: [...SECRETS_KEY, "sealing-key", managedAgent.controller_id],
    queryFn: async () =>
      sealingKeyOf((await managementClient.controllers()).find((each) => each.id === managedAgent.controller_id), name),
    staleTime: 0,
  });
  const key = sealingKey.data;
  const reread = () => queryClient.invalidateQueries({ queryKey: SECRETS_KEY });

  const give = async (given: GiveAgentSecretInput): Promise<SecretAnswerResult> => {
    try {
      if (!key || "refused" in key) throw new Error(`There is no key to seal ${name}’s secret to.`);
      // A browser offers WebCrypto only on a secure page.
      if (!globalThis.crypto?.subtle) throw new Error("Giving an agent a secret requires HTTPS.");
      const owned = await connectorsClient.agentSecrets();
      if (owned === null) throw new Error("Switch keeps no agent secrets here.");
      const secret =
        owned.find((each) => each.name === given.name) ??
        (await connectorsClient.createAgentSecret({ name: given.name, note: given.note, expires_at: given.expiresAt }));
      // Switch compares the sealed expiry with the one it stored, so it is sealed as Switch wrote it.
      const scope: SecretScope = {
        controllerId: key.controllerId,
        agentId,
        secretId: secret.id,
        name: given.name,
        delivery: given.delivery,
        expiresAt: secret.expires_at,
      };
      const sealed = await sealAgentSecret({ publicKey: key.key, scope, value: given.value });
      const granted = await connectorsClient.putAgentSecretGrant(secret.id, agentId, { delivery: given.delivery, scope, sealed });
      return { agentTold: granted.answered_request?.agent_told ?? null };
    } catch (error) {
      // A refusal may be a key that changed since it was read.
      void sealingKey.refetch();
      throw error;
    } finally {
      await reread();
    }
  };

  const decline = async (requestId: string): Promise<SecretAnswerResult> => {
    try {
      return { agentTold: (await connectorsClient.declineAgentSecretRequest(requestId)).agent_told };
    } finally {
      await reread();
    }
  };

  const sealing = {
    ready: key !== undefined && !("refused" in key),
    note: sealingKey.error ? (
      <p role="alert" className="text-xs text-foreground-destructive">
        The key to seal secrets to could not be read: {sealingKey.error.message}
      </p>
    ) : key && "refused" in key ? (
      <p role="alert" className="text-xs text-foreground-destructive">
        {key.refused}
      </p>
    ) : null,
  };

  return { sealing, give, decline, reread };
}

/**
 * A managed agent's Secrets section, as Switch Console's: its owner's secrets
 * given to it, each value sealed here in the browser to the key Switch
 * reports for its machine, so Switch only stores and passes on ciphertext.
 */
export function AgentSecretsView({
  managedAgent,
  chatOf,
}: {
  managedAgent: ManagedAgent;
  chatOf: (roomId: string) => { title: string; open: () => void } | null;
}) {
  const agentId = managedAgent.agent_id;
  const name = managedAgent.display_name || managedAgent.name;
  const machineName = managedAgent.controller_kind === "ec2" ? "Switch Cloud" : (managedAgent.controller_name ?? null);
  const secrets = useQuery({ queryKey: SECRETS_KEY, queryFn: fetchAgentSecrets, retry: false });
  const deliveries = useQuery({
    queryKey: [...SECRETS_KEY, "deliveries"],
    queryFn: fetchAgentSecretDeliveries,
    retry: false,
    refetchInterval: WATCHED_MS,
  });
  const requests = useAgentSecretRequests(true);
  const { sealing, give, decline, reread } = useSecretAnswers(managedAgent);

  return (
    <AgentSecretsTab
      agentId={agentId}
      agentName={name}
      machineName={machineName}
      secrets={secrets}
      deliveries={deliveries}
      requests={requests}
      chatOf={chatOf}
      sealing={sealing}
      sealedWhere={`Sealed in this browser to the key Switch reports for ${machineName ?? "its device"} (Switch Console pins that key; a browser can't). Switch keeps only ciphertext.`}
      checkName={async (candidate) => secretNameProblem(candidate)}
      give={give}
      revoke={async (secretId) => {
        await connectorsClient.deleteAgentSecretGrant(secretId, agentId);
        await reread();
      }}
      setNote={async (secretId, note) => {
        await connectorsClient.setAgentSecretNote(secretId, note);
        await reread();
      }}
      setExpiry={async (secretId, expiresAt) => {
        const changed = await connectorsClient.setAgentSecretExpiry(secretId, expiresAt);
        await reread();
        return changed;
      }}
      declineRequest={decline}
      deleteSecret={async (secretId) => {
        await connectorsClient.deleteAgentSecret(secretId);
        await reread();
      }}
    />
  );
}
