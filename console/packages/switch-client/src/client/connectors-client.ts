import type {
  AgentSecret,
  AgentSecretDelivery,
  AgentSecretGrant,
  AgentSecretRequest,
  SecretDelivery,
  SecretExpiryChange,
} from '../contracts/agent-secrets';
import {
  type ServiceGrant,
  type ServiceGrants,
  type ConnectLevel,
  type ServiceConnection,
  type ServicePasteMethod,
  type WorkspaceServices,
  type ToolLevels,
  type GitHubConnection,
  type ConnectorApp,
  type ConnectorApps,
  type ConnectorAppCheck,
  type SaveConnectorAppInput,
  type ConnectorAppImpact,
  type ConnectorAppScope,
  type SavedConnectorApp,
  type GitHubAppManifestForm,
  type CreatedGitHubApp,
  type ServiceAgent,
  type ServiceInWorkspace,
  type SignInOutcome,
} from '../contracts/connectors';
import type {
  CustomConnectorAuth,
  CustomConnectorEdit,
  CustomInspection,
  CustomTestResult,
  CustomTool,
  NewCustomConnector,
} from '../model/custom-connectors';
import type { SealedLogin } from '../model/seal-login';
import type { SecretScope } from '../model/seal-secret';
import type { ChatsClientDeps, ChatsRequest } from './chats-client';

/** A 404 from whichever error type the app's `call` raises: each carries its `status`. */
function isNotFound(error: unknown): boolean {
  return (
    typeof error === 'object' && error !== null && (error as { status?: unknown }).status === 404
  );
}

const CONNECTOR_APPS_PATH: Record<ConnectorAppScope, string> = {
  server: '/connector-apps',
  organization: '/organizations/current/connector-apps',
};

/** Where a sign-in started here sends the browser, and the id the
 * connector's page reads its outcome by when the browser comes back. GitHub
 * signs in through its own App, so its flows have their own routes. */
function signInFlows(service: string): string {
  return service === 'github'
    ? '/provider-connections/github/flows'
    : `/service-connections/${service}/flows`;
}

/** What starts a sign-in: the choices, and the level where the person
 * picked one. An older server takes no level, so none is sent unpicked. */
function signInBody(
  choices: Record<string, string>,
  level: ConnectLevel | null
): Record<string, unknown> {
  return level === null ? { choices } : { choices, level };
}

/** Connectors: a person's and the workspace's service connections and the grants made from them, the connector apps the server's operator sets up, custom connectors, who uses a connector, and agent secrets. */
export class ConnectorsClient {
  constructor(private readonly deps: Pick<ChatsClientDeps, 'call'>) {}

  private async json<T>(path: string, request: ChatsRequest = {}): Promise<T> {
    return (await this.deps.call(path, request)).json() as Promise<T>;
  }

  private async none(path: string, request: ChatsRequest): Promise<void> {
    await this.deps.call(path, request);
  }

  /** The agent's grants; only its owner may read them. */
  async serviceGrants(agentId: string): Promise<ServiceGrants> {
    return this.json<ServiceGrants>(`/agents/${agentId}/service-grants`);
  }

  /**
   * Create or replace the agent's grant on a service. `warning` is set when
   * what the old grant gave out stays usable for a while.
   */
  async setServiceGrant(
    agentId: string,
    service: string,
    grant: {
      access: 'read' | 'write' | null;
      resources: Record<string, unknown>;
      destructive_mode?: 'off' | 'allow';
      allowed_destructive_tools?: string[];
    }
  ): Promise<{ grant: ServiceGrant; warning: string | null }> {
    // An on/off grant names no level: Switch gives it the connection's.
    const body =
      grant.access === null
        ? { resources: grant.resources }
        : {
            access: grant.access,
            resources: grant.resources,
            ...(grant.destructive_mode !== undefined
              ? { destructive_mode: grant.destructive_mode }
              : {}),
            ...(grant.allowed_destructive_tools !== undefined
              ? { allowed_destructive_tools: grant.allowed_destructive_tools }
              : {}),
          };
    return this.json(`/agents/${agentId}/service-grants/${service}`, { method: 'PUT', body: body });
  }

  /** Check the grant with its service now: a repository added back on GitHub
   * is reached again. Switch asks the service at most every 30 seconds. */
  async checkServiceGrant(agentId: string, service: string): Promise<{ grant: ServiceGrant }> {
    return this.json(`/agents/${agentId}/service-grants/${service}/check`, { method: 'POST' });
  }

