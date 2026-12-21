import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CloudMachine } from "@switch-console/switch-client/contracts/cloud-machines";
import type { Controller, ProviderStatus } from "@switch-console/switch-client/contracts/management";
import { ALL_OFF } from "../../data/featureFlags";
import { answer, signedInAs } from "../../test/signedIn";
import AIProvidersPage, { cloudRestLabel } from "./AIProvidersPage";
import { providersQueryClient } from "./DeviceProviders";
import { servedProvider } from "../../test/servedProviders";

vi.mock("../../data/AuthContext", () => ({ useAuth: vi.fn() }));

/** The experimental providers on (`additional_agent_providers`). */
const EXPERIMENTAL_ON = { ...ALL_OFF, additional_agent_providers: true };

function report(provider: string, extra: Partial<ProviderStatus> = {}): ProviderStatus {
  return {
    provider,
    installed: true,
    version: "1.0.0",
    auth: "ok",
    auth_source: "local",
    checked_at: new Date(Date.now() - 10 * 60_000).toISOString(),
    ...extra,
  };
}

function device(id: string, providers: ProviderStatus[], extra: Partial<Controller> = {}): Controller {
  return {
    id,
    name: id,
    description: null,
    kind: "daemon",
    platform: null,
    version: "0.1.1",
    state: "online",
    last_seen_at: null,
    connection: null,
    status: { providers } as Controller["status"],
    release: null,
    assignment_revision: 1,
    created_at: "2026-11-01T10:00:00Z",
    revoked_at: null,
    can_edit: true,
    can_remove: true,
    public_key: null,
    browser_sign_in: true,
    ...extra,
  };
}

/** Switch Cloud's box behind controller `box-1`, stopped unless `extra` says otherwise. */
function cloudMachine(extra: Partial<CloudMachine> = {}): CloudMachine {
  return {
    machine_id: "m1",
    state: "stopped",
    desired_state: "stopped",
    stop_reason: "idle",
    stopped_by_admin: false,
    sleeping: false,
    revision: 3,
    instance_type: null,
    error: null,
    error_code: null,
    retain_until: null,
    heartbeat_at: null,
    disk: null,
    memory: null,
    agents: [],
    controller_id: "box-1",
    backend: "box",
    start: null,
    ...extra,
  };
}

const PROVIDERS = {
  providers: [
    servedProvider("claude", "Claude Code"),
    servedProvider("codex", "Codex"),
  ],
};

/** A device's X25519 key, as its controller registers it. */
async function sealingKey(): Promise<NonNullable<Controller["public_key"]>> {
  const pair = (await crypto.subtle.generateKey({ name: "X25519" }, true, ["deriveBits"])) as CryptoKeyPair;
  const raw = new Uint8Array(await crypto.subtle.exportKey("raw", pair.publicKey));
  return { alg: "X25519", key: btoa(String.fromCharCode(...raw)), key_id: "k1" };
}

function renderPage() {
  render(
    <MemoryRouter>
      <AIProvidersPage />
    </MemoryRouter>,
  );
}

/** A provider's row, by the name after its icon (whose artwork carries a title of its own). */
function providerRow(name: string): HTMLElement {
  const row = screen.getAllByRole("row").find((each) => each.querySelector("td")?.textContent?.endsWith(name));
  if (!row) throw new Error(`No row for ${name}`);
  return row;
}

