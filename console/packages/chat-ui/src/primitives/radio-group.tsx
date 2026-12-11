import { Radio as RadioPrimitive } from '@base-ui/react/radio';
import { RadioGroup as RadioGroupPrimitive } from '@base-ui/react/radio-group';
import type { ReactNode } from 'react';
import { useId } from 'react';
import { cn } from '../model/cn';

function RadioGroup({ className, ...props }: RadioGroupPrimitive.Props) {
  return (
    <RadioGroupPrimitive
      data-slot="radio-group"
      className={cn('grid w-full gap-3', className)}
      {...props}
    />
  );
}

function RadioGroupItem({ className, ...props }: RadioPrimitive.Root.Props) {
  return (
    <RadioPrimitive.Root
      data-slot="radio-group-item"
      className={cn(
        'peer relative flex aspect-square size-4 shrink-0 rounded-full border border-border-1 outline-none after:absolute after:-inset-x-3 after:-inset-y-2 focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50 disabled:cursor-not-allowed disabled:opacity-50 data-checked:border-primary data-checked:bg-background-neutral data-disabled:cursor-not-allowed data-disabled:opacity-50',
        className
      )}
      {...props}
    >
      <RadioPrimitive.Indicator
        data-slot="radio-group-indicator"
        className="flex size-4 items-center justify-center"
      >
        <span className="absolute top-1/2 left-1/2 size-2 -translate-x-1/2 -translate-y-1/2 rounded-full bg-foreground-neutral" />
      </RadioPrimitive.Indicator>
    </RadioPrimitive.Root>
  );
}

/** One choice in a radio group: its radio, its name (which names the radio) and a muted line under it. */
function RadioChoice({
  value,
  label,
  hint,
  disabled = false,
}: {
  value: string;
  label: ReactNode;
  hint: ReactNode;
  disabled?: boolean;
}) {
  const labelId = useId();
  return (
    <label className="flex items-start gap-2.5 text-sm has-[[data-disabled]]:opacity-70">
      <RadioGroupItem
        value={value}
        disabled={disabled}
        className="mt-0.5"
        aria-labelledby={labelId}
      />
      <span className="flex flex-col">
        <span id={labelId} className="text-foreground">
          {label}
        </span>
        <span className="text-xs text-foreground-muted">{hint}</span>
      </span>
    </label>
  );
}

export { RadioChoice, RadioGroup, RadioGroupItem };