  /** Forget repositories the grant chose and no longer reaches; at least one stays. */
  async dropServiceGrantRepositories(
    agentId: string,
    service: string,
    repositoryIds: number[]
  ): Promise<{ grant: ServiceGrant }> {
    return this.json(`/agents/${agentId}/service-grants/${service}/drop`, {
      method: 'POST',
      body: {
        repository_ids: repositoryIds,
      },
    });
  }

  /** Every catalog service and the signed-in person's connection to it. */
  async serviceConnections(): Promise<ServiceConnection[]> {
    return (await this.json<{ connections: ServiceConnection[] }>('/service-connections'))
      .connections;
  }

  async workspaceServices(): Promise<WorkspaceServices> {
    return this.json<WorkspaceServices>('/workspace/services');
  }

  /** Switch a service on or off for the workspace; `warning` says what could not be revoked yet. */
  async setWorkspaceService(
    service: string,
    enabled: boolean
  ): Promise<{ warning: string | null }> {
    return this.json(`/workspace/services/${service}`, { method: 'PUT', body: { enabled } });
  }

  /** Drop the workspace's own setting, so its organization's default applies. */
  async clearWorkspaceService(service: string): Promise<{ warning: string | null }> {
    return this.json(`/workspace/services/${service}`, { method: 'DELETE' });
  }

  async toolLevels(service: string): Promise<ToolLevels> {
    return this.json<ToolLevels>(`/service-connections/${encodeURIComponent(service)}/tool-levels`);
  }

  async removeServiceGrant(agentId: string, service: string): Promise<{ warning: string | null }> {
    return this.json(`/agents/${agentId}/service-grants/${service}`, { method: 'DELETE' });
  }

  async gitHubConnection(): Promise<GitHubConnection> {
    return this.json<GitHubConnection>('/provider-connections/github');
  }

  async connectorApps(scope: ConnectorAppScope): Promise<ConnectorApps> {
    return this.json<ConnectorApps>(CONNECTOR_APPS_PATH[scope]);
  }

  async saveConnectorApp(
    scope: ConnectorAppScope,
    service: string,
    input: SaveConnectorAppInput
  ): Promise<SavedConnectorApp> {
    const payload = await this.json<ConnectorApp & { checks?: ConnectorAppCheck[] }>(
      `${CONNECTOR_APPS_PATH[scope]}/${service}`,
      { method: 'PUT', body: input }
    );
    const { checks, ...app } = payload;
    return { app, checks: checks ?? [] };
  }

  async importConnectorApp(service: string): Promise<ConnectorApp> {
    return this.json<ConnectorApp>(`/connector-apps/${service}/import`, { method: 'POST' });
  }

  async checkConnectorApp(
    scope: ConnectorAppScope,
    service: string
  ): Promise<{ ok: boolean; checks: ConnectorAppCheck[] }> {
    return this.json(`${CONNECTOR_APPS_PATH[scope]}/${service}/check`, { method: 'POST' });
  }

  async startGitHubAppManifest(
    scope: ConnectorAppScope,
    service: string,
    input: {
      redirect_url: string;
      organization: string | null;
      only_owner: boolean;
      name_tag: string;
    }
  ): Promise<GitHubAppManifestForm> {
    return this.json<GitHubAppManifestForm>(`${CONNECTOR_APPS_PATH[scope]}/${service}/manifest`, {
      method: 'POST',
      body: input,
    });
  }

  async convertGitHubAppManifest(
    scope: ConnectorAppScope,
    service: string,
    code: string
  ): Promise<{ app: ConnectorApp; checks: ConnectorAppCheck[]; created: CreatedGitHubApp }> {
    const { checks, created, ...app } = await this.json<
      ConnectorApp & { checks: ConnectorAppCheck[]; created: CreatedGitHubApp }
    >(`${CONNECTOR_APPS_PATH[scope]}/${service}/manifest/conversion`, {
      method: 'POST',
      body: {
        code,
        replace: false,
      },
    });
    return { app, checks, created };
  }

  async connectorAppImpact(
    scope: ConnectorAppScope,
    service: string,
    clientId: string,
    newPins: boolean
  ): Promise<ConnectorAppImpact> {
    const params = new URLSearchParams({ client_id: clientId, new_pins: String(newPins) });
    return this.json<ConnectorAppImpact>(
      `${CONNECTOR_APPS_PATH[scope]}/${service}/impact?${params}`
    );
  }

  async removeConnectorApp(scope: ConnectorAppScope, service: string): Promise<ConnectorAppImpact> {
    return this.json<ConnectorAppImpact>(`${CONNECTOR_APPS_PATH[scope]}/${service}`, {
      method: 'DELETE',
    });
  }

