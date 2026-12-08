import { AnimatePresence, motion, useReducedMotion } from 'motion/react';
import { type ReactNode, useEffect, useLayoutEffect, useState } from 'react';
import type { BuddyIntro } from '../model/first-run';
import { SHARED_UI_CLASS } from '../model/scope';
import { Button } from '../primitives/button';
import { BuddyAvatar } from './buddy-mark';
import { SpotlightBuddy, SpotlightText } from './buddy-spotlight';
import { FIRST_RUN_BACKGROUND } from './first-run';
import type { WizardExit } from './onboarding-surface';
import { type BubbleEntrance, TypedBubble } from './typed-bubble';

const BUBBLE_CLASS =
  'rounded-2xl bg-[rgb(150_172_184/0.22)] px-5 py-3 text-[15px] font-medium leading-snug text-neutral-900 backdrop-blur-sm emdark:bg-white/10 emdark:text-white';

/** The pause after a bubble finishes typing before the next one appears. */
const BUBBLE_GAP_MS = 180;
const CARD_SPRING = { type: 'spring', stiffness: 210, damping: 26 } as const;
/** The card grows and shrinks to its content without overshooting, which would show a gap under it. */
const CARD_HEIGHT_SPRING = {
  type: 'spring',
  stiffness: 260,
  damping: 34,
} as const;
/** A bubble rises into place and settles, without overshooting. */
const GENTLE_BUBBLE: BubbleEntrance = {
  from: { opacity: 0, scale: 0.97, y: 6 },
  transition: {
    type: 'spring',
    stiffness: 260,
    damping: 30,
    opacity: { duration: 0.2 },
  },
};

/** How long buddy's introduction holds each stage before the next: buddy
 * arriving, its words, then buddy moving to its place beside its lines. */
const INTRO_STAGE_MS = {
  arriving: 700,
  introducing: 2700,
  docking: 950,
} as const;
type IntroStage = keyof typeof INTRO_STAGE_MS | 'done';
const NEXT_INTRO_STAGE = {
  arriving: 'introducing',
  introducing: 'docking',
  docking: 'done',
} as const;
/** buddy's move from centre stage to beside its lines: slow to leave, gentle to land. */
const DOCK_TRANSITION = { duration: 0.95, ease: [0.7, 0, 0.2, 1] } as const;

/** Whether a frame has been on screen in this page load: the next one takes
 * over without its entrance, so going from one step to the next, even to
 * another page, looks like one screen. */
let frameShown = false;

/** The rendered height of `element`, kept up to date; null until measured,
 * or where the browser cannot watch an element's size. */
function useHeight(element: HTMLElement | null): number | null {
  const [height, setHeight] = useState<number | null>(null);
  useLayoutEffect(() => {
    if (element === null || typeof ResizeObserver === 'undefined') return;
    setHeight(element.getBoundingClientRect().height);
    const observer = new ResizeObserver(() => setHeight(element.getBoundingClientRect().height));
    observer.observe(element);
    return () => observer.disconnect();
  }, [element]);
  return height;
}

/** Whether a first-run frame has been on screen in this page load. */
export function firstRunShown(): boolean {
  return frameShown;
}

/** What shows while a first-run page loads. Straight on from a frame, that
 * frame with nothing said yet: buddy on the left under `header`, the app's
 * own top of the page (its wordmark), or null. Before any frame, the
 * background alone, so the page that loads makes its own entrance, buddy's
 * introduction included, rather than replacing a frame shown for a moment. */
export function BuddyFrameBackdrop({ header }: { header: ReactNode }) {
  const [seen] = useState(() => frameShown);
  return (
    <div
      className={`${SHARED_UI_CLASS} relative flex min-h-screen flex-col items-center px-4 pt-10 pb-6 ${FIRST_RUN_BACKGROUND}`}
    >
      {seen && (
        <>
          {header}
          <div className="relative mt-12 w-full max-w-[560px]">
            <div className="mb-3 sm:absolute sm:top-0 sm:-left-[72px] sm:mb-0">
              <BuddyAvatar />
            </div>
          </div>
        </>
      )}
    </div>
  );
}

