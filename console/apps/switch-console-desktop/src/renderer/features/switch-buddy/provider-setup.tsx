import { ProviderActionPanel } from '@switch-console/chat-ui/components/provider-choice';
import { TermInfo } from '@switch-console/chat-ui/primitives/term-info';
import { CircleAlert } from 'lucide-react';
import { observer } from 'mobx-react-lite';
import { ComputerNote, ProviderCard, SelectedPanel } from './provider-cards';
import { useProviderSetup } from './use-provider-setup';
import type { ThisComputer } from './use-this-computer';

/**
 * Pick the AI provider switch-buddy runs on, get it ready on this computer,
 * and create the buddy with it (see `useProviderSetup`).
 *
 * `thisComputer` is the page's own `useThisComputer`, so a page that already
 * follows this computer does not set it up a second time. `handOff`, where
 * set, takes the provider picked to the page that sets buddy up, rather than
 * creating buddy here.
 */
export const ProviderSetup = observer(function ProviderSetup({
  serverId,
  workspaceId,
  onCreated,
  handOff,
  thisComputer,
}: {
  serverId: string;
  workspaceId: string;
  onCreated: (agent: { agentId: string; name: string }) => void;
  handOff: ((providerId: string) => void) | null;
  thisComputer: {
    state: ThisComputer;
    recheck: () => Promise<string | null>;
    retry: () => void;
    turnOn: () => Promise<void>;
  };
}) {
  const computer = thisComputer.state;
  const setup = useProviderSetup({
    serverId,
    workspaceId,
    onCreated,
    handOff,
    computer,
    recheck: thisComputer.recheck,
  });

  return (
    <div className="flex flex-col gap-4">
      <ComputerNote
        serverId={serverId}
        computer={computer}
        onRetry={thisComputer.retry}
        onTurnOn={() => void thisComputer.turnOn()}
      />
      <p className="flex items-center gap-1.5 text-sm text-foreground-muted">
        Pick an AI provider to power switch-buddy:
        <TermInfo term="provider" />
      </p>
      <ul className="grid gap-3 sm:grid-cols-3">
        {setup.providers.map((provider) => (
          <ProviderCard
            key={provider.id}
            provider={provider}
            selected={setup.selected?.id === provider.id}
            disabled={setup.busy !== null || (setup.login !== null && setup.login.ended === null)}
            onSelect={() => setup.pick(provider.id)}
          />
        ))}
      </ul>

      {setup.selected && computer.kind === 'ready' && (
        <ProviderActionPanel providerId={setup.selected.id}>
          <SelectedPanel
            provider={setup.selected}
            login={setup.login?.providerId === setup.selected.id ? setup.login : null}
            busy={setup.busy}
            onStart={() => setup.start(setup.selected!)}
            onSignIn={() => void setup.signIn(setup.selected!)}
            onCancelSignIn={setup.cancelSignIn}
            onSignInCode={(code) => void setup.sendSignInCode(code)}
            checked={setup.checked}
            onInstall={() => void setup.install(setup.selected!)}
            installFailed={setup.installFailed === setup.selected.id}
            onCheckAgain={() => void setup.checkAgain()}
          />
          {setup.error && <SetupError message={setup.error} />}
        </ProviderActionPanel>
      )}

      {setup.error && !(setup.selected && computer.kind === 'ready') && (
        <SetupError message={setup.error} />
      )}
    </div>
  );
});

function SetupError({ message }: { message: string }) {
  return (
    <p role="alert" className="flex items-start gap-2 text-sm text-destructive">
      <CircleAlert className="mt-0.5 size-4 shrink-0" />
      <span>{message}</span>
    </p>
  );
}
