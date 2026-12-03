import "@switch-console/chat-ui/theme.css";
import { CircularProgress } from "@mui/material";
import { ApiKeys } from "@switch-console/chat-ui/components/api-keys";
import type { ApiKeyRow, ApiKeysHost, ApiKeysState, ApiKeyWords } from "@switch-console/chat-ui/contracts/api-keys";
import { splitApiKeys } from "@switch-console/chat-ui/model/api-keys";
import { failureText } from "@switch-console/chat-ui/model/failures";
import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
import { Alert, AlertAction, AlertDescription } from "@switch-console/chat-ui/primitives/alert";
import { Button } from "@switch-console/chat-ui/primitives/button";
import { PageHeader } from "@switch-console/chat-ui/primitives/page-header";
import { useMemo, useState } from "react";
import { useAuth } from "../../data/AuthContext";
import {
  type ApiKeyDetail,
  createApiKey,
  deleteApiKey,
  loadApiKeys,
  loadWorkspaceApiKeys,
  revealApiKey,
} from "../../data/api";
import { type ListScope, listScopeOf } from "../../data/listScope";
import { useLoad } from "../workspace/useLoad";

/** What an agent key is called: its agent's name now, or, its agent gone,
 *  the name it was made for. */
function agentKeyName(key: ApiKeyDetail): string {
  return key.agent_name ?? `${key.label} (agent deleted)`;
}

/** A key as Switch Console's list draws it: by its agent's name for an
 *  agent key, by whose it is in a list of everyone's. */
function webKeyRow(key: ApiKeyDetail, everyone: boolean): ApiKeyRow {
  return {
    id: key.id,
    label: key.type === "agent" ? agentKeyName(key) : key.label,
    type: key.type,
    keyPrefix: key.key_prefix,
    createdAt: key.created_at,
    expiresAt: key.expires_at,
    owner: everyone ? key.owner_name : null,
    heldBy: key.type === "retired" ? key.agent_name : null,
    canCopy: key.can_reveal,
    canDelete: key.can_delete,
  };
}

function webWords(workspace: string, userId: string, keys: readonly ApiKeyDetail[]): ApiKeyWords {
  const ownerOf = (row: ApiKeyRow) => keys.find((key) => key.id === row.id);
  return {
    registrationTitle: "Keys for adding agents",
    registrationNote: `Each lets whoever holds it add agents to ${workspace}.`,
    createButton: "Create API key",
    labelPlaceholder: "Label, such as the agent or device it is for",
    noRegistrationKeys: "No keys for adding agents yet.",
    agentNote:
      "One per agent, made when it's added. It's how the agent signs in, so only its owner can copy it, and it goes when the agent is deleted.",
    noAgentKeys: "No agent has a key yet. An agent gets its own key when it's added.",
    retiredNote:
      "Keys that no longer sign anything in, kept here for someone to remove. Nobody can copy one. A key an agent still holds can go once that agent is deleted.",
    confirmDelete: (row) => {
      const key = ownerOf(row);
      return key && key.owner_id !== userId ? `Delete ${key.owner_name}'s key?` : "Delete?";
    },
  };
}

/** The workspace's API keys, or a member's own, on Switch Console's page:
 *  the keys that add agents, the key each agent signs in with, and any
 *  retired ones. Only a key's owner can copy it; an admin sees everyone's
 *  and deletes anyone's key that adds agents. */
export default function ApiKeysPage() {
  const { session, capabilities } = useAuth();
  const tenant = session?.tenant;
  if (!session || !tenant) return <CircularProgress />;

  const scope = listScopeOf(capabilities);
  // A change of role changes what the lists hold; start them again.
  return <WebApiKeys key={scope} scope={scope} userId={session.user.id} workspace={tenant.name} />;
}

function WebApiKeys({ scope, userId, workspace }: { scope: ListScope; userId: string; workspace: string }) {
  const everyone = scope === "workspace";
  const { data, error, loading, refetch } = useLoad(everyone ? loadWorkspaceApiKeys : loadApiKeys);
  const [failure, setFailure] = useState<string | null>(null);

  const host = useMemo<ApiKeysHost>(
    () => ({
      words: webWords(workspace, userId, data ?? []),
      create: async (label, lifetime) => {
        const made = await createApiKey(label, lifetime);
        return { id: made.id, label: made.label, key: made.key, createdAt: made.created_at, expiresAt: made.expires_at };
      },
      reveal: (row) => revealApiKey(row.id),
      remove: async (row) => {
        try {
          await deleteApiKey(row.id);
        } catch (err) {
          // The refusal may be that it is already gone: the list catches up
          // while the page says why.
          void refetch();
          throw err;
        }
      },
      failed: (err, fallback) => setFailure(failureText(err, fallback)),
      changed: () => void refetch(),
    }),
    [workspace, userId, data, refetch],
  );

  let state: ApiKeysState | null;
  if (data === null) state = loading ? { kind: "loading" } : null;
  else {
    const { registration, agent, retired } = splitApiKeys(data.map((key) => webKeyRow(key, everyone)));
    state = { kind: "loaded", keys: { registration, agent, retired } };
  }

  return (
    <div className={`${SHARED_UI_CLASS} space-y-8 pb-10`}>
      <PageHeader
        title="API keys"
        description={everyone ? `The keys in ${workspace}. Only a key's owner can copy it.` : `Your keys in ${workspace}.`}
      />
      {error !== null && !(data === null && loading) && (
        <Alert variant={data === null ? "destructive" : "warning"}>
          <AlertDescription>
            {data === null
              ? `Couldn't load the API keys: ${error}`
              : `Couldn't refresh the API keys: ${error}. These are the keys as last loaded.`}
          </AlertDescription>
          <AlertAction>
            <Button size="sm" variant="outline" onClick={() => void refetch()}>
              Retry
            </Button>
          </AlertAction>
        </Alert>
      )}
      {failure && (
        <Alert variant="destructive">
          <AlertDescription>{failure}</AlertDescription>
          <AlertAction>
            <Button size="sm" variant="ghost" onClick={() => setFailure(null)}>
              Dismiss
            </Button>
          </AlertAction>
        </Alert>
      )}
      {state && <ApiKeys state={state} host={host} />}
    </div>
  );
}