export type BuddyFrameProps = {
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
  exit: WizardExit | null;
  /** Buttons for the step, above the footer; null for none. */
  actions: ReactNode;
  /** Fades everything but the background, as the flow leaves for another page. */
  leaving: boolean;
  /** The app's own top of the page (its wordmark), faded with the rest when `leaving`; null for none. */
  header: ReactNode;
  /** The app's own foot of the page, such as who is signed in and a way to sign out; null for none. */
  footer: ReactNode;
  /** buddy introduces itself centre stage before it first speaks, then moves
   * beside its lines; null to start with its lines. Not shown with reduced motion. */
  intro: BuddyIntro | null;
  /** The step's card; null for none. */
  children: ReactNode;
  /** A wider column, for a card with a long text to read (the license). */
  wide?: boolean;
};

/**
 * A first-run page with switch-buddy talking the person through it: the
 * app's header at the top, buddy beside what it says, then the step's card.
 * Every step, from the license to buddy saying it is set up, uses this one
 * frame, so going from one to the next only changes what buddy says and shows.
 *
 * Each of buddy's lines types itself out in turn and the card follows the
 * last one. After the first frame on screen, a frame takes over at rest, and
 * when buddy said all its lines on the page before, the card fades in after
 * `cardDelay` seconds. When `step` changes while the frame stays on screen,
 * buddy stays where it is: its old lines slide up and out before the new ones
 * come, and the card changes in place. `leaving`, everything but the
 * background fades. With reduced motion, everything is drawn at rest.
 */