describe("AIProvidersPage", () => {
  beforeEach(() => {
    vi.stubGlobal("isSecureContext", true);
    signedInAs("member");
  });

  afterEach(() => {
    cleanup();
    providersQueryClient.clear();
    vi.unstubAllGlobals();
  });

  it("lists each of your devices with its providers, signed in or not, leaving removed ones out", async () => {
    answer({
      "GET /management/controllers": [
        200,
        [
          device("laptop", [report("claude"), report("codex", { auth: "missing" }), report("kiro", { installed: false, version: null })]),
          device("old-box", [], { state: "revoked" }),
        ],
      ],
      "GET /management/providers": [200, PROVIDERS],
      "GET /hosted-machines": [200, { available: false, machines: [] }],
    });
    renderPage();

    expect(await screen.findByRole("heading", { name: "laptop" })).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "old-box" })).toBeNull();
    await waitFor(() => expect(providerRow("Claude Code").textContent).toContain("Signed in"));
    expect(providerRow("Claude Code").textContent).toContain("On the device");
    expect(providerRow("Claude Code").textContent).toContain("10 min ago");
    expect(providerRow("Codex").textContent).toContain("Not signed in");
    expect(providerRow("kiro").textContent).toContain("Not installed");
    expect(screen.getByText(/Switch can't install a provider on laptop/)).toBeTruthy();
  });

  it("says a login Switch gave that its provider turned down was not accepted, not expired", async () => {
    const reason = "The copilot login given to this machine was not accepted: GitHub Copilot didn't accept this token.";
    answer({
      "GET /management/controllers": [
        200,
        [
          device("laptop", [
            report("copilot", { auth: "missing", auth_source: "sealed", auth_problem: reason }),
            report("codex", { auth: "expired", auth_source: "sealed" }),
          ]),
        ],
      ],
      "GET /management/providers": [200, PROVIDERS],
      "GET /hosted-machines": [200, { available: false, machines: [] }],
    });
    renderPage();

    await waitFor(() => expect(providerRow("copilot").textContent).toContain("Login not accepted"));
    expect(within(providerRow("copilot")).getByTitle(reason)).toBeTruthy();
    expect(providerRow("copilot").textContent).not.toContain("expired");
    expect(providerRow("Codex").textContent).toContain("Sign-in expired");
  });

  it("says a sign-in it could not confirm is not confirmed, with the device's reason, never signed in", async () => {
    const reason =
      "Copilot CLI is signed in to https://github.com as octocat, with its token in the system keychain, which this check can't read. Recheck tries it with one request.";
    answer({
      "GET /management/controllers": [
        200,
        [device("laptop", [report("copilot", { auth: "unconfirmed", auth_source: null, auth_problem: reason })])],
      ],
      "GET /management/providers": [200, PROVIDERS],
      "GET /hosted-machines": [200, { available: false, machines: [] }],
    });
    renderPage();

    await waitFor(() => expect(providerRow("copilot").textContent).toContain("Sign-in not confirmed"));
    expect(providerRow("copilot").textContent).not.toContain("Signed in");
    expect(providerRow("copilot").textContent).not.toContain("On the device");
    // The device's reason, on the sign-in cell.
    expect(within(providerRow("copilot")).getByTitle(reason)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Recheck copilot on laptop" })).toBeTruthy();
  });

  it("says a signed-in Kiro uses its stored login over its key, on the sign-in cell, still signed in", async () => {
    signedInAs("member", EXPERIMENTAL_ON);
    const warning =
      "Signed in to Kiro CLI with the login stored on this device, which Kiro uses instead of the KIRO_API_KEY it was given. Run kiro-cli logout on this device to use the key.";
    answer({
      "GET /management/controllers": [200, [device("laptop", [report("kiro", { auth_problem: warning })])]],
      "GET /management/providers": [200, PROVIDERS],
      "GET /hosted-machines": [200, { available: false, machines: [] }],
    });
    renderPage();

    await waitFor(() => expect(providerRow("kiro").textContent).toContain("Signed in"));
    expect(providerRow("kiro").textContent).toContain("On the device");
    expect(within(providerRow("kiro")).getByTitle(warning)).toBeTruthy();
  });

  it("says nothing beside a signed-in provider without the experimental providers, as before them", async () => {
    // A device says why a login given to it is not used while its own works, and Kiro why it
    // uses its stored login: shown beside "Signed in" only with additional_agent_providers on.
    const unused = "The claude login given to this machine is not used: it can't be opened here.";
    const warning = "Signed in to Kiro CLI with the login stored on this device.";
    const routes = {
      "GET /management/controllers": [
        200,
        [device("laptop", [report("claude", { auth_problem: unused }), report("kiro", { auth_problem: warning })])],
      ],
      "GET /management/providers": [200, PROVIDERS],
      "GET /hosted-machines": [200, { available: false, machines: [] }],
    } as const;
    answer(routes as never);
    renderPage();

    await waitFor(() => expect(providerRow("Claude Code").textContent).toContain("Signed in"));
    expect(within(providerRow("Claude Code")).queryByTitle(unused)).toBeNull();
    expect(providerRow("kiro").textContent).toContain("Signed in");
    expect(within(providerRow("kiro")).queryByTitle(warning)).toBeNull();

    cleanup();
    providersQueryClient.clear();
    signedInAs("member", EXPERIMENTAL_ON);
    answer(routes as never);
    renderPage();

    await waitFor(() => expect(within(providerRow("Claude Code")).getByTitle(unused)).toBeTruthy());
    expect(within(providerRow("kiro")).getByTitle(warning)).toBeTruthy();
  });

  it("rechecks a provider and shows when the device last checked it", async () => {
    const calls = answer({
      "GET /management/controllers": [
        [200, [device("laptop", [report("codex")])]],
        [200, [device("laptop", [report("codex", { checked_at: new Date().toISOString() })])]],
      ],
      "GET /management/providers": [200, PROVIDERS],
      "GET /hosted-machines": [200, { available: false, machines: [] }],
      "POST /management/operations": [201, { id: "op1" }],
      "GET /management/operations": [200, [{ id: "op1", state: "succeeded", result: { outcome: "ok" } }]],
    });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Recheck Codex on laptop" }));

    await waitFor(() => expect(providerRow("Codex").textContent).toContain("Just now"));
    expect(calls.filter((call) => call.method === "POST").map((call) => call.body)).toEqual([
      { controller_id: "laptop", agent_id: null, kind: "provider.recheck", params: { provider: "codex" } },
    ]);
  });

  it("rechecks a provider the device reported not installed, and shows it installed once found", async () => {
    const calls = answer({
      "GET /management/controllers": [
        [200, [device("laptop", [report("kiro", { installed: false, version: null })])]],
        [200, [device("laptop", [report("kiro", { version: "1.4.0" })])]],
      ],
      "GET /management/providers": [200, PROVIDERS],
      "GET /hosted-machines": [200, { available: false, machines: [] }],
      "POST /management/operations": [201, { id: "op1" }],
      "GET /management/operations": [200, [{ id: "op1", state: "succeeded", result: { outcome: "ok" } }]],
    });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Recheck kiro on laptop" }));

    await waitFor(() => expect(providerRow("kiro").textContent).toContain("Installed · v1.4.0"));
    expect(calls.filter((call) => call.method === "POST").map((call) => call.body)).toEqual([
      { controller_id: "laptop", agent_id: null, kind: "provider.recheck", params: { provider: "kiro" } },
    ]);
  });

  it("says why a device could not check a provider, in its own words", async () => {
    answer({
      "GET /management/controllers": [200, [device("laptop", [report("codex")])]],
      "GET /management/providers": [200, PROVIDERS],
      "GET /hosted-machines": [200, { available: false, machines: [] }],
      "POST /management/operations": [201, { id: "op1" }],
      "GET /management/operations": [200, [{ id: "op1", state: "expired", result: null }]],
    });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Recheck Codex on laptop" }));
    expect(await screen.findByText("laptop did not check the provider in time. Is it online?")).toBeTruthy();
  });

  it("gives a device a login sealed in the browser for it alone, and says the provider signs in", async () => {
    const key = await sealingKey();
    const calls = answer({
      "GET /management/controllers": [200, [device("laptop", [report("codex", { auth: "missing" })], { public_key: key })]],
      "GET /management/providers": [200, PROVIDERS],
      "GET /hosted-machines": [200, { available: false, machines: [] }],
      "PUT /management/controllers/laptop/provider-logins/codex": [200, { operation: { id: "op7" } }],
      "GET /management/operations": [200, [{ id: "op7", state: "succeeded", result: { outcome: "ok" } }]],
    });
    renderPage();

    await waitFor(() => fireEvent.click(within(providerRow("Codex")).getByRole("button", { name: /^Sign in$/ })));
    const form = screen.getByRole("group", { name: "" });
    fireEvent.click(within(form).getByLabelText("API key", { selector: "button" }));
    fireEvent.change(within(form).getByLabelText("API key", { selector: "input" }), {
      target: { value: "sk-not-real" },
    });
    fireEvent.click(within(form).getByRole("button", { name: "Sign in" }));

    expect(await screen.findByText("Codex signs in on laptop.")).toBeTruthy();
    const given = calls.find((call) => call.method === "PUT");
    const sealed = (given?.body as { sealed: Record<string, string> }).sealed;
    expect(sealed.alg).toBe("X25519-HKDF-SHA256-A256GCM");
    expect(JSON.stringify(sealed)).not.toContain("sk-not-real");
  });

  it("signs Claude Code in with a browser first, on the device itself", async () => {
    const url = "https://claude.ai/oauth/authorize?code=true";
    const open = { id: "op8", state: "claimed", result: null, progress: { message: "", sign_in: { url, needs_code: true } } };
    const calls = answer({
      "GET /management/controllers": [200, [device("laptop", [report("claude", { auth: "missing" })], { public_key: await sealingKey() })]],
      "GET /management/providers": [200, PROVIDERS],
      "GET /hosted-machines": [200, { available: false, machines: [] }],
      "POST /management/controllers/laptop/provider-logins/claude/browser": [200, { operation: { id: "op8" } }],
      "GET /management/operations": [
        [200, [{ ...open, state: "pending", progress: null }]],
        [200, [open]],
        [200, [open]],
        [200, [{ id: "op8", state: "succeeded", result: { outcome: "succeeded" }, progress: null }]],
      ],
      "POST /management/operations/op8/sign-in-code": [200, { ok: true }],
    });
    renderPage();

    await waitFor(() => fireEvent.click(within(providerRow("Claude Code")).getByRole("button", { name: /^Sign in$/ })));
    const form = screen.getByRole("group", { name: "" });
    expect(within(form).getByLabelText("Sign in with browser").getAttribute("aria-pressed")).toBe("true");
    fireEvent.click(within(form).getByRole("button", { name: "Start sign-in" }));

    const page = await screen.findByRole("link", { name: /Open sign-in page/ }, { timeout: 5000 });
    expect(page.getAttribute("href")).toBe(url);
    fireEvent.change(screen.getByLabelText("Sign-in code"), { target: { value: "abc#def" } });
    fireEvent.click(screen.getByRole("button", { name: "Send code" }));
    expect(await screen.findByText("Signed in: Claude Code signs in on laptop.", {}, { timeout: 8000 })).toBeTruthy();
    expect(calls.find((call) => call.path.endsWith("/sign-in-code"))?.body).toEqual({ code: "abc#def" });
  });

  it("offers a device whose controller is too old a key in place of a browser sign-in, and says to update it", async () => {
    const calls = answer({
      "GET /management/controllers": [
        200,
        [
          device("laptop", [report("claude", { auth: "missing" })], {
            public_key: await sealingKey(),
            browser_sign_in: false,
          }),
        ],
      ],
      "GET /management/providers": [200, PROVIDERS],
      "GET /hosted-machines": [200, { available: false, machines: [] }],
    });
    renderPage();

    await waitFor(
      () => fireEvent.click(within(providerRow("Claude Code")).getByRole("button", { name: /^Sign in$/ })),
      { timeout: 5000 },
    );
    const form = screen.getByRole("group", { name: "" });
    expect(within(form).queryByLabelText("Sign in with browser")).toBeNull();
    expect(within(form).queryByRole("button", { name: "Start sign-in" })).toBeNull();
    expect(within(form).getByRole("note").textContent).toBe("Update this machine to sign in with a browser.");
    expect(within(form).getByLabelText("Setup token", { selector: "button" }).getAttribute("aria-pressed")).toBe("true");
    expect(calls.some((call) => call.path.endsWith("/browser"))).toBe(false);
  });

  it("offers a browser sign-in on a Switch Cloud device for each provider it carries", async () => {
    answer({
      "GET /management/controllers": [
        200,
        [
          device("cloud-1", [report("claude", { auth: "missing" }), report("codex", { auth: "missing" })], {
            kind: "ec2",
            public_key: await sealingKey(),
          }),
        ],
      ],
      "GET /management/providers": [200, PROVIDERS],
      "GET /hosted-machines": [200, { available: true, machines: [] }],
    });
    renderPage();
    await waitFor(() => fireEvent.click(within(providerRow("Claude Code")).getByRole("button", { name: /^Sign in$/ })));
    expect(screen.getByLabelText("Sign in with browser").getAttribute("aria-pressed")).toBe("true");
    cleanup();

    renderPage();
    await waitFor(() => fireEvent.click(within(providerRow("Codex")).getByRole("button", { name: /^Sign in$/ })));
    expect(screen.getByLabelText("Sign in with browser").getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByLabelText("API key")).toBeTruthy();
  });

  it("offers a login on Switch Cloud for a provider it signs in only through a browser", async () => {
    answer({
      "GET /management/controllers": [
        200,
        [
          device("cloud-1", [report("cursor", { auth: "missing" }), report("antigravity", { auth: "missing" })], {
            kind: "ec2",
            public_key: await sealingKey(),
          }),
        ],
      ],
      "GET /management/providers": [
        200,
        {
          providers: [
            servedProvider("cursor", "Cursor CLI"),
            servedProvider("antigravity", "Antigravity"),
          ],
        },
      ],
      "GET /hosted-machines": [200, { available: true, machines: [] }],
    });
    renderPage();
    await waitFor(
      () => fireEvent.click(within(providerRow("Cursor CLI")).getByRole("button", { name: /^Sign in$/ })),
      { timeout: 5000 },
    );
    // The browser sign-in is the only way, so the form shows it with no tabs to pick from.
    expect(screen.getByRole("button", { name: "Start sign-in" })).toBeTruthy();
    expect(screen.queryByLabelText("API key")).toBeNull();
    expect(within(providerRow("Antigravity")).getByRole("button", { name: /^Sign in$/ })).toBeTruthy();
  });

  it("gives a flagged provider its own key on Switch Cloud, by its own name and hint, beside Copilot's device sign-in", async () => {
    const key = await sealingKey();
    const calls = answer({
      "GET /management/controllers": [
        200,
        [device("cloud-1", [report("copilot", { auth: "missing" })], { kind: "ec2", public_key: key })],
      ],
      "GET /management/providers": [200, { providers: [servedProvider("copilot", "GitHub Copilot")] }],
      "GET /hosted-machines": [200, { available: true, machines: [] }],
      "PUT /management/controllers/cloud-1/provider-logins/copilot": [200, { operation: { id: "op9" } }],
      "GET /management/operations": [200, [{ id: "op9", state: "succeeded", result: { outcome: "ok" } }]],
    });
    renderPage();
    await waitFor(
      () => fireEvent.click(within(providerRow("GitHub Copilot")).getByRole("button", { name: /^Sign in$/ })),
      { timeout: 5000 },
    );
    // GitHub's device sign-in is offered first on a box too; its token is given like a pasted one.
    expect(screen.getByRole("button", { name: "Start sign-in" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "GitHub token" }));
    expect(screen.queryByRole("button", { name: "Start sign-in" })).toBeNull();
    expect(screen.getByText(/Copilot Requests permission/)).toBeTruthy();
    const form = screen.getByRole("group", { name: "" });
    fireEvent.change(within(form).getByLabelText("GitHub token", { selector: "input" }), {
      target: { value: "github_pat_not_real" },
    });
    fireEvent.click(within(form).getByRole("button", { name: "Sign in" }));
    expect(await screen.findByText(/GitHub Copilot signs in on/)).toBeTruthy();
    const given = calls.find((call) => call.method === "PUT");
    expect(JSON.stringify(given?.body)).not.toContain("github_pat_not_real");
  });

  it("gives Goose on Switch Cloud an Anthropic or OpenAI key for the gateway, with no endpoint of its own", async () => {
    const key = await sealingKey();
    const calls = answer({
      "GET /management/controllers": [
        200,
        [device("cloud-1", [report("goose", { auth: "missing" })], { kind: "ec2", public_key: key })],
      ],
      "GET /management/providers": [200, { providers: [servedProvider("goose", "Goose")] }],
      "GET /hosted-machines": [200, { available: true, machines: [] }],
      "PUT /management/controllers/cloud-1/provider-logins/goose": [200, { operation: { id: "op11" } }],
      "GET /management/operations": [200, [{ id: "op11", state: "succeeded", result: { outcome: "ok" } }]],
    });
    renderPage();
    await waitFor(
      () => fireEvent.click(within(providerRow("Goose")).getByRole("button", { name: /^Sign in$/ })),
      { timeout: 5000 },
    );
    const form = screen.getByRole("group", { name: "" });
    expect(within(form).getByRole("combobox", { name: "Model provider" }).textContent).toContain("Anthropic");
    expect(within(form).queryByLabelText("Endpoint")).toBeNull();
    fireEvent.change(within(form).getByLabelText("API key", { selector: "input" }), {
      target: { value: "sk-ant-not-real" },
    });
    fireEvent.change(within(form).getByLabelText("Model"), { target: { value: "claude-sonnet-5" } });
    fireEvent.click(within(form).getByRole("button", { name: "Sign in" }));
    expect(await screen.findByText(/Goose signs in on/)).toBeTruthy();
    const given = calls.find((call) => call.method === "PUT");
    expect(JSON.stringify(given?.body)).not.toContain("sk-ant-not-real");
  });

  it("never replaces a working login: Sign in only while the provider isn't signed in", async () => {
    answer({
      "GET /management/controllers": [
        200,
        [
          device("laptop", [report("claude", { auth_source: "sealed" }), report("codex", { auth: "expired", auth_source: "sealed" })], {
            public_key: await sealingKey(),
          }),
        ],
      ],
      "GET /management/providers": [200, PROVIDERS],
      "GET /hosted-machines": [200, { available: false, machines: [] }],
    });
    renderPage();

    await waitFor(() => expect(within(providerRow("Codex")).getByRole("button", { name: /^Sign in$/ })).toBeTruthy());
    expect(within(providerRow("Claude Code")).queryByRole("button", { name: /^Sign in$/ })).toBeNull();
  });

  it("removes a login Switch gave a device, working or not, once confirmed, offering no Sign in over it, and points elsewhere for one made on the device", async () => {
    const calls = answer({
      "GET /management/controllers": [
        200,
        [device("laptop", [report("claude", { auth: "expired", auth_source: "sealed" }), report("codex")], { public_key: await sealingKey() })],
      ],
      "GET /management/controllers/laptop/provider-logins": [
        [200, [{ provider: "claude", revision: 2, key_id: "k1", updated_at: "2026-12-01T10:00:00Z" }]],
        [200, []],
      ],
      "DELETE /management/controllers/laptop/provider-logins/claude": [200, { ok: true }],
      "GET /management/providers": [200, PROVIDERS],
      "GET /hosted-machines": [200, { available: false, machines: [] }],
    });
    renderPage();

    const remove = await screen.findByRole("button", { name: "Remove Claude Code's login from laptop" });
    expect(within(providerRow("Codex")).queryByRole("button", { name: /Remove/ })).toBeNull();
    // Switch holds a login for it: removed first, never signed in over.
    expect(within(providerRow("Claude Code")).queryByRole("button", { name: /^Sign in$/ })).toBeNull();
    expect(within(providerRow("Codex")).getByText("On the device").getAttribute("title")).toContain(
      "Signed in on laptop itself",
    );
    fireEvent.click(remove);
    expect(calls.some((call) => call.method === "DELETE")).toBe(false);
    fireEvent.click(await screen.findByRole("button", { name: "Remove login" }));

    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Remove Claude Code's login from laptop" })).toBeNull(),
    );
    expect(calls.filter((call) => call.method === "DELETE").map((call) => call.path)).toEqual([
      "/management/controllers/laptop/provider-logins/claude",
    ]);
  });

  it("signs Cursor out on a cloud device, which keeps that sign-in itself", async () => {
    const calls = answer({
      "GET /management/controllers": [
        200,
        [device("cloud-1", [report("cursor"), report("codex")], { kind: "ec2", public_key: await sealingKey() })],
      ],
      "GET /management/controllers/cloud-1/provider-logins": [200, []],
      "DELETE /management/controllers/cloud-1/provider-logins/cursor": [200, { ok: true }],
      "GET /management/providers": [
        200,
        {
          providers: [
            servedProvider("cursor", "Cursor CLI"),
            servedProvider("codex", "Codex"),
          ],
        },
      ],
      "GET /hosted-machines": [200, { available: true, machines: [] }],
    });
    renderPage();

    const remove = await screen.findByRole("button", { name: "Remove Cursor CLI's login from Switch Cloud" });
    // Signed in on the device by its own CLI, but nobody signs out there: no pointer to a CLI.
    expect(within(providerRow("Cursor CLI")).getByText("On the device").getAttribute("title")).toBeNull();
    expect(within(providerRow("Codex")).queryByRole("button", { name: /Remove/ })).toBeNull();
    fireEvent.click(remove);
    fireEvent.click(await screen.findByRole("button", { name: "Remove login" }));
    await waitFor(() =>
      expect(calls.filter((call) => call.method === "DELETE").map((call) => call.path)).toEqual([
        "/management/controllers/cloud-1/provider-logins/cursor",
      ]),
    );
  });

  it("offers no login where the device keeps no key to seal one to, or is offline", async () => {
    answer({
      "GET /management/controllers": [
        200,
        [device("laptop", [report("codex")]), device("desk", [report("claude")], { state: "offline", public_key: await sealingKey() })],
      ],
      "GET /management/providers": [200, PROVIDERS],
      "GET /hosted-machines": [200, { available: false, machines: [] }],
    });
    renderPage();

    await screen.findByRole("heading", { name: "desk" });
    expect(screen.queryByRole("button", { name: /^Sign in$/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Recheck Claude Code on desk" })).toBeNull();
    expect(screen.getByRole("button", { name: "Recheck Codex on laptop" })).toBeTruthy();
  });

  it("rechecks a provider on Switch Cloud asleep, which the request wakes, saying it is waking up", async () => {
    const calls = answer({
      "GET /management/controllers": [200, [device("box-1", [report("codex")], { kind: "ec2", state: "offline" })]],
      "GET /management/providers": [200, PROVIDERS],
      "GET /hosted-machines": [200, { available: true, machines: [cloudMachine({ sleeping: true })] }],
      "POST /management/operations": [201, { id: "op1" }],
      "GET /management/operations": [200, [{ id: "op1", state: "pending", result: null }]],
    });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Recheck Codex on Switch Cloud" }));
    expect(await screen.findByText(/Switch Cloud is waking up/)).toBeTruthy();
    expect(calls.filter((call) => call.method === "POST").map((call) => call.path)).toEqual(["/management/operations"]);
  });

  it("asks before starting Switch Cloud its owner stopped, then rechecks", async () => {
    const calls = answer({
      "GET /management/controllers": [200, [device("box-1", [report("codex")], { kind: "ec2", state: "offline" })]],
      "GET /management/providers": [200, PROVIDERS],
      "GET /hosted-machines": [200, { available: true, machines: [cloudMachine({ stop_reason: "owner" })] }],
      "POST /hosted-machines/m1/lifecycle": [200, { machine: cloudMachine({ desired_state: "running" }) }],
      "POST /management/operations": [201, { id: "op1" }],
      "GET /management/operations": [200, [{ id: "op1", state: "pending", result: null }]],
    });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Recheck Codex on Switch Cloud" }));
    expect((await screen.findByRole("dialog", { name: "Start Switch Cloud?" })).textContent).toContain(
      "Switch Cloud is stopped. Start it to check Codex",
    );
    expect(calls.some((call) => call.method === "POST")).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: "Start and recheck" }));
    await waitFor(() =>
      expect(calls.filter((call) => call.method === "POST").map((call) => [call.path, call.body])).toEqual([
        ["/hosted-machines/m1/lifecycle", { action: "start", revision: 3 }],
        [
          "/management/operations",
          { controller_id: "box-1", agent_id: null, kind: "provider.recheck", params: { provider: "codex" } },
        ],
      ]),
    );
  });

  it("offers no way to add a device of its own, and leads to Devices when you have none", async () => {
    answer({
      "GET /management/controllers": [200, []],
      "GET /management/providers": [200, PROVIDERS],
      "GET /hosted-machines": [200, { available: false, machines: [] }],
    });
    renderPage();

    expect(await screen.findByText("You have no devices yet")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Add device" })).toBeNull();
    expect(screen.getByRole("link", { name: "Go to Devices" }).getAttribute("href")).toBe("/settings/devices");
  });

  it("leads to setting up Switch Cloud where there is one to have and you have none yet", async () => {
    answer({
      "GET /management/controllers": [200, []],
      "GET /management/providers": [200, PROVIDERS],
      "GET /hosted-machines": [200, { available: true, machines: [] }],
    });
    renderPage();

    expect((await screen.findByRole("link", { name: "Set up Switch Cloud" })).getAttribute("href")).toBe("/get-started");
    expect(screen.queryByText("You have no devices yet")).toBeNull();
  });

  it("shows your Switch Cloud device by the product's name, with its providers", async () => {
    answer({
      "GET /management/controllers": [200, [device("cloud-1", [report("claude")], { kind: "ec2", name: "Switch cloud" })]],
      "GET /management/providers": [200, PROVIDERS],
      "GET /hosted-machines": [200, { available: true, machines: [] }],
    });
    renderPage();

    expect(await screen.findByRole("heading", { name: "Switch Cloud" })).toBeTruthy();
    expect(screen.queryByRole("link", { name: "Set up Switch Cloud" })).toBeNull();
    expect(screen.getByRole("button", { name: "Recheck Claude Code on Switch Cloud" })).toBeTruthy();
  });

  it("says plainly when your devices can't be loaded", async () => {
    answer({
      "GET /management/controllers": [503, { error: { code: "unavailable", message: "Switch is restarting.", retryable: true } }],
      "GET /management/providers": [200, PROVIDERS],
      "GET /hosted-machines": [200, { available: false, machines: [] }],
    });
    renderPage();

    expect(await screen.findByText("Couldn't load your devices: Switch is restarting.", {}, { timeout: 5000 })).toBeTruthy();
  });
});

