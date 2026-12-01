import type { CloudMachine } from "../../data/management";

/**
 * What a new person sees while their cloud box gets ready, between signing up
 * and "Meet switch-buddy" (designer's launch wait states v2, table A, with
 * table B when the server doesn't say `from_pool`), and when they come back to
 * a box that was put away (10a). Every state has words; none says "pool",
 * "claim", "retained" or an error code.
 */
export type WaitState = {
  title: string;
  line: string;
  /** Offer Try again: the box failed, or is taking far longer than it should. */
  tryAgain: boolean;
  failed: boolean;
};

/** About how long a waiting box takes to be ready, for "under {N} seconds". */
export const READY_SECONDS = 20;
const QUICK_MS = 5_000;
const SLOWER_MS = 30_000;
const LONG_MS = 2 * 60_000;
/** Past this with no box, setting up has failed. */
export const GIVE_UP_MS = 10 * 60_000;

const SETTING_UP = "Setting up your Switch Cloud";
const FAILED: WaitState = {
  title: "We couldn't finish setting up",
  line: "Sorry, something went wrong on our side. Your account is safe. Please try again.",
  tryAgain: true,
  failed: true,
};

function isBox(machine: CloudMachine): boolean {
  return machine.backend === "box";
}

function comingBack(machine: CloudMachine): boolean {
  return machine.desired_state === "retained" || machine.start?.kind === "wake";
}

/**
 * The state to show, or null when there's nothing to wait for (the box is
 * ready, or isn't a box, or an administrator holds it: the page says so
 * itself). `openedAt` stands in for `start.since` when the server gives none.
 */
export function waitState(machine: CloudMachine | null, now: number, openedAt: number): WaitState | null {
  if (!machine || !isBox(machine) || machine.stopped_by_admin) return null;
  if (machine.state === "error") return FAILED;
  if (machine.state === "ready" && machine.desired_state === "running") return null;
  if (machine.desired_state === "stopped" || machine.desired_state === "deleted") return null;
  const since = machine.start?.since ? Date.parse(machine.start.since) : NaN;
  const elapsed = now - (Number.isNaN(since) ? openedAt : since);
  if (comingBack(machine)) {
    return elapsed >= LONG_MS
      ? {
          title: "Getting your cloud box ready",
          line: "Still getting ready. This is taking longer than usual.",
          tryAgain: true,
          failed: false,
        }
      : {
          title: "Getting your cloud box ready",
          line: `This takes about ${READY_SECONDS} seconds. You can carry on where you left off.`,
          tryAgain: false,
          failed: false,
        };
  }
  if (elapsed >= GIVE_UP_MS) return FAILED;
  if (elapsed >= LONG_MS)
    return {
      title: "Still setting up",
      line: "Thanks for waiting. Your cloud box should be ready in a few minutes. You can leave this page open.",
      tryAgain: false,
      failed: false,
    };
  const fromPool = machine.start?.from_pool;
  if (fromPool === undefined) {
    // Table B: time only.
    return {
      title: SETTING_UP,
      line:
        elapsed < SLOWER_MS
          ? "Getting your cloud box ready…"
          : "This is taking a little longer than usual. You can leave this page open.",
      tryAgain: false,
      failed: false,
    };
  }
  if (!fromPool)
    return {
      title: SETTING_UP,
      line: "Lots of people are joining right now, so this may take a couple of minutes. You can leave this page open.",
      tryAgain: false,
      failed: false,
    };
  return {
    title: SETTING_UP,
    line:
      elapsed < QUICK_MS
        ? "Getting your cloud box ready…"
        : elapsed < SLOWER_MS
          ? `Almost there. This usually takes under ${READY_SECONDS} seconds.`
          : "Taking a little longer than usual. Nearly there.",
    tryAgain: false,
    failed: false,
  };
}
