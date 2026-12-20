import { type FormEvent, useState } from 'react';
import type { OnboardingTelemetry } from '../model/first-run';
import { inviteTokenFrom } from '../model/invite-link';
import { Alert } from '../primitives/alert';
import { Button } from '../primitives/button';
import { Field } from '../primitives/field';
import { Input } from '../primitives/input';
import { Label } from '../primitives/label';
import { FIRST_RUN_OUTLINE_BUTTON } from './first-run';

export type JoinWithInviteProps = {
  /** Joins with the invite `token`, read from the link the person pasted (or the bare token). A throw is shown on the card. */
  onJoin: (token: string) => Promise<void> | void;
  telemetry: OnboardingTelemetry;
};

/** Joining a workspace with the link from an invitation. */
export function JoinWithInvite({ onJoin, telemetry }: JoinWithInviteProps) {
  const [invite, setInvite] = useState('');
  const [inviteError, setInviteError] = useState<string | null>(null);

  const joinWithInvite = async (e: FormEvent) => {
    e.preventDefault();
    const token = inviteTokenFrom(invite);
    if (token === null) {
      telemetry.refused('invite_link_entered');
      setInviteError("That doesn't look like an invite link.");
      return;
    }
    telemetry.done('invite_link_entered');
    try {
      await onJoin(token);
    } catch (err) {
      setInviteError(
        `Couldn't join with that invite: ${err instanceof Error ? err.message : String(err)}`
      );
    }
  };

  return (
    <form onSubmit={(e) => void joinWithInvite(e)} className="space-y-4">
      <h3 className="text-base font-semibold">Have an invite link?</h3>
      {inviteError && <Alert variant="destructive">{inviteError}</Alert>}
      <Field>
        <Label htmlFor="invite-link">Invite link</Label>
        <Input
          id="invite-link"
          className="h-10 bg-white"
          placeholder="Paste the link you were sent"
          value={invite}
          onChange={(e) => {
            setInvite(e.target.value);
            setInviteError(null);
          }}
        />
      </Field>
      <Button
        type="submit"
        variant="outline"
        disabled={invite.trim() === ''}
        className={FIRST_RUN_OUTLINE_BUTTON}
      >
        Join with invite
      </Button>
    </form>
  );
}
