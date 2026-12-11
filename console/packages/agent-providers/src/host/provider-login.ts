import { z } from 'zod';
import { modelKeyRefusal, parseModelKeyLogin } from '../model-key-login';
import { PROVIDER_RUNTIMES, providerRuntime } from '../providers/registry';
import { GIVEN_LOGIN_KINDS } from '../providers/support';
import { refineVertexCredential } from '../sealed-login';
import { signsInThroughVertex, VERTEX_PROVIDERS_ONLY } from '../vertex-login';

/** The providers an agent host applies a login given to its machine for: those with a `loginEnvironment`. */
const GIVEN_LOGIN_PROVIDERS = PROVIDER_RUNTIMES.filter(
  (runtime) => runtime.loginEnvironment !== null
).map((runtime) => runtime.id);

/** A provider login Switch holds for an agent, as an agent host applies it (`materializeHostedProvider`). */
export const hostedCredentialSchema = z.discriminatedUnion('status', [
  z.object({ status: z.literal('revoked') }),
  z
    .object({
      status: z.literal('connected'),
      revision: z.string(),
      provider: z.enum(GIVEN_LOGIN_PROVIDERS),
      kind: z.enum(GIVEN_LOGIN_KINDS),
      credential: z.string().min(1).max(16384),
    })
    .superRefine((login, context) => {
      if (login.kind === 'vertex' && !signsInThroughVertex(login.provider))
        context.addIssue({
          code: 'custom',
          path: ['kind'],
          message: VERTEX_PROVIDERS_ONLY,
        });
      refineVertexCredential(login, context);
      if (login.kind === 'model-key') {
        // The model provider login, and whether this provider can use it.
        let refusal: string | null;
        try {
          const runtime = providerRuntime(login.provider);
          refusal = modelKeyRefusal(
            login.provider,
            runtime.modelKey,
            parseModelKeyLogin(login.credential)
          );
        } catch (error) {
          refusal = error instanceof Error ? error.message : String(error);
        }
        if (refusal) context.addIssue({ code: 'custom', path: ['credential'], message: refusal });
      }
    }),
]);
export type HostedCredential = z.infer<typeof hostedCredentialSchema>;

/**
 * The environment the sessions of an agent host rooted at `root` run with to
 * use `credential`: the provider's token variable, or the directory
 * `materializeHostedProvider` writes its login file into under `root`, or for
 * Claude or Antigravity on Vertex AI the project, the region and that file
 * (each provider's `loginEnvironment`). What an agent controller puts in the
 * agent's configuration, so the sessions get it whatever environment they
 * would otherwise inherit.
 */
export function providerLoginEnvironment(
  root: string,
  credential: Extract<HostedCredential, { status: 'connected' }>
): Record<string, string> {
  if (credential.kind === 'vertex' && !signsInThroughVertex(credential.provider))
    throw new Error(VERTEX_PROVIDERS_ONLY);
  const environment = providerRuntime(credential.provider).loginEnvironment;
  if (!environment) throw new Error(`Switch gives no ${credential.provider} login to a machine.`);
  return environment(root, credential);
}
