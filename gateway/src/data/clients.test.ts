import { afterEach, describe, expect, it, vi } from "vitest";
import { oidcLoginUrl } from "./signIn";
import { ownedRefusal } from "@switch-console/switch-client/contracts/workspace";
import { accountClient, workspaceClient } from "./clients";
import { messagingClient } from "./clients";
import { agentDirectory } from "./clients";
import { roomsClient } from "./clients";
import { ApiError, errorText } from "./gatewayCall";
import { LONG_REQUEST_TIMEOUT_MS, REQUEST_TIMEOUT_MS } from "./gatewayFetch";


describe("oidcLoginUrl", () => {
  it("leaves the choice to the provider without a login option", () => {
    expect(oidcLoginUrl(null, null)).toBe("/gateway/auth/oidc/login");
  });

  it("names the login option a button stands for", () => {
    expect(oidcLoginUrl("google workspace", null)).toBe(
      "/gateway/auth/oidc/login?provider=google+workspace",
    );
  });

  it("says where on the dashboard to land", () => {
    expect(oidcLoginUrl(null, "/rooms?tab=archived")).toBe(
      "/gateway/auth/oidc/login?next=%2Frooms%3Ftab%3Darchived",
    );
  });
});

describe("errorText", () => {
  it("returns a string detail as is", () => {
    expect(errorText("Cannot demote the last admin", "x")).toBe("Cannot demote the last admin");
  });

  it("joins validation messages", () => {
    expect(
      errorText([{ msg: "field required" }, { msg: "too long" }], "fallback"),
    ).toBe("field required; too long");
  });

  it("reads message, then error, from an object detail", () => {
    expect(errorText({ message: "Workspace limit reached", error: "cap" }, "x")).toBe(
      "Workspace limit reached",
    );
    expect(errorText({ error: "cap" }, "x")).toBe("cap");
  });

  it("falls back rather than printing an object", () => {
    expect(errorText({ code: 7 }, "fallback")).toBe("fallback");
    expect(errorText(null, "fallback")).toBe("fallback");
    expect(errorText([], "fallback")).toBe("fallback");
  });
});

function respond(status: number, body: unknown) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(JSON.stringify(body), { status })),
  );
}

describe("fetchSession", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("is null when signed out", async () => {
    respond(401, { detail: "Not authenticated" });
    await expect(accountClient.session()).resolves.toBeNull();
  });

  it("throws, keeping the status, on any other failure", async () => {
    respond(500, { detail: "boom" });
    const err = await accountClient.session().catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).status).toBe(500);
    expect((err as ApiError).message).toBe("boom");
  });
});

describe("changePassword", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("words a rejected password, not [object Object]", async () => {
    respond(422, {
      detail: [
        {
          type: "string_too_short",
          loc: ["body", "new_password"],
          msg: "String should have at least 8 characters",
        },
      ],
    });
    const err = await accountClient.changePassword("correct horse", "hello").catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).message).toBe("String should have at least 8 characters");
  });
});

describe("fetchTeamPlacements", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("returns the organisation's teams", async () => {
    respond(200, {
      teams: [{ team_id: "t1", name: "Engineering", has_switch: true, is_default: true }],
      default_team_id: "t1",
      in_catalog: true,
      catalog_problem: null,
    });
    const result = await messagingClient.teamPlacements("b1");
    expect(result.teams).toHaveLength(1);
    expect(result.default_team_id).toBe("t1");
  });

  it("throws the server's own words on a connection that is not running", async () => {
    respond(409, { detail: "The Teams messaging app is not running; try again in a moment." });
    const err = await messagingClient.teamPlacements("b1").catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).status).toBe(409);
    expect((err as ApiError).message).toBe(
      "The Teams messaging app is not running; try again in a moment.",
    );
  });
});