  async serviceAgents(service: string): Promise<ServiceAgent[]> {
    return this.json<ServiceAgent[]>(`/service-connections/${service}/agents`);
  }

  /** Who uses a connector in this workspace: its admins only. */
  async serviceInWorkspace(service: string): Promise<ServiceInWorkspace> {
    return this.json<ServiceInWorkspace>(`/service-connections/${service}/workspace`);
  }

  /** End someone else's connection, as a workspace admin. */
  async revokeServiceConnection(
    service: string,
    userId: string
  ): Promise<{ warning: string | null }> {
    return this.json(`/service-connections/${service}/people/${userId}`, { method: 'DELETE' });
  }

  /** End your own connection; `warning` names what could not be revoked. */
  async disconnectService(service: string): Promise<{ warning: string | null }> {
    return this.json(`/service-connections/${service}`, { method: 'DELETE' });
  }

  /** Start a sign-in here with what the person picked for the service's
   * choices (a site), or none where it asks nothing, at `level`, or the
   * highest the service offers where null. */
  async startWebSignIn(
    service: string,
    choices: Record<string, string>,
    level: ConnectLevel | null
  ): Promise<{ id: string; url: string }> {
    return this.json(`${signInFlows(service)}/web`, {
      method: 'POST',
      body: signInBody(choices, level),
    });
  }

  /** Begin a manual-step sign-in: the vendor's page to open, which comes back
   * to an address on this computer that the person pastes back. */
  async startManualSignIn(
    service: string,
    choices: Record<string, string>,
    level: ConnectLevel | null
  ): Promise<{ id: string; url: string }> {
    return this.json(`${signInFlows(service)}/paste`, {
      method: 'POST',
      body: signInBody(choices, level),
    });
  }

  /** Finish a manual-step sign-in with the address the browser landed on. */
  async finishManualSignIn(service: string, id: string, address: string): Promise<unknown> {
    return this.json(`${signInFlows(service)}/${encodeURIComponent(id)}/paste`, {
      method: 'POST',
      body: { address },
    });
  }

  async signInOutcome(service: string, id: string): Promise<SignInOutcome> {
    const answer = await this.json<SignInOutcome & { login?: string }>(
      `${signInFlows(service)}/${id}`
    );
    return {
      status: answer.status,
      account: answer.account ?? (answer.login || null),
      error: answer.error,
      warning: answer.warning,
    };
  }

  /** Done with a sign-in's outcome: it is dropped rather than left to expire. */
  async dropSignIn(service: string, id: string): Promise<void> {
    return this.none(`${signInFlows(service)}/${id}`, { method: 'DELETE' });
  }

  /** Connect a service by pasting a token or keys in place of signing in, at
   * the site picked, once its vendor accepts them; pasting again replaces them. */
  async connectServiceWithPaste(
    service: string,
    paste: {
      method: ServicePasteMethod['method'];
      fields: Record<string, string>;
      choices: Record<string, string>;
    }
  ): Promise<{ warning: string | null; external_identity: string }> {
    return this.json(`/service-connections/${service}/paste`, { method: 'PUT', body: paste });
  }

  /** Connect a key-based connector, or replace its key, once the vendor accepts it. */
  async connectServiceWithKey(
    service: string,
    fields: Record<string, string>
  ): Promise<{ warning: string | null; external_identity: string }> {
    return this.json(`/service-connections/${service}/key`, { method: 'PUT', body: { fields } });
  }

  // ── Custom connectors: a remote MCP server someone adds by its address ────
  async inspectCustomConnector(url: string): Promise<CustomInspection> {
    return this.json('/custom-connectors/inspect', { method: 'POST', body: { url } });
  }

  /** A key or no credentials: its tools. A sign-in: whether it can start (`sign_in_ready`). */
  async testCustomConnector(auth: CustomConnectorAuth): Promise<CustomTestResult> {
    return this.json('/custom-connectors/test', { method: 'POST', body: auth });
  }

  /** A custom connector's server's own icon, fetched by Switch (never a third party), as a `data:` URL. */
  async customConnectorIcon(url: string): Promise<{ icon_data_url: string | null }> {
    return this.json('/custom-connectors/icon', { method: 'POST', body: { url } });
  }

  /** Add one; with a key or no credentials the person adding it is connected. The new entry, as listed. */
  async createCustomConnector(connector: NewCustomConnector): Promise<ServiceConnection> {
    return this.json('/custom-connectors', { method: 'POST', body: connector });
  }

  async updateCustomConnector(slug: string, edit: CustomConnectorEdit): Promise<ServiceConnection> {
    return this.json(`/custom-connectors/${encodeURIComponent(slug)}`, {
      method: 'PATCH',
      body: edit,
    });
  }

