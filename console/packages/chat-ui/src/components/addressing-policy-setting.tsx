import { CircleAlert } from 'lucide-react';
import { useState } from 'react';
import type { AddressingPolicy } from '../contracts/switch-servers';
import type { RuleSuggestion, RuleSuggestionResult } from '../model/console-links';
import {
  type ResolvedSuggestion,
  resolveRuleSuggestion,
  type SuggestionResult,
} from '../model/rule-suggestion';
import { Button } from '../primitives/button';
import { InfoTooltip } from '../primitives/info-tooltip';
import { AddressingPolicyControl } from './addressing-policy-control';
import { type OptionItem, policyHasDeadRule } from './addressing-policy-editor';

/** What the setting needs from the app it is shown in. */
export type AddressingPolicyHost = {
  rooms: OptionItem[];
  roomGroups: OptionItem[];
  users: OptionItem[];
  agents: OptionItem[];
  /** Whether the saved policy and the rooms, users and agents above have
   * arrived: a suggested rule is checked against them. A host that cannot
   * load one says why itself. */
  choicesLoaded: boolean;
  /** Whoever is looking may let more people or agents talk to the agent. */
  canWiden: boolean;
  /** As {@link AddressingPolicyControl}'s `unlinkedApps`. */
  unlinkedApps: string[] | null;
  onOpenMessagingApps: () => void;
  /** Writes the policy, resolving once `saved` shows it; rejects with the words to show when it cannot. */
  save: (policy: AddressingPolicy | null) => Promise<void>;
};

/** The suggested draft as the person changed it, for the suggestion it was made from. */
type EditedProposal = { from: RuleSuggestion; policy: AddressingPolicy | null };

/**
 * "Who can talk to your agent" as a settings row: the agent's saved policy,
 * changed with {@link AddressingPolicyControl}. Someone who does not own the
 * agent reads "Who can talk to this agent", in words about its owner.
 *
 * A rule an `agent-rule` link suggested (`suggestion`) is shown as a draft:
 * the saved policy with the rule added, written only when the person presses
 * Save. A link can come from anywhere, so following one never changes who can
 * talk to the agent by itself; one that cannot be read or applied says why.
 * `onSuggestionDone` is called once it is saved, discarded or dismissed.
 */