/** `provider` as the server lists it, with the model providers a box takes a login for it set to `modelProviders`. */
function withCloudModelProviders(id: string, label: string, modelProviders: string[]) {
  const served = servedProvider(id, label);
  return {
    ...served,
    cloud: {
      ...(served.cloud ?? { login: "gateway", browser_sign_in: false, login_kinds: [] }),
      model_providers: modelProviders,
    },
  } as typeof served;
}

describe("AIProvidersPage: a Switch Cloud box's model logins", () => {
  const BOX_PROVIDERS = {
    providers: [
      withCloudModelProviders("claude", "Claude Code", ["anthropic"]),
      withCloudModelProviders("goose", "Goose", ["anthropic", "amazon-bedrock"]),
    ],
  };
  const LISTED = [
    { provider: "model:anthropic", revision: 2, key_id: "k1", updated_at: "2026-12-01T10:00:00Z" },
    { provider: "model:amazon-bedrock", revision: 1, key_id: "k1", updated_at: "2026-12-02T10:00:00Z" },
  ];

  beforeEach(() => {
    vi.stubGlobal("isSecureContext", true);
    signedInAs("member", EXPERIMENTAL_ON);
  });

  afterEach(() => {
    cleanup();
    providersQueryClient.clear();
    vi.unstubAllGlobals();
  });

  // Signed in, as the box reported, with its Anthropic login, unless `reports` says otherwise.
  async function box(extra: Partial<Controller> = {}, reports?: ProviderStatus[]) {
    return device(
      "cloud-1",
      reports ?? [
        report("claude", { auth_source: "sealed", box_model_login: "anthropic" }),
        report("goose", { auth_source: "sealed", box_model_login: "anthropic" }),
      ],
      { kind: "ec2", public_key: await sealingKey(), model_logins: true, ...extra },
    );
  }

  // The box refused the Anthropic login, so it runs Goose on Bedrock; Claude Code has no other.
  const REFUSED_ANTHROPIC = [
    report("claude", {
      auth: "expired",
      auth_source: "sealed",
      box_model_login: "anthropic",
      auth_problem: "The box's Anthropic login didn't work: invalid x-api-key",
    }),
    report("goose", { auth_source: "sealed", box_model_login: "amazon-bedrock" }),
  ];

  it("offers no Remove for Antigravity on the box's Vertex AI login, which signing it out would leave", async () => {
    answer({
      "GET /management/controllers": [
        200,
        [await box({ antigravity_vertex: true }, [report("antigravity", { auth_source: "sealed", box_model_login: "vertex" })])],
      ],
      "GET /management/controllers/cloud-1/provider-logins": [
        200,
        [{ provider: "model:vertex", revision: 1, key_id: "k1", updated_at: "2026-12-01T10:00:00Z" }],
      ],
      "GET /management/providers": [200, { providers: [servedProvider("antigravity", "Antigravity")] }],
      "GET /hosted-machines": [200, { available: true, machines: [] }],
    });
    renderPage();

    await waitFor(() => expect(providerRow("Antigravity").textContent).toContain("Box's Vertex AI login"));
    expect(within(providerRow("Antigravity")).queryByRole("button", { name: /Remove/ })).toBeNull();
    expect(within(providerRow("Antigravity")).getByRole("button", { name: "Use its own login" })).toBeTruthy();
  });

  it("says a Remove beside Antigravity's kept Google sign-in takes back only the Vertex AI login Switch gave", async () => {
    const calls = answer({
      "GET /management/controllers": [
        200,
        [await box({ antigravity_vertex: true }, [report("antigravity", { auth_source: "local" })])],
      ],
      "GET /management/controllers/cloud-1/provider-logins": [
        200,
        [{ provider: "antigravity", revision: 1, key_id: "k1", updated_at: "2026-12-01T10:00:00Z" }],
      ],
      "DELETE /management/controllers/cloud-1/provider-logins/antigravity": [200, { ok: true }],
      "GET /management/providers": [200, { providers: [servedProvider("antigravity", "Antigravity")] }],
      "GET /hosted-machines": [200, { available: true, machines: [] }],
    });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Remove Antigravity's login from Switch Cloud" }));
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByText(
        "This takes back the login Switch gave Antigravity, which it isn’t using. Antigravity keeps its own sign-in on Switch Cloud, so its agents keep working; Remove again to sign that out.",
      ),
    ).toBeTruthy();
    expect(within(dialog).queryByText(/stop working/)).toBeNull();
    fireEvent.click(within(dialog).getByRole("button", { name: "Remove login" }));
    await waitFor(() =>
      expect(calls.filter((call) => call.method === "DELETE").map((call) => call.path)).toEqual([
        "/management/controllers/cloud-1/provider-logins/antigravity",
      ]),
    );
  });

  it("offers Antigravity a Vertex AI login at global only on a box that runs it on one, and none on another, and never a sign-in file", async () => {
    for (const antigravity_vertex of [true, false]) {
      answer({
        "GET /management/controllers": [
          200,
          [await box({ antigravity_vertex }, [report("antigravity", { auth: "missing", auth_source: null })])],
        ],
        "GET /management/controllers/cloud-1/provider-logins": [200, []],
        "GET /management/providers": [200, { providers: [servedProvider("antigravity", "Antigravity")] }],
        "GET /hosted-machines": [200, { available: true, machines: [] }],
      });
      renderPage();

      await waitFor(
        () => fireEvent.click(within(providerRow("Antigravity")).getByRole("button", { name: /^Sign in$/ })),
        { timeout: 5000 },
      );
      const vertex = screen.queryByLabelText("Vertex AI", { selector: "button" });
      // agy reads no sign-in file, so a box is never given one.
      expect(screen.queryByLabelText("Sign-in file", { selector: "button" })).toBeNull();
      expect(screen.queryByText(/acp_token\.json/)).toBeNull();
      if (antigravity_vertex) {
        expect(vertex).toBeTruthy();
        fireEvent.click(vertex!);
        const region = screen.getByLabelText("Region") as HTMLInputElement;
        expect(region.disabled).toBe(true);
        expect(region.value).toBe("global");
        expect(
          screen.getByText(
            "Antigravity on Switch Cloud runs on Vertex AI at location global only, where Google serves its Gemini models.",
          ),
        ).toBeTruthy();
      } else {
        expect(vertex, "no Vertex AI login on a box that can't run it").toBeNull();
      }
      cleanup();
      providersQueryClient.clear();
    }
  });

  it("says the box login the box reported a provider runs on, past a refused first one", async () => {
    answer({
      "GET /management/controllers": [200, [await box({}, REFUSED_ANTHROPIC)]],
      "GET /management/controllers/cloud-1/provider-logins": [200, LISTED],
      "GET /management/providers": [200, BOX_PROVIDERS],
      "GET /hosted-machines": [200, { available: true, machines: [] }],
    });
    renderPage();

    await waitFor(() => expect(providerRow("Goose").textContent).toContain("Box's Amazon Bedrock login"));
    expect(providerRow("Goose").textContent).not.toContain("Anthropic");
    expect(providerRow("Claude Code").textContent).toContain("Sign-in expired");
    expect(within(providerRow("Claude Code")).getByTitle(/^The box's Anthropic login didn't work/)).toBeTruthy();
    expect(providerRow("Claude Code").textContent).not.toContain("Box's");
  });

  it("names on removal the providers the box reported using that login", async () => {
    answer({
      "GET /management/controllers": [200, [await box({}, REFUSED_ANTHROPIC)]],
      "GET /management/controllers/cloud-1/provider-logins": [200, LISTED],
      "GET /management/providers": [200, BOX_PROVIDERS],
      "GET /hosted-machines": [200, { available: true, machines: [] }],
    });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Remove the Amazon Bedrock model login from Switch Cloud" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog.textContent).toContain("This signs out Goose on Switch Cloud");
    expect(dialog.textContent).not.toContain("No provider");
    expect(dialog.textContent).not.toContain("Claude Code");
  });

  it("lists the box's model logins, and says on each provider row which one it uses", async () => {
    answer({
      "GET /management/controllers": [200, [await box()]],
      "GET /management/controllers/cloud-1/provider-logins": [200, LISTED],
      "GET /management/providers": [200, BOX_PROVIDERS],
      "GET /hosted-machines": [200, { available: true, machines: [] }],
    });
    renderPage();

    const section = await screen.findByRole("region", { name: "Model logins" });
    await waitFor(() => expect(within(section).getAllByRole("listitem")).toHaveLength(2));
    const [first, second] = within(section).getAllByRole("listitem");
    expect(first.textContent).toContain("Anthropic");
    expect(first.textContent).toContain("Revision 2");
    expect(second.textContent).toContain("Amazon Bedrock");
    await waitFor(() => expect(providerRow("Claude Code").textContent).toContain("Box's Anthropic login"));
    expect(providerRow("Goose").textContent).toContain("Box's Anthropic login");
    // A label short enough for its column, said in full on hover.
    expect(within(providerRow("Goose")).getByTitle("Uses the box's Anthropic login").textContent).toBe(
      "Box's Anthropic login",
    );
    // Signed in through the box's login, a provider can still be given its own, which comes first.
    expect(within(providerRow("Goose")).getByRole("button", { name: "Use its own login" })).toBeTruthy();
    expect(within(providerRow("Goose")).queryByRole("button", { name: /^Sign in$/ })).toBeNull();
  });

  it("says a provider with its own login uses that, not the box's", async () => {
    answer({
      "GET /management/controllers": [200, [await box()]],
      "GET /management/controllers/cloud-1/provider-logins": [
        200,
        [...LISTED, { provider: "goose", revision: 1, key_id: "k1", updated_at: "2026-12-03T10:00:00Z" }],
      ],
      "GET /management/providers": [200, BOX_PROVIDERS],
      "GET /hosted-machines": [200, { available: true, machines: [] }],
    });
    renderPage();

    await waitFor(() => expect(providerRow("Claude Code").textContent).toContain("Box's Anthropic login"));
    expect(providerRow("Goose").textContent).toContain("Given through Switch");
    expect(screen.getByRole("button", { name: "Remove Goose's login from Switch Cloud" })).toBeTruthy();
  });

  it("says on removing a provider's own login that a box login that fits takes over, if one does", async () => {
    const own = (provider: string) => ({ provider, revision: 1, key_id: "k1", updated_at: "2026-12-03T10:00:00Z" });
    answer({
      "GET /management/controllers": [
        200,
        [await box({}, [report("claude", { auth_source: "sealed" }), report("goose", { auth_source: "sealed" })])],
      ],
      "GET /management/controllers/cloud-1/provider-logins": [200, [LISTED[1], own("claude"), own("goose")]],
      "GET /management/providers": [200, BOX_PROVIDERS],
      "GET /hosted-machines": [200, { available: true, machines: [] }],
    });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Remove Goose's login from Switch Cloud" }));
    let dialog = await screen.findByRole("dialog");
    expect(dialog.textContent).toContain("Goose agents on Switch Cloud switch to the box’s Amazon Bedrock login.");
    expect(dialog.textContent).not.toContain("stop working");
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    // Claude Code takes only the box's Anthropic login, which it doesn't have.
    fireEvent.click(screen.getByRole("button", { name: "Remove Claude Code's login from Switch Cloud" }));
    dialog = await screen.findByRole("dialog");
    expect(dialog.textContent).toContain(
      "Claude Code agents on Switch Cloud stop working until you give it a login again.",
    );
  });

  it("adds a model login sealed in the browser for the box, under its model provider", async () => {
    const calls = answer({
      "GET /management/controllers": [200, [await box()]],
      "GET /management/controllers/cloud-1/provider-logins": [200, []],
      "GET /management/providers": [200, BOX_PROVIDERS],
      "GET /hosted-machines": [200, { available: true, machines: [] }],
      "PUT /management/controllers/cloud-1/provider-logins/model%3Aanthropic": [200, { operation: { id: "op21" } }],
      "GET /management/operations": [200, [{ id: "op21", state: "succeeded", result: { outcome: "ok" } }]],
    });
    renderPage();

    const section = await screen.findByRole("region", { name: "Model logins" });
    expect(await within(section).findByText("No model login yet.")).toBeTruthy();
    fireEvent.click(within(section).getByRole("button", { name: "Add a model login" }));
    const form = within(section).getByRole("group", { name: "" });
    expect(within(form).getByRole("combobox", { name: "Model provider" }).textContent).toContain("Anthropic");
    expect(within(form).queryByLabelText("Endpoint")).toBeNull();
    fireEvent.change(within(form).getByLabelText("API key", { selector: "input" }), {
      target: { value: "sk-ant-not-real" },
    });
    fireEvent.change(within(form).getByLabelText("Model"), { target: { value: "claude-sonnet-5" } });
    fireEvent.click(within(form).getByRole("button", { name: "Sign in" }));

    expect(await screen.findByText(/Switch Cloud has the login/)).toBeTruthy();
    const given = calls.find((call) => call.method === "PUT");
    expect(given?.path).toBe("/management/controllers/cloud-1/provider-logins/model%3Aanthropic");
    expect(JSON.stringify(given?.body)).not.toContain("sk-ant-not-real");
  });

  it("says in the model login form that Antigravity uses a Vertex AI login only at global, on a box that runs it so", async () => {
    for (const antigravity_vertex of [true, false]) {
      answer({
        "GET /management/controllers": [200, [await box({ antigravity_vertex })]],
        "GET /management/controllers/cloud-1/provider-logins": [200, []],
        "GET /management/providers": [
          200,
          { providers: [...BOX_PROVIDERS.providers, servedProvider("antigravity", "Antigravity")] },
        ],
        "GET /hosted-machines": [200, { available: true, machines: [] }],
      });
      renderPage();

      const section = await screen.findByRole("region", { name: "Model logins" });
      fireEvent.click(await within(section).findByRole("button", { name: "Add a model login" }));
      const note = within(section).queryByText(/Antigravity on Switch Cloud runs on Vertex AI at location global only/);
      expect(Boolean(note), String(antigravity_vertex)).toBe(antigravity_vertex);
      cleanup();
      providersQueryClient.clear();
    }
  });

  it("offers no model login form before the server's providers are read, nor without a sealing key", async () => {
    answer({
      "GET /management/controllers": [200, [await box()]],
      "GET /management/controllers/cloud-1/provider-logins": [200, []],
      "GET /management/providers": [500, { detail: "down" }],
      "GET /hosted-machines": [200, { available: true, machines: [] }],
    });
    renderPage();
    let section = await screen.findByRole("region", { name: "Model logins" });
    expect(await within(section).findByText("No model login yet.")).toBeTruthy();
    expect(within(section).queryByRole("button", { name: "Add a model login" })).toBeNull();
    cleanup();
    providersQueryClient.clear();

    answer({
      "GET /management/controllers": [200, [await box({ public_key: null })]],
      "GET /management/controllers/cloud-1/provider-logins": [200, []],
      "GET /management/providers": [200, BOX_PROVIDERS],
      "GET /hosted-machines": [200, { available: true, machines: [] }],
    });
    renderPage();
    section = await screen.findByRole("region", { name: "Model logins" });
    expect(await within(section).findByText("No model login yet.")).toBeTruthy();
    expect(within(section).queryByRole("button", { name: "Add a model login" })).toBeNull();
  });

  it("removes a model login once confirmed, naming the providers it signs out", async () => {
    const calls = answer({
      "GET /management/controllers": [200, [await box()]],
      "GET /management/controllers/cloud-1/provider-logins": [[200, LISTED], [200, LISTED.slice(1)]],
      "DELETE /management/controllers/cloud-1/provider-logins/model%3Aanthropic": [200, { ok: true }],
      "GET /management/providers": [200, BOX_PROVIDERS],
      "GET /hosted-machines": [200, { available: true, machines: [] }],
    });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Remove the Anthropic model login from Switch Cloud" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Remove Switch Cloud’s Anthropic login?")).toBeTruthy();
    expect(dialog.textContent).toContain("This signs out Claude Code on Switch Cloud");
    expect(dialog.textContent).toContain("Goose moves to the box's Amazon Bedrock login.");
    expect(calls.some((call) => call.method === "DELETE")).toBe(false);
    fireEvent.click(within(dialog).getByRole("button", { name: "Remove login" }));

    await waitFor(() =>
      expect(calls.filter((call) => call.method === "DELETE").map((call) => call.path)).toEqual([
        "/management/controllers/cloud-1/provider-logins/model%3Aanthropic",
      ]),
    );
  });

  it("shows no model logins with the flag off, on a box that doesn't take them, or on another device", async () => {
    const routes = async (controllers: Controller[]) => ({
      "GET /management/controllers": [200, controllers] as [number, unknown],
      "GET /management/controllers/cloud-1/provider-logins": [200, LISTED] as [number, unknown],
      "GET /management/controllers/laptop/provider-logins": [200, LISTED] as [number, unknown],
      "GET /management/providers": [200, BOX_PROVIDERS] as [number, unknown],
      "GET /hosted-machines": [200, { available: true, machines: [] }] as [number, unknown],
    });
    for (const [features, controllers] of [
      [ALL_OFF, [await box()]],
      [EXPERIMENTAL_ON, [await box({ model_logins: false })]],
      [EXPERIMENTAL_ON, [await box({ model_logins: undefined })]],
      [EXPERIMENTAL_ON, [{ ...(await box()), id: "laptop", name: "laptop", kind: "daemon" }]],
    ] as const) {
      signedInAs("member", features);
      answer(await routes([...controllers]));
      renderPage();
      await waitFor(() => expect(providerRow("Claude Code").textContent).toContain("Signed in"));
      expect(screen.queryByRole("region", { name: "Model logins" })).toBeNull();
      expect(providerRow("Claude Code").textContent).not.toContain("Box's");
      cleanup();
      providersQueryClient.clear();
    }
  });
});

