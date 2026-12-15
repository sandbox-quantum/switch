import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  BROWSER_ID_DAYS,
  FLUSH_MS,
  VISIT_IDLE_MS,
  MAX_BATCH,
  MAX_WAITING,
  browserId,
  flush,
  learnTelemetryEnabled,
  queuedForTests,
  report,
  resetReportingForTests,
  startReporting,
} from "./report";

type Sent = { url: string; init: RequestInit | undefined };

/** Stubs `fetch`: `/auth/config` answers with `enabled`, the events endpoint
 * with `status`, and every call is kept. */
function server(enabled: boolean | "fails", status = 204): Sent[] {
  const sent: Sent[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      sent.push({ url, init });
      if (url.endsWith("/auth/config")) {
        if (enabled === "fails") throw new TypeError("Failed to fetch");
        return new Response(JSON.stringify({ telemetry_enabled: enabled }), { status: 200 });
      }
      return new Response(status === 204 ? null : JSON.stringify({ detail: ["bad event"] }), { status });
    }),
  );
  return sent;
}

const posts = (sent: Sent[]) => sent.filter((call) => call.url.endsWith("/telemetry/events"));
const eventsIn = (call: Sent) => (JSON.parse(String(call.init?.body)) as { events: unknown[] }).events;

const view = (page = "/overview") => report("page_viewed", { page });

beforeEach(() => {
  resetReportingForTests();
  vi.useFakeTimers();
});

afterEach(() => {
  resetReportingForTests();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("before it is started", () => {
  it("queues what a page reports and sends nothing", async () => {
    const sent = server(true);
    view();
    await vi.advanceTimersByTimeAsync(FLUSH_MS * 3);
    expect(sent).toEqual([]);
    expect(queuedForTests()).toEqual([{ name: "page_viewed", properties: { page: "/overview" } }]);
  });

  it("holds no more than it may", () => {
    for (let index = 0; index < MAX_WAITING + 10; index += 1) view();
    expect(queuedForTests()).toHaveLength(MAX_WAITING);
  });
});

describe("once started", () => {
  it("asks whether the server wants usage, and sends a batch together", async () => {
    const sent = server(true);
    startReporting();
    view("/overview");
    report("onboarding_action", { action: "sign_in", outcome: "success", failure_reason: "none" });
    await vi.advanceTimersByTimeAsync(FLUSH_MS);

    expect(sent[0]!.url).toBe("/gateway/auth/config");
    expect(posts(sent)).toHaveLength(1);
    expect(eventsIn(posts(sent)[0]!)).toEqual([
      { name: "page_viewed", properties: { page: "/overview" } },
      { name: "onboarding_action", properties: { action: "sign_in", outcome: "success", failure_reason: "none" } },
    ]);
    expect(new Headers(posts(sent)[0]!.init?.headers).get("X-Switch-Client")).toBe("web");
  });

  it("does not ask when a page has already said", async () => {
    const sent = server(true);
    learnTelemetryEnabled(true);
    startReporting();
    view();
    await vi.advanceTimersByTimeAsync(FLUSH_MS);
    expect(sent.map((call) => call.url)).toEqual(["/gateway/telemetry/events"]);
  });

  it("sends no more than the server takes in one post", async () => {
    const sent = server(true);
    learnTelemetryEnabled(true);
    startReporting();
    for (let index = 0; index < MAX_BATCH + 3; index += 1) view();
    await vi.advanceTimersByTimeAsync(FLUSH_MS);
    expect(posts(sent).map((call) => eventsIn(call).length)).toEqual([MAX_BATCH, 3]);
  });

  it("sends nothing, and keeps nothing, for a server that reports no usage", async () => {
    const sent = server(false);
    startReporting();
    view();
    await vi.advanceTimersByTimeAsync(FLUSH_MS);
    view();
    await vi.advanceTimersByTimeAsync(FLUSH_MS);
    expect(posts(sent)).toEqual([]);
    expect(queuedForTests()).toEqual([]);
  });

  it("keeps what it holds while it cannot tell, and warns once", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const sent = server("fails");
    startReporting();
    view();
    await vi.advanceTimersByTimeAsync(FLUSH_MS * 3);
    expect(posts(sent)).toEqual([]);
    expect(queuedForTests()).toHaveLength(1);
    expect(warn).toHaveBeenCalledTimes(1);
  });

  it("warns, rather than staying quiet, when the server refuses events", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    server(true, 400);
    learnTelemetryEnabled(true);
    startReporting();
    view();
    await flush();
    expect(warn).toHaveBeenCalledWith(
      "Switch refused usage events the dashboard should not have sent",
      ["bad event"],
    );
  });

  it("keeps a batch the server did not take, and tries it again later", async () => {
    vi.spyOn(console, "warn").mockImplementation(() => {});
    const statuses = [503, 204];
    const sent: Sent[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        sent.push({ url: String(input), init });
        return new Response(null, { status: statuses.shift() ?? 204 });
      }),
    );
    learnTelemetryEnabled(true);
    startReporting();
    view("/overview");
    await flush();
    expect(queuedForTests()).toHaveLength(1);
    view("/chats");
    await vi.advanceTimersByTimeAsync(FLUSH_MS * 2);
    expect(posts(sent).map(eventsIn)).toEqual([
      [{ name: "page_viewed", properties: { page: "/overview" } }],
      [
        { name: "page_viewed", properties: { page: "/overview" } },
        { name: "page_viewed", properties: { page: "/chats" } },
      ],
    ]);
    expect(queuedForTests()).toEqual([]);
  });

  it("drops what the server refused rather than sending it again", async () => {
    vi.spyOn(console, "warn").mockImplementation(() => {});
    const sent = server(true, 400);
    learnTelemetryEnabled(true);
    startReporting();
    view();
    await flush();
    await vi.advanceTimersByTimeAsync(FLUSH_MS * 4);
    expect(posts(sent)).toHaveLength(1);
    expect(queuedForTests()).toEqual([]);
  });

  it("never throws when sending fails", async () => {
    vi.spyOn(console, "warn").mockImplementation(() => {});
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        throw new TypeError("Failed to fetch");
      }),
    );
    learnTelemetryEnabled(true);
    startReporting();
    view();
    await expect(flush()).resolves.toBeUndefined();
  });
});

