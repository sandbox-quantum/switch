import { providerRuntime, withSelfUpdateOff } from '../providers/registry';
import {
  loginCommandOf,
  readiness,
  signInWith,
  worthTrying,
  type ProviderReadiness,
} from '../readiness';
import { JsonRpcError } from '../transport/stdio-json-rpc';

export { providerReadinessSchema, type ProviderReadiness } from '../readiness';

/**
 * Whether a provider's CLI is signed in on this machine, asked of the CLI
 * itself through the provider's own check. A failure the check did not
 * recognise is reported as unknown, never as signed out. With `verify`, a
 * login the CLI says it has, or may have, is also tried with one real
 * request where the provider has such a test (`verifySignIn`), and that
 * answer stands, with what the check warned of beside a login it found working.
 */
export async function checkProviderReadiness(input: {
  provider: string;
  binaryPath: string;
  cwd: string;
  env: Record<string, string>;
  verify?: boolean;
}): Promise<ProviderReadiness> {
  const runtime = providerRuntime(input.provider);
  const loginCommand = loginCommandOf(runtime, input.binaryPath);
  const check = { ...input, env: withSelfUpdateOff(input.provider, input.env) };
  const result = await (async () => {
    try {
      return await runtime.checkSignIn(check);
    } catch (error) {
      if (
        error instanceof JsonRpcError &&
        error.code === -32000 &&
        /auth|log.?in|sign.?in|API key is missing|no API key/i.test(error.message)
      )
        return readiness(
          'unauthenticated',
          loginCommand === null ? 'It is not signed in.' : signInWith(loginCommand)
        );
      return readiness(
        'unknown',
        `Could not verify authentication. Check the connection and provider setup, then retry. (${failureDetail(error)})`
      );
    }
  })();
  const tested =
    input.verify && worthTrying(result.status) && runtime.verifySignIn
      ? ((await runtime
          .verifySignIn(check)
          .catch((error: unknown): ProviderReadiness =>
            readiness(
              'unknown',
              `Could not try the login with a test prompt. (${failureDetail(error)})`
            )
          )) ?? result)
      : result;
  // What the check warned of (a saved login used over a given key, an old
  // runtime) still holds of a login the test prompt found working.
  const answer =
    tested !== result && tested.status === 'authenticated' && result.warning && !tested.warning
      ? { ...tested, warning: result.warning }
      : tested;
  return loginCommand === null || loginCommand === runtime.loginCommand
    ? answer
    : { ...answer, loginCommand };
}

/** What went wrong, short enough for a status line: the error and each cause, the last 1000 characters. */
function failureDetail(error: unknown): string {
  const parts: string[] = [];
  for (let next: unknown = error; next !== undefined && parts.length < 4;) {
    parts.push(next instanceof Error ? next.message : String(next));
    next = next instanceof Error ? next.cause : undefined;
  }
  const text = parts.join(': ').replace(/\s+/g, ' ').trim();
  return text.length > 1000 ? `…${text.slice(-1000)}` : text;
}
