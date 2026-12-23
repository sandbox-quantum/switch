/**
 * A Claude login through Google Vertex AI, as a machine takes it: the
 * credential of a provider login of kind `vertex`, the JSON
 * `@switch-console/agent-providers`' `vertexLoginCredential` makes in
 * Console, checked here before it is sealed so a mistake is said at once
 * rather than by the machine.
 */

/** A Google Cloud project id: 6 to 30 lowercase letters, digits and hyphens, starting with a letter. */
export const GCP_PROJECT = /^[a-z][a-z0-9-]{4,28}[a-z0-9]$/;
const REGION = /^[a-z0-9-]{1,64}$/;

/** Claude on Vertex AI is served from the global endpoint unless the project pins a region. */
export const VERTEX_DEFAULT_REGION = 'global';

const REQUIRED: Record<string, readonly string[]> = {
  service_account: ['client_email', 'private_key'],
  authorized_user: ['client_id', 'client_secret', 'refresh_token'],
};

/** Throws, saying so, unless `project` is a Google Cloud project id. */
export function checkGcpProject(project: string): void {
  if (!GCP_PROJECT.test(project))
    throw new Error(
      `'${project}' is not a Google Cloud project id: 6 to 30 lowercase letters, digits and hyphens, starting with a letter.`
    );
}

/**
 * A Google credential's JSON, checked to have the fields a Vertex AI login
 * signs in with: a service account key, or (unless `serviceAccountOnly`)
 * the sign-in `gcloud auth application-default login` writes. Throws,
 * saying what is wrong.
 */
export function googleCredentialsOf(
  text: string,
  serviceAccountOnly = false
): Record<string, unknown> {
  let credentials: unknown;
  try {
    credentials = JSON.parse(text);
  } catch {
    throw new Error(
      serviceAccountOnly
        ? 'The service account key is not JSON.'
        : 'The Google credential is not JSON.'
    );
  }
  if (!credentials || typeof credentials !== 'object' || Array.isArray(credentials))
    throw new Error(
      serviceAccountOnly
        ? 'The service account key is not a JSON object.'
        : 'The Google credential is not a JSON object.'
    );
  const fields = credentials as Record<string, unknown>;
  const type = typeof fields.type === 'string' ? fields.type : null;
  const required =
    type && (!serviceAccountOnly || type === 'service_account') ? REQUIRED[type] : undefined;
  if (!required)
    throw new Error(
      serviceAccountOnly
        ? 'Only a service account key can be given: its JSON has "type": "service_account".'
        : 'Only a service account key or a Google sign-in from `gcloud auth application-default login` can be given.'
    );
  const missing = required.filter(
    (field) => typeof fields[field] !== 'string' || (fields[field] as string).trim() === ''
  );
  if (missing.length)
    throw new Error(
      `The ${type === 'service_account' ? 'service account key' : 'Google sign-in'} is missing ${missing.join(', ')}.`
    );
  return fields;
}

/**
 * Where a Vertex AI login's Google credential comes from: the key of a
 * service account that can use only Vertex AI, which forms recommend, or the
 * person's own Google Cloud sign-in, which gives the machine all of their
 * Google Cloud access.
 */
export type VertexSource = 'key' | 'own';

/** The two ways every Vertex AI login form offers, the recommended one first. */
export const VERTEX_SOURCES: { value: VertexSource; label: string }[] = [
  { value: 'key', label: 'Service account key (recommended)' },
  { value: 'own', label: 'Your Google Cloud sign-in' },
];

/**
 * Where a form reads a Vertex AI login's credential: a service account key
 * given in the form, the person's own sign-in on this computer (Console,
 * `thisComputer`), or, in a browser, which cannot read it, the file that sign-in
 * is kept in, given in the form.
 */
export type VertexFrom = 'key' | 'this-computer' | 'sign-in-file';

export function vertexFrom(source: VertexSource, thisComputer: boolean): VertexFrom {
  return source === 'key' ? 'key' : thisComputer ? 'this-computer' : 'sign-in-file';
}

/** Said beside a Vertex AI login that is the person's own sign-in: what it gives `machine`. */
export function ownSignInWarning(machine: string): string {
  return `This gives ${machine} all of your Google Cloud access, and agents there run any command they choose. A key for a Vertex-only service account gives it only Vertex AI.`;
}

/**
 * A Google credential's JSON given as `source`, checked as
 * `googleCredentialsOf` checks it and to be what the person chose, so the
 * warning an own sign-in carries is never skipped by giving one as a key.
 * Throws, saying which to choose instead.
 */
export function googleCredentialsAs(text: string, source: VertexSource): Record<string, unknown> {
  const credentials = googleCredentialsOf(text);
  const key = credentials.type === 'service_account';
  if (source === 'key' && !key)
    throw new Error(
      'This is a Google sign-in, not a service account key. Choose Your Google Cloud sign-in to give it.'
    );
  if (source === 'own' && key)
    throw new Error(
      'This is a service account key, not your own Google sign-in. Choose Service account key to give it.'
    );
  return credentials;
}

/** The credential of a `vertex` login; throws, saying what is wrong. */
export function vertexLoginCredential(input: {
  project: string;
  region: string;
  /** A service account key, or the sign-in `gcloud auth application-default login` writes, as JSON. */
  googleCredentials: string;
}): string {
  const project = input.project.trim();
  const region = input.region.trim();
  checkGcpProject(project);
  if (!REGION.test(region))
    throw new Error(`'${region}' is not a Vertex AI region, such as global or us-east5.`);
  const credentials = googleCredentialsOf(input.googleCredentials);
  return JSON.stringify({ v: 1, project, region, credentials });
}