describe("addBridgeToTeam / removeBridgeFromTeam", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("posts to the team's id and resolves on 204", async () => {
    const fetchMock = vi.fn(async () => new Response(null, { status: 204 }));
    vi.stubGlobal("fetch", fetchMock);

    await messagingClient.addBridgeToTeam("b1", "t2");

    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toContain("/collaborations/b1/teams/t2");
    expect(init.method).toBe("POST");
  });

  it("throws the catalogue problem when the app cannot be added yet", async () => {
    respond(409, {
      detail: "Switch is not in your organisation's Teams app list yet.",
    });
    const err = await messagingClient.addBridgeToTeam("b1", "t2").catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).message).toBe(
      "Switch is not in your organisation's Teams app list yet.",
    );
  });

  it("deletes to remove Switch from a team", async () => {
    const fetchMock = vi.fn(async () => new Response(null, { status: 204 }));
    vi.stubGlobal("fetch", fetchMock);

    await messagingClient.removeBridgeFromTeam("b1", "t1");

    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toContain("/collaborations/b1/teams/t1");
    expect(init.method).toBe("DELETE");
  });
});

describe("setDefaultTeamsTeam", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("PATCHes the connection's config and turns channel creation on", async () => {
    const bridge = {
      bridge_id: "b1",
      bridge_type: "teams",
      display_name: "Acme Corp",
      status: "active",
      agent_greetings_enabled: true,
      channel_creation_supported: true,
      channel_creation_enabled: true,
      room_count: 2,
      created_at: "2026-01-01",
      attention: null,
      team_placement_supported: true,
    };
    const fetchMock = vi.fn(
      async () => new Response(JSON.stringify(bridge), { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);

    const result = await messagingClient.setDefaultTeamsTeam("b1", "t3");

    expect(result).toEqual(bridge);
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toContain("/collaborations/b1");
    expect(init.method).toBe("PATCH");
    expect(JSON.parse(String(init.body))).toEqual({
      connection_config: { team_id: "t3" },
      channel_creation_enabled: true,
    });
  });

  it("throws the server's reason when the team cannot be made the default", async () => {
    respond(422, {
      detail: "Switch is not in that team. Add it to the team first, then make it the default.",
    });
    const err = await messagingClient.setDefaultTeamsTeam("b1", "t3").catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).status).toBe(422);
    expect((err as ApiError).message).toBe(
      "Switch is not in that team. Add it to the team first, then make it the default.",
    );
  });
});

describe("setZulipAgentBotsOwner", () => {
  afterEach(() => vi.unstubAllGlobals());

  const zulip = { bridge_id: "b1", bridge_type: "zulip", display_name: "Example Zulip" };

  function patching() {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify(zulip), { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    return () => {
      const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
      return { url, method: init.method, body: JSON.parse(String(init.body)) as unknown };
    };
  }

  it("PATCHes the owner's email and key together into the connection's config", async () => {
    const sent = patching();

    await expect(
      messagingClient.setZulipAgentBotsOwner("b1", { email: "grace@zulip.example.com", apiKey: "not-a-real-owner-key" }),
    ).resolves.toEqual(zulip);

    expect(sent()).toEqual({
      url: "/gateway/collaborations/b1",
      method: "PATCH",
      body: { connection_config: { owner_email: "grace@zulip.example.com", owner_api_key: "not-a-real-owner-key" } },
    });
  });

  it("re-keys the same owner by sending the email again with the new key", async () => {
    const sent = patching();

    await messagingClient.setZulipAgentBotsOwner("b1", { email: "grace@zulip.example.com", apiKey: "not-a-real-new-key" });

    expect(sent().body).toEqual({
      connection_config: { owner_email: "grace@zulip.example.com", owner_api_key: "not-a-real-new-key" },
    });
  });

  it("turns agent bots off by clearing both fields", async () => {
    const sent = patching();

    await messagingClient.setZulipAgentBotsOwner("b1", null);

    expect(sent().body).toEqual({ connection_config: { owner_email: null, owner_api_key: null } });
  });

  it("throws Switch's refusal of the account as its own sentence", async () => {
    const refusal =
      "Grace Hopper doesn't own the Switch bot and isn't an organization admin. Use the zuliprc of the person who owns the Switch bot, or of an organization admin.";
    respond(422, { detail: refusal });

    const err = await messagingClient.setZulipAgentBotsOwner("b1", {
      email: "grace@zulip.example.com",
      apiKey: "not-a-real-owner-key",
    }).catch((e: unknown) => e);

    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).status).toBe(422);
    expect((err as ApiError).message).toBe(refusal);
  });
});

