import { CircleAlert } from 'lucide-react';
import type { ComponentType, ReactNode } from 'react';
import { BUDDY_PROVIDER_ASK } from '../model/buddy-setup';
import { Button } from '../primitives/button';
import type { BuddyFrameProps } from './buddy-frame';
import { buddyIntroLines } from './buddy-intro-lines';
import { SetupChecklist, type SetupStageState } from './setup-checklist';

/**
 * Getting started with switch-buddy, page for page as the web dashboard's
 * Get started draws it: Meet switch-buddy, Set up an AI provider, and Setting
 * up switch-buddy, each in buddy's own frame (`BuddyFrame`). Both apps draw
 * these pages; what each page holds below buddy's lines, and what it does,
 * stays with the app.
 */

/**
 * The app's own first-run frame: `BuddyFrame` with the app's top and foot of
 * the page and its way out of the flow already given.
 */
export type GetStartedFrame = ComponentType<GetStartedFrameProps>;

/** What the pages set on the frame: everything but the app's own top, foot and way out. */
export type GetStartedFrameProps = Omit<
  BuddyFrameProps,
  'header' | 'footer' | 'exit' | 'intro' | 'wide'
>;

/** The `layoutId` that carries buddy's last line on Meet switch-buddy on to the providers. */
export const PROVIDER_ASK_ID = 'buddy-provider-ask';
/** How long buddy and its line take to move into place before the providers come in. */
export const PROVIDERS_AFTER_S = 0.6;

/** Something that went wrong, said in the card. */
export function GetStartedAlert({ children }: { children: ReactNode }) {
  return (
    <p role="alert" className="flex items-start justify-center gap-2 text-sm text-destructive">
      <CircleAlert className="mt-0.5 size-4 shrink-0" />
      <span className="min-w-0 wrap-anywhere">{children}</span>
    </p>
  );
}

/** A small line at the foot of the card, such as where else switch-buddy could run. */
export function GetStartedHint({ children }: { children: ReactNode }) {
  return <p className="text-xs text-foreground-muted">{children}</p>;
}

/** A link (or a button drawn as one) inside `GetStartedHint`. */
export const HINT_LINK_CLASS =
  'cursor-pointer underline underline-offset-2 hover:text-foreground disabled:cursor-default disabled:opacity-60';

/** A limit the person reached rather than a failure: nothing to retry or wait for. */
export function GetStartedLimit({ title, line }: { title: string; line: string }) {
  return (
    <p role="status" className="mx-auto max-w-[540px] text-center text-sm text-foreground">
      <strong className="block">{title}</strong>
      {line}
    </p>
  );
}

/**
 * Meet switch-buddy: who it is, in its own lines, and how to start it (the
 * card, `children`; null for no card). `here` is where the person meets it,
 * for "or right here in …".
 */
export function MeetBuddyScreen({
  Frame,
  firstName,
  here,
  actions,
  children,
}: {
  Frame: GetStartedFrame;
  firstName: string | null;
  here: string;
  /** The page's buttons, such as Open switch-buddy; null for none. */
  actions: ReactNode;
  children: ReactNode;
}) {
  return (
    <Frame
      step="meet"
      title="Meet switch-buddy"
      lines={buddyIntroLines(firstName, here)}
      carriedLineId={null}
      lastLineId={PROVIDER_ASK_ID}
      cardDelay={0}
      actions={actions}
      leaving={false}
    >
      {children === null ? null : <div className="flex flex-col gap-4">{children}</div>}
    </Frame>
  );
}

/**
 * Set up an AI provider: buddy asks for one, and the card (`children`) lists
 * them. `firstPage`: getting started opened here rather than on Meet
 * switch-buddy, so buddy asks afresh and there is no Back. `retry`, where set,
 * is a Try again for what the card says went wrong.
 */
export function ProviderScreen({
  Frame,
  firstPage,
  onBack,
  onSkip,
  retry,
  children,
}: {
  Frame: GetStartedFrame;
  firstPage: boolean;
  onBack: () => void;
  onSkip: () => void;
  retry: (() => void) | null;
  /** The card; null while there is nothing to show in it yet. */
  children: ReactNode;
}) {
  return (
    <Frame
      step="providers"
      title="Set up an AI provider"
      lines={[BUDDY_PROVIDER_ASK]}
      carriedLineId={firstPage ? null : PROVIDER_ASK_ID}
      lastLineId={null}
      // Once buddy and its line have moved into place from Meet switch-buddy.
      cardDelay={firstPage ? 0 : PROVIDERS_AFTER_S}
      actions={
        <>
          {!firstPage && (
            <Button variant="outline" onClick={onBack}>
              Back
            </Button>
          )}
          <Button variant="ghost" onClick={onSkip}>
            Skip for now
          </Button>
          {retry && <Button onClick={retry}>Try again</Button>}
        </>
      }
      leaving={false}
    >
      {children === null ? null : <div className="flex flex-col gap-4">{children}</div>}
    </Frame>
  );
}

/**
 * Setting up switch-buddy: what buddy says (`buddySetupLines`), the stages
 * ticked as they go (`buddySetupStages`), and under them what the person may
 * need to do or know (`children`: a sign-in, why something failed). Once
 * `done`, buddy says so with no card.
 */
export function SettingUpScreen({
  Frame,
  done,
  leaving,
  lines,
  stages,
  note,
  actions,
  children,
}: {
  Frame: GetStartedFrame;
  done: boolean;
  /** Everything but the background fades, as the flow leaves for buddy's chat. */
  leaving: boolean;
  lines: string[];
  stages: { label: string; state: SetupStageState }[];
  /** A line under the stages, such as how far the machine has got; null for none. */
  note: string | null;
  actions: ReactNode;
  children: ReactNode;
}) {
  return (
    <Frame
      step={done ? 'ready' : 'setup'}
      title="Setting up switch-buddy"
      lines={lines}
      carriedLineId={null}
      lastLineId={null}
      cardDelay={0}
      actions={actions}
      leaving={leaving}
    >
      {done ? null : (
        <div className="flex flex-col gap-5">
          <SetupChecklist
            title="Setting up switch-buddy…"
            showTitle={false}
            stages={stages}
            note={note}
          />
          {children}
        </div>
      )}
    </Frame>
  );
}

/** The browser sign-in buddy needs while it sets up, set off from the stages above it. */
export function SettingUpSignIn({ children }: { children: ReactNode }) {
  return <div className="border-t border-black/10 pt-5 emdark:border-white/10">{children}</div>;
}
