import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Controller } from "@switch-console/switch-client/contracts/management";
import { answerFetch, type Answer } from "../../test/answerFetch";
import { connectOpenAiKey, removeOpenAiKey } from "./codex-key";

/** A box with a real X25519 public key, so the key is really sealed to it. */
async function box(): Promise<Controller> {
  const pair = (await crypto.subtle.generateKey({ name: "X25519" }, true, [
    "deriveBits",
  ])) as CryptoKeyPair;
  const raw = new Uint8Array(await crypto.subtle.exportKey("raw", pair.publicKey));
  const key = btoa(String.fromCharCode(...raw));
  return { id: "c1", public_key: { alg: "X25519", key, key_id: "id" } } as unknown as Controller;
}

// Built here rather than written out, so it reads as no key to a secret scanner.
const KEY = ["sk", "proj", "KEYMARKER", "0001"].join("-");
const LOGINS = "/management/controllers/c1/provider-logins/codex";
const OPS = "/management/operations";
const fast = { pollMs: 0, limitMs: 50, sleep: async () => {} };

const asked: Answer = [200, { operation: { id: "check1" } }];
const given: Answer = [200, { login: { provider: "codex", revision: 2 }, operation: { id: "login1" } }];
const done = (id: string, error?: { code: string; message: string }): Answer => [
  200,
  [{ id, state: error ? "failed" : "succeeded", result: error ? { error } : { outcome: "ok" } }],
];

beforeEach(() => {
  vi.stubGlobal("isSecureContext", true);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

/** Every request body sent to Switch, as text. */
function sentBodies(calls: { body: unknown }[]): string {
  return calls.map((call) => JSON.stringify(call.body)).join("\n");
}

describe("connectOpenAiKey", () => {
  it("has the box check the sealed key first, then gives the same sealed copy once it passes", async () => {
    const calls = answerFetch({
      [`POST ${LOGINS}/check`]: asked,
      [`PUT ${LOGINS}`]: given,
      [`GET ${OPS}`]: [done("check1"), done("login1")],
    });
    expect(await connectOpenAiKey(await box(), KEY, { replacing: false, ...fast })).toBe("ok");
    const check = calls.find((call) => call.path === `${LOGINS}/check`)!;
    const put = calls.find((call) => call.method === "PUT")!;
    expect(calls.indexOf(check)).toBeLessThan(calls.indexOf(put));
    expect(put.body).toEqual(check.body);
    expect(Object.keys((check.body as { sealed: object }).sealed).sort()).toEqual([
      "alg",
      "ciphertext",
      "ephemeral_key",
      "key_id",
      "nonce",
    ]);
    // Switch only ever gets the sealed copy: the key, or any part of it, is in no request.
    expect(sentBodies(calls)).not.toContain("KEYMARKER");
    expect(sentBodies(calls)).not.toContain("sk-");
  });

  it("gives nothing, and replaces nothing, when OpenAI turns the key down", async () => {
    for (const replacing of [false, true]) {
      const calls = answerFetch({
        [`POST ${LOGINS}/check`]: asked,
        [`GET ${OPS}`]: done("check1", { code: "login_rejected", message: "No." }),
      });
      expect(await connectOpenAiKey(await box(), KEY, { replacing, ...fast })).toBe("rejected");
      expect(calls.some((call) => call.method === "PUT" || call.method === "DELETE")).toBe(false);
    }
  });

  it("gives nothing for a check the box couldn't run, or one refused as too many", async () => {
    const unchecked = answerFetch({
      [`POST ${LOGINS}/check`]: asked,
      [`GET ${OPS}`]: done("check1", { code: "login_not_checked", message: "No answer." }),
    });
    expect(await connectOpenAiKey(await box(), KEY, { replacing: false, ...fast })).toBe("unreachable");
    expect(unchecked.some((call) => call.method === "PUT")).toBe(false);

    const limited = answerFetch({
      [`POST ${LOGINS}/check`]: [429, { error: { code: "rate_limited", message: "Too many." } }],
    });
    expect(await connectOpenAiKey(await box(), KEY, { replacing: false, ...fast })).toBe("rate-limited");
    expect(limited.some((call) => call.method === "PUT")).toBe(false);

    const waiting = answerFetch({
      [`POST ${LOGINS}/check`]: asked,
      [`GET ${OPS}`]: [200, [{ id: "check1", state: "claimed" }]],
    });
    expect(await connectOpenAiKey(await box(), KEY, { replacing: false, ...fast })).toBe("unreachable");
    expect(waiting.some((call) => call.method === "PUT")).toBe(false);
  });

  it("gives a first key to a box too old to check first, but never replaces a key on one", async () => {
    const unsupported = done("check1", { code: "operation_unsupported", message: "Old." });
    const first = answerFetch({
      [`POST ${LOGINS}/check`]: asked,
      [`PUT ${LOGINS}`]: given,
      [`GET ${OPS}`]: [unsupported, done("login1")],
    });
    expect(await connectOpenAiKey(await box(), KEY, { replacing: false, ...fast })).toBe("ok");
    expect(first.some((call) => call.method === "PUT")).toBe(true);

    const replace = answerFetch({
      [`POST ${LOGINS}/check`]: asked,
      [`GET ${OPS}`]: unsupported,
    });
    expect(await connectOpenAiKey(await box(), KEY, { replacing: true, ...fast })).toBe("unreachable");
    expect(replace.some((call) => call.method === "PUT")).toBe(false);
  });

  it("takes a first key back off the box when it was given but doesn't work there", async () => {
    const calls = answerFetch({
      [`POST ${LOGINS}/check`]: asked,
      [`PUT ${LOGINS}`]: given,
      [`DELETE ${LOGINS}`]: [200, { ok: true }],
      [`GET ${OPS}`]: [done("check1"), done("login1", { code: "login_rejected", message: "No." })],
    });
    expect(await connectOpenAiKey(await box(), KEY, { replacing: false, ...fast })).toBe("rejected");
    expect(calls.at(-1)).toMatchObject({ method: "DELETE", path: LOGINS });
  });

  it("sends nothing without a secure page or a box key to seal to", async () => {
    const calls = answerFetch({});
    const keyless = { id: "c1", public_key: null } as unknown as Controller;
    expect(await connectOpenAiKey(keyless, KEY, { replacing: false, ...fast })).toBe("unreachable");
    vi.stubGlobal("isSecureContext", false);
    expect(await connectOpenAiKey(await box(), KEY, { replacing: false, ...fast })).toBe("unreachable");
    expect(calls).toEqual([]);
  });
});

describe("removeOpenAiKey", () => {
  it("withdraws Codex's login from the box", async () => {
    const calls = answerFetch({ [`DELETE ${LOGINS}`]: [200, { ok: true }] });
    await removeOpenAiKey({ id: "c1" } as Controller);
    expect(calls).toEqual([{ method: "DELETE", path: LOGINS, body: null }]);
  });
});