describe("fetchTeamsAppPackage", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("reads the filename off Content-Disposition", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(new Blob(["zip bytes"]), {
            status: 200,
            headers: {
              "Content-Disposition": 'attachment; filename="switch-teams-1.0.0.zip"',
            },
          }),
      ),
    );
    const result = await messagingClient.teamsAppPackage("b1");
    expect(result.filename).toBe("switch-teams-1.0.0.zip");
    expect(result.blob).toBeInstanceOf(Blob);
  });

  it("throws with the server's detail on failure", async () => {
    respond(404, { detail: "This deployment has no distributed Teams app." });
    await expect(messagingClient.teamsAppPackage("b1")).rejects.toThrow(
      "This deployment has no distributed Teams app.",
    );
  });
});

describe("logout", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("asks the server to clear this browser's session", async () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({ ok: true }), { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);

    expect(await accountClient.logout()).toEqual({ endSessionUrl: null, notice: null });

    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toContain("/auth/logout");
    expect(init.method).toBe("POST");
  });

  it("answers where to end the WorkOS sign-in", async () => {
    respond(200, { ok: true, end_session_url: "https://auth.example.test/logout" });
    expect((await accountClient.logout()).endSessionUrl).toBe("https://auth.example.test/logout");
  });

  it("throws when the session wasn't cleared", async () => {
    respond(403, { detail: "This request didn't come from Switch." });
    await expect(accountClient.logout()).rejects.toBeInstanceOf(ApiError);
  });
});

describe("createApiKey", () => {
  afterEach(() => vi.unstubAllGlobals());

  it.each([[90], [365], ["never" as const]])("sends the chosen lifetime %s", async (lifetime) => {
    const fetchMock = vi.fn(
      async () =>
        new Response(
          JSON.stringify({ id: "k", label: "l", key: "s", created_at: "c", expires_at: null }),
          { status: 200 },
        ),
    );
    vi.stubGlobal("fetch", fetchMock);

    await workspaceClient.createApiKey("l", lifetime);

    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({ label: "l", expires_in_days: lifetime });
  });
});

describe("linking a chat account", () => {
  afterEach(() => vi.unstubAllGlobals());

  const capture = (body: unknown) => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify(body), { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    return () => fetchMock.mock.calls[0] as unknown as [string, RequestInit];
  };

  it("claims expecting to confirm, and asks for a message to tap", async () => {
    const call = capture({ id: "acct-1", claimed_by: [], link_request: null });

    await messagingClient.claimBridgeIdentity("b1", { external_user_id: "U1", username: "ada" });

    const [url, init] = call();
    expect(url).toContain("/collaborations/b1/identities");
    expect(init.method).toBe("POST");
    expect(JSON.parse(String(init.body))).toEqual({
      external_user_id: "U1",
      username: "ada",
      expects_confirmation: true,
      wants_prompt: true,
    });
  });

  it("asks for a message to tap with every new code", async () => {
    const call = capture({ code: "ABCD-EFGH" });

    await messagingClient.issueLinkCode("b1", "acct-1");

    const [url, init] = call();
    expect(url).toContain("/collaborations/b1/identities/acct-1/code");
    expect(JSON.parse(String(init.body))).toEqual({ wants_prompt: true });
  });

  it("cancels only the request waiting, never the link", async () => {
    const call = capture({});

    await messagingClient.cancelLinkRequest("b1", "acct-1");

    const [url, init] = call();
    expect(url).toMatch(/\/collaborations\/b1\/identities\/acct-1\/request$/);
    expect(init.method).toBe("DELETE");
  });
});

