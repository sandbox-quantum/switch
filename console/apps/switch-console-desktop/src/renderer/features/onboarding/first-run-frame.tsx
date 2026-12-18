import {
  BuddyFrame,
  BuddyFrameBackdrop,
  type BuddyFrameProps,
} from '@switch-console/chat-ui/components/buddy-frame';
import type { GetStartedFrameProps } from '@switch-console/chat-ui/components/get-started';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import type { ReactNode } from 'react';
import { useWizardExit, type WizardExit } from '@renderer/lib/ui/wizard-frame';

/**
 * The web dashboard's first-run frame (`BuddyFrame`, switch-buddy talking the
 * person through a step) as this window draws it: filling the window, with
 * its own title bar in place of the dashboard's wordmark and the flow's way
 * out in place of the dashboard's sign-out.
 *
 * The frame is as tall as the window and grows with its card, so it scrolls
 * inside the window rather than the window scrolling. The title bar lies over
 * its top padding, where nothing is drawn, and is what the frameless window
 * is moved by; the way out in it stays clickable.
 */
export function FirstRunFrame({
  actions,
  ...props
}: Pick<BuddyFrameProps, 'step' | 'title' | 'lines' | 'intro' | 'children' | 'wide'> & {
  /** Buttons for the step, such as Back, above the foot of the page; null for none. */
  actions: ReactNode;
}) {
  return (
    <FirstRunWindow>
      <BuddyFrame
        {...props}
        carriedLineId={null}
        lastLineId={null}
        cardDelay={0}
        actions={actions}
        leaving={false}
        exit={null}
        header={null}
        footer={null}
      />
    </FirstRunWindow>
  );
}

/**
 * The same frame with every choice the shared Get started pages make
 * (`GetStartedFrame`): a line carried on from the page before, the card's
 * delay, the fade as the flow leaves.
 */
export function GetStartedWindowFrame(props: GetStartedFrameProps) {
  return (
    <FirstRunWindow>
      <BuddyFrame {...props} exit={null} header={null} footer={null} intro={null} />
    </FirstRunWindow>
  );
}

/** The frame with nothing said yet, while a step is being read from the server. */
export function FirstRunBackdrop() {
  return (
    <FirstRunWindow>
      <BuddyFrameBackdrop header={null} />
    </FirstRunWindow>
  );
}

/**
 * The window with a spinner and nothing of the first run on it, while the
 * server says where someone who just signed in stands. Whoever is already set
 * up goes on to the app from here without a first-run page drawn for the
 * moment that takes.
 */
export function FirstRunWaiting() {
  return (
    <div
      data-testid="first-run-waiting"
      className="flex h-full items-center justify-center bg-background [-webkit-app-region:drag]"
    >
      <Spinner className="size-4" />
    </div>
  );
}

function FirstRunWindow({ children }: { children: ReactNode }) {
  const exit = useWizardExit();
  return (
    <div className="relative h-full">
      <div className="h-full overflow-x-hidden overflow-y-auto">{children}</div>
      <FirstRunTitlebar exit={exit} />
    </div>
  );
}

function FirstRunTitlebar({ exit }: { exit: WizardExit | null }) {
  return (
    <div
      data-slot="onboarding-titlebar"
      className="absolute inset-x-0 top-0 z-20 flex h-11 items-center justify-end px-3 [-webkit-app-region:drag]"
    >
      {exit && (
        <Button
          variant="ghost"
          size="sm"
          className="[-webkit-app-region:no-drag]"
          onClick={exit.onExit}
        >
          {exit.label}
        </Button>
      )}
    </div>
  );
}
