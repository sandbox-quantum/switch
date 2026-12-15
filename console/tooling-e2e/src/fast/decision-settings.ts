import { expect } from "vitest";
import { SwitchHttpError } from "../clients/switch-client.ts";
import type { FastScenario } from "./scenario.ts";

/**
 * A workspace's decision routing settings and a room's auto-route switch,
 * through the gateway as the workspace's admin:
 *
 * 1. the settings read back as the server's decision service until the
 *    workspace chooses, with whether auto-route can act and why not;
 * 2. Test runs without saving anything, and fails when the server has no
 *    decision service to ask;
 * 3. a backend the workspace may not choose is refused;
 * 4. where auto-route cannot act, a room can't turn it on and says why;
 * 5. resetting goes back to the server default.
 *
 * It changes the workspace's setting while it runs, so it stays off shared
 * environments.
 *
 * @property decision.unavailable-fails-visibly
 */
export const decisionSettings: FastScenario = {
  header: {
    id: "decision-settings",
    covers: [
      "GET /gateway/decision-settings",
      "PUT /gateway/decision-settings",
      "DELETE /gateway/decision-settings",
      "POST /gateway/decision-settings/test",
      "PUT /gateway/rooms/{room_id}/auto-route",
    ],
    lane: "fast",
    environments: ["ephemeral", "local"],
    owner: "platform",
    requires: [],
  },
  async run({ fixtures, switchClient, log }) {
    const before = await switchClient.decisionSettings();
    if (before.backend !== "server_default") {
      throw new Error(
        "The workspace already has its own decision endpoint; this scenario " +
          "would overwrite it. Run it against a server whose workspace uses " +
          "the server default.",
      );
    }
    expect(before.endpoint).toBeNull();
    expect(before.has_key).toBe(false);
    expect(typeof before.endpoint_allowed).toBe("boolean");
    expect(typeof before.available).toBe("boolean");
    if (before.available) {
      expect(before.reason).toBeNull();
    } else {
      expect(typeof before.reason).toBe("string");
    }
    log(
      `decision settings start on the server default: ${JSON.stringify(before.server_default)}, ` +
        `available: ${String(before.available)}`,
    );

    try {
      // ── Test with nothing saved ───────────────────────────────────────────
      const tested = await switchClient.testDecisionSettings({
        backend: "default",
      });
      expect(typeof tested.ok).toBe("boolean");
      if (!before.available) {
        expect(tested.ok).toBe(false);
        expect(typeof (tested.error as { code: string }).code).toBe("string");
      }
      expect((await switchClient.decisionSettings()).backend).toBe(
        "server_default",
      );

      // ── A backend the workspace may not choose ────────────────────────────
      const unoffered = await switchClient
        .saveDecisionSettings({ backend: "none" })
        .then(
          () => null,
          (error: unknown) => error,
        );
      expect(unoffered).toBeInstanceOf(SwitchHttpError);
      expect((unoffered as SwitchHttpError).status).toBe(422);

      // ── Saving the server default with a threshold of its own ─────────────
      const saved = await switchClient.saveDecisionSettings({
        backend: "server_default",
        threshold: 0.5,
      });
      expect(saved.backend).toBe("server_default");
      expect(saved.threshold).toBe(0.5);

      // ── A room's switch ───────────────────────────────────────────────────
      const agent = await fixtures.agent("dragent");
      const room = await fixtures.internalRoom("drroom", [agent]);
      const off = await switchClient.setRoomAutoRoute(room.id, { on: false });
      expect(off.on).toBe(false);
      expect(off.available).toBe(before.available);
      if (!before.available) {
        const refused = await switchClient
          .setRoomAutoRoute(room.id, { on: true })
          .then(
            () => null,
            (error: unknown) => error,
          );
        expect(refused).toBeInstanceOf(SwitchHttpError);
        expect((refused as SwitchHttpError).status).toBe(409);
        log("auto-route can't be turned on where there is no decision service");
      }
    } finally {
      // ── back to the server default ────────────────────────────────────────
      await switchClient.resetDecisionSettings();
    }
    const after = await switchClient.decisionSettings();
    expect(after.backend).toBe("server_default");
    expect(after.endpoint).toBeNull();
  },
};
