import { Alert } from "@switch-console/chat-ui/primitives/alert";
import { Button } from "@switch-console/chat-ui/primitives/button";
import { Spinner } from "@switch-console/chat-ui/primitives/spinner";
import { useCallback, useEffect, useRef, useState } from "react";
import { type LicenseAcceptance, type LicenseText, acceptLicense, fetchLicense } from "../../data/api";
import { PRIMARY_BUTTON, SignUpSteps } from "../auth/AuthLayout";
import CenteredCard from "./CenteredCard";
import { failureReason } from "../../telemetry/failure";
import { reportDone, reportFailed, useOnboardingPage } from "../../telemetry/onboarding";

function message(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

/** The license Switch is offered under, as the server ships it. */
export function useLicenseText(): { license: LicenseText | null; error: string | null } {
  const [license, setLicense] = useState<LicenseText | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    fetchLicense().then(setLicense, (err: unknown) =>
      setError(`Couldn't load the license: ${message(err)}`),
    );
  }, []);
  return { license, error };
}

export function LicensePanel({ text }: { text: string }) {
  return (
    <pre
      tabIndex={0}
      aria-label="License text"
      className="max-h-[55vh] overflow-y-auto whitespace-pre-wrap rounded-xl border border-black/10 bg-white/80 p-6 font-mono text-xs leading-relaxed text-neutral-800 dark:border-white/10 dark:bg-black/30 dark:text-neutral-200"
    >
      {text}
    </pre>
  );
}

/** The tab's note that its person pressed accept for a license version, kept
 * until the server has recorded it: a page that loads again before the answer
 * says the acceptance didn't arrive and asks for another press, rather than
 * losing it silently; it is never sent again on its own. Session storage, so it
 * never outlives the tab. */
export function pendingAcceptKey(userId: string): string {
  return `switch.license.accepting:${userId}`;
}

export function clearPendingAccept(userId: string): void {
  window.sessionStorage.removeItem(pendingAcceptKey(userId));
}

/** Asks the signed-in person to accept the license, once per version of it.
 * `showSteps` marks it as sign-up's step after the account. */
export function LicenseStep({
  signingUp,
  showSteps,
  userId,
  onAccepted,
}: {
  signingUp: boolean;
  showSteps: boolean;
  /** Whose acceptance a pending click is: the signed-in person's. */
  userId: string;
  onAccepted: (acceptance: LicenseAcceptance) => void;
}) {
  const { license, error } = useLicenseText();
  const [submitting, setSubmitting] = useState(false);
  const [acceptError, setAcceptError] = useState<string | null>(null);
  useOnboardingPage("license");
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
        reportDone("license_accepted");
        onAccepted(accepted);
      } catch (err) {
        reportFailed("license_accepted", failureReason(err));
        // Said, never lost: the person presses accept again.
        window.sessionStorage.removeItem(key);
        setAcceptError(
          `Couldn't record that you accepted the license (${message(err)}). Press accept again to try once more.`,
        );
        setSubmitting(false);
      }
    },
    [userId, onAccepted],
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
    const navigation = performance.getEntriesByType("navigation")[0] as
      | PerformanceNavigationTiming
      | undefined;
    console.warn("License accept pending when the license page loaded again; asking again", {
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
        console.warn("License page closed with an accept pending", {
          path: window.location.pathname,
          visible: document.visibilityState,
        });
    },
    [userId],
  );

  return (
    <CenteredCard
      title="Review the license"
      subtitle={
        signingUp
          ? "Switch is offered under this license. Read it, then accept it to get started."
          : "The license Switch is offered under has changed. Read it, then accept it to carry on."
      }
      width="xl"
    >
      {showSteps && <SignUpSteps active={1} />}
      <div className="flex flex-col gap-5">
        {(error ?? acceptError) && <Alert variant="destructive">{error ?? acceptError}</Alert>}
        {unanswered && !acceptError && (
          <Alert role="status">We didn’t get your acceptance, please press Accept again.</Alert>
        )}
        {license ? <LicensePanel text={license.text} /> : !error && <Spinner className="mx-auto size-5" />}
        <Button className={PRIMARY_BUTTON} disabled={license === null || submitting} onClick={() => license && void accept(license.version)}>
          {submitting && <Spinner className="size-4" />}I have reviewed and accept the license
        </Button>
      </div>
    </CenteredCard>
  );
}