describe("AIProvidersPage: Claude Code's Amazon Bedrock login", () => {
  const withBedrock = () => {
    const served = servedProvider("claude", "Claude Code");
    const kinds = [...served.login_kinds.filter((kind) => kind !== "bedrock"), "bedrock" as const];
    return {
      providers: [
        {
          ...served,
          login_kinds: kinds,
          cloud: served.cloud && {
            ...served.cloud,
            login_kinds: [...served.cloud.login_kinds.filter((kind) => kind !== "bedrock"), "bedrock" as const],
          },
        },
      ],
    };
  };

  beforeEach(() => vi.stubGlobal("isSecureContext", true));

  afterEach(() => {
    cleanup();
    providersQueryClient.clear();
    vi.unstubAllGlobals();
  });

  it.each([
    ["a device", "laptop", "daemon"],
    ["Switch Cloud", "cloud-1", "ec2"],
  ] as const)("gives Claude Code on %s a Bedrock API key and its region, sealed in the browser", async (_where, id, kind) => {
    signedInAs("member", EXPERIMENTAL_ON);
    const calls = answer({
      "GET /management/controllers": [
        200,
        [
          device(id, [report("claude", { auth: "missing" })], {
            kind,
            public_key: await sealingKey(),
            browser_sign_in: false,
          }),
        ],
      ],
      "GET /management/providers": [200, withBedrock()],
      "GET /hosted-machines": [200, { available: kind === "ec2", machines: [] }],
      [`PUT /management/controllers/${id}/provider-logins/claude`]: [200, { operation: { id: "op31" } }],
      "GET /management/operations": [200, [{ id: "op31", state: "succeeded", result: { outcome: "ok" } }]],
    });
    renderPage();

    await waitFor(() => fireEvent.click(within(providerRow("Claude Code")).getByRole("button", { name: /^Sign in$/ })), {
      timeout: 5000,
    });
    const form = screen.getByRole("group", { name: "" });
    fireEvent.click(within(form).getByLabelText("Amazon Bedrock", { selector: "button" }));
    expect(within(form).getByText(/signs in to Amazon Bedrock with a Bedrock API key/)).toBeTruthy();
    fireEvent.change(within(form).getByLabelText("Bedrock API key", { selector: "input" }), {
      target: { value: "bedrock-key-not-real" },
    });
    fireEvent.change(within(form).getByLabelText("AWS region"), { target: { value: "eu-central-1" } });
    fireEvent.click(within(form).getByRole("button", { name: "Sign in" }));

    expect(await screen.findByText(/Claude Code signs in on/)).toBeTruthy();
    const given = calls.find((call) => call.method === "PUT");
    expect(JSON.stringify(given?.body)).not.toContain("bedrock-key-not-real");
  });

  it("offers Claude Code's Vertex AI login both ways, and gives the person's own Google sign-in, saying what it gives", async () => {
    signedInAs("member", ALL_OFF);
    const calls = answer({
      "GET /management/controllers": [
        200,
        [
          device("laptop", [report("claude", { auth: "missing" })], {
            public_key: await sealingKey(),
            browser_sign_in: false,
          }),
        ],
      ],
      "GET /management/providers": [200, withBedrock()],
      "GET /hosted-machines": [200, { available: false, machines: [] }],
      "PUT /management/controllers/laptop/provider-logins/claude": [200, { operation: { id: "op32" } }],
      "GET /management/operations": [200, [{ id: "op32", state: "succeeded", result: { outcome: "ok" } }]],
    });
    renderPage();

    await waitFor(() => fireEvent.click(within(providerRow("Claude Code")).getByRole("button", { name: /^Sign in$/ })), {
      timeout: 5000,
    });
    const form = screen.getByRole("group", { name: "" });
    fireEvent.click(within(form).getByLabelText("Vertex AI", { selector: "button" }));
    const sources = within(form).getByRole("group", { name: "Google credential" });
    expect(within(sources).getAllByRole("button").map((each) => each.textContent)).toEqual([
      "Service account key (recommended)",
      "Your Google Cloud sign-in",
    ]);
    fireEvent.click(within(sources).getByRole("button", { name: "Your Google Cloud sign-in" }));
    expect(within(form).getByText(/This gives laptop all of your Google Cloud access/)).toBeTruthy();
    expect(within(form).getByText(/application_default_credentials\.json/)).toBeTruthy();
    fireEvent.change(within(form).getByLabelText("Google sign-in"), {
      target: {
        value: JSON.stringify({
          type: "authorized_user",
          client_id: "a",
          client_secret: "b",
          refresh_token: "google-token-not-real",
        }),
      },
    });
    fireEvent.change(within(form).getByLabelText("Google Cloud project"), { target: { value: "acme-ai" } });
    fireEvent.click(within(form).getByRole("button", { name: "Sign in" }));

    expect(await screen.findByText(/Claude Code signs in on/)).toBeTruthy();
    const given = calls.find((call) => call.method === "PUT");
    expect(given).toBeTruthy();
    expect(JSON.stringify(given?.body)).not.toContain("google-token-not-real");
  });

  it("is not offered with the flag off", async () => {
    signedInAs("member", ALL_OFF);
    answer({
      "GET /management/controllers": [
        200,
        [
          device("laptop", [report("claude", { auth: "missing" })], {
            public_key: await sealingKey(),
            browser_sign_in: false,
          }),
        ],
      ],
      "GET /management/providers": [200, withBedrock()],
      "GET /hosted-machines": [200, { available: false, machines: [] }],
    });
    renderPage();

    await waitFor(() => fireEvent.click(within(providerRow("Claude Code")).getByRole("button", { name: /^Sign in$/ })));
    const form = screen.getByRole("group", { name: "" });
    expect(within(form).queryByLabelText("Amazon Bedrock", { selector: "button" })).toBeNull();
    expect(within(form).getByLabelText("Vertex AI", { selector: "button" })).toBeTruthy();
  });
});

