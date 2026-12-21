import type { HostControllerSetupOffer } from '@shared/core/host-controllers/host-controllers';

/** What the person chose at setup: an SSH host can run this Console's own controller instead of the standard one. */
export type MachineSetupChoice = {
  /**
   * True for this Console's own controller, false for the server's release;
   * absent when the person wasn't asked (no checkbox was shown), which on a
   * development build of Console means its own.
   */
  useConsoleController?: boolean;
};

/**
 * Whether the setup prompt asks (only for an SSH host whose server offers a
 * release), what the checkbox shows, and what is sent: the person's choice
 * for this host and workspace when they made one, else the default (ticked
 * on a development build), and nothing at all when they weren't asked.
 */
export function setupChoice(input: {
  sshHost: string | null;
  offer: HostControllerSetupOffer | undefined;
  /** What the person ticked, and for which host and workspace. */
  chosen: { target: string; value: boolean } | null;
  target: string;
}): { offered: boolean; checked: boolean; choice: MachineSetupChoice } {
  const offered = input.sshHost !== null && input.offer?.release != null;
  if (!offered) return { offered, checked: false, choice: {} };
  const checked =
    input.chosen?.target === input.target ? input.chosen.value : (input.offer?.devBuild ?? false);
  return { offered, checked, choice: { useConsoleController: checked } };
}
