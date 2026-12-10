import { LicenseStep as SharedLicenseStep, useLicenseText as useSharedLicenseText } from "@switch-console/chat-ui/components/license-step";
import type { LicenseAcceptance, LicenseText } from "@switch-console/chat-ui/contracts/onboarding";
import { acceptLicense, fetchLicense } from "../../data/api";
import { ONBOARDING_TELEMETRY } from "../../telemetry/onboarding";

/** The license Switch is offered under, as the server ships it. */
export function useLicenseText(): { license: LicenseText | null; error: string | null } {
  return useSharedLicenseText(fetchLicense);
}

/** Asks the signed-in person to accept the license, once per version of it,
 * through the dashboard's API. `showSteps` marks it as sign-up's step after
 * the account. The card's content; `BuddyFrame` draws the page around it. */
export function LicenseStep({
  showSteps,
  userId,
  onAccepted,
}: {
  showSteps: boolean;
  /** Whose acceptance a pending click is: the signed-in person's. */
  userId: string;
  onAccepted: (acceptance: LicenseAcceptance) => void;
}) {
  return (
    <SharedLicenseStep
      showSteps={showSteps}
      userId={userId}
      readLicense={fetchLicense}
      acceptLicense={acceptLicense}
      onAccepted={onAccepted}
      telemetry={ONBOARDING_TELEMETRY}
    />
  );
}
