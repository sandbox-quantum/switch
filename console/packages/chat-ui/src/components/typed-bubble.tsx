import { type Transition, motion } from 'motion/react';
import { useEffect, useRef, useState } from 'react';

/** Characters typed per second. */
const TYPING_RATE = 80;
/** How long a bubble's spring runs before its text starts. */
const TYPING_LEAD = 0.09;

/** How a chat bubble arrives: where it starts from, and how it gets to rest. */
export type BubbleEntrance = {
  from: { opacity: number; scale: number; y: number };
  transition: Transition;
};

/**
 * One line as a chat bubble. It holds its full size from the start, the text
 * still to come drawn transparent, so nothing around it moves as it types.
 * Screen readers get the whole line at once; once typed, it is plain text.
 */
export function TypedBubble({
  className,
  entrance,
  layoutId,
  text,
  state,
  animated,
  onTyped,
}: {
  className: string;
  entrance: BubbleEntrance;
  /** Carries the bubble on to where a bubble with the same id appears next; null for none. */
  layoutId: string | null;
  text: string;
  state: 'waiting' | 'typing' | 'done';
  animated: boolean;
  onTyped: () => void;
}) {
  const [typed, setTyped] = useState(animated ? 0 : text.length);
  const typedRef = useRef(onTyped);
  typedRef.current = onTyped;

  useEffect(() => {
    if (state !== 'typing') return;
    // A timer rather than animation frames: a window the browser is not
    // painting stops those, and the next bubble waits on this one finishing.
    const start = performance.now() + TYPING_LEAD * 1000;
    const total = (text.length / TYPING_RATE) * 1000;
    let timer: ReturnType<typeof setTimeout>;
    const step = () => {
      const elapsed = performance.now() - start;
      if (elapsed >= 0) {
        // Eased so the first characters come a touch quicker than the last.
        const progress = Math.min(1, elapsed / total);
        const eased = 1 - (1 - progress) ** 1.6;
        setTyped(Math.round(eased * text.length));
        if (progress >= 1) {
          typedRef.current();
          return;
        }
      }
      timer = setTimeout(step, 16);
    };
    timer = setTimeout(step, 16);
    return () => clearTimeout(timer);
  }, [state, text]);

  const shown = state === 'done' ? text.length : state === 'waiting' ? 0 : typed;
  return (
    <motion.p
      layoutId={layoutId ?? undefined}
      className={className}
      style={{ transformOrigin: '0% 100%' }}
      initial={animated ? entrance.from : false}
      animate={state === 'waiting' ? entrance.from : { opacity: 1, scale: 1, y: 0 }}
      transition={entrance.transition}
    >
      {shown >= text.length ? (
        text
      ) : (
        <>
          <span className="sr-only">{text}</span>
          <span aria-hidden>
            {text.slice(0, shown)}
            <span className="text-transparent">{text.slice(shown)}</span>
          </span>
        </>
      )}
    </motion.p>
  );
}
