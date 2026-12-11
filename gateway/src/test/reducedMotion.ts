import { vi } from "vitest";

/** Tells motion the person asked their system for less motion, so the
 * first-run pages draw buddy's lines and the card at rest rather than over a
 * second of typing. jsdom has no `matchMedia`; call this before the first render. */
export function preferReducedMotion(): void {
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: query.includes("prefers-reduced-motion"),
    media: query,
    onchange: null,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
    dispatchEvent: () => false,
  }));
}
