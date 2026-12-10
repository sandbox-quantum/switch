/**
 * A person's own secrets and their grants to that person's agents, as
 * Switch's `/agent-secrets` routes answer them. Never a value: the owner's
 * Console seals it to the agent's machine, and Switch keeps only ciphertext.
 */

/** How a grant reaches the agent's sessions: a variable, a file, or a hidden MCP server. */
export type SecretDelivery = 'env' | 'file' | 'hidden';

export type AgentSecretGrant = {
  grant_id: string;
  agent_id: string;
  controller_id: string;
  delivery: SecretDelivery;
  revision: number;
  /** The scope the value was sealed for; `url` only for a hidden secret. */
  scope: { sessionMaxSeconds: number; url?: string };
  created_at: string;
  updated_at: string;
};

export type AgentSecret = {
  id: string;
  name: string;
  note: string;
  expires_at: string | null;
  created_at: string;
  updated_at: string;
  grants: AgentSecretGrant[];
};

/** What changing a secret's expiry did: it revokes every grant, whose sealed scope names the old one. */
export type SecretExpiryChange = { revoked_grants: number; message: string | null };

/** A machine delivering one of the owner's secrets into an agent session. */
export type AgentSecretDelivery = {
  id: string;
  agent_id: string;
  controller_id: string;
  secret_id: string;
  secret_name: string;
  grant_revision: number;
  session_id: string;
  delivered_at: string;
};

/**
 * A secret to give an agent, from the owner's form. `note` and `expiresAt`
 * name a new secret; one the owner already has by `name` keeps its own.
 */
export type GiveAgentSecretInput = {
  name: string;
  value: string;
  note: string;
  expiresAt: string | null;
  delivery: SecretDelivery;
  sessionMaxSeconds: number;
  hidden: { url: string; headerName: string; headerTemplate: string } | null;
};

/**
 * Whether Switch told the agent how its request was answered: null when the
 * action answered no request, false when telling it failed (the answer stands).
 */
export type SecretAnswerResult = { agentTold: boolean | null };

/** A secret one of the owner's agents asked for (`request_secret`), waiting for an answer. */
export type AgentSecretRequest = {
  request_id: string;
  agent_id: string;
  agent_name: string;
  name: string;
  purpose: string;
  /** What the agent asked for; the owner picks the delivery when giving it. */
  delivery: 'visible' | 'hidden';
  requested_at: string;
  expires_at: string;
};
