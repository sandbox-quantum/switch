import "@switch-console/chat-ui/theme.css";
import {
  type BuddyFrameProps,
  BuddyFrameBackdrop as SharedBuddyFrameBackdrop,
  BuddyFrame as SharedBuddyFrame,
} from "@switch-console/chat-ui/components/buddy-frame";
import { Alert } from "@switch-console/chat-ui/primitives/alert";
import { useState } from "react";
import { useAuth } from "../../data/AuthContext";
import LinkNoticeBanner from "../../layout/LinkNoticeBanner";
import { FirstRunHeader } from "../auth/AuthLayout";

export { firstNameOf } from "@switch-console/chat-ui/model/first-run";

/** "Signed in as …" and the sign-out button under a first-run page. */
export function SignedInFooter() {
  const { user, logout } = useAuth();
  const [signOutError, setSignOutError] = useState<string | null>(null);
  const signOut = async () => {
    setSignOutError(null);
    try {
      await logout();
    } catch (err) {
      setSignOutError(`Couldn't sign out: ${err instanceof Error ? err.message : String(err)}`);
    }
  };
  return (
    <div className="flex flex-col items-center gap-2">
      <p className="flex items-center gap-2">
        {user && <span>Signed in as {user.email}</span>}
        {user && <span aria-hidden>·</span>}
        <button
          type="button"
          className="cursor-pointer font-medium text-neutral-900 underline underline-offset-4 hover:text-neutral-700 dark:text-white"
          onClick={() => void signOut()}
        >
          Sign out
        </button>
      </p>
      {signOutError && (
        <Alert variant="destructive" className="break-words">
          {signOutError}
        </Alert>
      )}
    </div>
  );
}

/** The shared frame while a first-run page loads, under the dashboard's wordmark. */
export function BuddyFrameBackdrop() {
  return <SharedBuddyFrameBackdrop header={<FirstRunHeader />} />;
}

/** The shared first-run frame (`@switch-console/chat-ui`) as the dashboard
 * draws it: its wordmark on top, who is signed in and a way out at the foot,
 * and a notice over the card when a link named a workspace the page could
 * not switch to. */
export default function BuddyFrame({ children, ...props }: Omit<BuddyFrameProps, "header" | "footer">) {
  return (
    <SharedBuddyFrame {...props} header={<FirstRunHeader />} footer={<SignedInFooter />}>
      {children === null ? null : (
        <>
          <LinkNoticeBanner />
          {children}
        </>
      )}
    </SharedBuddyFrame>
  );
}