describe("visits", () => {
  it("names the visit a post's events belong to, and starts a new one after a long pause", async () => {
    const sent = server(true);
    learnTelemetryEnabled(true);
    startReporting();
    const began = Date.now();
    view("/overview");
    await vi.advanceTimersByTimeAsync(FLUSH_MS);
    view("/chats");
    await vi.advanceTimersByTimeAsync(FLUSH_MS);
    await vi.advanceTimersByTimeAsync(VISIT_IDLE_MS);
    const later = Date.now();
    view("/agents");
    await vi.advanceTimersByTimeAsync(FLUSH_MS);

    const visits = posts(sent).map(
      (call) => (JSON.parse(String(call.init?.body)) as { session_id: number }).session_id,
    );
    expect(visits).toEqual([began, began, later]);
  });

  it("never puts two visits' events in one post", async () => {
    const sent = server(true);
    view("/overview");
    vi.advanceTimersByTime(VISIT_IDLE_MS);
    view("/chats");
    learnTelemetryEnabled(true);
    startReporting();
    await vi.advanceTimersByTimeAsync(FLUSH_MS);
    expect(posts(sent).map(eventsIn)).toEqual([
      [{ name: "page_viewed", properties: { page: "/overview" } }],
      [{ name: "page_viewed", properties: { page: "/chats" } }],
    ]);
  });
});

describe("as the page goes away", () => {
  it("sends what is waiting in requests the browser finishes after the page", () => {
    const sent = server(true);
    learnTelemetryEnabled(true);
    startReporting();
    view();
    window.dispatchEvent(new Event("pagehide"));
    expect(posts(sent)).toHaveLength(1);
    expect(posts(sent)[0]!.init?.keepalive).toBe(true);
    expect(new Headers(posts(sent)[0]!.init?.headers).get("X-Switch-Client")).toBe("web");
    expect(queuedForTests()).toEqual([]);
  });

  it("sends what is waiting even before the server has said, as there may be no later", () => {
    const sent = server(true);
    startReporting();
    view();
    window.dispatchEvent(new Event("pagehide"));
    expect(posts(sent)).toHaveLength(1);
  });

  it("sends nothing to a server that reports no usage", async () => {
    const sent = server(false);
    startReporting();
    await vi.advanceTimersByTimeAsync(0);
    view();
    window.dispatchEvent(new Event("pagehide"));
    expect(posts(sent)).toEqual([]);
  });
});

describe("the browser's id", () => {
  it("is sent with every post, the same until it is replaced after 30 days", async () => {
    const sent = server(true);
    learnTelemetryEnabled(true);
    startReporting();
    view("/overview");
    await vi.advanceTimersByTimeAsync(FLUSH_MS);
    view("/chats");
    await vi.advanceTimersByTimeAsync(FLUSH_MS);
    vi.advanceTimersByTime(BROWSER_ID_DAYS * 86_400_000);
    view("/agents");
    await vi.advanceTimersByTimeAsync(FLUSH_MS);

    const ids = posts(sent).map(
      (call) => (JSON.parse(String(call.init?.body)) as { browser_id: string }).browser_id,
    );
    expect(ids[0]).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
    expect(ids[1]).toBe(ids[0]);
    expect(ids[2]).not.toBe(ids[0]);
  });

  it("is left out where the browser will not store one", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new DOMException("denied", "SecurityError");
    });
    expect(browserId()).toBeNull();
  });
});
