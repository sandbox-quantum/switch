import { useState } from 'react';
import type { AddressingPolicy } from '../contracts/switch-servers';
import { InfoTooltip } from '../primitives/info-tooltip';
import { AddressingPolicyControl } from './addressing-policy-control';
import { type OptionItem, policyHasDeadRule } from './addressing-policy-editor';

/** What the setting needs from the app it is shown in. */
export type AddressingPolicyHost = {
  rooms: OptionItem[];
  roomGroups: OptionItem[];
  users: OptionItem[];
  agents: OptionItem[];
  /** As {@link AddressingPolicyControl}'s `unlinkedApps`. */
  unlinkedApps: string[] | null;
  onOpenMessagingApps: () => void;
  /** Writes the policy, resolving once `saved` shows it; rejects with the words to show when it cannot. */
  save: (policy: AddressingPolicy | null) => Promise<void>;
};

/**
 * "Who can talk to your agent" as a settings row: the agent's saved policy,
 * changed with {@link AddressingPolicyControl}. Someone who does not own the
 * agent reads "Who can talk to this agent", in words about its owner.
 */
export function AddressingPolicySetting({
  saved,
  host,
  readOnly,
  ownedByViewer,
}: {
  saved: AddressingPolicy | null;
  host: AddressingPolicyHost;
  readOnly: boolean;
  /** The signed-in person owns the agent. */
  ownedByViewer: boolean;
}) {
  const [draft, setDraft] = useState<AddressingPolicy | null>(null);
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Until the user edits, show the saved policy; once dirty, show the draft.
  const value = dirty ? draft : saved;

  // Saved the moment it is changed — there is no Save button. A rule set that
  // admits nobody is the one exception: it is held as a draft rather than
  // written, because saving it mid-edit would silently shut the agent off.
  const change = (next: AddressingPolicy | null) => {
    setDraft(next);
    setDirty(true);
    if (policyHasDeadRule(next)) return;
    setSaving(true);
    host
      .save(next)
      .then(
        () => {
          setDirty(false);
          setError(null);
        },
        (err: unknown) => setError(err instanceof Error ? err.message : String(err))
      )
      .finally(() => setSaving(false));
  };

  return (
    <>
      <AddressingPolicyControl
        value={value}
        onChange={change}
        ownedByViewer={ownedByViewer}
        inlineLabel={
          <span className="flex items-center gap-1.5 text-sm leading-snug font-medium">
            {ownedByViewer ? 'Who can talk to your agent' : 'Who can talk to this agent'}
            <InfoTooltip
              label="More info about addressing"
              content={`Talking to an agent means an @mention or a targeted message. Only ${ownedByViewer ? 'you' : 'its owner'}, anyone in the agent's rooms, or whoever a rule admits.`}
            />
          </span>
        }
        rooms={host.rooms}
        roomGroups={host.roomGroups}
        users={host.users}
        agents={host.agents}
        unlinkedApps={host.unlinkedApps}
        onOpenMessagingApps={host.onOpenMessagingApps}
        disabled={saving}
        readOnly={readOnly}
      />
      {error && <span className="text-xs text-destructive">{error}</span>}
      {policyHasDeadRule(value) && (
        <span className="text-xs text-foreground-warning">
          Not saved — a rule admits nobody. It is kept here until it names a sender.
        </span>
      )}
    </>
  );
}
