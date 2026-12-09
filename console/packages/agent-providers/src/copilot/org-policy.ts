/**
 * What to tell a person whose Copilot seat an organization's Copilot policy
 * limits, from what Copilot CLI said. A Business or Enterprise admin can turn
 * off the Copilot CLI itself, MCP servers (which is how Switch's tools reach
 * an agent), a model, Assisted permissions or Allow All; only the admin can
 * turn them back on, so the room says who to ask.
 *
 * The wording is Copilot CLI 1.0.124's own, from its bundle ("Third-party MCP
 * servers are disabled by your organization's Copilot policy", "You may need
 * to contact your organization administrator to enable this model",
 * "Bypass permissions mode has been disabled by policy"). GitHub's own words
 * for a seat refused the CLI altogether were not recorded (no test
 * organization): it is read from Copilot CLI named with "disabled", "not
 * enabled" or "blocked", or from any mention of a policy. Assisted
 * permissions an organization turned off are refused before a session starts
 * (`copilotPermissions`), with its own advice, which is left as it is.
 */

const ADMIN = "your organization's Copilot admin";

const MCP_OFF = /MCP servers? (?:are|is) disabled by (?:your )?(?:organization|enterprise)/i;
const MODEL_OFF = /contact your (?:organization )?administrator to enable this model/i;
const CLI_OFF =
  /Copilot CLI\b[^\n]{0,80}\b(?:disabled|not enabled|not allowed|blocked)\b|\b(?:disabled|not enabled|blocked)\b[^\n]{0,80}\bCopilot CLI\b/i;
/** A message that already says whom to ask. */
const NAMES_THE_ADMIN = /Copilot admin/i;
const ANY_POLICY =
  /\b(?:disabled|blocked|not (?:allowed|enabled))\b[^\n]*\bby (?:your )?(?:organization|enterprise|administrator|admin)(?:'s)?\b|\b(?:organization|enterprise|administrator)(?:'s)? (?:Copilot )?polic(?:y|ies)\b|\bdisabled by policy\b/i;

export function explainCopilotFailure(message: string): string | undefined {
  if (NAMES_THE_ADMIN.test(message)) return undefined;
  if (MCP_OFF.test(message))
    return `Your organization's Copilot policy turns off MCP servers, and Switch's tools reach Copilot as one, so this agent can't post to rooms or use Switch's tools. Ask ${ADMIN} to allow MCP servers in Copilot for your seat.`;
  if (MODEL_OFF.test(message))
    return `Your organization's Copilot policy doesn't allow this model. Choose another model for this agent, or ask ${ADMIN} to enable it.`;
  if (CLI_OFF.test(message))
    return `Your organization's Copilot policy doesn't let your seat use Copilot CLI. Ask ${ADMIN} to turn on the Copilot CLI policy for you, or sign Copilot in with an account it allows.`;
  if (ANY_POLICY.test(message))
    return `Your organization's Copilot policy blocks this. Ask ${ADMIN} to allow it for your seat.`;
  return undefined;
}
