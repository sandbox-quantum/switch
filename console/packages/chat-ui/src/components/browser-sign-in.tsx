import { useMutation } from '@tanstack/react-query';
import { Check, CircleAlert, CircleCheck, Copy, ExternalLink, Link } from 'lucide-react';
import { type MouseEvent, type ReactNode, useEffect, useRef, useState } from 'react';
import type { BrowserSignInState } from '../contracts/machine-logins';
import { browserSignInAccount } from '../model/buddy-setup';
import { cn } from '../model/cn';
import { browserCodePrompt } from '../model/provider-catalogue';
import { Button, buttonVariants } from '../primitives/button';
import { Input } from '../primitives/input';
import { Spinner } from '../primitives/spinner';

/** The size of a step's own button: the one the person is being asked to press. */
const STEP_BUTTON = 'h-9 px-3.5 text-sm';

/**
 * A browser sign-in running on a machine, as its owner follows it: the
 * machine starting it, then numbered steps (the code to type on the page,
 * copied first, then the page; or the page, then a field for the code it
 * shows), and how it ended. The app reads the state and sends the code. An
 * app that opens the page itself (`openPage`) has it opened once, as soon as
 * it is known, and the button opens it again, unless there is a code to copy
 * first: that page waits for its button, which copies the code and opens it.
 * A browser would block opening it unasked as a pop-up, so there the person
 * always opens it.
 */
export function BrowserSignInPanel({
  machineName,
  provider,
  providerName,
  state,
  sendCode,
  openPage,
  failureText,
  centered,
}: {
  machineName: string;
  provider: string;
  providerName: string;
  state: BrowserSignInState;
  sendCode: (code: string) => Promise<void>;
  /** How the app opens the page outside itself; null where the link opens it in a new tab. */
  openPage: ((url: string) => void) | null;
  failureText: (error: unknown, fallback: string) => string;
  /** Centred, for a card standing on its own rather than a form's field. */
  centered: boolean;
}) {
  const row = centered ? 'justify-center' : '';
  const account = browserSignInAccount(provider, providerName);
  const [code, setCode] = useState('');
  const [copied, setCopied] = useState(false);
  // The person has had the page: opened for them, or by them.
  const [visited, setVisited] = useState(false);
  const sending = useMutation({ mutationFn: sendCode, onSuccess: () => setCode('') });
  const opened = useRef(false);
  const page = state.state === 'open' ? state.url : null;
  // A code to type there is copied first, so the page waits for the person to open it.
  const hasCode = state.state === 'open' && state.userCode !== null;
  useEffect(() => {
    if (!openPage || page === null || hasCode || opened.current) return;
    opened.current = true;
    setVisited(true);
    openPage(page);
  }, [openPage, page, hasCode]);

  if (state.state === 'starting')
    return (
      <p className={`flex items-center gap-2 text-xs text-foreground-muted ${row}`} role="status">
        <Spinner className="size-3.5" />
        {state.message ?? `Starting sign-in on ${machineName}`}…
      </p>
    );
  if (state.state === 'succeeded')
    return (
      <p className={`flex items-center gap-2 text-xs ${row}`} role="status">
        <CircleCheck className="size-3.5 text-emerald-500" />
        Signed in: {providerName} signs in on {machineName}.
      </p>
    );
  if (state.state === 'failed')
    return (
      <p className={`flex items-start gap-2 text-xs whitespace-pre-line ${row}`} role="alert">
        <CircleAlert className="mt-0.5 size-3.5 shrink-0 text-amber-500" />
        {state.message}
      </p>
    );

  const waitingForCode = state.needsCode && !sending.isSuccess;
  const userCode = state.userCode;
  const url = state.url;
  // No clipboard (a page not served over HTTPS) leaves the code to be copied by hand.
  const copyCode = (): Promise<void> =>
    (navigator.clipboard?.writeText(userCode!) ?? Promise.reject(new Error('no clipboard'))).then(
      () => setCopied(true),
      () => {}
    );
  // In a browser the link opens its own tab; Console opens the page itself,
  // once the code is copied, as the page taking focus could refuse the copy.
  const visit = (event: MouseEvent<HTMLAnchorElement>, copyFirst: boolean) => {
    setVisited(true);
    const copying = copyFirst ? copyCode() : Promise.resolve();
    if (openPage) {
      event.preventDefault();
      void copying.finally(() => openPage(url));
    }
  };
  const pageLink = (copyFirst: boolean) => (
    <a
      className={cn(buttonVariants({ variant: 'outline', className: STEP_BUTTON }))}
      href={url}
      target="_blank"
      rel="noopener noreferrer"
      onClick={(event) => visit(event, copyFirst && !visited)}
    >
      {copyFirst && !visited ? <Copy className="size-4" /> : <ExternalLink className="size-4" />}
      {visited
        ? 'Open the page again'
        : copyFirst
          ? 'Copy code & open sign-in page'
          : 'Open sign-in page'}
    </a>
  );

  return (
    <div className={centered ? 'mx-auto w-fit max-w-full space-y-4 text-left' : 'space-y-4'}>
      <ol className="space-y-4">
        {userCode ? (
          <>
            <SignInStep number={1} done={copied} label={copied ? 'Code copied' : 'Copy this code'}>
              <div className="flex items-center gap-2">
                <code className="flex h-9 items-center rounded border bg-background-1 px-2.5 font-mono text-base font-semibold tracking-widest select-all">
                  {userCode}
                </code>
                <Button
                  variant="outline"
                  className={STEP_BUTTON}
                  aria-label="Copy the code"
                  onClick={() => void copyCode()}
                >
                  {copied ? <Check className="size-4" /> : <Copy className="size-4" />}
                  {copied ? 'Copied' : 'Copy'}
                </Button>
              </div>
            </SignInStep>
            <SignInStep
              number={2}
              done={false}
              label={
                // Pasting is promised only once the code was copied; a copy that failed leaves it to type.
                !visited
                  ? `Sign in with ${account} and enter the code`
                  : copied
                    ? 'Paste it on the sign-in page in your browser'
                    : 'Enter the code above on the sign-in page in your browser'
              }
            >
              {pageLink(true)}
            </SignInStep>
          </>
        ) : (
          <SignInStep
            number={1}
            done={false}
            label={
              openPage && visited
                ? `Sign in with your ${account} account on the page that opened`
                : `Sign in with your ${account} account`
            }
          >
            {pageLink(false)}
          </SignInStep>
        )}
        {waitingForCode && (
          <SignInStep number={userCode ? 3 : 2} done={false} label={browserCodePrompt(provider)}>
            <form
              className="flex w-full flex-wrap items-center gap-2"
              onSubmit={(event) => {
                event.preventDefault();
                if (code.trim()) sending.mutate(code.trim());
              }}
            >
              <Input
                value={code}
                onChange={(event) => setCode(event.target.value)}
                placeholder="Paste the code here"
                aria-label="Sign-in code"
                autoComplete="off"
                spellCheck={false}
                className="h-8 flex-1 font-mono"
                disabled={sending.isPending}
              />
              <Button
                type="submit"
                variant="outline"
                size="sm"
                disabled={!code.trim() || sending.isPending}
              >
                {sending.isPending && <Spinner className="size-3.5" />}
                Send code
              </Button>
            </form>
          </SignInStep>
        )}
      </ol>
      <OtherComputerLink url={url} />
      {!waitingForCode && (visited || sending.isSuccess) && (
        <p className="flex items-center gap-2 text-xs text-foreground-muted" role="status">
          <Spinner className="size-3" />
          {sending.isSuccess
            ? `Checking the code on ${machineName}…`
            : 'Waiting for you to finish signing in…'}
        </p>
      )}
      {sending.error && (
        <p className="flex items-start gap-2 text-xs" role="alert">
          <CircleAlert className="mt-0.5 size-3.5 shrink-0 text-amber-500" />
          {failureText(sending.error, 'The code could not be sent. Start the sign-in again.')}
        </p>
      )}
    </div>
  );
}

