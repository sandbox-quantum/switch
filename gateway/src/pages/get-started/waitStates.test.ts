import { describe, expect, it } from "vitest";
import type { CloudMachine } from "../../data/management";
import { GIVE_UP_MS, READY_SECONDS, waitState } from "./waitStates";

const NOW = Date.parse("2026-12-01T12:00:00Z");
const ago = (ms: number) => new Date(NOW - ms).toISOString();

function box(patch: Partial<CloudMachine>): CloudMachine {
  return {
    machine_id: "m1",
    state: "provisioning",
    desired_state: "running",
    stop_reason: null,
    stopped_by_admin: false,
    sleeping: false,
    revision: 1,
    instance_type: null,
    error: null,
    error_code: null,
    retain_until: null,
    heartbeat_at: null,
    disk: null,
    memory: null,
    agents: [],
    controller_id: null,
    backend: "box",
    start: { kind: "first", since: ago(0), waiting_for_room: false },
    ...patch,
  };
}

const start = (sinceMs: number, fromPool?: boolean) => ({
  kind: "first" as const,
  since: ago(sinceMs),
  waiting_for_room: false,
  ...(fromPool === undefined ? {} : { from_pool: fromPool }),
});

const BANNED = /pool|claim|retained|controller|provisioning|error code/i;

describe("waitState (designer's launch wait states v2, 10a)", () => {
  it("table A: a waiting box handed out is quick, then 'almost there', then 'nearly there'", () => {
    expect(waitState(box({ start: start(1_000, true) }), NOW, NOW)?.line).toBe(
      "Getting your cloud box ready…",
    );
    expect(waitState(box({ start: start(10_000, true) }), NOW, NOW)?.line).toBe(
      `Almost there. This usually takes under ${READY_SECONDS} seconds.`,
    );
    expect(waitState(box({ start: start(40_000, true) }), NOW, NOW)?.line).toBe(
      "Taking a little longer than usual. Nearly there.",
    );
  });

  it("table A: a box being built says calmly that many people are joining", () => {
    expect(waitState(box({ start: start(1_000, false) }), NOW, NOW)?.line).toMatch(
      /^Lots of people are joining right now/,
    );
  });

  it("table B: with no from_pool, time alone decides", () => {
    expect(waitState(box({ start: start(10_000) }), NOW, NOW)?.line).toBe(
      "Getting your cloud box ready…",
    );
    expect(waitState(box({ start: start(60_000) }), NOW, NOW)?.line).toMatch(
      /taking a little longer than usual/,
    );
  });

  it("over two minutes: still setting up, then after ten minutes it's a failure with Try again", () => {
    const long = waitState(box({ start: start(3 * 60_000, true) }), NOW, NOW);
    expect(long?.title).toBe("Still setting up");
    expect(long?.tryAgain).toBe(false);
    const failed = waitState(box({ start: start(GIVE_UP_MS + 1, true) }), NOW, NOW);
    expect(failed).toMatchObject({ title: "We couldn't finish setting up", tryAgain: true, failed: true });
  });

  it("a box in error fails with Try again and no error code", () => {
    const failed = waitState(box({ state: "error", error_code: "machine_connect_timeout" }), NOW, NOW);
    expect(failed?.failed).toBe(true);
    expect(failed?.line).not.toMatch(/machine_connect_timeout/);
  });

  it("10a: coming back to a box that was put away says it's getting ready, then offers Try again", () => {
    const back = waitState(
      box({ state: "retained", desired_state: "retained", start: null }),
      NOW,
      NOW - 5_000,
    );
    expect(back).toMatchObject({ title: "Getting your cloud box ready", tryAgain: false });
    const slow = waitState(box({ start: { ...start(3 * 60_000), kind: "wake" } }), NOW, NOW);
    expect(slow).toMatchObject({
      line: "Still getting ready. This is taking longer than usual.",
      tryAgain: true,
    });
  });

  it("is nothing for a ready box, a v1 machine or one an administrator holds", () => {
    expect(waitState(box({ state: "ready", start: null }), NOW, NOW)).toBeNull();
    expect(waitState(box({ backend: "vm" }), NOW, NOW)).toBeNull();
    expect(waitState(box({ stopped_by_admin: true }), NOW, NOW)).toBeNull();
    expect(waitState(null, NOW, NOW)).toBeNull();
  });

  it("never says pool, claim, retained, controller or provisioning", () => {
    const cases = [
      box({ start: start(1_000, true) }),
      box({ start: start(10_000, true) }),
      box({ start: start(40_000, true) }),
      box({ start: start(1_000, false) }),
      box({ start: start(60_000) }),
      box({ start: start(3 * 60_000) }),
      box({ start: start(GIVE_UP_MS + 1) }),
      box({ state: "error" }),
      box({ state: "retained", desired_state: "retained", start: null }),
    ];
    for (const machine of cases) {
      const shown = waitState(machine, NOW, NOW);
      expect(shown).not.toBeNull();
      expect(`${shown?.title} ${shown?.line}`).not.toMatch(BANNED);
    }
  });
});
