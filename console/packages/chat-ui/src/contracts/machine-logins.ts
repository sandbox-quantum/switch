import type { ModelProvider } from '../model/model-key-login';

/**
 * A provider login to give a machine: a key or token typed in (or a sign-in
 * file picked, `auth-json`), this
 * computer's own sign-in for the provider, read from its file, or (Claude
 * and Antigravity) Google Vertex AI, with a service account key pasted or picked, or this
 * computer's Google application-default sign-in, or a model provider's key
 * (`model-key`): the model provider, the key, and the model, endpoint,
 * region and (Vertex AI, whose key is a service account key's JSON) project,
 * each blank where not given; or (Claude) an Amazon Bedrock API key with its
 * region and maybe a model (`bedrock`).
 */
export type MachineLoginInput =
  | { source: 'typed'; kind: 'api-key' | 'setup-token' | 'auth-json'; credential: string }
  | {
      source: 'model-key';
      provider: ModelProvider;
      key: string;
      model: string;
      baseUrl: string;
      region: string;
      project: string;
    }
  | { source: 'bedrock'; key: string; region: string; model: string }
  | { source: 'this-computer' }
  | {
      source: 'vertex';
      project: string;
      region: string;
      credentials: { from: 'key'; json: string } | { from: 'this-computer' };
    };

/**
 * Where a browser sign-in on a machine stands: the machine is starting it
 * (with what it says it is doing, once it says); its page is open to sign in
 * on (with a code to type there, or waiting for the code the page shows to be
 * pasted back); or it ended.
 */
export type BrowserSignInState =
  | { state: 'starting'; message?: string }
  | { state: 'open'; url: string; userCode: string | null; needsCode: boolean }
  | { state: 'succeeded' }
  | { state: 'failed'; message: string };

/**
 * Which account a Kiro browser sign-in is with, as Switch sends it
 * (`params.kiro`): Google or GitHub, or the organization's IAM Identity
 * Center at its start URL and region. A Builder ID, Kiro's default, is sent
 * as no choice at all, so a machine whose controller predates the choice
 * still signs in with one.
 */
export type KiroSignInChoice =
  | { via: 'google' | 'github' }
  | { via: 'identity-center'; start_url: string; region: string };

/** What a browser sign-in is started with, beside the provider: for Kiro, the account chosen. */
export type BrowserSignInOptions = { kiro?: KiroSignInChoice };

/**
 * What an app does for a browser sign-in on a machine: start it, read it,
 * send it the code, and open its page.
 */
export type BrowserSignInHost = {
  /** Starts it; answers the operation the machine runs it as. */
  start: (options?: BrowserSignInOptions) => Promise<string>;
  read: (operationId: string) => Promise<BrowserSignInState>;
  sendCode: (operationId: string, code: string) => Promise<void>;
  /**
   * Opens the sign-in page outside the app, for one whose window opens no
   * tabs of its own (Console); null where following the link opens it in a
   * new tab, as in a browser.
   */
  openPage: ((url: string) => void) | null;
};