describe("a read the server refuses", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("throws the server's reason, keeping the status, rather than a bare failure", async () => {
    respond(404, { detail: "Room not found" });
    const failed = await roomsClient.get("r1").catch((err: unknown) => err);
    expect(failed).toBeInstanceOf(ApiError);
    expect((failed as ApiError).status).toBe(404);
    expect((failed as ApiError).message).toBe("Room not found");
  });

  it("says the status when the server gives no reason", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("oops", { status: 500, statusText: "Internal Server Error" })),
    );
    await expect(roomsClient.get("r1")).rejects.toThrow("500 Internal Server Error");
  });
});

describe("a write refused as invalid", () => {
  afterEach(() => vi.unstubAllGlobals());

  const invalid = { detail: [{ msg: "String should have at most 200 characters" }] };

  it.each([
    ["registerKnownAgent", () => agentDirectory.registerKnown("claude-code", "n", "d", {})],
    ["registerOtherAgent", () => agentDirectory.registerOther("n", "d")],
    ["createApiKey", () => workspaceClient.createApiKey("l", 90)],
    ["revealApiKey", () => workspaceClient.revealApiKey("k")],
    ["createBridge", () => messagingClient.createBridge("slack", "n", {}, true, false)],
    ["roomsClient.get", () => roomsClient.get("r1")],
  ])("%s says what was wrong, not [object Object]", async (_name, send) => {
    respond(422, invalid);
    const failed = await send().catch((err: unknown) => err);
    expect(failed).toBeInstanceOf(ApiError);
    expect((failed as ApiError).message).toBe("String should have at most 200 characters");
  });
});

describe("a check the server makes with a platform", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it.each([
    ["checkZulipServer", () => messagingClient.checkZulipServer("https://zulip.example.com")],
    [
      "checkZulipAccount",
      () =>
        messagingClient.checkZulipAccount({
          serverUrl: "https://zulip.example.com",
          email: "grace@zulip.example.com",
          apiKey: "not-a-real-owner-key",
        }),
    ],
    [
      "checkZulipBot",
      () =>
        messagingClient.checkZulipBot({
          serverUrl: "https://zulip.example.com",
          botEmail: "switch-bot@zulip.example.com",
          apiKey: "not-a-real-key",
          owner: null,
        }),
    ],
    ["checkSlackTokens", () => messagingClient.checkSlackTokens("not-a-real-bot-token", "not-a-real-app-token")],
    [
      "setZulipAgentBotsOwner",
      () => messagingClient.setZulipAgentBotsOwner("b1", { email: "grace@zulip.example.com", apiKey: "not-a-real-owner-key" }),
    ],
  ])("%s waits past the usual 30 seconds for the server's own sentence", async (_name, send) => {
    vi.useFakeTimers();
    const refusal = "Could not reach the platform at its address.";
    vi.stubGlobal(
      "fetch",
      vi.fn(
        (_url: string, init?: RequestInit) =>
          new Promise<Response>((resolve, reject) => {
            init?.signal?.addEventListener("abort", () => reject(init.signal?.reason));
            setTimeout(
              () => resolve(new Response(JSON.stringify({ detail: refusal }), { status: 422 })),
              REQUEST_TIMEOUT_MS + 5_000,
            );
          }),
      ),
    );
    const failed = expect(send()).rejects.toThrow(refusal);
    await vi.advanceTimersByTimeAsync(REQUEST_TIMEOUT_MS + 5_000);
    await failed;
  });
});

