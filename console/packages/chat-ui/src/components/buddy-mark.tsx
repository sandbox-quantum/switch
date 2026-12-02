import { useReducedMotion } from 'motion/react';
import { BuddyFace, useBuddyExpression } from './buddy-face';

/** The face's frame leaves room around the tile; this scales it so the tile fills `size`. */
const FRAME_PER_TILE = 256 / 160;

/**
 * switch-buddy's mark, the tile filling `size`, which blinks and now and then
 * smiles while the page is open.
 */
export function BuddyMark({ size }: { size: number }) {
  const reduced = useReducedMotion() ?? false;
  const expression = useBuddyExpression(!reduced);
  const frame = size * FRAME_PER_TILE;
  return (
    <span
      className="relative block overflow-visible"
      style={{ width: size, height: size }}
    >
      {/* Sized outright: shrink-to-fit would squeeze the frame to the room left of its offset, off centre. */}
      <span
        className="absolute"
        style={{ left: (size - frame) / 2, top: (size - frame) / 2, width: frame, height: frame }}
      >
        <BuddyFace size={frame} expression={expression} />
      </span>
    </span>
  );
}

/** switch-buddy beside what it says, as a chat's avatar: its mark on a white disc. */
export function BuddyAvatar() {
  return (
    <span className="inline-flex size-12 shrink-0 items-center justify-center rounded-full bg-white emdark:bg-neutral-800">
      <BuddyMark size={28} />
    </span>
  );
}
