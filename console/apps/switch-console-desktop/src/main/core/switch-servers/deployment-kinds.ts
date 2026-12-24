import type { SwitchAuthConfig } from '@shared/core/switch-servers/switch-servers';

/**
 * Which kind of server a server says it is (`deployment_kind` on
 * `/gateway/auth/config`): Switch Cloud, a server a Switch Console runs, or
 * one someone runs themselves.
 */
export type ServerDeploymentKind = NonNullable<SwitchAuthConfig['deploymentKind']>;

const KINDS: readonly ServerDeploymentKind[] = [
  'switch_cloud',
  'managed_by_console',
  'self_hosted',
];

/** `value` as a kind this app knows, or null for anything else, absent included. */
export function asDeploymentKind(value: unknown): ServerDeploymentKind | null {
  return KINDS.find((kind) => kind === value) ?? null;
}