describe("leaving an organization", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("reads what leaving would do from the organization's leave route", async () => {
    const fetchMock = vi.fn(
      async () =>
        new Response(
          JSON.stringify({
            organization: { id: "org/1", name: "Acme" },
            linked: true,
            workspaces: [],
            belongings: { agents: [], machines: 0, cloud_boxes: 0, service_connections: 0, handed_over: {} },
            refusal: null,
          }),
          { status: 200 },
        ),
    );
    vi.stubGlobal("fetch", fetchMock);

    const preview = await accountClient.leavePreview("org/1");

    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("/gateway/organizations/org%2F1/leave");
    expect(init.method).toBe("GET");
    expect(preview.linked).toBe(true);
  });

  it.each([
    [true, "delete_owned=true"],
    [false, "delete_owned=false"],
  ])("says whether to delete what the caller owns (%s)", async (deleteOwned, query) => {
    const fetchMock = vi.fn(
      async () => new Response(JSON.stringify({ ok: true, warning: null, deleted: null }), { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await accountClient.leaveOrganization("org-1", deleteOwned);

    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe(`/gateway/organizations/org-1/leave?${query}`);
    expect(init.method).toBe("POST");
  });

  it("refuses with what the caller owns when they didn't ask for it to be deleted", async () => {
    const owned = { agents: ["notes-bot"], machines: 1, cloud_boxes: 0, service_connections: 0, handed_over: {} };
    respond(409, { detail: { error: "owns_agents", message: "You own notes-bot.", owned } });

    const err = await accountClient.leaveOrganization("org-1", false).catch((e: unknown) => e);

    expect((err as ApiError).message).toBe("You own notes-bot.");
    expect(ownedRefusal(err)).toEqual(owned);
  });
});

describe("checkSignalDaemon", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("waits as long as Switch waits for a daemon that doesn't answer, rather than blaming Switch", async () => {
    vi.useFakeTimers();
    vi.stubGlobal(
      "fetch",
      vi.fn(
        (_input: RequestInfo | URL, init?: RequestInit) =>
          new Promise<Response>((_resolve, reject) => {
            init?.signal?.addEventListener("abort", () => reject(init.signal?.reason));
          }),
      ),
    );
    let settled = false;
    const checked = messagingClient.checkSignalDaemon({ daemonUrl: "https://signal.example.com", daemonSecret: null }).finally(() => {
      settled = true;
    });
    const failed = expect(checked).rejects.toThrow("Switch didn't answer within 120 seconds");

    await vi.advanceTimersByTimeAsync(REQUEST_TIMEOUT_MS + 5_000);
    expect(settled).toBe(false);
    await vi.advanceTimersByTimeAsync(LONG_REQUEST_TIMEOUT_MS - REQUEST_TIMEOUT_MS);
    await failed;
  });

  it("raises Switch's sentence when it refuses the daemon", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify({ detail: "The daemon refused the secret." }), { status: 422 })),
    );

    await expect(messagingClient.checkSignalDaemon({ daemonUrl: "https://signal.example.com", daemonSecret: "x" })).rejects.toThrow(
      "The daemon refused the secret.",
    );
  });
});

describe("beginMessagingAppLink", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("counts the code's time by Switch's clock, not this browser's", async () => {
    // Switch's clock is two minutes behind this browser's: by the browser the
    // expiry has passed, by Switch the code has 90 seconds left.
    const serverNow = Date.now() - 120_000;
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(
            JSON.stringify({
              id: "l-1",
              status: "waiting_for_scan",
              qr_svg: "<svg/>",
              expires_at: new Date(serverNow + 90_000).toISOString(),
            }),
            { status: 201, headers: { date: new Date(serverNow).toUTCString() } },
          ),
      ),
    );

    await expect(messagingClient.beginMessagingAppLink("signal", { kind: "official" })).resolves.toEqual({
      kind: "started",
      link: { id: "l-1", qrSvg: "<svg/>", secondsLeft: 89 },
    });
  });
});

describe("a link the server won't start", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("comes back as a refusal the person can act on, with when to try again", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(JSON.stringify({ detail: "Another link is under way.", retry_after_seconds: 42 }), {
            status: 409,
          }),
      ),
    );

    await expect(messagingClient.beginMessagingAppLink("signal", { kind: "official" })).resolves.toEqual({
      kind: "busy",
      message: "Another link is under way.",
      retryAfterSeconds: 42,
    });
  });

  it("throws any other failure", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify({ detail: "Only a workspace admin can do that." }), { status: 403 })),
    );

    await expect(messagingClient.beginMessagingAppLink("signal", { kind: "official" })).rejects.toThrow(
      "Only a workspace admin can do that.",
    );
  });
});
