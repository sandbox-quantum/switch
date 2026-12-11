import { SegmentedControl } from '@switch-console/chat-ui/primitives/segmented-control';
import { Cloud, Laptop } from 'lucide-react';

/** Where an agent runs: on this computer, or on the person's cloud box. */
export type RunPlace = 'local' | 'cloud';

/**
 * Where the agent whose AI provider is being picked runs, as a small switch
 * above the providers: every place a provider is picked offers both where
 * the server has cloud boxes, and the providers under it are those of the
 * place chosen. `cloudName` is what the box is called ("Switch Cloud" on
 * Switch Cloud, "Cloud box" elsewhere).
 */
export function RunPlaceSwitch({
  value,
  onChange,
  cloudName,
  disabled = false,
}: {
  value: RunPlace;
  onChange: (place: RunPlace) => void;
  cloudName: string;
  /** While something is under way on the place chosen, such as a sign-in. */
  disabled?: boolean;
}) {
  return (
    <div className="flex flex-col items-center gap-1.5" data-testid="run-place-switch">
      <SegmentedControl<RunPlace>
        ariaLabel="Where it runs"
        value={value}
        onChange={onChange}
        options={[
          { value: 'local', label: 'This computer', icon: Laptop, disabled },
          { value: 'cloud', label: cloudName, icon: Cloud, disabled },
        ]}
      />
      <p className="text-xs text-foreground-muted">
        {value === 'local'
          ? 'Uses the AI providers signed in here, and runs while this computer is on.'
          : 'Keeps running when this computer is off.'}
      </p>
    </div>
  );
}
