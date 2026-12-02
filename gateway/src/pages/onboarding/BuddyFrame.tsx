import "@switch-console/chat-ui/theme.css";
import { Alert } from "@switch-console/chat-ui/primitives/alert";
import { BuddyAvatar } from "@switch-console/chat-ui/components/buddy-mark";
import { type BubbleEntrance, TypedBubble } from "@switch-console/chat-ui/components/meet-buddy-intro";
import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import { type ReactNode, useEffect, useState } from "react";
import { Button } from "@switch-console/chat-ui/primitives/button";
import { useAuth } from "../../data/AuthContext";
import LinkNoticeBanner from "../../layout/LinkNoticeBanner";
import { FIRST_RUN_BACKGROUND, FirstRunHeader } from "../auth/AuthLayout";

const BUBBLE_CLASS =
  "rounded-2xl bg-[rgb(150_172_184/0.22)] px-5 py-3 text-[15px] font-medium leading-snug text-neutral-900 backdrop-blur-sm dark:bg-white/10 dark:text-white";

/** The pause after a bubble finishes typing before the next one appears. */
const BUBBLE_GAP_MS = 180;
const CARD_SPRING = { type: "spring", stiffness: 210, damping: 26 } as const;
/** A bubble rises into place and settles, without overshooting. */
const GENTLE_BUBBLE: BubbleEntrance = {
  from: { opacity: 0, scale: 0.97, y: 6 },
  transition: { type: "spring", stiffness: 260, damping: 30, opacity: { duration: 0.2 } },
};

/** The person's first name, for buddy to greet them by, capitalised; null without one. */
export function firstNameOf(name: string | null | undefined): string | null {
  const first = name?.trim().split(/\s+/)[0];
  return first ? first[0].toUpperCase() + first.slice(1) : null;
}

/** buddy's hello and who it is, by the person's first name when it has one. */
export function greeting(name: string | null | undefined): string {
  const first = firstNameOf(name);
  return `Hi ${first ?? "there"}! I’ll be your buddy assistant for anything Switch related.`;
}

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

/** Whether a frame has been on screen in this page load: the next one takes
 * over without its entrance, so going from one step to the next, even to
 * another page, looks like one screen. */
let frameShown = false;

/** Whether a first-run frame has been on screen in this page load. */
export function firstRunShown(): boolean {
  return frameShown;
}

/**
 * A first-run page with switch-buddy talking the person through it: Switch's
 * mark at the top, buddy beside what it says, then the step's card. Every
 * step, from the license to buddy saying it is set up, uses this one frame,
 * so going from one to the next only changes what buddy says and shows.
 *
 * Each of buddy's lines types itself out in turn and the card follows the
 * last one. After the first frame on screen, a frame takes over at rest, and
 * when buddy said all its lines on the page before, the card fades in after
 * `cardDelay` seconds. When `step`
 * changes while the frame stays on screen, buddy stays where it is: its old
 * lines slide up and out before the new ones come, and the card changes in
 * place. `leaving`, everything but the background fades. With reduced motion,
 * everything is drawn at rest.
 */
/** The frame alone, buddy on the left and nothing said yet: what shows while
 * a first-run page loads, so the step before runs straight on into it. */
export function BuddyFrameBackdrop() {
  useEffect(() => {
    frameShown = true;
  }, []);
  return (
    <div
      className={`${SHARED_UI_CLASS} relative flex min-h-screen flex-col items-center px-4 pb-6 pt-10 ${FIRST_RUN_BACKGROUND}`}
    >
      <FirstRunHeader />
      <div className="relative mt-12 w-full max-w-[560px]">
        <div className="mb-3 sm:absolute sm:-left-[72px] sm:top-0 sm:mb-0">
          <BuddyAvatar />
        </div>
      </div>
    </div>
  );
}

