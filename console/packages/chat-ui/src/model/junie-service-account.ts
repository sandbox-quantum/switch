/**
 * A JetBrains service account given to Junie (AI Seats in JetBrains Console:
 * a client id and secret, and a workspace other than the account's default),
 * as the credential of Junie's `api-key` login: the JSON
 * `@switch-console/agent-providers`' `junieServiceAccountCredential` makes,
 * checked here before it is sealed so a mistake is said at once rather than
 * by the machine. A test holds the two to the same shape.
 */

const PRINTABLE = /^[\x21-\x7e]+$/;

export type JunieServiceAccountDraft = { id: string; secret: string; workspace: string };

export const EMPTY_JUNIE_SERVICE_ACCOUNT: JunieServiceAccountDraft = {
  id: '',
  secret: '',
  workspace: '',
};

/** Whether the form has what a service account needs: its id and secret. */
export function junieServiceAccountReady(draft: JunieServiceAccountDraft): boolean {
  return draft.id.trim() !== '' && draft.secret.trim() !== '';
}

/** The credential of a Junie `api-key` login holding `draft`; throws, saying what is wrong. */
export function junieServiceAccountCredential(draft: JunieServiceAccountDraft): string {
  const id = draft.id.trim();
  const secret = draft.secret.trim();
  const workspace = draft.workspace.trim();
  if (!id) throw new Error("Enter the service account's client ID.");
  if (!secret) throw new Error("Enter the service account's client secret.");
  const word = (value: string, what: string, max: number) => {
    if (!PRINTABLE.test(value) || value.length > max)
      throw new Error(`The ${what} must be one word of printable characters.`);
  };
  word(id, 'client ID', 512);
  word(secret, 'client secret', 8192);
  if (workspace) word(workspace, 'workspace ID', 512);
  return JSON.stringify({
    v: 1,
    service_account: { id, secret, ...(workspace ? { workspace } : {}) },
  });
}
