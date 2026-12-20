import { motion } from 'motion/react';
import { useEffect, useId, useState } from 'react';

/**
 * switch-buddy's drawing, as its avatar image has it, in a 73×73 frame: a
 * tile with two chamfered corners, filled with a gradient from coral to
 * teal, and two upright capsule eyes.
 */
export const BUDDY_BODY_PATH =
  'M64.3969 0C69.1482 0 73 3.85176 73 8.60314V53.2145C73 55.4961 72.0936 57.6844 70.4802 59.2978L59.2978 70.4802C57.6844 72.0936 55.4961 73 53.2145 73H8.60314C3.85176 73 0 69.1482 0 64.3969V19.7856C0 17.5039 0.906375 15.3156 2.51975 13.7022L13.7022 2.51975C15.3156 0.906375 17.5039 0 19.7856 0H64.3969Z';
export const BUDDY_EYES = [
  {
    x: 22.86,
    path: 'M27.7232 28.8616C27.7232 26.1766 25.5466 24 22.8616 24C20.1766 24 18 26.1766 18 28.8616V36.4824C18 39.1674 20.1766 41.344 22.8616 41.344C25.5466 41.344 27.7232 39.1674 27.7232 36.4824V28.8616Z',
  },
  {
    x: 44.37,
    path: 'M49.231 28.8616C49.231 26.1766 47.0544 24 44.3694 24C41.6844 24 39.5078 26.1766 39.5078 28.8616V36.4824C39.5078 39.1674 41.6844 41.344 44.3694 41.344C47.0544 41.344 49.231 39.1674 49.231 36.4824V28.8616Z',
  },
] as const;
export const BUDDY_EYE_Y = 32.67;
export const BUDDY_INK = '#0F172A';

/** The body's gradient, as a `<radialGradient>` with the given id. */
export function BuddyGradient({ id }: { id: string }) {
  return (
    <radialGradient
      id={id}
      cx="0"
      cy="0"
      r="1"
      gradientUnits="userSpaceOnUse"
      gradientTransform="translate(0 68.4667) rotate(-43.115) scale(100.176)"
    >
      <stop stopColor="#FF895E" />
      <stop offset="0.784679" stopColor="#A1C9D2" />
    </radialGradient>
  );
}

/** The tile fills this share of a face's frame, as the old round-cornered one did. */
const BODY_SHARE = 160 / 256;
const TILT = -5;

type Expression = { blink: boolean; smile: boolean };

const BLINK_CLOSE = { duration: 0.07, ease: [0.4, 0, 1, 1] } as const;
const BLINK_OPEN = { duration: 0.12, ease: [0, 0, 0.2, 1] } as const;
const SMILE_SPRING = { type: 'spring', stiffness: 260, damping: 18 } as const;

/**
 * switch-buddy's face drawn as a vector, the same picture as its avatar
 * image, so it can blink and smile: turned a few degrees, with room around
 * the tile in its frame for the tile to move in.
 */
export function BuddyFace({ size, expression }: { size: number; expression: Expression }) {
  const gradient = useId();
  // A smile is the eyes alone: each upright eye gives way to a curved, happy one.
  const smiling = expression.smile && !expression.blink;
  const inset = (73 / BODY_SHARE - 73) / 2;
  return (
    <svg
      width={size}
      height={size}
      viewBox={`${-inset} ${-inset} ${73 + 2 * inset} ${73 + 2 * inset}`}
      aria-hidden
      className="block"
      // Inline, so a button or menu item sizing the icons in it leaves the face its size.
      style={{ width: size, height: size }}
    >
      <defs>
        <BuddyGradient id={gradient} />
      </defs>
      <g transform={`rotate(${TILT} 36.5 36.5)`}>
        <path d={BUDDY_BODY_PATH} fill={`url(#${gradient})`} />
        {BUDDY_EYES.map((eye) => (
          <g key={eye.x}>
            <motion.path
              d={eye.path}
              fill={BUDDY_INK}
              style={{ transformBox: 'fill-box', transformOrigin: 'center' }}
              initial={false}
              animate={{
                scaleY: expression.blink ? 0.1 : smiling ? 0.3 : 1,
                opacity: smiling ? 0 : 1,
              }}
              transition={
                expression.blink
                  ? BLINK_CLOSE
                  : smiling
                    ? { ...SMILE_SPRING, opacity: { duration: 0.1 } }
                    : { ...BLINK_OPEN, opacity: { duration: 0.12, delay: 0.04 } }
              }
            />
            <motion.path
              d={`M${eye.x - 5.2} ${BUDDY_EYE_Y + 2} Q${eye.x} ${BUDDY_EYE_Y - 6} ${eye.x + 5.2} ${BUDDY_EYE_Y + 2}`}
              fill="none"
              stroke={BUDDY_INK}
              strokeWidth={3.2}
              strokeLinecap="round"
              initial={false}
              animate={{
                pathLength: smiling ? 1 : 0,
                opacity: smiling ? 1 : 0,
                y: smiling ? 0 : 2,
              }}
              transition={{
                pathLength: SMILE_SPRING,
                y: SMILE_SPRING,
                opacity: { duration: smiling ? 0.08 : 0.14 },
              }}
            />
          </g>
        ))}
      </g>
    </svg>
  );
}

function between(min: number, max: number): number {
  return min + Math.random() * (max - min);
}

/**
 * A face that blinks every few seconds, now and then twice, and smiles once
 * in a while, never both at once. Still while `alive` is false.
 */
export function useBuddyExpression(alive: boolean): Expression {
  const [expression, setExpression] = useState<Expression>({ blink: false, smile: false });

  useEffect(() => {
    if (!alive) return;
    const timers = new Set<ReturnType<typeof setTimeout>>();
    let stopped = false;
    const later = (seconds: number, run: () => void) => {
      const timer = setTimeout(() => {
        timers.delete(timer);
        if (!stopped) run();
      }, seconds * 1000);
      timers.add(timer);
    };
    let smiling = false;

    const blinkOnce = (then: () => void) => {
      setExpression((current) => ({ ...current, blink: true }));
      later(0.11, () => {
        setExpression((current) => ({ ...current, blink: false }));
        then();
      });
    };
    const scheduleBlink = (seconds: number) =>
      later(seconds, () => {
        if (smiling) return scheduleBlink(between(0.8, 1.6));
        blinkOnce(() => {
          if (Math.random() < 0.18)
            later(0.16, () => blinkOnce(() => scheduleBlink(between(2.6, 5.4))));
          else scheduleBlink(between(2.6, 5.4));
        });
      });
    const scheduleSmile = (seconds: number) =>
      later(seconds, () => {
        smiling = true;
        setExpression({ blink: false, smile: true });
        later(between(1.3, 2), () => {
          smiling = false;
          setExpression({ blink: false, smile: false });
          scheduleSmile(between(7, 12));
        });
      });

    scheduleBlink(between(0.9, 1.6));
    scheduleSmile(between(3.2, 4.4));
    return () => {
      stopped = true;
      for (const timer of timers) clearTimeout(timer);
      setExpression({ blink: false, smile: false });
    };
  }, [alive]);

  return expression;
}
