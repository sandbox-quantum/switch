/** A kind of login Switch can give a machine, sealed to it: switch-core's `LoginKind`. */
export type GivenLoginKind =
  | 'setup-token'
  | 'api-key'
  | 'auth-json'
  | 'vertex'
  | 'model-key'
  | 'bedrock';

/** The model providers a `model-key` login can be for. */
export const MODEL_PROVIDERS = [
  'anthropic',
  'openai',
  'google',
  'openrouter',
  'amazon-bedrock',
  'xai',
  'groq',
  'vertex',
] as const;
export type ModelProvider = (typeof MODEL_PROVIDERS)[number];

/** What Switch can do for a provider beyond running it, as the server's providers list says. */
export type ServedProviderSupport = {
  id: string;
  login_kinds: readonly GivenLoginKind[];
  local_sign_in: boolean;
  model_key: {
    providers: readonly ModelProvider[];
    model: 'required' | 'optional' | 'none';
    base_url: boolean;
  } | null;
  /** `cloud_only`: offered on a Switch Cloud box alone (Pi's and Cline's ChatGPT sign-in). */
  browser_sign_in: { account: string; cloud_only?: boolean } | null;
  cloud: {
    login: 'gateway' | 'kept';
    browser_sign_in: boolean;
    login_kinds: readonly GivenLoginKind[];
    /** Absent from a server older than model keys on a box. */
    model_providers?: readonly ModelProvider[];
  } | null;
};
