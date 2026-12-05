import "@switch-console/chat-ui/theme.css";
import { FIRST_RUN_BACKGROUND } from "@switch-console/chat-ui/components/first-run";
import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
import type { ReactNode } from "react";

// 16px on phones: iOS zooms into any field with smaller text when it is tapped.
export const CARD_INPUT = "h-10 bg-white/90 px-3 text-base md:text-sm dark:bg-black/30";
export const CARD_LABEL = "font-medium text-foreground";
export const TEXT_LINK =
  "cursor-pointer text-indigo-600 underline-offset-2 hover:underline dark:text-indigo-300";

const WIDTH = { md: "max-w-[420px]", lg: "max-w-[640px]", xl: "max-w-[920px]" } as const;

/** Switch AI's wordmark, where every first-run page has it. */
export function FirstRunHeader() {
  return (
    <header className="flex h-10 items-center">
      <img src="/switch_ai_wordmark.svg" alt="Switch AI" width={148} height={24} className="dark:invert" />
    </header>
  );
}

/**
 * The frame of the sign-in and sign-up pages, and of first-run pages buddy
 * doesn't talk through: the first-run background and Switch AI's wordmark,
 * where buddy's pages have them, a heading, and a translucent card.
 */
export default function AuthLayout({
  heading,
  subheading,
  width = "md",
  footer,
  children,
}: {
  heading: string;
  subheading?: ReactNode;
  width?: keyof typeof WIDTH;
  footer?: ReactNode;
  children: ReactNode;
}) {
  return (
    <div
      className={`${SHARED_UI_CLASS} flex min-h-screen flex-col items-center px-4 pb-6 pt-10 text-foreground ${FIRST_RUN_BACKGROUND}`}
    >
      <FirstRunHeader />
      <h1 className="mt-12 text-center text-2xl font-semibold tracking-tight text-neutral-900 dark:text-white">
        {heading}
      </h1>
      {subheading && (
        <p className="mt-2 max-w-md text-center text-sm text-neutral-700 dark:text-neutral-300">
          {subheading}
        </p>
      )}
      <main
        className={`mt-8 w-full ${WIDTH[width]} rounded-3xl border border-white/60 bg-white/55 p-8 shadow-[0_12px_48px_rgba(40,20,10,0.12)] backdrop-blur-xl motion-safe:animate-in motion-safe:fade-in motion-safe:slide-in-from-bottom-2 motion-safe:duration-300 sm:p-10 dark:border-white/10 dark:bg-neutral-900/55 dark:shadow-[0_12px_48px_rgba(0,0,0,0.45)]`}
      >
        {children}
      </main>
      {footer && (
        <footer className="mt-auto pt-10 text-center text-sm text-neutral-800 dark:text-neutral-300">
          {footer}
        </footer>
      )}
    </div>
  );
}