export function AddressingPolicySetting({
  saved,
  host,
  readOnly,
  ownedByViewer,
  suggestion,
  onSuggestionDone,
}: {
  saved: AddressingPolicy | null;
  host: AddressingPolicyHost;
  readOnly: boolean;
  /** The signed-in person owns the agent. */
  ownedByViewer: boolean;
  suggestion: RuleSuggestionResult | null;
  onSuggestionDone: () => void;
}) {
  const suggested = suggestion?.ok === true ? suggestion.rule : null;
  const [draft, setDraft] = useState<AddressingPolicy | null>(null);
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [edited, setEdited] = useState<EditedProposal | null>(null);

  const checked: SuggestionResult | null =
    suggestion?.ok === false
      ? { ok: false, reasons: [suggestion.reason] }
      : suggested === null || !host.choicesLoaded
        ? null
        : resolveRuleSuggestion(suggested, host, saved, { readOnly, canWiden: host.canWiden });
  const editedNow =
    edited !== null && suggested !== null && sameSuggestion(edited.from, suggested) ? edited : null;
  // Built on the policy as saved now, so a change saved meanwhile is kept, until it is edited.
  const proposal: { policy: AddressingPolicy | null } | null =
    checked?.ok === true && saved !== null
      ? (editedNow ?? { policy: { rules: [...saved.rules, checked.suggestion.rule] } })
      : null;

  // Until the user edits, show the saved policy; once dirty, show the draft.
  const value = proposal !== null ? proposal.policy : dirty ? draft : saved;

  // Saved the moment it is changed — there is no Save button. A rule set that
  // admits nobody is one exception: it is held as a draft rather than
  // written, because saving it mid-edit would silently shut the agent off. A
  // suggested rule is the other, and waits for its own Save.
  const change = (next: AddressingPolicy | null) => {
    if (proposal !== null && suggested !== null) {
      setEdited({ from: suggested, policy: next });
      return;
    }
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

  const settleSuggestion = () => {
    setEdited(null);
    setError(null);
    onSuggestionDone();
  };

  const saveProposal = () => {
    if (proposal === null) return;
    setSaving(true);
    host
      .save(proposal.policy)
      .then(
        () => {
          setDirty(false);
          settleSuggestion();
        },
        (err: unknown) => setError(err instanceof Error ? err.message : String(err))
      )
      .finally(() => setSaving(false));
  };

  const notice =
    suggestion === null ? null : checked === null ? (
      <span className="text-xs text-foreground-muted">Checking the suggested rule…</span>
    ) : !checked.ok ? (
      <SuggestionRefused reasons={checked.reasons} onDismiss={settleSuggestion} />
    ) : proposal === null ? null : (
      <SuggestionDraft
        suggestion={checked.suggestion}
        edited={editedNow !== null}
        saving={saving}
        canSave={!policyHasDeadRule(proposal.policy)}
        onSave={saveProposal}
        onDiscard={settleSuggestion}
      />
    );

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
        notice={notice}
        rooms={host.rooms}
        roomGroups={host.roomGroups}
        users={host.users}
        agents={host.agents}
        unlinkedApps={host.unlinkedApps}
        onOpenMessagingApps={host.onOpenMessagingApps}
        canWiden={host.canWiden}
        suggestedIndex={
          proposal !== null && editedNow === null && saved !== null ? saved.rules.length : null
        }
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

/** What a suggested rule would let in, said before anything is saved, with the choice to save it. */
function SuggestionDraft({
  suggestion,
  edited,
  saving,
  canSave,
  onSave,
  onDiscard,
}: {
  suggestion: ResolvedSuggestion;
  edited: boolean;
  saving: boolean;
  canSave: boolean;
  onSave: () => void;
  onDiscard: () => void;
}) {
  const where =
    suggestion.rooms.length > 0
      ? `in ${listWords(suggestion.rooms)}`
      : suggestion.roomGroups.length > 0
        ? `in the rooms of ${listWords(suggestion.roomGroups)}`
        : 'in any room';
  const who = suggestion.subjects.length > 0 ? listWords(suggestion.subjects) : 'anyone';
  return (
    <div
      role="region"
      aria-label="Suggested rule"
      className="border-primary/50 flex flex-col gap-2 rounded-md border bg-background-1 px-2 py-1.5 text-xs"
    >
      <span>
        {edited
          ? 'You changed the suggested rules below. Nothing changes until you save.'
          : `This link suggests letting ${who} talk to it ${where}. Nothing changes until you save.`}
      </span>
      <div className="flex gap-2">
        <Button size="sm" disabled={saving || !canSave} onClick={onSave}>
          Save
        </Button>
        <Button size="sm" variant="outline" disabled={saving} onClick={onDiscard}>
          Discard
        </Button>
      </div>
    </div>
  );
}

/** Why a suggested rule cannot be applied, every reason, with nothing changed. */
function SuggestionRefused({ reasons, onDismiss }: { reasons: string[]; onDismiss: () => void }) {
  return (
    <div
      role="alert"
      className="flex items-start gap-2 rounded-md border border-border bg-background-1 px-2 py-1.5 text-xs"
    >
      <CircleAlert className="mt-0.5 size-3.5 shrink-0 text-destructive" />
      <div className="flex min-w-0 flex-1 flex-col gap-1.5">
        <span>The rule this link suggests can&apos;t be added, and nothing was changed:</span>
        <ul className="list-disc pl-4">
          {reasons.map((reason) => (
            <li key={reason}>{reason}</li>
          ))}
        </ul>
        <Button size="sm" variant="outline" className="w-fit" onClick={onDismiss}>
          Dismiss
        </Button>
      </div>
    </div>
  );
}

/** Whether two suggestions say the same, as a host may read one afresh on every render. */
function sameSuggestion(a: RuleSuggestion, b: RuleSuggestion): boolean {
  return JSON.stringify(a) === JSON.stringify(b);
}

function listWords(names: string[]): string {
  if (names.length <= 1) return names[0] ?? '';
  return `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`;
}
