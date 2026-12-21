/**
 * Antigravity on a Switch Cloud box, on a Vertex AI login or a Gemini API key
 * the provider gateway fronts. agy has an enterprise gateway mode of its own
 * (`AGY_LLM_GATEWAY_URL`, Google's "Connect Antigravity to an Enterprise
 * Gateway"): it sends its Gemini API calls (`POST /v1beta/models/<model>:
 * streamGenerateContent?alt=sse`, and for its web search a `:generateContent`
 * grounded with Google Search) to the gateway with the key in
 * `Authorization: Bearer`, and takes plain http on a loopback address. The
 * gateway sends each call on to Vertex AI with the login's own token, or to
 * the Gemini API with the key (which takes the calls as they are, Vertex AI's
 * `labels` included), so agy holds only the agent's gateway token, never a
 * Google credential.
 *
 * agy is given its model list and tiers too: with none, it asks the gateway
 * for one, then falls back to a list built into it that names a model Vertex
 * AI does not serve. Every model here answered a prompt and a tool call
 * through the gateway, with the agy release `ANTIGRAVITY_GATEWAY_CHECKED_WITH`
 * names, at Vertex AI's `global` location, the only one serving them; the
 * Gemini API serves each of them too.
 */

/** The variable whose presence puts agy in its gateway mode. */
export const ANTIGRAVITY_GATEWAY_URL = 'AGY_LLM_GATEWAY_URL';

/** The agy release the model list and tiers were checked with: the box image's `AGY_VERSION`. */
export const ANTIGRAVITY_GATEWAY_CHECKED_WITH = '1.5.21-6662629461196800';

/** The models agy offers on the gateway, the first its default. */
export const ANTIGRAVITY_GATEWAY_MODELS: readonly string[] = [
  'gemini-4-neon',
  'gemini-4-carbon',
  'gemini-4-argon',
  'gemini-4-hydrogen',
  'gemini-3.8-flash',
  'gemini-3.7-flash',
  'gemini-3.5-flash',
  'gemini-3.1-pro-preview',
  'gemini-3-flash-preview',
  'gemini-3.1-flash-lite',
];

/**
 * The model agy uses for each of its tiers: its utility calls (a
 * conversation's title), its Flash tier, and its Pro reasoning tier.
 */
export const ANTIGRAVITY_GATEWAY_TIERS = {
  flashLite: 'gemini-3.1-flash-lite',
  flash: 'gemini-3.8-flash',
  pro: 'gemini-4-neon',
} as const;

/**
 * agy's environment on the gateway: the gateway's endpoint and the agent's
 * token, the Gemini API wire protocol, and Switch's model list and tiers.
 * The variables agy could sign in with otherwise are set blank, so only the
 * gateway is signed in with.
 */
export function antigravityGatewayEnvironment(
  endpoint: string,
  token: string
): Record<string, string> {
  return {
    GEMINI_API_KEY: '',
    AGY_ADC_AUTH: '',
    GOOGLE_APPLICATION_CREDENTIALS: '',
    [ANTIGRAVITY_GATEWAY_URL]: endpoint,
    AGY_LLM_GATEWAY_API_KEY: token,
    AGY_LLM_GATEWAY_WIRE_PROTOCOL: 'genai',
    AGY_LLM_GATEWAY_MODELS: ANTIGRAVITY_GATEWAY_MODELS.join(','),
    AGY_LLM_GATEWAY_TIER_FLASH_LITE: ANTIGRAVITY_GATEWAY_TIERS.flashLite,
    AGY_LLM_GATEWAY_TIER_FLASH: ANTIGRAVITY_GATEWAY_TIERS.flash,
    AGY_LLM_GATEWAY_TIER_PRO: ANTIGRAVITY_GATEWAY_TIERS.pro,
  };
}

/** Whether agy runs in its gateway mode in `env`. */
export function onAntigravityGateway(env: Record<string, string>): boolean {
  return Boolean(env[ANTIGRAVITY_GATEWAY_URL]);
}