export function BuddyFrame({
  step,
  title,
  lines,
  carriedLineId,
  lastLineId,
  cardDelay,
  exit,
  actions,
  leaving,
  header,
  footer,
  intro,
  children,
  wide = false,
}: BuddyFrameProps) {
  const reduced = useReducedMotion() ?? false;
  const [seen] = useState(() => frameShown);
  useEffect(() => {
    frameShown = true;
  }, []);
  const [introStage, setIntroStage] = useState<IntroStage>(() =>
    intro !== null && !reduced ? 'arriving' : 'done'
  );
  const [introduced] = useState(() => introStage !== 'done');
  useEffect(() => {
    if (introStage === 'done') return;
    const timer = setTimeout(
      () => setIntroStage(NEXT_INTRO_STAGE[introStage]),
      INTRO_STAGE_MS[introStage]
    );
    return () => clearTimeout(timer);
  }, [introStage]);
  const spotlit = introStage === 'arriving' || introStage === 'introducing';
  const carried = carriedLineId === null ? 0 : 1;
  const [said, setSaid] = useState<{ step: string; count: number }>({
    step,
    count: carried,
  });
  const count = reduced ? lines.length : said.step === step ? said.count : 0;
  const talking = count < lines.length;
  // The step whose card is out: a step's card comes once buddy has said its
  // lines, or straight away when it said them all on the page before.
  const [cardStep, setCardStep] = useState<string | null>(() =>
    reduced || (seen && carried === lines.length) ? step : null
  );
  const shownStep = reduced ? step : cardStep;

  useEffect(() => {
    if (!talking && cardStep !== step) setCardStep(step);
  }, [talking, cardStep, step]);

  const typed = (index: number) => {
    setTimeout(() => {
      setSaid((current) =>
        (current.step === step ? current.count : 0) === index ? { step, count: index + 1 } : current
      );
    }, BUBBLE_GAP_MS);
  };
  const enter = !reduced && !seen;
  // Animated as a height: a layout transform would scale the content with the card, stretching it.
  const [content, setContent] = useState<HTMLDivElement | null>(null);
  const contentHeight = useHeight(reduced ? null : content);

  return (
    <div
      className={`${SHARED_UI_CLASS} relative flex min-h-screen flex-col items-center px-4 pt-10 pb-6 text-foreground ${FIRST_RUN_BACKGROUND}`}
    >
      {exit && (
        <Button variant="ghost" size="sm" className="absolute top-4 right-4" onClick={exit.onExit}>
          {exit.label}
        </Button>
      )}
      <motion.div
        initial={introduced ? { opacity: 0 } : false}
        animate={{ opacity: leaving || spotlit ? 0 : 1 }}
        transition={introduced && !leaving ? { duration: 0.6, delay: 0.25 } : { duration: 0.3 }}
      >
        {header}
      </motion.div>
      <h1 className="sr-only">{title}</h1>
      <motion.div
        className={`mt-12 w-full ${wide ? 'max-w-[820px]' : 'max-w-[560px]'}`}
        animate={{ opacity: leaving ? 0 : 1 }}
        transition={{ duration: 0.3 }}
      >
        <div className={`relative ${spotlit ? 'min-h-[460px]' : ''}`}>
          {spotlit ? (
            <motion.div
              layoutId="buddy-avatar"
              className="absolute top-[90px] left-[calc(50%-76px)] z-20"
              initial={{ opacity: 0, scale: 0.6 }}
              animate={{ opacity: 1, scale: 1 }}
              transition={{
                type: 'spring',
                stiffness: 160,
                damping: 18,
                opacity: { duration: 0.5 },
              }}
            >
              <SpotlightBuddy />
            </motion.div>
          ) : (
            <motion.div
              layoutId="buddy-avatar"
              className="relative z-20 mb-3 sm:absolute sm:top-0 sm:-left-[72px] sm:mb-0"
              initial={enter && !introduced ? { opacity: 0, y: 4 } : false}
              animate={{ opacity: 1, y: 0 }}
              transition={
                introduced
                  ? { duration: 0.4, ease: 'easeOut', layout: DOCK_TRANSITION }
                  : { duration: 0.4, ease: 'easeOut' }
              }
            >
              <BuddyAvatar />
            </motion.div>
          )}
          <AnimatePresence>
            {intro !== null && spotlit && (
              <motion.div
                key="intro"
                className="absolute inset-x-0 top-[270px]"
                initial={{ opacity: 0, y: 16 }}
                animate={
                  introStage === 'introducing' ? { opacity: 1, y: 0 } : { opacity: 0, y: 16 }
                }
                exit={{
                  opacity: 0,
                  y: -18,
                  transition: { duration: 0.5, ease: 'easeOut' },
                }}
                transition={{ duration: 0.6, ease: [0.2, 0.8, 0.2, 1] }}
              >
                <SpotlightText intro={intro} />
              </motion.div>
            )}
          </AnimatePresence>
          {/* Above the card, so a line moving in from the page before passes over it. */}
          <div
            aria-live="polite"
            className="relative z-10 flex min-h-12 flex-col items-start justify-center gap-3"
          >
            {introStage !== 'done' ? null : reduced ? (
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
                  exit={{
                    opacity: 0,
                    y: -14,
                    transition: { duration: 0.24, ease: 'easeIn' },
                  }}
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
                      state={index < count ? 'done' : index === count ? 'typing' : 'waiting'}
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
              className="mt-5 overflow-hidden rounded-[20px] border border-white/70 bg-[#f7f7f8]/90 shadow-[0_16px_48px_rgba(30,55,70,0.10)] backdrop-blur-xl emdark:border-white/10 emdark:bg-neutral-900/70"
              initial={reduced ? false : { opacity: 0, y: seen ? 10 : 24 }}
              animate={
                contentHeight === null
                  ? { opacity: 1, y: 0 }
                  : { opacity: 1, y: 0, height: contentHeight }
              }
              exit={reduced ? undefined : { opacity: 0, transition: { duration: 0.2 } }}
              transition={{
                ...CARD_SPRING,
                delay: seen && !reduced ? cardDelay : 0,
                opacity: {
                  duration: 0.3,
                  delay: seen && !reduced ? cardDelay : 0,
                },
                height: CARD_HEIGHT_SPRING,
              }}
            >
              {reduced ? (
                <div key={step} className="p-8">
                  {children}
                </div>
              ) : (
                <div ref={setContent}>
                  <AnimatePresence mode="wait" initial={false}>
                    <motion.div
                      key={step}
                      className="p-8"
                      initial={{ opacity: 0, x: 24 }}
                      animate={{ opacity: 1, x: 0 }}
                      exit={{
                        opacity: 0,
                        x: -24,
                        transition: { duration: 0.16 },
                      }}
                      transition={{
                        ...CARD_SPRING,
                        opacity: { duration: 0.22 },
                      }}
                    >
                      {children}
                    </motion.div>
                  </AnimatePresence>
                </div>
              )}
            </motion.main>
          )}
        </AnimatePresence>
      </motion.div>
      <footer className="mt-auto flex flex-col items-center gap-4 pt-10 text-center text-sm text-neutral-700 emdark:text-neutral-300">
        {actions !== null && <div className="flex items-center gap-2">{actions}</div>}
        {footer}
      </footer>
    </div>
  );
}
