/** How long a new key for adding agents works: a number of days (1–365), or never. */
export type ApiKeyLifetime = number | 'never';

/** One of the keys a person's API keys page lists. */
export type ApiKeyRow = {
  id: string;
  /** What the list calls it: its label, or for an agent's key, its agent. */
  label: string;
  /** `registration` or `bootstrap` for a key that adds agents, `agent`, or `retired`. */
  type: string;
  /** The start of the key's hash, not of the key: it tells keys apart without showing one. */
  keyPrefix: string;
  createdAt: string;
  expiresAt: string | null;
  /** Whose it is, where the list holds other people's keys too; null where every key is the person's. */
  owner: string | null;
  /** For a retired key, the agent that still holds it; null for any other, or one no agent holds. */
  heldBy: string | null;
  canCopy: boolean;
  canDelete: boolean;
};

/** A key just made, with its full value, shown once. */
export type CreatedApiKey = {
  id: string;
  label: string;
  key: string;
  createdAt: string;
  expiresAt: string | null;
};

/** The page's keys, in the sections it lists them in. */
export type ApiKeySections = {
  registration: ApiKeyRow[];
  agent: ApiKeyRow[];
  /** Keys that no longer sign anything in, kept for someone to remove; the section shows only with one. */
  retired: ApiKeyRow[];
};

/**
 * How the app names the page's parts: Switch Console says "registration
 * key"; the web dashboard says "API key" and names the workspace.
 */
export type ApiKeyWords = {
  registrationTitle: string;
  /** A line under the registration keys' title; null for none. */
  registrationNote: string | null;
  createButton: string;
  labelPlaceholder: string;
  noRegistrationKeys: string;
  agentNote: string;
  noAgentKeys: string;
  retiredNote: string;
  /** What the second click to delete a key asks. */
  confirmDelete: (key: ApiKeyRow) => string;
};

/**
 * What the API keys page asks of the app: its wording, making, copying and
 * deleting a key, saying an action failed, and reading the keys again.
 */
export type ApiKeysHost = {
  words: ApiKeyWords;
  create: (label: string, lifetime: ApiKeyLifetime) => Promise<CreatedApiKey>;
  reveal: (key: ApiKeyRow) => Promise<string>;
  remove: (key: ApiKeyRow) => Promise<void>;
  /** Tells the person an action failed, the app's own way. */
  failed: (error: unknown, fallback: string) => void;
  /** The keys changed: read them again. */
  changed: () => void;
};

/** The keys as the page draws them: being read, unreadable, or read. */
export type ApiKeysState =
  | { kind: 'loading' }
  | { kind: 'failed'; message: string }
  | { kind: 'loaded'; keys: ApiKeySections };
