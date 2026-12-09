import { useCallback, useEffect, useRef, useState } from 'react';
import type { LicenseAcceptance, LicenseText } from '../contracts/onboarding';
import { type OnboardingTelemetry, pendingAcceptKey } from '../model/first-run';
import { reflowLicense } from '../model/license';
import { Alert } from '../primitives/alert';
import { Button } from '../primitives/button';
import { Spinner } from '../primitives/spinner';
import { FIRST_RUN_PRIMARY_BUTTON, SignUpSteps, useStepShown } from './first-run';

function message(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

/** The license Switch is offered under, read once with `readLicense` when the
 * caller opens; a later `readLicense` is not called. */
export function useLicenseText(readLicense: () => Promise<LicenseText>): {
  license: LicenseText | null;
  error: string | null;
} {
  const [license, setLicense] = useState<LicenseText | null>(null);
  const [error, setError] = useState<string | null>(null);
  const read = useRef(readLicense);
  useEffect(() => {
    read
      .current()
      .then(setLicense, (err: unknown) => setError(`Couldn't load the license: ${message(err)}`));
  }, []);
  return { license, error };
}

/** The license's text, reflowed to the panel's width, in a scrolling panel
 * short enough to keep the accept button in view, fading out at its foot.
 * Drawn in a wide frame (`BuddyFrame`'s `wide`). */
export function LicensePanel({ text }: { text: string }) {
  return (
    <div className="relative">
      <pre
        tabIndex={0}
        aria-label="License text"
        className="max-h-[min(560px,58vh)] overflow-y-auto rounded-xl border border-black/10 bg-white px-7 pt-6 pb-12 font-sans text-[13px] leading-relaxed whitespace-pre-wrap text-neutral-800 emdark:border-white/10 emdark:bg-black/30 emdark:pb-5 emdark:text-neutral-200"
      >
        {reflowLicense(text)}
      </pre>
      <div
        aria-hidden
        className="pointer-events-none absolute inset-x-px bottom-px h-16 rounded-b-xl bg-gradient-to-b from-white/0 to-white to-90% emdark:hidden"
      />
    </div>
  );
}

export type LicenseStepProps = {
  /** Marks it as sign-up's step after the account. */
  showSteps: boolean;
  /** Whose acceptance a pending click is: the signed-in person's id. */
  userId: string;
  /** Reads the license the server is offered under. Called once, when the step opens. */
  readLicense: () => Promise<LicenseText>;
  /** Records that the person accepted `version`; resolves to their acceptance as the server now has it. */
  acceptLicense: (version: string) => Promise<LicenseAcceptance>;
  /** The server recorded the acceptance. */
  onAccepted: (acceptance: LicenseAcceptance) => void;
  telemetry: OnboardingTelemetry;
};

/** Asks the signed-in person to accept the license, once per version of it.
 * The card's content; `BuddyFrame` draws the page around it. */
export function LicenseStep({
  showSteps,
  userId,
  readLicense,
  acceptLicense,
  onAccepted,
  telemetry,
}: LicenseStepProps) {
  const { license, error } = useLicenseText(readLicense);
  const [submitting, setSubmitting] = useState(false);
  const [acceptError, setAcceptError] = useState<string | null>(null);
  useStepShown('license', telemetry);
  const resumed = useRef(false);
  const [unanswered, setUnanswered] = useState(false);

  const accept = useCallback(
    async (version: string) => {
      const key = pendingAcceptKey(userId);
      window.sessionStorage.setItem(key, version);
      setSubmitting(true);
      setAcceptError(null);
      setUnanswered(false);
      try {
        const accepted = await acceptLicense(version);
        window.sessionStorage.removeItem(key);
        telemetry.done('license_accepted');
        onAccepted(accepted);
      } catch (err) {
        telemetry.failed('license_accepted', err);
        // Said, never lost: the person presses accept again.
        window.sessionStorage.removeItem(key);
        setAcceptError(
          `Couldn't record that you accepted the license (${message(err)}). Press accept again to try once more.`
        );
        setSubmitting(false);
      }
    },
    [userId, acceptLicense, onAccepted, telemetry]
  );

  // A press this tab made that the server never answered, because the page
  // loaded again in between. Accepting the license is consent, so it is never
  // sent again on the person's behalf: they are told, and press Accept again.
  useEffect(() => {
    if (license === null || resumed.current) return;
    resumed.current = true;
    const key = pendingAcceptKey(userId);
    if (window.sessionStorage.getItem(key) === null) return;
    window.sessionStorage.removeItem(key);
    // To find what loads this page again under a press: where, and how it
    // was reached. No ids, nothing of the person.
    const navigation = performance.getEntriesByType('navigation')[0] as
      | PerformanceNavigationTiming
      | undefined;
    console.warn('License accept pending when the license page loaded again; asking again', {
      path: window.location.pathname,
      navigation: navigation?.type ?? null,
      visible: document.visibilityState,
    });
    setUnanswered(true);
  }, [license, userId]);

  // The other half: this page going away while a press is still pending.
  useEffect(
    () => () => {
      if (window.sessionStorage.getItem(pendingAcceptKey(userId)) !== null)
        console.warn('License page closed with an accept pending', {
          path: window.location.pathname,
          visible: document.visibilityState,
        });
    },
    [userId]
  );

  return (
    <>
      {showSteps && <SignUpSteps active={1} />}
      <div className="flex flex-col gap-5">
        {(error ?? acceptError) && <Alert variant="destructive">{error ?? acceptError}</Alert>}
        {unanswered && !acceptError && (
          <Alert role="status">We didn’t get your acceptance, please press Accept again.</Alert>
        )}
        {license ? (
          <LicensePanel text={license.text} />
        ) : (
          !error && <Spinner className="mx-auto size-5" />
        )}
        <Button
          className={FIRST_RUN_PRIMARY_BUTTON}
          disabled={license === null || submitting}
          onClick={() => license && void accept(license.version)}
        >
          {submitting && <Spinner className="size-4" />}I have reviewed and accept the license
        </Button>
      </div>
    </>
  );
}
