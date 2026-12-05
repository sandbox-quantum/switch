import { ChevronLeft } from 'lucide-react';
import { type ReactNode, useState } from 'react';
import type { ProviderChoice } from '../model/buddy-setup';
import type { LoginKind } from '../model/provider-catalogue';
import { Button } from '../primitives/button';
import { type BuddyLogin, BuddyLoginForm } from './buddy-login-form';
import { GetStartedAlert } from './get-started';
import { ProviderActionPanel, ProviderChoiceCard } from './provider-choice';

/** A login setting up could not use: which provider it was for, and why. */
export type BuddyLoginFailure = { provider: string; reason: string };

/**
 * Picking the AI provider switch-buddy runs on, and giving it its login, as
 * the web dashboard's Get started does: every provider as a card saying where
 * it stands on the machine (`providerChoices`), and the one picked pinned
 * below them with what it needs next: the sign-in the machine already has,
 * or a login to give (`BuddyLoginForm`). Picking one that needs a login
 * leaves it alone above its login, with a way back to them all. Back from a
 * login setting up could not use (`failure`), that provider is open again,
 * with why. Laid out as the dashboard's Set up an AI provider card: the line
 * over the cards, the cards, what went wrong, the one picked, and a hint at
 * the foot.
 */
export function BuddyProviderChoice({
  lead,
  note,
  alert,
  hint,
  choices,
  icon,
  deviceName,
  thisComputer,
  notes,
  failure,
  onPicked,
  onStart,
  onUnusable,
}: {
  /** The line over the cards (`providerChoiceLead`). */
  lead: string;
  /** Said under the line, such as that each workspace has its own cloud box; null for nothing. */
  note: string | null;
  /** Why the machine could not be had or read just now, under the cards; null when nothing is wrong. */
  alert: string | null;
  /** At the foot of the card, such as another place switch-buddy could run; null for nothing. */
  hint: ReactNode;
  choices: readonly ProviderChoice[];
  icon: (provider: string) => ReactNode;
  deviceName: string;
  /** The app runs on a computer whose own Google sign-in it can send (Console). */
  thisComputer: boolean;
  /** What becomes of what is given (`heldLoginNote`). */
  notes: { browser: string; sealed: string };
  failure: BuddyLoginFailure | null;
  /** The person picked a provider, for the app to count. */
  onPicked: (provider: string) => void;
  /** Starts setting up with `provider`: `login` to give it, or null to use the sign-in the machine has. */
  onStart: (provider: string, login: BuddyLogin | null) => void;
  /** What was given cannot be used, which is checked before anything is sent. */
  onUnusable: (provider: string, kind: LoginKind) => void;
}) {
  const [selectedId, setSelectedId] = useState<string | null>(failure?.provider ?? null);
  const [failed, setFailed] = useState(failure);
  const selected = choices.find((choice) => choice.id === selectedId && !choice.disabled) ?? null;
  const signingIn = selected !== null && selected.tone !== 'ready';
  const shown = signingIn ? [selected] : choices;
  const select = (id: string) => {
    if (id !== selectedId) onPicked(id);
    if (id !== failed?.provider) setFailed(null);
    setSelectedId(id);
  };
  const chooseAnother = () => {
    setFailed(null);
    setSelectedId(null);
  };
  // Said with its provider, or under them all when that provider can't be picked now.
  const failedHere = failed !== null && selected?.id === failed.provider ? failed.reason : null;
  const failedAbove = failed !== null && selected === null ? failed.reason : null;

  return (
    <div className="flex flex-col gap-4">
      <p className="text-sm text-foreground-muted">{lead}</p>
      {note && <p className="text-sm text-foreground-muted">{note}</p>}
      {signingIn && (
        <Button variant="outline" size="sm" className="self-start" onClick={chooseAnother}>
          <ChevronLeft aria-hidden className="size-4" />
          All providers
        </Button>
      )}
      <ul className="grid gap-3 sm:grid-cols-3">
        {shown.map((choice) => (
          <ProviderChoiceCard
            key={choice.id}
            icon={icon(choice.id)}
            name={choice.name}
            tag={choice.tag}
            tone={choice.tone}
            selected={selected?.id === choice.id}
            disabled={choice.disabled}
            // The provider being signed in to, picked again, goes back to them all.
            onSelect={() => (signingIn ? chooseAnother() : select(choice.id))}
            signIn={
              choice.disabled || choice.tone === 'ready' || signingIn
                ? null
                : () => select(choice.id)
            }
          />
        ))}
      </ul>
      {alert && <GetStartedAlert>{alert}</GetStartedAlert>}
      {selected && (
        <ProviderActionPanel providerId={selected.id}>
          {selected.tone === 'ready' ? (
            <>
              <div className="space-y-1">
                <p className="text-sm font-medium text-foreground">
                  Use the {selected.name} sign-in it already has
                </p>
                <p className="text-xs text-foreground-muted">
                  switch-buddy runs on {deviceName} with the {selected.name} login given to it
                  before.
                </p>
              </div>
              <div>
                <Button onClick={() => onStart(selected.id, null)}>
                  Start with {selected.name}
                </Button>
              </div>
            </>
          ) : (
            <>
              {selected.browserNote && (
                <p role="note" className="text-xs text-foreground-muted">
                  {selected.browserNote}
                </p>
              )}
              <BuddyLoginForm
                key={selected.id}
                provider={selected.id}
                name={selected.name}
                kinds={selected.logins}
                thisComputer={thisComputer}
                notes={notes}
                onStart={(login) => onStart(selected.id, login)}
                onUnusable={(kind) => onUnusable(selected.id, kind)}
              />
            </>
          )}
          {failedHere && <GetStartedAlert>{failedHere}</GetStartedAlert>}
        </ProviderActionPanel>
      )}
      {failedAbove && <GetStartedAlert>{failedAbove}</GetStartedAlert>}
      {hint}
    </div>
  );
}
