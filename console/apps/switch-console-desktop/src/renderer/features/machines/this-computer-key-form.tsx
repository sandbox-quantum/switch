import type { LoginKind } from '@switch-console/chat-ui/model/provider-catalogue';
import { GiveMachineLogin } from '@renderer/features/locations/components/add-agent-modal/give-machine-login';
import type { FeatureFlags } from '@shared/core/feature-flags/feature-flags';
import type { OwnedMachine } from '@shared/core/managed-agents/managed-agents';
import {
  type AgentProviderId,
  providerSupportOn,
} from '@shared/core/providers/agent-provider-registry';

/** The logins the key form gives: a key typed in, never a file or a browser sign-in. */
export const KEY_FORM_KINDS: readonly LoginKind[] = ['api-key', 'model-key'];

/**
 * Whether `provider` can be signed in on this computer with a key from
 * Console, on a server with `flags`. Only with `additional_agent_providers`
 * on: this computer takes given logins only then (its controller is handed a
 * key for them), so without it no provider, Claude Code and Codex included,
 * is offered the form, as before it.
 */
export function offersKeyForm(provider: string, flags: FeatureFlags): boolean {
  if (!flags.additional_agent_providers) return false;
  return providerSupportOn(provider, flags).loginKinds.some((kind) =>
    KEY_FORM_KINDS.includes(kind)
  );
}

/**
 * Signs a provider in on this computer with a key, for the CLIs whose own
 * sign-in is a terminal app (and as a second way for the rest): the key is a
 * login given to this computer's own agent controller, sealed to its key as
 * one given to any other machine is (`GiveMachineLogin`), and its agents'
 * sessions get it in the variables the CLI reads. Nothing is written to the
 * CLI's own files.
 */
export function ThisComputerKeyForm({
  serverId,
  machine,
  provider,
  onClose,
}: {
  serverId: string;
  /** This computer, as a machine of the workspace (`thisComputerIn`). */
  machine: OwnedMachine;
  provider: AgentProviderId;
  onClose: () => void;
}) {
  return (
    <GiveMachineLogin
      serverId={serverId}
      machine={machine}
      provider={provider}
      only={KEY_FORM_KINDS}
      // This computer is on whenever Console is: nothing to start first.
      ready={async () => {}}
      onClose={onClose}
    />
  );
}
