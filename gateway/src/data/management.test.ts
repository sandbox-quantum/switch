import { afterEach, describe, expect, it, vi } from "vitest";
import {
  enrollCommand,
  providerAutoModeUnreviewed,
  providerHasAutoMode,
  providerLabel,
  providerNewAgentAutoApprove,
  shellQuote,
} from "./management";
import { ManagementApiError, managementError } from "./gatewayCall";
import { managementClient } from "./clients";
import { servedProvider } from "../test/servedProviders";


function respond(status: number, body: unknown) {
  const fetch = vi.fn(async () => new Response(JSON.stringify(body), { status }));
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

describe("managementError", () => {
  it("reads the code and message from the error envelope", async () => {
    const error = await managementError(
      new Response(
        JSON.stringify({
          error: {
            code: "provider_login_expired",
            message: "Codex is not logged in on laptop.",
            retryable: false,
          },
        }),
        { status: 409 },
      ),
    );
    expect(error).toBeInstanceOf(ManagementApiError);
    expect(error.status).toBe(409);
    expect(error.code).toBe("provider_login_expired");
    expect(error.message).toBe("Codex is not logged in on laptop.");
  });

  it("falls back to the status line for a body that is not the envelope", async () => {
    const error = await managementError(
      new Response(JSON.stringify({ detail: "Not Found" }), {
        status: 404,
        statusText: "Not Found",
      }),
    );
    expect(error.code).toBe("http_error");
    expect(error.message).toBe("404 Not Found");
  });
});

describe("createManagedAgent", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("posts the definition and surfaces a placement refusal", async () => {
    const fetch = respond(409, {
      error: {
        code: "controller_offline",
        message: "The machine laptop has not reported recently.",
        retryable: true,
      },
    });
    await expect(
      managementClient.createManagedAgent({
        name: "pm-agent",
        description: "Writes PRDs",
        display_name: null,
        icon_url: null,
        controller_id: "c1",
        desired_state: "running",
        definition: {
          provider: "claude",
          model: null,
          instructions: "",
          auto_mode: true,
          auto_approve: false,
          directory: null,
          isolation: "shared",
          advanced_config: {},
        },
      }),
    ).rejects.toMatchObject({ code: "controller_offline" });
    const [url, init] = fetch.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("/gateway/management/agents");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toMatchObject({
      name: "pm-agent",
      controller_id: "c1",
      definition: { provider: "claude", auto_mode: true, auto_approve: false },
    });
  });
});

describe("managementClient.startBrowserSignIn", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("sends Kiro's account choice as the body, and no body otherwise", async () => {
    const fetch = respond(200, { operation: { id: "op-1" } });
    expect((await managementClient.startBrowserSignIn("c-1", "claude")).id).toBe("op-1");
    expect((fetch.mock.calls[0] as unknown as [string, RequestInit])[1].body).toBeUndefined();
    await managementClient.startBrowserSignIn("c-1", "kiro", { kiro: { via: "google" } });
    const [url, init] = fetch.mock.calls[1] as unknown as [string, RequestInit];
    expect(url).toContain("/controllers/c-1/provider-logins/kiro/browser");
    expect(init.method).toBe("POST");
    expect(JSON.parse(String(init.body))).toEqual({ kiro: { via: "google" } });
  });
});

describe("enrollCommand", () => {
  it("names the server and the code", () => {
    expect(
      enrollCommand("https://switch.example.com", "swce_example", { name: "", description: " " }),
    ).toBe("switch-agent-controller enroll --server https://switch.example.com --code swce_example");
  });

  it("adds the name and description, quoted for the shell", () => {
    expect(
      enrollCommand("https://switch.example.com", "swce_example", {
        name: " build-box ",
        description: "Bob's box: $HOME `x` \"y\"",
      }),
    ).toBe(
      "switch-agent-controller enroll --server https://switch.example.com --code swce_example" +
        " --name build-box --description 'Bob'\\''s box: $HOME `x` \"y\"'",
    );
  });
});

describe("shellQuote", () => {
  it("leaves plain words alone and single-quotes the rest", () => {
    expect(shellQuote("swce_a-b.c")).toBe("swce_a-b.c");
    expect(shellQuote("two words")).toBe("'two words'");
    expect(shellQuote("it's")).toBe("'it'\\''s'");
    expect(shellQuote("test'; id; echo '")).toBe("'test'\\''; id; echo '\\'''");
    expect(shellQuote("")).toBe("''");
  });
});

describe("managementClient.providers", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("reads the provider list the server serves", async () => {
    const providers = [servedProvider("codex", "Codex")];
    const fetch = respond(200, { providers });
    await expect(managementClient.providers()).resolves.toEqual(providers);
    expect(fetch).toHaveBeenCalledWith("/gateway/management/providers", expect.anything());
  });
});

describe("providerLabel", () => {
  it("is the listed label, else the id", () => {
    const providers = [servedProvider("codex", "Codex")];
    expect(providerLabel(providers, "codex")).toBe("Codex");
    expect(providerLabel(providers, "newcli")).toBe("newcli");
  });
});

describe("each provider's auto mode, as the server serves it", () => {
  const ids = [
    "copilot",
    "goose",
    "qwen",
    "mistral-vibe",
    "junie",
    "droid",
    "pi",
    "kiro",
    "cline",
    "deepseek-harness",
    "hermes",
  ];
  const served = ids.map((id) => servedProvider(id, id));
  const where = (has: (provider: (typeof served)[number]) => boolean) =>
    served.filter(has).map((provider) => provider.id);

  it("offers auto mode only where the provider has a review of its own", () => {
    expect(where(providerHasAutoMode)).toEqual(["copilot", "goose", "qwen", "mistral-vibe", "junie", "droid"]);
  });

  it("starts a new agent asking where auto mode can run a risky command unasked", () => {
    expect(where(providerAutoModeUnreviewed)).toEqual(["copilot", "droid"]);
  });

  it("never starts a new agent of these with bypass on", () => {
    expect(where((provider) => providerNewAgentAutoApprove(provider))).toEqual([]);
    expect(providerNewAgentAutoApprove(servedProvider("cursor", "Cursor CLI"))).toBe(true);
  });

  it("starts a new Pi agent on a Switch Cloud machine with bypass on, and nowhere else", () => {
    expect(where((provider) => providerNewAgentAutoApprove(provider, true))).toEqual(["pi"]);
    expect(providerNewAgentAutoApprove(servedProvider("pi", "Pi"))).toBe(false);
    expect(providerNewAgentAutoApprove(servedProvider("pi", "Pi"), true)).toBe(true);
    expect(providerNewAgentAutoApprove(servedProvider("cursor", "Cursor CLI"), true)).toBe(true);
    // A server older than the field: off.
    const { new_agent_auto_approve_on_cloud: _, ...older } = servedProvider("pi", "Pi");
    expect(providerNewAgentAutoApprove(older, true)).toBe(false);
  });
});
