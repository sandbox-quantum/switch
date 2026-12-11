import { ProviderActionPanel } from '@switch-console/chat-ui/components/provider-choice';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { TermInfo } from '@switch-console/chat-ui/primitives/term-info';
import { CircleAlert } from 'lucide-react';
import { observer } from 'mobx-react-lite';
import { offersKeyForm } from '@renderer/features/machines/this-computer-key-form';
import { useFeatureFlags } from '@renderer/lib/hooks/useFeatureFlags';
import { requireProvider } from '@shared/core/providers/agent-provider-registry';
import { BuddyKeyForm } from './buddy-key-form';
import { ComputerNote, ProviderCard, SelectedPanel } from './provider-cards';
import { type SetupBusy, useProviderSetup } from './use-provider-setup';
import type { ThisComputerFollowed } from './use-this-computer';

/**
 * Pick the AI provider switch-buddy runs on, get it ready on this computer,
 * and create the buddy with it (see `useProviderSetup`).
 *
 * `thisComputer` is the page's own `useThisComputer`, so a page that already
 * follows this computer does not check it a second time, and the providers
 * it already found are not checked again. `handOff`, where set, takes the
 * provider picked to the page that sets buddy up, rather than creating buddy
 * here. `startWith`, where set, is a provider the person already chose to
 * start with: it is started as soon as it is ready here.
 */
export const ProviderSetup = observer(function ProviderSetup({
  serverId,
  workspaceId,
  onCreated,
  handOff,
  thisComputer,
  startWith,
}: {
  serverId: string;
  workspaceId: string;
  onCreated: (agent: { agentId: string; name: string }) => void;
  handOff: ((providerId: string) => void) | null;
  thisComputer: ThisComputerFollowed;
  startWith: string | null;
}) {
  const computer = thisComputer.state;
  // The key form comes with the server's `additional_agent_providers` flag (`offersKeyForm`).
  const flags = useFeatureFlags(serverId);
  const setup = useProviderSetup({
    serverId,
    workspaceId,
    onCreated,
    handOff,
    computer,
    known: thisComputer.providers,
    recheck: thisComputer.recheck,
    turnOn: thisComputer.turnOn,
    startWith,
  });
  // What the selected provider needs, unless this computer cannot be read at all.
  const selected = computer.kind === 'failed' ? null : setup.selected;

  return (
    <div className="flex flex-col gap-4">
      <ComputerNote computer={computer} onRetry={thisComputer.retry} />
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

      {setup.overdue.length > 0 && (
        <ChecksOverdue
          names={setup.overdue.map((provider) => provider.name)}
          busy={setup.busy}
          onCheckAgain={() => void setup.checkAgain()}
        />
      )}

      {selected && (
        <ProviderActionPanel providerId={selected.id}>
          <SelectedPanel
            provider={selected}
            login={setup.login?.providerId === selected.id ? setup.login : null}
            busy={setup.busy}
            onStart={() => setup.start(selected)}
            onSignIn={() => void setup.signIn(selected)}
            onCancelSignIn={setup.cancelSignIn}
            onSignInCode={(code) => void setup.sendSignInCode(code)}
            checked={setup.checked}
            onInstall={() => void setup.install(selected)}
            installFailed={setup.installFailed === selected.id}
            onCheckAgain={() => void setup.checkAgain()}
            keyForm={
              offersKeyForm(selected.id, flags) ? (
                <BuddyKeyForm
                  key={selected.id}
                  serverId={serverId}
                  provider={selected.id}
                  providerName={selected.name}
                  computer={computer}
                  turnOn={thisComputer.turnOn}
                  open={!requireProvider(selected.id).consoleSignIn}
                  onSignedIn={() => void setup.checkAgain()}
                />
              ) : null
            }
          />
          {setup.error && <SetupError message={setup.error} />}
        </ProviderActionPanel>
      )}

      {setup.error && !selected && <SetupError message={setup.error} />}
    </div>
  );
});

/** `names` as a list in a sentence: "Cursor", "Cursor and Pi", "Cursor, Pi and Kiro CLI". */
function listed(names: string[]): string {
  return names.length < 2
    ? names.join('')
    : `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`;
}

/** Checks that have not come back after a while, said, with a way to check again. */
function ChecksOverdue({
  names,
  busy,
  onCheckAgain,
}: {
  names: string[];
  busy: SetupBusy;
  onCheckAgain: () => void;
}) {
  return (
    <div className="flex flex-wrap items-center gap-3">
      <p role="alert" className="flex items-start gap-2 text-sm text-destructive">
        <CircleAlert className="mt-0.5 size-4 shrink-0" />
        <span>Checking {listed(names)} on this computer is taking longer than it should.</span>
      </p>
      <Button variant="outline" size="sm" onClick={onCheckAgain} disabled={busy !== null}>
        {busy === 'check' && <Spinner className="size-3.5" />}
        Check again
      </Button>
    </div>
  );
}

function SetupError({ message }: { message: string }) {
  return (
    <p role="alert" className="flex items-start gap-2 text-sm text-destructive">
      <CircleAlert className="mt-0.5 size-4 shrink-0" />
      <span>{message}</span>
    </p>
  );
}