  /** Remove it: every person's connection and every agent's grant on it go too.
   * `warnings` says what Switch could not revoke at the server. */
  async removeCustomConnector(slug: string): Promise<{ warnings: string[] }> {
    return this.json(`/custom-connectors/${encodeURIComponent(slug)}`, { method: 'DELETE' });
  }

  /** Its tools, listed live with the person's own connection. */
  async customConnectorTools(slug: string): Promise<CustomTool[]> {
    return (
      await this.json<{ tools: CustomTool[] }>(
        `/custom-connectors/${encodeURIComponent(slug)}/tools`
      )
    ).tools;
  }

  /** Connect one that takes no credentials. */
  async connectCustomConnector(slug: string): Promise<void> {
    return this.none(`/custom-connectors/${encodeURIComponent(slug)}/connect`, { method: 'POST' });
  }

  // ── Agent secrets: a person's own, sealed in the browser to one machine ───
  /** The person's own secrets with their grants, never a value; null when the server keeps none (a 404). */
  async agentSecrets(): Promise<AgentSecret[] | null> {
    try {
      return (await this.json<{ secrets: AgentSecret[] }>('/agent-secrets')).secrets;
    } catch (error) {
      if (isNotFound(error)) return null;
      throw error;
    }
  }

  /** The newest deliveries of the person's secrets into agent sessions, newest first. */
  async agentSecretDeliveries(): Promise<AgentSecretDelivery[]> {
    return (
      await this.json<{ deliveries: AgentSecretDelivery[] }>('/agent-secrets/deliveries?limit=200')
    ).deliveries;
  }

  /** What the person's agents asked for, waiting for an answer; null when the server takes no requests (a 404). */
  async agentSecretRequests(): Promise<AgentSecretRequest[] | null> {
    try {
      return (await this.json<{ requests: AgentSecretRequest[] }>('/agent-secrets/requests'))
        .requests;
    } catch (error) {
      if (isNotFound(error)) return null;
      throw error;
    }
  }

  /** Declines what one of the person's agents asked for; Switch tells the agent. */
  async declineAgentSecretRequest(requestId: string): Promise<{ agent_told: boolean }> {
    return this.json(`/agent-secrets/requests/${encodeURIComponent(requestId)}/decline`, {
      method: 'POST',
    });
  }

  /** Names a new secret; its value goes with each grant, sealed. */
  async createAgentSecret(secret: {
    name: string;
    note: string;
    expires_at: string | null;
  }): Promise<AgentSecret> {
    return (
      await this.json<{ secret: AgentSecret }>('/agent-secrets', { method: 'POST', body: secret })
    ).secret;
  }

  /** Gives a secret to an agent, sealed to its machine's key for `scope`; replaces any grant of it the agent has. */
  async putAgentSecretGrant(
    secretId: string,
    agentId: string,
    grant: { delivery: SecretDelivery; scope: SecretScope; sealed: SealedLogin }
  ): Promise<{
    grant: AgentSecretGrant;
    answered_request?: { request_id: string; agent_told: boolean } | null;
  }> {
    return this.json(
      `/agent-secrets/${encodeURIComponent(secretId)}/grants/${encodeURIComponent(agentId)}`,
      { method: 'PUT', body: grant }
    );
  }

  /** Takes a secret back from an agent. */
  async deleteAgentSecretGrant(secretId: string, agentId: string): Promise<void> {
    await this.json(
      `/agent-secrets/${encodeURIComponent(secretId)}/grants/${encodeURIComponent(agentId)}`,
      { method: 'DELETE' }
    );
  }

  async setAgentSecretNote(secretId: string, note: string): Promise<void> {
    await this.json(`/agent-secrets/${encodeURIComponent(secretId)}/note`, {
      method: 'PUT',
      body: { note },
    });
  }

  /** Changes when a secret expires, which revokes every grant of it: each sealed the old expiry. */
  async setAgentSecretExpiry(
    secretId: string,
    expiresAt: string | null
  ): Promise<SecretExpiryChange> {
    const { revoked_grants, message } = await this.json<SecretExpiryChange>(
      `/agent-secrets/${encodeURIComponent(secretId)}/expiry`,
      { method: 'PUT', body: { expires_at: expiresAt } }
    );
    return { revoked_grants, message };
  }

  /** Deletes a secret and every grant of it. */
  async deleteAgentSecret(secretId: string): Promise<void> {
    await this.json(`/agent-secrets/${encodeURIComponent(secretId)}`, { method: 'DELETE' });
  }
}
