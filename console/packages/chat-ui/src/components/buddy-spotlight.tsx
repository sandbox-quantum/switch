import { motion } from 'motion/react';
import type { BuddyIntro } from '../model/first-run';
import { BuddyMark } from './buddy-mark';

/** buddy centre stage while it introduces itself: its mark, bobbing, on a translucent disc with a halo. */
export function SpotlightBuddy() {
  return (
    <span className="relative block size-[152px] rounded-full bg-white/50 shadow-[0_0_0_16px_rgba(255,255,255,0.22),0_30px_60px_-20px_rgba(40,70,90,0.35)] emdark:bg-white/10 emdark:shadow-[0_0_0_16px_rgba(255,255,255,0.05),0_30px_60px_-20px_rgba(0,0,0,0.5)]">
      <motion.span
        className="absolute inset-0 flex items-center justify-center"
        animate={{ y: [0, -7, 0], rotate: [-4, 0, -4] }}
        transition={{ duration: 3.2, ease: 'easeInOut', repeat: Infinity }}
      >
        <BuddyMark size={94} />
      </motion.span>
    </span>
  );
}

/** What buddy's introduction says under it: who it is welcoming, its name, and what it is for. */
export function SpotlightText({ intro }: { intro: BuddyIntro }) {
  return (
    <div className="text-center">
      <p className="mb-3 text-[13px] font-semibold tracking-[0.12em] text-[#35505C] uppercase emdark:text-[#9DB8C4]">
        {intro.eyebrow}
      </p>
      <h2 className="text-[40px] leading-[1.05] font-semibold tracking-[-0.03em] text-neutral-900 sm:text-[56px] emdark:text-white">
        {intro.heading}
      </h2>
      <p className="mx-auto mt-[18px] max-w-[470px] text-lg leading-normal text-[#33404A] emdark:text-neutral-300">
        {intro.text}
      </p>
    </div>
  );
}
