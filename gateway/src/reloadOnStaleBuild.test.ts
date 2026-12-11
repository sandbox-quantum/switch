import { afterEach, describe, expect, it, vi } from "vitest";
import { reloadOnStaleBuild } from "./reloadOnStaleBuild";

function fakeWindow() {
  const target = new EventTarget();
  const reload = vi.fn();
  const win = {
    addEventListener: target.addEventListener.bind(target),
    sessionStorage: window.sessionStorage,
    location: { reload },
  } as unknown as Window;
  reloadOnStaleBuild(win);
  return { fire: () => target.dispatchEvent(new Event("vite:preloadError")), reload };
}

describe("reloadOnStaleBuild", () => {
  afterEach(() => {
    window.sessionStorage.clear();
    vi.useRealTimers();
  });

  it("reloads once for a missing chunk, and not again straight after", () => {
    vi.useFakeTimers();
    const { fire, reload } = fakeWindow();
    fire();
    expect(reload).toHaveBeenCalledTimes(1);
    fire();
    expect(reload).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(11_000);
    fire();
    expect(reload).toHaveBeenCalledTimes(2);
  });
});
