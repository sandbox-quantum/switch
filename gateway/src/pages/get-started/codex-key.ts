import type { OpenAiKeyOutcome } from "@switch-console/chat-ui/model/openai-key";
import { type SealedLogin, sealProviderLogin } from "@switch-console/chat-ui/model/seal-login";
import { operationOutcome } from "../../data/management";
import type { Controller } from "@switch-console/switch-client/contracts/management";
import { ManagementApiError, managementError } from "../../data/gatewayCall";
import { gatewayFetch } from "../../data/gatewayFetch";

/**
 * Codex on Switch Cloud runs on an OpenAI API key, never Codex's own sign-in.
 * Connecting one:
 *
 * 1. The key is sealed here, in the browser, to the cloud box's own key.
 *    Switch only ever holds and passes on that sealed copy.
 * 2. The box is asked to check it (`provider.check_login`): it opens it, asks
 *    OpenAI whether it accepts it, and answers with a verdict alone. Nothing
 *    is saved as its login yet, so a key OpenAI turns down never replaces one
 *    that works.
 * 3. Only then is the same sealed copy given to the box as Codex's login, and
 *    the box takes it up (checking it once more as it does).
 *
 * A box too old to check a login on its own is given a first key directly and
 * checks it as it takes it up; a key it already has is not replaced there.
 */

const LOGINS = "/gateway/management/controllers";

/** How often, and for how long, connecting waits on the box. */
export const KEY_POLL_MS = 1500;
export const KEY_LIMIT_MS = 120_000;

/** The box's reasons that say OpenAI turned the key down, rather than that it went unchecked. */
const REFUSED = new Set(["login_rejected", "provider_login_expired"]);

type Connected = Exclude<OpenAiKeyOutcome, "looks-wrong">;

type Wait = { pollMs?: number; limitMs?: number; sleep?: (ms: number) => Promise<void> };

async function send<T>(path: string, init: RequestInit): Promise<T> {
  const res = await gatewayFetch(path, {
    ...init,
    credentials: "include",
    headers: init.body ? { "Content-Type": "application/json" } : undefined,
  });
  if (!res.ok) throw await managementError(res);
  return (await res.json()) as T;
}

function loginPath(controller: Controller, suffix = ""): string {
  return `${LOGINS}/${encodeURIComponent(controller.id)}/provider-logins/codex${suffix}`;
}

/** How the box's operation ended: its verdict, or `unsupported` from a box too old to run it. */
async function waitFor(
  controller: Controller,
  operationId: string,
  wait: Wait,
): Promise<Connected | "unsupported"> {
  const sleep = wait.sleep ?? ((ms: number) => new Promise((done) => setTimeout(done, ms)));
  const until = Date.now() + (wait.limitMs ?? KEY_LIMIT_MS);
  for (;;) {
    const outcome = await operationOutcome(controller.id, operationId, {
      expired: "",
      failed: "",
    }).catch(() => null);
    if (outcome?.state === "succeeded") return "ok";
    if (outcome?.state === "failed") {
      if (outcome.code === "operation_unsupported") return "unsupported";
      return outcome.code && REFUSED.has(outcome.code) ? "rejected" : "unreachable";
    }
    if (Date.now() >= until) return "unreachable";
    await sleep(wait.pollMs ?? KEY_POLL_MS);
  }
}

/**
 * Connects Codex on the cloud box with `key` (already tidied and shaped like
 * an OpenAI key), or replaces the key it has (`replacing`). Never rejects,
 * and no answer carries anything of the key.
 */
export async function connectOpenAiKey(
  controller: Controller,
  key: string,
  options: { replacing: boolean } & Wait,
): Promise<Connected> {
  const publicKey = controller.public_key?.key;
  if (!publicKey || !window.isSecureContext) return "unreachable";
  let sealed: SealedLogin;
  try {
    sealed = await sealProviderLogin({
      publicKey,
      controllerId: controller.id,
      provider: "codex",
      login: { kind: "api-key", credential: key },
    });
  } catch {
    return "unreachable";
  }
  try {
    const asked = await send<{ operation: { id: string } }>(loginPath(controller, "/check"), {
      method: "POST",
      body: JSON.stringify({ sealed }),
    });
    const checked = await waitFor(controller, asked.operation.id, options);
    if (checked === "unsupported") {
      // A box too old to check first: a first key is checked as it is given,
      // but a working key is never swapped for one nobody has checked.
      if (options.replacing) return "unreachable";
    } else if (checked !== "ok") return checked;
    const given = await send<{ operation: { id: string } }>(loginPath(controller), {
      method: "PUT",
      body: JSON.stringify({ sealed }),
    });
    const taken = await waitFor(controller, given.operation.id, options);
    if (taken === "ok") return "ok";
    // Given but not working: a first key is taken back, so nothing half-connected is left.
    if (!options.replacing) await removeOpenAiKey(controller).catch(() => {});
    return taken === "unsupported" ? "unreachable" : taken;
  } catch (error) {
    // The box has checked too many keys lately: nothing was checked or saved.
    if (error instanceof ManagementApiError && error.code === "rate_limited") return "rate-limited";
    // Refused (the box not ready) or Switch unreachable.
    return "unreachable";
  }
}

/** Takes Codex's key off the cloud box; the box then checks Codex again and stops using it. */
export async function removeOpenAiKey(controller: Controller): Promise<void> {
  await send<{ ok: boolean }>(loginPath(controller), { method: "DELETE" });
}
