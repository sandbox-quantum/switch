import { z } from 'zod';
import { parseCopilotLogin } from '../copilot/ghe-host';
import { modelKeyRefusal, parseModelKeyLogin } from '../model-key-login';
import { PROVIDER_RUNTIMES, providerRuntime } from '../providers/registry';
import { GIVEN_LOGIN_KINDS } from '../providers/support';
import { refineBedrockCredential, refineVertexCredential } from '../sealed-login';
import {
  parseVertexLogin,
  signsInThroughVertex,
  VERTEX_PROVIDERS_ONLY,
  vertexRegionRefusal,
} from '../vertex-login';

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
      if (login.kind === 'vertex' && signsInThroughVertex(login.provider)) {
        let refusal: string | null = null;
        try {
          refusal = vertexRegionRefusal(login.provider, parseVertexLogin(login.credential).region);
        } catch {
          // An unreadable login: refineVertexCredential says so.
        }
        if (refusal) context.addIssue({ code: 'custom', path: ['credential'], message: refusal });
      }
      if (login.kind === 'bedrock' && login.provider !== 'claude')
        context.addIssue({
          code: 'custom',
          path: ['kind'],
          message: 'Only Claude Code signs in with an Amazon Bedrock login.',
        });
      refineBedrockCredential(login, context);
      if (login.provider === 'copilot' && login.kind === 'api-key')
        try {
          parseCopilotLogin(login.credential);
        } catch (error) {
          context.addIssue({
            code: 'custom',
            path: ['credential'],
            message: error instanceof Error ? error.message : String(error),
          });
        }
      if (login.kind === 'model-key') {
        // The model provider login, and whether this provider can use it:
        // on a machine of the person's own, or through a Switch Cloud box's
        // provider gateway (`box.modelProviders`).
        let refusal: string | null;
        try {
          const runtime = providerRuntime(login.provider);
          const support = runtime.modelKey && {
            ...runtime.modelKey,
            providers: [
              ...new Set([...runtime.modelKey.providers, ...(runtime.box?.modelProviders ?? [])]),
            ],
          };
          refusal = modelKeyRefusal(login.provider, support, parseModelKeyLogin(login.credential));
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