export default function BuddyFrame({
  step,
  title,
  lines,
  carriedLineId,
  lastLineId,
  cardDelay,
  exit,
  actions,
  leaving,
  children,
}: {
  /** Which step is showing; a new one replays buddy's lines and swaps the card. */
  step: string;
  /** The page's heading for screen readers; buddy's lines say it on screen. */
  title: string;
  lines: string[];
  /** The first line was said on the page before, and moves here from it: drawn at rest, with this `layoutId`. */
  carriedLineId: string | null;
  /** A `layoutId` for the last line, so the page after can carry it on; null for none. */
  lastLineId: string | null;
  /** Seconds before the card fades in, when the frame takes over from another. */
  cardDelay: number;
  /** A way out of the flow, top right; null for none. */
  exit: { label: string; onExit: () => void } | null;
  /** Buttons for the step, above the signed-in line; null for none. */
  actions: ReactNode;
  leaving: boolean;
  /** The step's card; null for none. */
  children: ReactNode;
}) {
  const reduced = useReducedMotion() ?? false;
  const [seen] = useState(() => frameShown);
  useEffect(() => {
    frameShown = true;
  }, []);
  const carried = carriedLineId === null ? 0 : 1;
  const [said, setSaid] = useState<{ step: string; count: number }>({ step, count: carried });
  const count = reduced ? lines.length : said.step === step ? said.count : 0;
  const talking = count < lines.length;
  // The step whose card is out: a step's card comes once buddy has said its
  // lines, or straight away when it said them all on the page before.
  const [cardStep, setCardStep] = useState<string | null>(() =>
    reduced || (seen && carried === lines.length) ? step : null,
  );
  const shownStep = reduced ? step : cardStep;

  useEffect(() => {
    if (!talking && cardStep !== step) setCardStep(step);
  }, [talking, cardStep, step]);

  const typed = (index: number) => {
    setTimeout(() => {
      setSaid((current) =>
        (current.step === step ? current.count : 0) === index ? { step, count: index + 1 } : current,
      );
    }, BUBBLE_GAP_MS);
  };
  const enter = !reduced && !seen;

  return (
    <div
      className={`${SHARED_UI_CLASS} relative flex min-h-screen flex-col items-center px-4 pb-6 pt-10 text-foreground ${FIRST_RUN_BACKGROUND}`}
    >
      {exit && (
        <Button variant="ghost" size="sm" className="absolute right-4 top-4" onClick={exit.onExit}>
          {exit.label}
        </Button>
      )}
      <motion.div animate={{ opacity: leaving ? 0 : 1 }} transition={{ duration: 0.3 }}>
        <FirstRunHeader />
      </motion.div>
      <h1 className="sr-only">{title}</h1>
      <motion.div
        className="mt-12 w-full max-w-[560px]"
        animate={{ opacity: leaving ? 0 : 1 }}
        transition={{ duration: 0.3 }}
      >
        <div className="relative">
          <motion.div
            layoutId="buddy-avatar"
            className="mb-3 sm:absolute sm:-left-[72px] sm:top-0 sm:mb-0"
            initial={enter ? { opacity: 0, y: 4 } : false}
            animate={{ opacity: 1, y: 0 }}
            transition={{ duration: 0.4, ease: "easeOut" }}
          >
            <BuddyAvatar />
          </motion.div>
          {/* Above the card, so a line moving in from the page before passes over it. */}
          <div aria-live="polite" className="relative z-10 flex min-h-12 flex-col items-start justify-center gap-3">
            {reduced ? (
              lines.map((line) => (
                <p key={`${step}:${line}`} className={BUBBLE_CLASS}>
                  {line}
                </p>
              ))
            ) : (
              // The old step's lines leave, upwards, before the new ones come.
              <AnimatePresence mode="wait">
                <motion.div
                  key={step}
                  className="flex flex-col items-start gap-3"
                  exit={{ opacity: 0, y: -14, transition: { duration: 0.24, ease: "easeIn" } }}
                >
                  {lines.map((line, index) => (
                    <TypedBubble
                      key={line}
                      className={BUBBLE_CLASS}
                      entrance={GENTLE_BUBBLE}
                      layoutId={
                        index === 0 && carriedLineId !== null
                          ? carriedLineId
                          : index === lines.length - 1
                            ? lastLineId
                            : null
                      }
                      text={line}
                      state={index < count ? "done" : index === count ? "typing" : "waiting"}
                      animated={!(index === 0 && carriedLineId !== null)}
                      onTyped={() => typed(index)}
                    />
                  ))}
                </motion.div>
              </AnimatePresence>
            )}
          </div>
        </div>
        <AnimatePresence>
          {shownStep === step && children !== null && (
            <motion.main
              layout={reduced ? false : "size"}
              className="mt-5 overflow-hidden rounded-[20px] border border-white/70 bg-[#f7f7f8]/90 shadow-[0_16px_48px_rgba(30,55,70,0.10)] backdrop-blur-xl dark:border-white/10 dark:bg-neutral-900/70"
              initial={reduced ? false : { opacity: 0, y: seen ? 10 : 24 }}
              animate={{ opacity: 1, y: 0 }}
              exit={reduced ? undefined : { opacity: 0, transition: { duration: 0.2 } }}
              transition={{
                ...CARD_SPRING,
                delay: seen && !reduced ? cardDelay : 0,
                opacity: { duration: 0.3, delay: seen && !reduced ? cardDelay : 0 },
              }}
            >
              {reduced ? (
                <div key={step} className="p-8">
                  <LinkNoticeBanner />
                  {children}
                </div>
              ) : (
                <AnimatePresence mode="wait" initial={false}>
                  <motion.div
                    key={step}
                    className="p-8"
                    initial={{ opacity: 0, x: 24 }}
                    animate={{ opacity: 1, x: 0 }}
                    exit={{ opacity: 0, x: -24, transition: { duration: 0.16 } }}
                    transition={{ ...CARD_SPRING, opacity: { duration: 0.22 } }}
                  >
                    <LinkNoticeBanner />
                    {children}
                  </motion.div>
                </AnimatePresence>
              )}
            </motion.main>
          )}
        </AnimatePresence>
      </motion.div>
      <footer className="mt-auto flex flex-col items-center gap-4 pt-10 text-center text-sm text-neutral-700 dark:text-neutral-300">
        {actions !== null && <div className="flex items-center gap-2">{actions}</div>}
        <SignedInFooter />
      </footer>
    </div>
  );
}
