import { type ComponentType, type ReactNode, useState } from 'react';
import { type Participant } from '../model/participant-search';
import { type ParticipantMarks, ParticipantPicker } from './participant-picker';

/** The Add button's label: how many it adds once there is more than one. */
export function addLabel(count: number): string {
  return count > 1 ? `Add ${count}` : 'Add';
}

/**
 * Adds each pick in turn and resolves to the picks that were refused, each
 * with its reason in `describe`'s words. One at a time, so each add sees the
 * room as the one before left it.
 */
export async function addEach(
  picks: Participant[],
  add: (participant: Participant) => Promise<void>,
  describe: (cause: unknown) => string
): Promise<{ participant: Participant; reason: string }[]> {
  const failures: { participant: Participant; reason: string }[] = [];
  for (const participant of picks) {
    try {
      await add(participant);
    } catch (cause) {
      failures.push({ participant, reason: describe(cause) });
    }
  }
  return failures;
}

/**
 * Adding to a room: picks gather as chips in one search field, and Add puts
 * them all in. A pick the server refuses stays picked, with the reason under
 * the field. The app supplies who may be added and how to add each.
 */
export function AddParticipantsPanel({
  inputId,
  serverId,
  candidates,
  loading,
  errors,
  add,
  describe,
  hint,
  marks,
  ConfirmButton,
}: {
  /** For the field's label. */
  inputId: string;
  serverId: string | null;
  /** Who can be added, never anyone already in the room. */
  candidates: Participant[];
  loading: boolean;
  /** Why some of the candidates could not be listed, one line each. */
  errors: string[];
  add: (participant: Participant) => Promise<void>;
  describe: (cause: unknown) => string;
  /** Under the field, such as where to go for someone who is not listed. */
  hint: ReactNode;
  marks: ParticipantMarks;
  ConfirmButton: ComponentType<{
    onClick: () => void;
    disabled: boolean;
    className?: string;
    children: ReactNode;
  }>;
}) {
  const [picked, setPicked] = useState<Participant[]>([]);
  const [adding, setAdding] = useState(false);
  const [refused, setRefused] = useState<string[]>([]);

  async function addAll() {
    if (adding || picked.length === 0) return;
    setAdding(true);
    setRefused([]);
    const failures = await addEach(picked, add, describe);
    setPicked(failures.map((failure) => failure.participant));
    setRefused(
      failures.map(({ participant, reason }) => `${participant.name} was not added — ${reason}`)
    );
    setAdding(false);
  }

  return (
    <div className="flex flex-col gap-2 pt-1">
      <div className="flex items-start gap-2">
        <div className="min-w-0 flex-1">
          <ParticipantPicker
            inputId={inputId}
            autoFocus={false}
            busy={adding}
            // It is shown in a dialog, which clips a list floating past its edge.
            overlay={false}
            candidates={candidates}
            picked={picked}
            onChange={setPicked}
            serverId={serverId}
            loading={loading}
            marks={marks}
          />
        </div>
        <ConfirmButton
          className="h-8 shrink-0"
          disabled={picked.length === 0 || adding}
          onClick={() => void addAll()}
        >
          {addLabel(picked.length)}
        </ConfirmButton>
      </div>
      {refused.map((line) => (
        <p key={line} className="text-xs text-destructive">
          {line}
        </p>
      ))}
      {errors.map((line) => (
        <p key={line} className="text-xs text-destructive">
          {line}
        </p>
      ))}
      {hint}
    </div>
  );
}