/**
 * The sign-in page's address, to open in another browser or on another
 * computer: one where the account is signed in, as following the button here
 * can lead to a login page that loses it.
 */
function OtherComputerLink({ url }: { url: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <div className="space-y-1 text-xs text-foreground-muted">
      <p>Signing in somewhere else? Open this address there:</p>
      <div className="flex items-center gap-2">
        <code
          className="min-w-0 flex-1 truncate rounded bg-background-2 px-2 py-1 font-mono select-all"
          title={url}
        >
          {url}
        </code>
        <Button
          variant="ghost"
          size="sm"
          aria-label="Copy the sign-in link"
          onClick={() =>
            void navigator.clipboard?.writeText(url).then(
              () => setCopied(true),
              () => {}
            )
          }
        >
          {copied ? <Check className="size-3.5" /> : <Link className="size-3.5" />}
          {copied ? 'Copied' : 'Copy link'}
        </Button>
      </div>
    </div>
  );
}

/** One numbered step of a sign-in: what to do, and the control that does it. */
function SignInStep({
  number,
  done,
  label,
  children,
}: {
  number: number;
  done: boolean;
  label: string;
  children: ReactNode;
}) {
  return (
    <li className="flex items-start gap-2.5">
      <span
        aria-hidden
        className={
          done
            ? 'mt-0.5 flex size-[18px] shrink-0 items-center justify-center rounded-full bg-emerald-500/15 text-emerald-600'
            : 'mt-0.5 flex size-[18px] shrink-0 items-center justify-center rounded-full bg-background-2 text-[11px] text-foreground-muted'
        }
      >
        {done ? <Check className="size-3" /> : number}
      </span>
      <div className="min-w-0 flex-1 space-y-2">
        <p className="text-sm text-foreground">{label}</p>
        {children}
      </div>
    </li>
  );
}