describe("cloudRestLabel", () => {
  const asleep = {
    state: "stopped",
    desired_state: "stopped",
    sleeping: true,
    stopped_by_admin: false,
    error_code: null,
    retain_until: null,
    backend: "box",
    start: null,
  } as unknown as CloudMachine;
  const starting = { ...asleep, state: "provisioning", desired_state: "running", sleeping: false } as CloudMachine;

  it("says asleep for a box that slept, and waking up once it was asked to run again", () => {
    expect(cloudRestLabel(asleep)).toMatch(/^Asleep/);
    expect(cloudRestLabel({ ...starting, state: "stopped" } as CloudMachine)).toMatch(/^Waking up/);
    expect(
      cloudRestLabel({ ...starting, start: { kind: "wake", since: null, waiting_for_room: false } } as CloudMachine),
    ).toMatch(/^Waking up/);
  });

  it("says neither for a first start, a box waiting for room, a v1 machine, one in error, or one that is up", () => {
    const first = { kind: "first", since: null, waiting_for_room: false };
    const noRoom = { kind: "wake", since: null, waiting_for_room: true };
    expect(cloudRestLabel({ ...starting, start: first } as CloudMachine)).toBeNull();
    expect(cloudRestLabel({ ...starting, start: noRoom } as CloudMachine)).toBeNull();
    expect(cloudRestLabel({ ...starting, backend: "vm" } as CloudMachine)).toBeNull();
    expect(cloudRestLabel({ ...asleep, state: "error" } as CloudMachine)).toBeNull();
    expect(cloudRestLabel({ ...asleep, stopped_by_admin: true } as CloudMachine)).toBeNull();
    expect(cloudRestLabel({ ...asleep, desired_state: "deleted" } as CloudMachine)).toBeNull();
    expect(cloudRestLabel({ ...starting, state: "ready" } as CloudMachine)).toBeNull();
    expect(cloudRestLabel(undefined)).toBeNull();
  });
});
