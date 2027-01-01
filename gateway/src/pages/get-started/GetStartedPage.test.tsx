import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { userEvent } from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CloudMachine } from "@switch-console/switch-client/contracts/cloud-machines";
import type { Controller, ManagedAgent } from "@switch-console/switch-client/contracts/management";
import { GET_SWITCH_CONSOLE_URL } from "../templates/OpenInConsoleDialog";
import { report } from "../../telemetry/report";
import { MANAGED_AGENTS_QUERY_KEY } from "./buddyPresence";
import GetStartedPage, { startDecision } from "./GetStartedPage";
import type { CloudSnapshot } from "./useCloudDevice";
import { preferReducedMotion } from "../../test/reducedMotion";
import { servedProvider } from "../../test/servedProviders";

/** What buddy asks on the page getting started opens on. */
const PROVIDER_ASK = "To start things off, let’s set up an AI provider for me!";

const auth = vi.hoisted(() => ({ refresh: vi.fn() }));
vi.mock("../../data/AuthContext", () => ({
  useAuth: () => ({
    user: { id: "me", name: "Ada Lovelace", email: "ada@example.com" },
    session: { tenant: { id: "t1" } },
    refresh: auth.refresh,
    linkNotice: null,
    dismissLinkNotice: vi.fn(),
  }),
}));

const device = vi.hoisted(() => ({
  snapshot: null as CloudSnapshot | null,
  listeners: new Set<() => void>(),
  refresh: vi.fn(),
  error: null as string | null,
  limited: false,
}));
vi.mock("./useCloudDevice", async (importOriginal) => {
  const { useSyncExternalStore } = await import("react");
  return {
    ...(await importOriginal<typeof import("./useCloudDevice")>()),
    useCloudDevice: () => ({
      snapshot: useSyncExternalStore(
        (listener) => {
          device.listeners.add(listener);
          return () => device.listeners.delete(listener);
        },
        () => device.snapshot,
      ),
      error: device.error,
      limited: device.limited,
      refresh: device.refresh,
    }),
  };
});

const management = vi.hoisted(() => ({
  browserSignIn: vi.fn(),
}));
const managementClient = vi.hoisted(() => ({
  controllers: vi.fn(),
  providers: vi.fn(),
  cloudMachineLifecycle: vi.fn(),
  startBrowserSignIn: vi.fn(),
  sendSignInCode: vi.fn(),
}));
vi.mock("../../data/clients", () => ({ managementClient }));

/** What the server lists by default, in its order. */
const SERVER_PROVIDERS = [
  ["claude", "Claude Code"],
  ["codex", "Codex"],
  ["opencode", "OpenCode"],
  ["antigravity", "Antigravity"],
  ["cursor", "Cursor CLI"],
  ["kiro", "Kiro CLI"],
].map(([id, label]) => servedProvider(id, label));
vi.mock("../../data/management", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../data/management")>()),
  ...management,
}));

function setDevice(snapshot: CloudSnapshot | null) {
  act(() => {
    device.snapshot = snapshot;
    for (const listener of device.listeners) listener();
  });
}

function setControllers(controllers: Controller[]) {
  managementClient.controllers.mockResolvedValue(controllers);
}

const onboarding = vi.hoisted(() => ({
  giveMachineLogin: vi.fn(),
  loginOutcome: vi.fn(),
  createBuddy: vi.fn(),
  welcomeChat: vi.fn(),
  startOver: vi.fn(),
}));
vi.mock("./onboarding", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./onboarding")>()),
  ...onboarding,
}));

const codexKey = vi.hoisted(() => ({ connectOpenAiKey: vi.fn(), removeOpenAiKey: vi.fn() }));
vi.mock("./codex-key", () => codexKey);

/** A device reporting Codex signed in with an API key given through Switch, beside Claude. */
function codexConnected(): Controller {
  const base = controller("missing");
  return {
    ...base,
    status: {
      providers: [
        ...base.status!.providers,
        { provider: "codex", installed: true, auth: "ok", auth_source: "sealed" },
      ],
    },
  } as unknown as Controller;
}

const api = vi.hoisted(() => ({ fetchAuthConfig: vi.fn() }));
vi.mock("../../data/signIn", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../data/signIn")>()),
  fetchAuthConfig: api.fetchAuthConfig,
}));

vi.mock("../../telemetry/report");

function machine(overrides: Partial<CloudMachine> = {}): CloudMachine {
  return {
    machine_id: "m1",
    state: "ready",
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
    controller_id: "c1",
    ...overrides,
  };
}

function controller(auth: "ok" | "missing" | "expired", problem?: string): Controller {
  return {
    id: "c1",
    state: "online",
    status: {
      providers: [
        {
          provider: "claude",
          installed: true,
          auth,
          auth_source: auth === "missing" ? null : "sealed",
          auth_problem: problem,
        },
      ],
    },
    public_key: { alg: "x25519", key: "k", key_id: "id" },
    browser_sign_in: true,
  } as unknown as Controller;
}

/** A device that reports `installed` installed, none signed in. */
function reporting(installed: string[]): Controller {
  const reported = controller("missing");
  return {
    ...reported,
    status: {
      providers: installed.map((provider) => ({
        provider,
        installed: true,
        auth: "missing",
        auth_source: null,
      })),
    },
  } as unknown as Controller;
}

function snapshot(overrides: Partial<CloudSnapshot> = {}): CloudSnapshot {
  return {
    available: true,
    machine: machine(),
    controller: controller("missing"),
    agents: [],
    boxElsewhere: false,
    ...overrides,
  };
}

const buddy = {
  agent_id: "a1",
  name: "switch-buddy-ada-lovelace",
  template: { id: "official:switch-buddy", key: "buddy" },
} as unknown as ManagedAgent;

function Where() {
  const location = useLocation();
  return <span data-testid="where">{location.pathname + location.search}</span>;
}

function renderPage(entry = "/get-started") {
  return render(
    <MemoryRouter initialEntries={[entry]}>
      <Routes>
        <Route path="/get-started" element={<GetStartedPage />} />
        <Route path="*" element={null} />
      </Routes>
      <Where />
    </MemoryRouter>,
  );
}

async function pickClaudeWithToken(token: string) {
  await screen.findByText(PROVIDER_ASK);
  fireEvent.click(screen.getByRole("button", { name: /Claude/, pressed: false }));
  fireEvent.click(screen.getByLabelText("Setup token"));
  fireEvent.change(screen.getByPlaceholderText("Setup token"), { target: { value: token } });
  fireEvent.click(screen.getByRole("button", { name: "Start with Claude Code" }));
}

beforeEach(() => {
  preferReducedMotion();
  device.error = null;
  device.limited = false;
  device.snapshot = snapshot();
  managementClient.controllers.mockResolvedValue([]);
  managementClient.providers.mockResolvedValue(SERVER_PROVIDERS);
  onboarding.welcomeChat.mockResolvedValue({ roomId: "r1", created: true });
  api.fetchAuthConfig.mockResolvedValue({ test_account_reset_enabled: false });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("GetStartedPage", () => {
  it("opens on choosing an AI provider, and asks nothing about the device", async () => {
    device.snapshot = snapshot({ machine: machine({ state: "provisioning" }), controller: null });
    renderPage();
    expect(await screen.findByText(PROVIDER_ASK)).toBeTruthy();
    expect(screen.queryByText(/device/i)).toBeNull();
  });

  it("shows the AI providers while the cloud box is still getting ready, leaving the wait to setting up", async () => {
    device.snapshot = snapshot({
      machine: machine({
        backend: "box",
        state: "provisioning",
        start: { kind: "first", since: new Date().toISOString(), waiting_for_room: false, from_pool: true },
      }),
      controller: null,
    });
    renderPage();
    expect(await screen.findByText(PROVIDER_ASK)).toBeTruthy();
    expect(screen.getByRole("button", { name: /Claude/, pressed: false })).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "Setting up your Switch Cloud" })).toBeNull();
  });

  it("holds the login until the device runs, then gives it and waits for it to sign in", async () => {
    device.snapshot = snapshot({ machine: machine({ state: "provisioning" }), controller: null });
    onboarding.giveMachineLogin.mockResolvedValue("op1");
    onboarding.loginOutcome.mockResolvedValue({ state: "succeeded" });
    onboarding.createBuddy.mockResolvedValue({ agentId: "a1", name: buddy.name });
    renderPage();
    await pickClaudeWithToken("sk-ant-oat");
    const stages = await screen.findByRole("status", { name: "Setting up switch-buddy…" });
    expect(stages.querySelector('[data-state="current"]')?.textContent).toBe(
      "Getting Switch Cloud ready",
    );
    expect(onboarding.giveMachineLogin).not.toHaveBeenCalled();

    setDevice(snapshot());
    await waitFor(() =>
      expect(onboarding.giveMachineLogin).toHaveBeenCalledWith(
        expect.objectContaining({ id: "c1" }),
        "claude",
        { kind: "setup-token", credential: "sk-ant-oat" },
      ),
    );
    expect(stages.querySelector('[data-state="current"]')?.textContent).toBe("Connecting Claude Code");

    setDevice(snapshot({ controller: controller("ok") }));
    await waitFor(() =>
      expect(onboarding.createBuddy).toHaveBeenCalledWith({
        controllerId: "c1",
        provider: "claude",
        person: { name: "Ada Lovelace", email: "ada@example.com" },
      }),
    );
    // buddy says it is ready for a moment before its chat opens.
    await waitFor(
      () => expect(screen.getByTestId("where").textContent).toBe("/chats/agents/a1?chat=r1"),
      { timeout: 3000 },
    );
    expect(onboarding.welcomeChat).toHaveBeenCalledWith({
      agentId: "a1",
      agentName: buddy.name,
    });
  });

  it("signs Claude Code in with a browser on Switch Cloud once it has started", async () => {
    device.snapshot = snapshot({ machine: machine({ state: "provisioning" }), controller: null });
    managementClient.startBrowserSignIn.mockResolvedValue({ id: "op-b" });
    management.browserSignIn.mockResolvedValue({ state: "starting" });
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    fireEvent.click(screen.getByRole("button", { name: /Claude/, pressed: false }));
    expect(screen.getByLabelText("Sign in with browser").getAttribute("aria-pressed")).toBe("true");
    fireEvent.click(screen.getByRole("button", { name: "Sign in with Claude" }));

    expect(await screen.findByText(/Waiting for Switch Cloud to start…/)).toBeTruthy();
    expect(managementClient.startBrowserSignIn).not.toHaveBeenCalled();

    setDevice(snapshot());
    await waitFor(() => expect(managementClient.startBrowserSignIn).toHaveBeenCalledWith("c1", "claude", undefined));
    expect(screen.queryByText(/Waiting for Switch Cloud to start…/)).toBeNull();
  });

  it("offers a browser sign-in on Switch Cloud for every provider it carries but OpenCode", async () => {
    device.snapshot = snapshot({ controller: reporting(["codex", "opencode", "cursor", "antigravity"]) });
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    fireEvent.click(await screen.findByRole("button", { name: /Codex/, pressed: false }));
    expect(screen.getByLabelText("Sign in with browser").getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByRole("button", { name: "Sign in with ChatGPT" })).toBeTruthy();
    expect(screen.getByLabelText("API key")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "All providers" }));
    // OpenCode takes an OpenCode Go key, first, or a model provider's key; Cursor and
    // Antigravity only their browser sign-in.
    fireEvent.click(await screen.findByRole("button", { name: /OpenCode/, pressed: false }));
    expect(screen.queryByLabelText("Sign in with browser")).toBeNull();
    expect(screen.queryByLabelText("Sign-in file")).toBeNull();
    expect(screen.getByRole("button", { name: "OpenCode Go API key", pressed: true })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Model provider key", pressed: false })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "All providers" }));
    for (const [name, hint] of [
      [/Cursor CLI/, /Sign in with your Cursor account/],
      [/Antigravity/, /Sign in with your Google account/],
    ] as const) {
      fireEvent.click(await screen.findByRole("button", { name, pressed: false }));
      expect(screen.getByText(hint)).toBeTruthy();
      expect(screen.queryByLabelText("Sign-in file")).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "All providers" }));
    }
  });

  it("asks for a Grok or Cursor account where the server names Cursor Grok Build (grok_build)", async () => {
    managementClient.providers.mockResolvedValue(
      SERVER_PROVIDERS.map((provider) =>
        provider.id === "cursor"
          ? {
              ...provider,
              label: "Grok Build (formerly Cursor)",
              browser_sign_in: { account: "Grok or Cursor" },
            }
          : provider,
      ),
    );
    device.snapshot = snapshot({ controller: reporting(["codex", "cursor"]) });
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    fireEvent.click(await screen.findByRole("button", { name: /Grok Build/, pressed: false }));
    expect(screen.getByText(/Sign in with your Grok or Cursor account/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Sign in with Grok or Cursor" })).toBeTruthy();
  });

  it("says nothing is starting while Switch Cloud sleeps or an administrator stopped it", async () => {
    device.snapshot = snapshot({ machine: machine({ state: "stopped", sleeping: true }), controller: null });
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    expect((screen.getByRole("button", { name: /^Claude Code/, pressed: false }) as HTMLButtonElement).disabled).toBe(
      false,
    );
    expect(screen.queryByRole("button", { name: /^Kiro CLI/ })).toBeNull();
    expect(screen.queryByText("Switch Cloud is starting…")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();

    setDevice(snapshot({ machine: machine({ state: "stopped", stopped_by_admin: true }), controller: null }));
    expect(await screen.findByText(/A Switch administrator stopped Switch Cloud/)).toBeTruthy();
    expect(screen.queryByText("Switch Cloud is starting…")).toBeNull();
  });

  it("shows why Switch Cloud could not be had, not spinners", async () => {
    device.snapshot = null;
    device.error = "This server does not support cloud agents.";
    renderPage();
    expect(await screen.findByText("This server does not support cloud agents.")).toBeTruthy();
    expect(await screen.findByText("This server does not support cloud agents.")).toBeTruthy();
    expect(screen.queryByText(/Checking Switch Cloud|Switch Cloud is starting/)).toBeNull();
    expect(screen.queryByRole("button", { name: /^Kiro CLI/ })).toBeNull();
  });

  it("goes back to the providers with the device's reason when the login does not work", async () => {
    onboarding.giveMachineLogin.mockResolvedValue("op1");
    onboarding.loginOutcome.mockResolvedValue({
      state: "failed",
      message: "That token was refused.",
    });
    renderPage();
    await pickClaudeWithToken("bad");
    expect(await screen.findByText("That token was refused.", {}, { timeout: 4000 })).toBeTruthy();
    expect(screen.getByText(PROVIDER_ASK)).toBeTruthy();
    expect(onboarding.createBuddy).not.toHaveBeenCalled();
  });

  it("says why a login did not work with its provider alone, and not after choosing another", async () => {
    onboarding.giveMachineLogin.mockResolvedValue("op1");
    onboarding.loginOutcome.mockResolvedValue({ state: "failed", message: "That token was refused." });
    renderPage();
    await pickClaudeWithToken("bad");
    expect(await screen.findByText("That token was refused.", {}, { timeout: 4000 })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Sign in with Claude" })).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "All providers" }));
    expect(screen.queryByText("That token was refused.")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Codex/, pressed: false }));
    expect(screen.queryByText("That token was refused.")).toBeNull();
  });

  it("offers no Finish later outside test servers", async () => {
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    await waitFor(() => expect(api.fetchAuthConfig).toHaveBeenCalled());
    expect(screen.queryByRole("button", { name: "Finish later" })).toBeNull();
  });

  it("asks only for a browser sign-in with the account it signs in with", async () => {
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    fireEvent.click(screen.getByRole("button", { name: /Claude/, pressed: false }));
    expect(screen.getByText("Sign in with your Claude account")).toBeTruthy();
    expect(screen.queryByText(/Your device runs the sign-in/)).toBeNull();
    expect(screen.getByRole("button", { name: "Sign in with Claude" })).toBeTruthy();
  });

  it("goes back from setting up to the providers", async () => {
    device.snapshot = snapshot({ machine: machine({ state: "provisioning" }), controller: null });
    renderPage();
    await pickClaudeWithToken("sk-ant-oat");
    await screen.findByRole("status", { name: "Setting up switch-buddy…" });
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByText(PROVIDER_ASK)).toBeTruthy();
    expect(screen.getByRole("button", { name: /Claude/, pressed: false })).toBeTruthy();
    expect(onboarding.giveMachineLogin).not.toHaveBeenCalled();
  });

  it("shows why the server refuses to start a stopped device, and asks again on Try again", async () => {
    device.snapshot = snapshot({
      machine: machine({ state: "stopped", desired_state: "stopped", stop_reason: "owner" }),
      controller: null,
    });
    managementClient.cloudMachineLifecycle.mockRejectedValue(
      new Error("This server does not support cloud agents."),
    );
    renderPage();
    await pickClaudeWithToken("sk-ant-oat");
    expect(
      await screen.findByText("This server does not support cloud agents."),
    ).toBeTruthy();
    expect(managementClient.cloudMachineLifecycle).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(managementClient.cloudMachineLifecycle).toHaveBeenCalledTimes(2));
    expect(managementClient.cloudMachineLifecycle).toHaveBeenLastCalledWith("m1", "start", 1);
  });

  it("starts with the provider the device is already signed in to", async () => {
    device.snapshot = snapshot({ controller: controller("ok") });
    onboarding.createBuddy.mockResolvedValue({ agentId: "a1", name: buddy.name });
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /Signed in on Switch Cloud/ }));
    fireEvent.click(screen.getByRole("button", { name: "Start with Claude Code" }));
    // buddy says it is ready for a moment before its chat opens.
    await waitFor(
      () => expect(screen.getByTestId("where").textContent).toBe("/chats/agents/a1?chat=r1"),
      { timeout: 3000 },
    );
    expect(onboarding.giveMachineLogin).not.toHaveBeenCalled();
  });

  it("opens the buddy the person already has", async () => {
    device.snapshot = snapshot({ agents: [buddy] });
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Open switch-buddy" }));
    await waitFor(() =>
      expect(screen.getByTestId("where").textContent).toBe("/chats/agents/a1?chat=r1"),
    );
  });

  it("offers Claude's Vertex AI login both ways, and gives a pasted service account key", async () => {
    onboarding.giveMachineLogin.mockResolvedValue("op1");
    onboarding.loginOutcome.mockResolvedValue({ state: "pending" });
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    fireEvent.click(screen.getByRole("button", { name: /Claude/, pressed: false }));
    fireEvent.click(screen.getByRole("button", { name: "Vertex AI" }));
    const sources = screen.getByRole("group", { name: "Google credential" });
    expect(within(sources).getAllByRole("button").map((each) => each.textContent)).toEqual([
      "Service account key (recommended)",
      "Your Google Cloud sign-in",
    ]);
    expect(screen.getByText(/roles\/aiplatform\.user/)).toBeTruthy();
    expect(screen.queryByText(/all of your Google Cloud access/)).toBeNull();
    fireEvent.change(screen.getByLabelText("Google Cloud project"), {
      target: { value: "my-project" },
    });
    const key = {
      type: "service_account",
      client_email: "vertex@my-project.iam.gserviceaccount.com",
      private_key: "not-a-real-key",
    };
    fireEvent.change(screen.getByLabelText("Service account key"), {
      target: { value: JSON.stringify(key) },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start with Claude Code" }));
    await waitFor(() => expect(onboarding.giveMachineLogin).toHaveBeenCalled());
    const login = onboarding.giveMachineLogin.mock.calls[0]![2] as { kind: string; credential: string };
    expect(login.kind).toBe("vertex");
    expect(JSON.parse(login.credential)).toEqual({
      v: 1,
      project: "my-project",
      region: "global",
      credentials: key,
    });
  });

  it("gives Claude an Amazon Bedrock login with its region, and a model only when one is named", async () => {
    onboarding.giveMachineLogin.mockResolvedValue("op1");
    onboarding.loginOutcome.mockResolvedValue({ state: "pending" });
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    fireEvent.click(screen.getByRole("button", { name: /Claude/, pressed: false }));
    fireEvent.click(screen.getByRole("button", { name: "Amazon Bedrock" }));
    fireEvent.change(screen.getByLabelText("Bedrock API key"), { target: { value: " bedrock-key-placeholder " } });
    const start = screen.getByRole("button", { name: "Start with Claude Code" });
    expect((start as HTMLButtonElement).disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("AWS region"), { target: { value: "eu-west-1" } });
    expect(screen.getByText("Left empty, eu.anthropic.claude-opus-5-5 is used.")).toBeTruthy();
    expect(screen.getByLabelText("Model").getAttribute("placeholder")).toBe("eu.anthropic.claude-opus-5-5");
    fireEvent.click(start);
    await waitFor(() => expect(onboarding.giveMachineLogin).toHaveBeenCalled());
    const login = onboarding.giveMachineLogin.mock.calls[0]![2] as { kind: string; credential: string };
    expect(login.kind).toBe("bedrock");
    expect(JSON.parse(login.credential)).toEqual({ v: 1, key: "bedrock-key-placeholder", region: "eu-west-1" });
  });

  it("refuses a Bedrock login for Claude with a region that isn't an AWS region, before sending it", async () => {
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    fireEvent.click(screen.getByRole("button", { name: /Claude/, pressed: false }));
    fireEvent.click(screen.getByRole("button", { name: "Amazon Bedrock" }));
    fireEvent.change(screen.getByLabelText("Bedrock API key"), { target: { value: "bedrock-key-placeholder" } });
    fireEvent.change(screen.getByLabelText("AWS region"), { target: { value: "europe" } });
    fireEvent.change(screen.getByLabelText("Model"), { target: { value: "eu.anthropic.claude-opus-5-5" } });
    fireEvent.click(screen.getByRole("button", { name: "Start with Claude Code" }));
    expect(await screen.findByRole("alert")).toBeTruthy();
    expect(onboarding.giveMachineLogin).not.toHaveBeenCalled();
  });

  it("gives Claude a Vertex AI login from the person's own Google sign-in, picked, and says what it gives", async () => {
    onboarding.giveMachineLogin.mockResolvedValue("op1");
    onboarding.loginOutcome.mockResolvedValue({ state: "pending" });
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    fireEvent.click(screen.getByRole("button", { name: /Claude/, pressed: false }));
    fireEvent.click(screen.getByRole("button", { name: "Vertex AI" }));
    fireEvent.click(screen.getByRole("button", { name: "Your Google Cloud sign-in" }));
    expect(screen.getByRole("note").textContent).toContain(
      "This gives the device all of your Google Cloud access",
    );
    expect(screen.getByText(/application_default_credentials\.json/)).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Google Cloud project"), {
      target: { value: "my-project" },
    });
    const google = {
      type: "authorized_user",
      client_id: "a",
      client_secret: "b",
      refresh_token: "c",
    };
    fireEvent.change(screen.getByLabelText("Google sign-in file"), {
      target: {
        files: [new File([JSON.stringify(google)], "adc.json", { type: "application/json" })],
      },
    });
    await screen.findByText("adc.json");
    fireEvent.click(screen.getByRole("button", { name: "Start with Claude Code" }));
    await waitFor(() => expect(onboarding.giveMachineLogin).toHaveBeenCalled());
    const login = onboarding.giveMachineLogin.mock.calls[0]![2] as {
      kind: string;
      credential: string;
    };
    expect(login.kind).toBe("vertex");
    expect(JSON.parse(login.credential)).toEqual({
      v: 1,
      project: "my-project",
      region: "global",
      credentials: google,
    });
  });

  it("refuses a Google sign-in given as a service account key, saying to choose the person's own sign-in", async () => {
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    fireEvent.click(screen.getByRole("button", { name: /Claude/, pressed: false }));
    fireEvent.click(screen.getByRole("button", { name: "Vertex AI" }));
    fireEvent.change(screen.getByLabelText("Google Cloud project"), {
      target: { value: "my-project" },
    });
    fireEvent.change(screen.getByLabelText("Service account key"), {
      target: {
        value: JSON.stringify({ type: "authorized_user", client_id: "a", client_secret: "b", refresh_token: "c" }),
      },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start with Claude Code" }));
    expect((await screen.findByRole("alert")).textContent).toContain("Choose Your Google Cloud sign-in to give it.");
    expect(onboarding.giveMachineLogin).not.toHaveBeenCalled();
  });

  it("does not carry a key typed for one login into another", async () => {
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    fireEvent.click(screen.getByRole("button", { name: /Claude/, pressed: false }));
    fireEvent.click(screen.getByRole("button", { name: "API key" }));
    fireEvent.change(screen.getByLabelText("API key", { selector: "input" }), { target: { value: "sk-ant-test" } });
    fireEvent.click(screen.getByRole("button", { name: "Vertex AI" }));
    expect((screen.getByLabelText("Service account key") as HTMLTextAreaElement).value).toBe("");
  });

  it("offers Codex on Switch Cloud a ChatGPT sign-in in a browser or an OpenAI API key, as tabs, and no sign-in file", async () => {
    device.snapshot = snapshot({ controller: reporting(["claude", "codex"]) });
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    const card = screen.getByRole("button", { name: /Codex/, pressed: false });
    expect(card.textContent).toMatch(/ChatGPT or an OpenAI API key/);
    fireEvent.click(screen.getByRole("button", { name: "Sign in to Codex" }));
    // The browser sign-in first, the key in a tab of its own.
    const tabs = screen.getByRole("group", { name: "How it signs in" });
    expect(within(tabs).getAllByRole("button").map((each) => each.textContent)).toEqual([
      "Sign in with browser",
      "API key",
    ]);
    expect(screen.getByLabelText("Sign in with browser").getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByText(/Sign in with your ChatGPT account/)).toBeTruthy();
    expect(screen.queryByText("Connect Codex with an API key")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Sign in with ChatGPT" }));
    await waitFor(() => expect(managementClient.startBrowserSignIn).toHaveBeenCalledWith("c1", "codex", undefined));
    cleanup();

    renderPage();
    await screen.findByText(PROVIDER_ASK);
    fireEvent.click(screen.getByRole("button", { name: "Sign in to Codex" }));
    fireEvent.click(screen.getByLabelText("API key"));
    expect(screen.queryByRole("button", { name: "Start with Codex" })).toBeNull();
    expect(screen.getByText("Connect Codex with an API key")).toBeTruthy();
    expect(
      screen.getByText(
        "Give Codex on Switch Cloud an OpenAI API key. Switch Cloud checks it with OpenAI before it is saved.",
      ),
    ).toBeTruthy();
    expect(screen.getByText(/Switch keeps your key encrypted so only your cloud box can use it/)).toBeTruthy();
    expect(screen.getByText("Tip: use a project key with a spending limit.")).toBeTruthy();
    const link = screen.getByRole("link", { name: "Where do I get one?" });
    expect(link.getAttribute("href")).toBe("https://platform.openai.com/api-keys");
    expect(link.getAttribute("target")).toBe("_blank");
    expect(link.getAttribute("rel")).toContain("noopener");
    // No sign-in file.
    expect(screen.queryByLabelText("Sign-in file")).toBeNull();
    expect(screen.queryByText(/This computer/)).toBeNull();
    const field = screen.getByLabelText("OpenAI API key") as HTMLInputElement;
    expect(field.type).toBe("password");
    expect(field.getAttribute("autocomplete")).toBe("off");
    expect(field.getAttribute("spellcheck")).toBe("false");
    expect(field.placeholder).toBe("sk-…");
    const connect = screen.getByRole("button", { name: "Connect Codex" }) as HTMLButtonElement;
    expect(connect.disabled).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "Show key" }));
    expect(field.type).toBe("text");
    fireEvent.click(screen.getByRole("button", { name: "Hide key" }));
    expect(field.type).toBe("password");
  });

  it("offers Codex on a Switch Cloud too old for a browser sign-in only the API key, and says to update it", async () => {
    device.snapshot = snapshot({
      controller: { ...reporting(["claude", "codex"]), browser_sign_in: false } as Controller,
    });
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    fireEvent.click(screen.getByRole("button", { name: "Sign in to Codex" }));
    expect(screen.queryByRole("group", { name: "How it signs in" })).toBeNull();
    expect(screen.queryByLabelText("Sign in with browser")).toBeNull();
    expect(screen.getByRole("note").textContent).toBe("Update this machine to sign in with a browser.");
    expect(screen.getByText("Connect Codex with an API key")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Start with Codex" })).toBeNull();
  });

  it("offers a browser sign-in on a Switch Cloud that has not reported yet", async () => {
    device.snapshot = snapshot({
      controller: { ...controller("missing"), status: null, browser_sign_in: false } as Controller,
    });
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    fireEvent.click(screen.getByRole("button", { name: /Claude/, pressed: false }));
    expect(screen.getByLabelText("Sign in with browser").getAttribute("aria-pressed")).toBe("true");
    expect(screen.queryByRole("note")).toBeNull();
  });

  it("refuses what isn't an OpenAI key without sending anything", async () => {
    device.snapshot = snapshot({ controller: reporting(["claude", "codex"]) });
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    fireEvent.click(screen.getByRole("button", { name: "Sign in to Codex" }));
    fireEvent.click(screen.getByLabelText("API key"));
    const field = screen.getByLabelText("OpenAI API key") as HTMLInputElement;
    fireEvent.change(field, { target: { value: "not-a-key" } });
    fireEvent.click(screen.getByRole("button", { name: "Connect Codex" }));
    const error = await screen.findByText(
      "That doesn’t look like an OpenAI API key. They start with sk-.",
    );
    expect(field.getAttribute("aria-describedby")).toContain(error.parentElement!.id);
    expect(field.getAttribute("aria-invalid")).toBe("true");
    expect(codexKey.connectOpenAiKey).not.toHaveBeenCalled();
    expect(onboarding.giveMachineLogin).not.toHaveBeenCalled();
  });

  it("has the box check the key, clears the field at once, and says when OpenAI turns it down", async () => {
    let answer: (outcome: string) => void = () => {};
    codexKey.connectOpenAiKey.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    device.snapshot = snapshot({ controller: reporting(["claude", "codex"]) });
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    fireEvent.click(screen.getByRole("button", { name: "Sign in to Codex" }));
    fireEvent.click(screen.getByLabelText("API key"));
    const field = screen.getByLabelText("OpenAI API key") as HTMLInputElement;
    fireEvent.change(field, { target: { value: "  sk-proj-KEYMARKER0001 \n" } });
    fireEvent.click(screen.getByRole("button", { name: "Connect Codex" }));
    await waitFor(() =>
      expect(codexKey.connectOpenAiKey).toHaveBeenCalledWith(
        expect.objectContaining({ id: "c1" }),
        "sk-proj-KEYMARKER0001",
        { replacing: false },
      ),
    );
    // Being sealed and sent: nothing of it is left in the page, and no plain copy goes anywhere else.
    expect(field.value).toBe("");
    expect(field.disabled).toBe(true);
    expect(screen.getByRole("button", { name: "Checking…" })).toBeTruthy();
    expect(onboarding.giveMachineLogin).not.toHaveBeenCalled();

    await act(async () => answer("rejected"));
    expect(
      await screen.findByText(
        "OpenAI didn’t accept that key. Paste it again, and check it’s copied in full and still active.",
      ),
    ).toBeTruthy();
    await waitFor(() => expect(document.activeElement).toBe(field));
    expect(document.body.textContent).not.toContain("KEYMARKER");
    expect(onboarding.createBuddy).not.toHaveBeenCalled();
  });

  it("says when the key couldn't be checked, and makes no agent", async () => {
    codexKey.connectOpenAiKey.mockResolvedValue("unreachable");
    device.snapshot = snapshot({ controller: reporting(["claude", "codex"]) });
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    fireEvent.click(screen.getByRole("button", { name: "Sign in to Codex" }));
    fireEvent.click(screen.getByLabelText("API key"));
    fireEvent.change(screen.getByLabelText("OpenAI API key"), {
      target: { value: "sk-test-key-0001" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Connect Codex" }));
    expect(
      await screen.findByText(
        "We couldn’t check the key just now. Try again in a moment. The key wasn’t saved.",
      ),
    ).toBeTruthy();
    expect(onboarding.createBuddy).not.toHaveBeenCalled();
  });

  it("goes on to set switch-buddy up once the box has the key working", async () => {
    codexKey.connectOpenAiKey.mockResolvedValue("ok");
    onboarding.createBuddy.mockResolvedValue({ agentId: "a1", name: buddy.name });
    device.snapshot = snapshot({ controller: reporting(["claude", "codex"]) });
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    fireEvent.click(screen.getByRole("button", { name: "Sign in to Codex" }));
    fireEvent.click(screen.getByLabelText("API key"));
    fireEvent.change(screen.getByLabelText("OpenAI API key"), {
      target: { value: "sk-test-key-0001" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Connect Codex" }));
    expect(await screen.findByText("Connected. Setting up switch-buddy…")).toBeTruthy();
    expect(onboarding.createBuddy).not.toHaveBeenCalled();
    setDevice(snapshot({ controller: codexConnected() }));
    await waitFor(() =>
      expect(onboarding.createBuddy).toHaveBeenCalledWith(
        expect.objectContaining({ controllerId: "c1", provider: "codex" }),
      ),
    );
  });

  it("gives up waiting for the box to confirm a key after 30 seconds, however often it reports", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      codexKey.connectOpenAiKey.mockResolvedValue("ok");
      device.snapshot = snapshot({ controller: reporting(["claude", "codex"]) });
      renderPage();
      await screen.findByText(PROVIDER_ASK);
      fireEvent.click(screen.getByRole("button", { name: "Sign in to Codex" }));
      fireEvent.click(screen.getByLabelText("API key"));
      fireEvent.change(screen.getByLabelText("OpenAI API key"), {
        target: { value: "sk-test-key-0001" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Connect Codex" }));
      expect(await screen.findByText("Connected. Setting up switch-buddy…")).toBeTruthy();

      // A report every three seconds, each a fresh copy that still has no key working.
      for (let second = 0; second < 30; second += 3) {
        setDevice(snapshot({ controller: reporting(["claude", "codex"]) }));
        await act(async () => {
          vi.advanceTimersByTime(3_000);
        });
      }

      expect(
        await screen.findByText("We couldn’t check the key just now. Try again in a moment."),
      ).toBeTruthy();
      expect(screen.queryByText("Connected. Setting up switch-buddy…")).toBeNull();
      expect(onboarding.createBuddy).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("replaces a connected login with a key only through the same check, and removes one once confirmed", async () => {
    codexKey.connectOpenAiKey.mockResolvedValue("ok");
    codexKey.removeOpenAiKey.mockResolvedValue(undefined);
    device.snapshot = snapshot({ controller: codexConnected() });
    const user = userEvent.setup();
    renderPage();
    const card = await screen.findByRole("button", { name: /^Codex/, pressed: false });
    expect(card.textContent).toMatch(/Connected/);

    await user.click(screen.getByRole("button", { name: "Codex login actions" }));
    await user.click(await screen.findByRole("menuitem", { name: "Replace login" }));
    // Either login can replace it: a browser sign-in run here, or a key.
    expect(screen.getByLabelText("Sign in with browser").getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByRole("button", { name: "Start sign-in" })).toBeTruthy();
    fireEvent.click(screen.getByLabelText("API key"));
    expect(screen.getByText("Replace Codex’s login with an API key")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("OpenAI API key"), {
      target: { value: "sk-new-key-0002" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save new key" }));
    await waitFor(() =>
      expect(codexKey.connectOpenAiKey).toHaveBeenCalledWith(
        expect.objectContaining({ id: "c1" }),
        "sk-new-key-0002",
        { replacing: true },
      ),
    );
    expect(await screen.findByText("New key saved.")).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Codex login actions" }));
    await user.click(await screen.findByRole("menuitem", { name: "Remove login" }));
    expect(await screen.findByText("Remove Codex’s login?")).toBeTruthy();
    expect(screen.getByText(/revoke it there if it may have leaked/)).toBeTruthy();
    expect(codexKey.removeOpenAiKey).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Remove login" }));
    await waitFor(() =>
      expect(codexKey.removeOpenAiKey).toHaveBeenCalledWith(expect.objectContaining({ id: "c1" })),
    );
  });

  it("shows every provider Switch Cloud runs, those the device can't run yet disabled with why", async () => {
    device.snapshot = snapshot({ machine: machine({ state: "provisioning" }), controller: null });
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    const card = (name: RegExp) =>
      screen.getByRole("button", { name, pressed: false }) as HTMLButtonElement;
    await screen.findByRole("button", { name: /Antigravity/, pressed: false });
    // Before the device reports: what every cloud device installs can be picked,
    // and one no cloud device runs isn't offered. Setting up waits for the
    // device, so this page says nothing of it starting.
    expect(screen.queryByText("Switch Cloud is starting…")).toBeNull();
    for (const name of [/Claude Code/, /Codex/, /OpenCode/, /Antigravity/, /Cursor CLI/])
      expect(card(name).disabled).toBe(false);
    expect(screen.queryByRole("button", { name: /^Kiro CLI/ })).toBeNull();

    setDevice(
      snapshot({
        controller: {
          ...reporting(["claude", "opencode", "antigravity"]),
          status: {
            providers: [
              ...reporting(["claude", "opencode", "antigravity"]).status!.providers,
              { provider: "codex", installed: false, auth: "missing", auth_source: null },
            ],
          },
        } as unknown as Controller,
      }),
    );
    await waitFor(() => expect(card(/Codex/).textContent).toMatch(/Coming soon/));
    expect(card(/Codex/).disabled).toBe(true);
    expect(screen.queryByText("Switch Cloud is starting…")).toBeNull();
    expect(screen.queryByText(/Checking Switch Cloud/)).toBeNull();
    expect(screen.queryByRole("button", { name: /^Kiro CLI/ })).toBeNull();
    expect(card(/OpenCode/).disabled).toBe(false);
    expect(card(/Antigravity/).disabled).toBe(false);
  });

  it("lets one Switch Cloud runs be picked before its check, and calls it coming soon once a settled report leaves it out", async () => {
    const reported = (observedAt: string) =>
      ({
        ...reporting(["claude", "codex", "antigravity", "cursor"]),
        connection: { connected_at: "2026-11-26T10:00:00Z", disconnected_at: null, disconnect_reason: null },
        status: {
          ...reporting(["claude", "codex", "antigravity", "cursor"]).status!,
          observed_at: observedAt,
        },
      }) as unknown as Controller;
    device.snapshot = snapshot({ controller: reported("2026-11-26T10:00:20Z") });
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    const opencode = () => screen.getByRole("button", { name: /^OpenCode/, pressed: false }) as HTMLButtonElement;
    expect(opencode().disabled).toBe(false);
    expect(screen.queryByText(/Checking Switch Cloud/)).toBeNull();

    setDevice(snapshot({ controller: reported("2026-11-26T10:02:00Z") }));
    await waitFor(() => expect(opencode().textContent).toMatch(/Coming soon/));
    expect(opencode().disabled).toBe(true);
  });

  it("leaves out the providers no Switch Cloud device runs, before and after it reports", async () => {
    device.snapshot = snapshot({ machine: machine({ state: "provisioning" }), controller: null });
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    const left = [/^Kiro CLI/];
    const shownLeft = () => left.filter((name) => screen.queryByRole("button", { name, pressed: false }));
    expect(screen.getByRole("button", { name: /^Claude Code/, pressed: false })).toBeTruthy();
    expect(shownLeft()).toEqual([]);

    setDevice(snapshot({ controller: reporting(["claude", "codex"]) }));
    await screen.findByRole("button", { name: /^Codex/, pressed: false });
    expect(shownLeft()).toEqual([]);
    expect(screen.queryByText(/Runs on your own computer|Checking Switch Cloud/)).toBeNull();
  });

  it("leaves a picked provider alone above its login, with the login's first field focused", async () => {
    device.snapshot = snapshot({ controller: reporting(["claude", "codex"]) });
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    expect(screen.queryByText(/starts with no AI logins/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Sign in to Claude Code" }));
    fireEvent.click(screen.getByLabelText("Setup token"));

    expect(document.activeElement).toBe(screen.getByPlaceholderText("Setup token"));
    expect(screen.getByText(/claude setup-token/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Codex/ })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "All providers" }));
    expect(screen.getByRole("button", { name: /Codex/, pressed: false })).toBeTruthy();
    expect(screen.queryByPlaceholderText("Setup token")).toBeNull();
  });

  it("says switch-buddy runs on Switch Cloud, and where to get Switch Console to run agents locally", async () => {
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    expect(screen.getByText(/switch-buddy runs on your Switch Cloud\. To run agents on your own computer/)).toBeTruthy();
    expect(screen.getByRole("link", { name: "Switch Console" }).getAttribute("href")).toBe(
      GET_SWITCH_CONSOLE_URL,
    );
  });

  it("puts a Sign in button in each card that needs a login, and it opens that login", async () => {
    device.snapshot = snapshot({
      controller: {
        ...controller("ok"),
        status: {
          providers: [
            ...controller("ok").status!.providers,
            ...reporting(["codex", "antigravity"]).status!.providers,
            { provider: "opencode", installed: false, auth: "missing", auth_source: null },
          ],
        },
      } as unknown as Controller,
    });
    renderPage();
    await screen.findByRole("button", { name: /^Antigravity/, pressed: false });
    expect(screen.queryByRole("button", { name: "Sign in to Claude Code" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Sign in to OpenCode" })).toBeNull();
    // Codex on Switch Cloud signs in with ChatGPT or takes an OpenAI API key.
    expect(screen.getByRole("button", { name: "Sign in to Codex" })).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Sign in to Antigravity" }));
    expect(screen.getByRole("button", { name: /^Antigravity/, pressed: true })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Sign in with Google" })).toBeTruthy();
  });

  it("gives OpenCode an OpenCode Go key, and offers Antigravity only its browser sign-in on Switch Cloud", async () => {
    onboarding.giveMachineLogin.mockResolvedValue("op1");
    onboarding.loginOutcome.mockResolvedValue({ state: "pending" });
    device.snapshot = snapshot({ controller: reporting(["opencode", "antigravity"]) });
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    fireEvent.click(await screen.findByRole("button", { name: /Antigravity/, pressed: false }));
    expect(screen.queryByRole("button", { name: "Sign-in file" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Vertex AI" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "All providers" }));
    fireEvent.click(screen.getByRole("button", { name: /OpenCode/, pressed: false }));
    expect(screen.queryByRole("button", { name: "Sign-in file" })).toBeNull();
    expect(screen.getByText(/OpenCode Go subscription/)).toBeTruthy();
    const goKey = screen
      .getAllByLabelText("OpenCode Go API key")
      .find((element) => element.tagName === "INPUT")!;
    fireEvent.change(goKey, { target: { value: " oc_sk_placeholder " } });
    fireEvent.click(screen.getByRole("button", { name: "Start with OpenCode" }));
    await waitFor(() =>
      expect(onboarding.giveMachineLogin).toHaveBeenCalledWith(
        expect.objectContaining({ id: "c1" }),
        "opencode",
        { kind: "api-key", credential: "oc_sk_placeholder" },
      ),
    );
  });

  it("gives Antigravity a Vertex AI login at global on a box that runs it on one, saying why the region is fixed", async () => {
    onboarding.giveMachineLogin.mockResolvedValue("op1");
    onboarding.loginOutcome.mockResolvedValue({ state: "pending" });
    device.snapshot = snapshot({
      controller: { ...reporting(["antigravity"]), antigravity_vertex: true } as Controller,
    });
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    fireEvent.click(await screen.findByRole("button", { name: /Antigravity/, pressed: false }));
    fireEvent.click(screen.getByRole("button", { name: "Vertex AI" }));
    const region = screen.getByLabelText("Region") as HTMLInputElement;
    expect(region.disabled).toBe(true);
    expect(region.value).toBe("global");
    expect(
      screen.getByText(
        "Antigravity on Switch Cloud runs on Vertex AI at location global only, where Google serves its Gemini models.",
      ),
    ).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Google Cloud project"), { target: { value: "my-project" } });
    const key = {
      type: "service_account",
      client_email: "vertex@my-project.iam.gserviceaccount.com",
      private_key: "not-a-real-key",
    };
    fireEvent.change(screen.getByLabelText("Service account key"), { target: { value: JSON.stringify(key) } });
    fireEvent.click(screen.getByRole("button", { name: "Start with Antigravity" }));
    await waitFor(() => expect(onboarding.giveMachineLogin).toHaveBeenCalled());
    const [, provider, login] = onboarding.giveMachineLogin.mock.calls[0]! as [
      unknown,
      string,
      { kind: string; credential: string },
    ];
    expect(provider).toBe("antigravity");
    expect(login.kind).toBe("vertex");
    expect(JSON.parse(login.credential)).toEqual({ v: 1, project: "my-project", region: "global", credentials: key });
  });

  it("gives Goose on Switch Cloud an Anthropic or OpenAI key with its model, for the box's gateway", async () => {
    managementClient.providers.mockResolvedValue([...SERVER_PROVIDERS, servedProvider("goose", "Goose")]);
    onboarding.giveMachineLogin.mockResolvedValue("op1");
    onboarding.loginOutcome.mockResolvedValue({ state: "pending" });
    device.snapshot = snapshot({ controller: reporting(["goose"]) });
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    fireEvent.click(await screen.findByRole("button", { name: /Goose/, pressed: false }));
    expect(screen.getByRole("combobox", { name: "Model provider" }).textContent).toContain("Anthropic");
    expect(screen.queryByLabelText("Endpoint")).toBeNull();
    fireEvent.change(screen.getByLabelText("API key"), { target: { value: " sk-ant-placeholder " } });
    const start = screen.getByRole("button", { name: "Start with Goose" });
    expect((start as HTMLButtonElement).disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("Model"), { target: { value: "claude-sonnet-5" } });
    fireEvent.click(start);
    await waitFor(() =>
      expect(onboarding.giveMachineLogin).toHaveBeenCalledWith(
        expect.objectContaining({ id: "c1" }),
        "goose",
        {
          kind: "model-key",
          credential: JSON.stringify({ v: 1, provider: "anthropic", key: "sk-ant-placeholder", model: "claude-sonnet-5" }),
        },
      ),
    );
  });

  it("skips to AI providers, from meeting switch-buddy and from picking a provider", async () => {
    // Meet switch-buddy, where it runs on a device of the person's own.
    device.snapshot = snapshot({ available: false, machine: null, controller: null });
    setControllers([controller("missing")]);
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Skip" }, { timeout: 6000 }));
    expect(screen.getByTestId("where").textContent).toBe("/settings/ai-providers");
    cleanup();

    device.snapshot = snapshot();
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    fireEvent.click(screen.getByRole("button", { name: "Skip for now" }));
    expect(screen.getByTestId("where").textContent).toBe("/settings/ai-providers");
  });

  it("starts getting started over on a test server, once confirmed, and signs out", async () => {
    api.fetchAuthConfig.mockResolvedValue({ test_account_reset_enabled: true });
    const ctrl = controller("ok");
    device.snapshot = snapshot({ agents: [buddy], controller: ctrl });
    onboarding.startOver.mockResolvedValue(null);
    localStorage.setItem("switch.get-started.sent:me:t1", "2026-01-01");
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Start over" }));
    expect(screen.getByText("This can’t be undone.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Yes, start over" }));
    await waitFor(() =>
      expect(onboarding.startOver).toHaveBeenCalledWith({
        buddyId: buddy.agent_id,
        controller: ctrl,
        email: "ada@example.com",
      }),
    );
    // Signed out by the server; the session is read again to show it.
    await waitFor(() => expect(auth.refresh).toHaveBeenCalled());
    // The next sign-in opens Get started again, as a first visit does.
    expect(localStorage.getItem("switch.get-started.sent:me:t1")).toBeNull();
  });

  it("leaves for WorkOS to end the sign-in when starting over stood on one", async () => {
    api.fetchAuthConfig.mockResolvedValue({ test_account_reset_enabled: true });
    device.snapshot = snapshot({ agents: [buddy], controller: controller("ok") });
    onboarding.startOver.mockResolvedValue("https://auth.example.test/logout");
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Start over" }));
    const assign = vi.fn();
    const realLocation = window.location;
    Object.defineProperty(window, "location", { value: { assign }, configurable: true });
    try {
      fireEvent.click(screen.getByRole("button", { name: "Yes, start over" }));
      await waitFor(() => expect(assign).toHaveBeenCalledWith("https://auth.example.test/logout"));
      expect(auth.refresh).not.toHaveBeenCalled();
    } finally {
      Object.defineProperty(window, "location", { value: realLocation, configurable: true });
    }
  });

  it("offers no start over outside test servers", async () => {
    device.snapshot = snapshot({ agents: [buddy] });
    renderPage();
    await screen.findByRole("button", { name: "Open switch-buddy" });
    await waitFor(() => expect(api.fetchAuthConfig).toHaveBeenCalled());
    expect(screen.queryByRole("button", { name: "Start over" })).toBeNull();
  });

  it("offers adding a device when cloud unavailable and no local devices", async () => {
    device.snapshot = snapshot({ available: false, machine: null, controller: null });
    renderPage();
    expect(await screen.findByText(/needs a device to run on/, {}, { timeout: 6000 })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Add a device" })).toBeTruthy();
  });

  it("moves on when a device appears after adding one", async () => {
    device.snapshot = snapshot({ available: false, machine: null, controller: null });
    onboarding.createBuddy.mockResolvedValue({ agentId: "a1", name: buddy.name });
    renderPage();
    expect(await screen.findByText(/needs a device to run on/, {}, { timeout: 6000 })).toBeTruthy();

    const localController = controller("ok");
    setControllers([localController]);

    await waitFor(
      () => {
        expect(screen.queryByText(/needs a device to run on/)).toBeNull();
      },
      { timeout: 6000 }
    );
    expect(screen.getByRole("button", { name: /Signed in on/ })).toBeTruthy();
  }, 15000);

  it("signs Kiro in on a device of your own with an AWS Builder ID or a Kiro API key", async () => {
    managementClient.providers.mockResolvedValue(SERVER_PROVIDERS);
    device.snapshot = snapshot({ available: false, machine: null, controller: null });
    setControllers([reporting(["kiro"])]);
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Set up AI provider" }, { timeout: 6000 }));
    fireEvent.click(await screen.findByRole("button", { name: /^Kiro CLI/, pressed: false }, { timeout: 6000 }));
    expect(screen.getByLabelText("Sign in with browser").getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByText("Sign in with your AWS Builder ID account")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Sign in with AWS Builder ID" })).toBeTruthy();
    fireEvent.click(screen.getByLabelText("Kiro API key"));
    expect(screen.getByText(/Only paid Kiro plans/)).toBeTruthy();
  }, 15000);

  it("uses local device when cloud unavailable and device is online", async () => {
    device.snapshot = snapshot({ available: false, machine: null, controller: null });
    const localController = controller("ok");
    setControllers([localController]);
    onboarding.createBuddy.mockResolvedValue({ agentId: "a1", name: buddy.name });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: /Signed in on/ }, { timeout: 6000 }));

    await waitFor(() =>
      expect(onboarding.createBuddy).toHaveBeenCalledWith({
        controllerId: "c1",
        provider: "claude",
        person: { name: "Ada Lovelace", email: "ada@example.com" },
      }),
    );
    // buddy says it is ready for a moment before its chat opens.
    await waitFor(
      () => expect(screen.getByTestId("where").textContent).toBe("/chats/agents/a1?chat=r1"),
      { timeout: 3000 },
    );
  });

  it("shows device name in provider choice when using local device", async () => {
    device.snapshot = snapshot({ available: false, machine: null, controller: null });
    const localController = { ...controller("ok"), name: "My Laptop" };
    setControllers([localController]);
    renderPage();

    expect(await screen.findByText(/Signed in on My Laptop/, {}, { timeout: 6000 })).toBeTruthy();
    expect(screen.queryByRole("link", { name: "Switch Console" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "use other providers" }));
    expect(screen.getByText("Pick an AI provider to power switch-buddy:")).toBeTruthy();
  });

  it("shows device selector when multiple local devices available", async () => {
    device.snapshot = snapshot({ available: false, machine: null, controller: null });
    const c1 = { ...controller("ok"), id: "c1", name: "Device 1" };
    const c2 = { ...controller("missing"), id: "c2", name: "Device 2" };
    setControllers([c1, c2]);
    renderPage();

    expect(await screen.findByText("Device:", {}, { timeout: 6000 })).toBeTruthy();
    const select = screen.getByRole("combobox", { name: "Device" });
    expect(select.querySelector("[data-slot=select-value]")?.textContent).toBe("Device 1");
  }, 10000);

  it("picks the second device and uses it for createBuddy", async () => {
    const user = userEvent.setup();
    device.snapshot = snapshot({ available: false, machine: null, controller: null });
    const c1 = { ...controller("missing"), id: "c1", name: "Device 1" };
    const c2 = { ...controller("missing"), id: "c2", name: "Device 2" };
    setControllers([c1, c2]);
    onboarding.giveMachineLogin.mockResolvedValue("op1");
    onboarding.loginOutcome.mockResolvedValue({ state: "succeeded" });
    onboarding.createBuddy.mockResolvedValue({ agentId: "a1", name: buddy.name });
    renderPage();

    expect(await screen.findByText("Device:", {}, { timeout: 6000 })).toBeTruthy();
    const deviceSelect = screen.getByRole("combobox", { name: "Device" });

    await user.click(deviceSelect);
    const option2 = await screen.findByRole("option", { name: "Device 2" });
    await user.click(option2);
    await waitFor(() =>
      expect(deviceSelect.querySelector("[data-slot=select-value]")?.textContent).toBe("Device 2"),
    );

    fireEvent.click(screen.getByRole("button", { name: "Set up AI provider" }));
    fireEvent.click(screen.getByRole("button", { name: /Claude/, pressed: false }));
    fireEvent.click(screen.getByLabelText("Setup token"));
    fireEvent.change(screen.getByPlaceholderText("Setup token"), { target: { value: "sk-ant-oat" } });
    fireEvent.click(screen.getByRole("button", { name: "Start with Claude Code" }));

    await waitFor(() =>
      expect(onboarding.giveMachineLogin).toHaveBeenCalledWith(
        expect.objectContaining({ id: "c2" }),
        "claude",
        { kind: "setup-token", credential: "sk-ant-oat" },
      ),
    );

    const signedInC2 = { ...c2, status: { providers: [{ provider: "claude", installed: true, auth: "ok", auth_source: "sealed" }] } } as Controller;
    setControllers([c1, signedInC2]);

    await waitFor(
      () =>
        expect(onboarding.createBuddy).toHaveBeenCalledWith({
          controllerId: "c2",
          provider: "claude",
          person: { name: "Ada Lovelace", email: "ada@example.com" },
        }),
      { timeout: 6000 }
    );
    // buddy says it is ready for a moment, then its chat opens: waited for, so
    // the opening is not reported in the test after this one.
    await waitFor(
      () => expect(screen.getByTestId("where").textContent).toBe("/chats/agents/a1?chat=r1"),
      { timeout: 5000 },
    );
  }, 15000);

  it("gives provider login to local device when using local path", async () => {
    device.snapshot = snapshot({ available: false, machine: null, controller: null });
    const localController = controller("missing");
    setControllers([localController]);
    onboarding.giveMachineLogin.mockResolvedValue("op1");
    onboarding.loginOutcome.mockResolvedValue({ state: "succeeded" });
    onboarding.createBuddy.mockResolvedValue({ agentId: "a1", name: buddy.name });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Set up AI provider" }, { timeout: 6000 }));
    fireEvent.click(screen.getByRole("button", { name: /Claude/, pressed: false }));
    fireEvent.click(screen.getByLabelText("Setup token"));
    fireEvent.change(screen.getByPlaceholderText("Setup token"), { target: { value: "sk-ant-oat" } });
    fireEvent.click(screen.getByRole("button", { name: "Start with Claude Code" }));

    await waitFor(() =>
      expect(onboarding.giveMachineLogin).toHaveBeenCalledWith(
        expect.objectContaining({ id: "c1" }),
        "claude",
        { kind: "setup-token", credential: "sk-ant-oat" },
      ),
    );

    const signedIn = { ...localController, status: { providers: [{ provider: "claude", installed: true, auth: "ok", auth_source: "sealed" }] } } as Controller;
    setControllers([signedIn]);

    await waitFor(
      () =>
        expect(onboarding.createBuddy).toHaveBeenCalledWith({
          controllerId: "c1",
          provider: "claude",
          person: { name: "Ada Lovelace", email: "ada@example.com" },
        }),
      { timeout: 6000 }
    );
    // buddy says it is ready for a moment, then its chat opens: waited for, so
    // the opening is not reported in the test after this one.
    await waitFor(
      () => expect(screen.getByTestId("where").textContent).toBe("/chats/agents/a1?chat=r1"),
      { timeout: 5000 },
    );
  }, 15000);

  it("signs Claude Code in with a browser on a device of your own", async () => {
    device.snapshot = snapshot({ available: false, machine: null, controller: null });
    const localController = controller("missing");
    setControllers([localController]);
    const url = "https://claude.ai/oauth/authorize?code=true";
    managementClient.startBrowserSignIn.mockResolvedValue({ id: "op-b" });
    management.browserSignIn
      .mockResolvedValueOnce({ state: "open", url, userCode: null, needsCode: true })
      .mockResolvedValue({ state: "succeeded" });
    managementClient.sendSignInCode.mockResolvedValue(undefined);
    onboarding.createBuddy.mockResolvedValue({ agentId: "a1", name: buddy.name });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Set up AI provider" }, { timeout: 6000 }));
    fireEvent.click(screen.getByRole("button", { name: /Claude/, pressed: false }));
    expect(screen.getByLabelText("Sign in with browser").getAttribute("aria-pressed")).toBe("true");
    expect(screen.queryByPlaceholderText("Setup token")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Sign in with Claude" }));

    await waitFor(() => expect(managementClient.startBrowserSignIn).toHaveBeenCalledWith("c1", "claude", undefined));
    const page = await screen.findByRole("link", { name: /Open sign-in page/ }, { timeout: 4000 });
    expect(page.getAttribute("href")).toBe(url);
    fireEvent.change(screen.getByLabelText("Sign-in code"), { target: { value: "abc#def" } });
    fireEvent.click(screen.getByRole("button", { name: "Send code" }));
    await waitFor(() => expect(managementClient.sendSignInCode).toHaveBeenCalledWith("op-b", "abc#def"));

    const signedIn = { ...localController, status: { providers: [{ provider: "claude", installed: true, auth: "ok", auth_source: "sealed" }] } } as Controller;
    setControllers([signedIn]);
    await waitFor(() => expect(onboarding.createBuddy).toHaveBeenCalled(), { timeout: 8000 });
    expect(onboarding.giveMachineLogin).not.toHaveBeenCalled();
    // buddy says it is ready for a moment, then its chat opens: waited for, so
    // the opening is not reported in the test after this one.
    await waitFor(
      () => expect(screen.getByTestId("where").textContent).toBe("/chats/agents/a1?chat=r1"),
      { timeout: 5000 },
    );
  }, 20000);

  it("gives a device of your own too old for a browser sign-in a token, and says to update it", async () => {
    device.snapshot = snapshot({ available: false, machine: null, controller: null });
    setControllers([{ ...controller("missing"), browser_sign_in: false }]);
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Set up AI provider" }, { timeout: 6000 }));
    fireEvent.click(screen.getByRole("button", { name: /Claude/, pressed: false }));
    expect(screen.queryByLabelText("Sign in with browser")).toBeNull();
    expect(screen.getByRole("note").textContent).toBe("Update this machine to sign in with a browser.");
    expect(screen.getByRole("button", { name: "Setup token" }).getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByPlaceholderText("Setup token")).toBeTruthy();
    expect(managementClient.startBrowserSignIn).not.toHaveBeenCalled();
  });

  it("goes back to the providers with the device's reason when the browser sign-in fails", async () => {
    device.snapshot = snapshot({ available: false, machine: null, controller: null });
    setControllers([controller("missing")]);
    managementClient.startBrowserSignIn.mockResolvedValue({ id: "op-b" });
    management.browserSignIn.mockResolvedValue({ state: "failed", message: "That code wasn't accepted." });
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Set up AI provider" }, { timeout: 6000 }));
    fireEvent.click(screen.getByRole("button", { name: /Claude/, pressed: false }));
    fireEvent.click(screen.getByRole("button", { name: "Sign in with Claude" }));
    expect(await screen.findByText("That code wasn't accepted.", {}, { timeout: 4000 })).toBeTruthy();
    expect(screen.getByText(/Pick an AI provider to power switch-buddy/)).toBeTruthy();
  }, 15000);
});

describe("A cloud box in another workspace", () => {
  it("says each workspace signs in once, only to someone with a box elsewhere", async () => {
    device.snapshot = snapshot({ controller: reporting(["claude", "codex"]), boxElsewhere: true });
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    expect(
      screen.getByText(
        "Each workspace has its own cloud box, so sign in to your AI provider once here.",
      ),
    ).toBeTruthy();
    cleanup();
    device.snapshot = snapshot({ controller: reporting(["claude", "codex"]) });
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    expect(screen.queryByText(/Each workspace has its own cloud box/)).toBeNull();
  });
});

describe("The per-person cloud box limit", () => {
  it("says it under its own title, as Console does, and not as an error", async () => {
    const body =
      "You have a cloud box in 2 workspaces, which is the most you can have. To use Switch Cloud here, leave a workspace you no longer need, or contact us to raise your limit.";
    device.error = body;
    device.limited = true;
    device.snapshot = snapshot({ machine: null, controller: null });
    renderPage();
    const status = await screen.findByText("You’ve reached your cloud box limit");
    expect(status.parentElement?.textContent).toContain(body);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("shows any other failure as before", async () => {
    device.error = "Switch Cloud could not be reached.";
    renderPage();
    expect((await screen.findByRole("alert")).textContent).toContain(
      "Switch Cloud could not be reached.",
    );
    expect(screen.queryByText("You’ve reached your cloud box limit")).toBeNull();
  });
});

describe("what Get started reports", () => {
  const reported = () => vi.mocked(report).mock.calls.map(([name, properties]) => ({ name, ...properties }));
  const steps = () => reported().filter((event) => event.name === "buddy_step");

  it("every page and step from choosing an AI provider to its Welcome chat", async () => {
    onboarding.giveMachineLogin.mockResolvedValue("op1");
    onboarding.loginOutcome.mockResolvedValue({ state: "succeeded" });
    onboarding.createBuddy.mockResolvedValue({ agentId: "a1", name: buddy.name });
    renderPage();
    await pickClaudeWithToken("sk-ant-oat");
    setDevice(snapshot({ controller: controller("ok") }));
    // buddy says it is ready for a moment before its chat opens.
    await waitFor(
      () => expect(screen.getByTestId("where").textContent).toBe("/chats/agents/a1?chat=r1"),
      { timeout: 3000 },
    );

    expect(reported().filter((event) => event.name === "onboarding_page")).toEqual([
      { name: "onboarding_page", page: "provider_setup", path: "cloud" },
      { name: "onboarding_page", page: "provider_login", path: "cloud" },
      { name: "onboarding_page", page: "setting_up", path: "cloud" },
      { name: "onboarding_page", page: "welcome_chat", path: "cloud" },
    ]);
    const base = { name: "buddy_step", path: "cloud", opened_from: "get_started", failure_reason: "none" };
    expect(steps()).toEqual([
      { ...base, action: "provider_selected", provider: "claude", login_kind: "none" },
      { ...base, action: "start", provider: "claude", login_kind: "setup_token" },
      { ...base, action: "device_ready", provider: "claude", login_kind: "setup_token" },
      { ...base, action: "login_given", provider: "claude", login_kind: "setup_token" },
      { ...base, action: "created", provider: "claude", login_kind: "setup_token" },
    ]);
  });

  it("a login the device refused, as that", async () => {
    onboarding.giveMachineLogin.mockResolvedValue("op1");
    onboarding.loginOutcome.mockResolvedValue({ state: "failed", message: "That token was refused." });
    renderPage();
    await pickClaudeWithToken("bad");
    await waitFor(
      () =>
        expect(steps()).toContainEqual({
          name: "buddy_step",
          action: "login_failed",
          provider: "claude",
          path: "cloud",
          login_kind: "setup_token",
          opened_from: "get_started",
          failure_reason: "login_refused",
        }),
      { timeout: 4000 },
    );
  });

  it("finishing later, on a test server", async () => {
    api.fetchAuthConfig.mockResolvedValue({ test_account_reset_enabled: true });
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Finish later" }));
    expect(reported()).toContainEqual({
      name: "onboarding_action",
      action: "finish_later",
      outcome: "success",
      failure_reason: "none",
    });
  });

  it("skipping the provider", async () => {
    renderPage();
    await screen.findByText(PROVIDER_ASK);
    fireEvent.click(screen.getByRole("button", { name: "Skip for now" }));
    expect(steps()).toContainEqual({
      name: "buddy_step",
      action: "skip",
      provider: "none",
      path: "cloud",
      login_kind: "none",
      opened_from: "get_started",
      failure_reason: "none",
    });
  });
});

describe("opened from a pending switch-buddy entry, with ?start=<provider>", () => {
  const reported = () => vi.mocked(report).mock.calls.map(([name, properties]) => ({ name, ...properties }));
  const steps = () => reported().filter((event) => event.name === "buddy_step");
  const CHECKING = "Checking that Claude Code is signed in on your device…";

  it("goes straight to setting up with a provider signed in on the device, then opens buddy's chat", async () => {
    device.snapshot = snapshot({ controller: controller("ok") });
    onboarding.createBuddy.mockResolvedValue({ agentId: "a1", name: buddy.name });
    renderPage("/get-started?start=claude");
    await waitFor(() =>
      expect(onboarding.createBuddy).toHaveBeenCalledWith({
        controllerId: "c1",
        provider: "claude",
        person: { name: "Ada Lovelace", email: "ada@example.com" },
      }),
    );
    expect(screen.queryByText(PROVIDER_ASK)).toBeNull();
    expect(screen.queryByRole("button", { name: /Signed in on Switch Cloud/ })).toBeNull();
    await waitFor(
      () => expect(screen.getByTestId("where").textContent).toBe("/chats/agents/a1?chat=r1"),
      { timeout: 3000 },
    );
    expect(onboarding.giveMachineLogin).not.toHaveBeenCalled();

    expect(reported().filter((event) => event.name === "onboarding_page")).toEqual([
      { name: "onboarding_page", page: "setting_up", path: "cloud" },
      { name: "onboarding_page", page: "welcome_chat", path: "cloud" },
    ]);
    const base = {
      name: "buddy_step",
      provider: "claude",
      path: "cloud",
      login_kind: "already_signed_in",
      opened_from: "pending_entry",
      failure_reason: "none",
    };
    expect(steps()).toEqual([
      { ...base, action: "start" },
      { ...base, action: "device_ready" },
      { ...base, action: "created" },
    ]);
  });

  it("waits for the device to say the provider is signed in, rather than taking not knowing for no", async () => {
    device.snapshot = null;
    onboarding.createBuddy.mockResolvedValue({ agentId: "a1", name: buddy.name });
    renderPage("/get-started?start=claude");
    expect((await screen.findByRole("status")).textContent).toContain(CHECKING);
    expect(screen.queryByText(PROVIDER_ASK)).toBeNull();

    // Read, but waking: its controller has not reported yet.
    setDevice(
      snapshot({
        machine: machine({ state: "provisioning", sleeping: true }),
        controller: { ...controller("ok"), status: null } as unknown as Controller,
      }),
    );
    expect(screen.getByRole("status").textContent).toContain(CHECKING);
    expect(screen.queryByText(PROVIDER_ASK)).toBeNull();
    expect(reported().filter((event) => event.name === "onboarding_page")).toEqual([]);

    setDevice(snapshot({ controller: controller("ok") }));
    await waitFor(() => expect(onboarding.createBuddy).toHaveBeenCalled());
    expect(steps()[0]).toMatchObject({ action: "start", provider: "claude", opened_from: "pending_entry" });
  });

  it("can be set up another way while the device has not said", async () => {
    device.snapshot = null;
    renderPage("/get-started?start=claude");
    fireEvent.click(await screen.findByRole("button", { name: "Set up another way" }));
    setDevice(snapshot());
    expect(await screen.findByText(PROVIDER_ASK)).toBeTruthy();
    expect(steps()).toContainEqual(
      expect.objectContaining({ action: "setup_opened", opened_from: "pending_entry" }),
    );
    // Decided once: the device saying so later does not take the page away.
    setDevice(snapshot({ controller: controller("ok") }));
    expect(screen.getByText(PROVIDER_ASK)).toBeTruthy();
    expect(onboarding.createBuddy).not.toHaveBeenCalled();
  });

  it("goes on as today when the provider is not signed in on the device", async () => {
    device.snapshot = snapshot({ controller: controller("missing") });
    renderPage("/get-started?start=claude");
    expect(await screen.findByText(PROVIDER_ASK)).toBeTruthy();
    expect(screen.queryByRole("status", { name: "Setting up switch-buddy…" })).toBeNull();
    expect(onboarding.createBuddy).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Skip for now" }));
    expect(steps()).toContainEqual(expect.objectContaining({ action: "skip", opened_from: "pending_entry" }));
  });

  it("opens the buddy the person already has, without asking", async () => {
    device.snapshot = snapshot({ controller: controller("ok"), agents: [buddy] });
    renderPage("/get-started?start=claude");
    await waitFor(() =>
      expect(screen.getByTestId("where").textContent).toBe("/chats/agents/a1?chat=r1"),
    );
    expect(onboarding.welcomeChat).toHaveBeenCalledWith({ agentId: "a1", agentName: buddy.name });
    expect(onboarding.createBuddy).not.toHaveBeenCalled();
    expect(steps()).toEqual([
      {
        name: "buddy_step",
        action: "opened_existing",
        provider: "none",
        path: "cloud",
        login_kind: "none",
        opened_from: "pending_entry",
        failure_reason: "none",
      },
    ]);
  });

  it("shows why the buddy's chat could not be opened, on Meet switch-buddy with its Open button", async () => {
    device.snapshot = snapshot({ agents: [buddy] });
    onboarding.welcomeChat.mockRejectedValue(new Error("Switch did not answer."));
    renderPage("/get-started?start=claude");
    expect((await screen.findByRole("alert")).textContent).toContain("Switch did not answer.");
    expect(screen.getByRole("button", { name: "Open switch-buddy" })).toBeTruthy();
  });

  it("reports a start from a pending entry with no provider named (?from=pending) as from that entry", async () => {
    device.snapshot = snapshot({ controller: controller("missing") });
    renderPage("/get-started?from=pending");
    expect(await screen.findByText(PROVIDER_ASK)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Skip for now" }));
    expect(steps()).toContainEqual(expect.objectContaining({ action: "skip", opened_from: "pending_entry" }));
  });

  it("ignores a provider Switch does not list", async () => {
    device.snapshot = snapshot({ controller: controller("ok") });
    renderPage("/get-started?start=not-a-provider");
    expect(await screen.findByText(PROVIDER_ASK)).toBeTruthy();
    expect(screen.getByRole("button", { name: /Signed in on Switch Cloud/ })).toBeTruthy();
    expect(onboarding.createBuddy).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Skip for now" }));
    expect(steps()).toContainEqual(expect.objectContaining({ action: "skip", opened_from: "get_started" }));
  });

  it("goes on as today, saying why, when the device cannot be read", async () => {
    device.snapshot = null;
    device.error = "Switch Cloud could not be reached.";
    renderPage("/get-started?start=claude");
    expect((await screen.findByRole("alert")).textContent).toContain("Switch Cloud could not be reached.");
    expect(screen.queryByText(CHECKING)).toBeNull();
    expect(onboarding.createBuddy).not.toHaveBeenCalled();
  });

  it("starts on the person's own device where the workspace has no cloud devices", async () => {
    device.snapshot = snapshot({ available: false, machine: null, controller: null });
    setControllers([controller("ok")]);
    onboarding.createBuddy.mockResolvedValue({ agentId: "a1", name: buddy.name });
    renderPage("/get-started?start=claude");
    await waitFor(() =>
      expect(onboarding.createBuddy).toHaveBeenCalledWith(
        expect.objectContaining({ controllerId: "c1", provider: "claude" }),
      ),
    );
    expect(steps()[0]).toMatchObject({ action: "start", path: "local", opened_from: "pending_entry" });
  });

  it("has Home, Agents and Chats read the person's agents again once the buddy is made", async () => {
    device.snapshot = snapshot({ controller: controller("ok") });
    onboarding.createBuddy.mockResolvedValue({ agentId: "a1", name: buddy.name });
    const client = new QueryClient();
    client.setQueryData(MANAGED_AGENTS_QUERY_KEY, []);
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/get-started?start=claude"]}>
          <Routes>
            <Route path="/get-started" element={<GetStartedPage />} />
            <Route path="*" element={null} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(client.getQueryState(MANAGED_AGENTS_QUERY_KEY)?.isInvalidated).toBe(false);
    await waitFor(() => expect(onboarding.createBuddy).toHaveBeenCalled());
    await waitFor(() =>
      expect(client.getQueryState(MANAGED_AGENTS_QUERY_KEY)?.isInvalidated).toBe(true),
    );
  });
});

describe("startDecision", () => {
  const providers = SERVER_PROVIDERS;
  const none = { snapshot: null, error: null };
  const decide = (overrides: Partial<Parameters<typeof startDecision>[0]>) =>
    startDecision({
      asked: "claude",
      providers,
      providersError: null,
      cloud: { snapshot: snapshot({ controller: controller("ok") }), error: null },
      local: none,
      ...overrides,
    });

  it("starts with a signed-in provider and no buddy", () => {
    expect(decide({})).toBe("start");
  });

  it("waits while the providers or the device are not known", () => {
    expect(decide({ providers: null })).toBe("wait");
    expect(decide({ cloud: none })).toBe("wait");
    expect(
      decide({ cloud: { snapshot: snapshot({ controller: null }), error: null } }),
    ).toBe("wait");
    const unreported = { ...controller("ok"), status: null } as unknown as Controller;
    expect(decide({ cloud: { snapshot: snapshot({ controller: unreported }), error: null } })).toBe("wait");
    expect(
      decide({ cloud: { snapshot: snapshot({ available: false, controller: null }), error: null } }),
    ).toBe("wait");
  });

  it("goes on as today when it is known not to be signed in, unlisted, or unreadable", () => {
    expect(decide({ cloud: { snapshot: snapshot(), error: null } })).toBe("as_today");
    expect(decide({ asked: "not-a-provider" })).toBe("as_today");
    expect(decide({ providers: null, providersError: "no" })).toBe("as_today");
    expect(decide({ cloud: { snapshot: null, error: "unreachable" } })).toBe("as_today");
    expect(
      decide({ cloud: { snapshot: snapshot({ controller: null }), error: "unreachable" } }),
    ).toBe("as_today");
    expect(
      decide({
        cloud: { snapshot: snapshot({ available: false, controller: null }), error: null },
        local: { snapshot: { controllers: [], selected: null }, error: null },
      }),
    ).toBe("as_today");
  });

  it("decides from the last report while a later read fails", () => {
    expect(decide({ cloud: { snapshot: snapshot({ controller: controller("ok") }), error: "blip" } })).toBe(
      "start",
    );
  });

  it("opens the buddy the person has", () => {
    expect(decide({ cloud: { snapshot: snapshot({ agents: [buddy] }), error: null } })).toBe("open");
  });

  it("reads the person's own device where the workspace has no cloud devices", () => {
    const cloud = { snapshot: snapshot({ available: false, machine: null, controller: null }), error: null };
    expect(decide({ cloud, local: { snapshot: { controllers: [controller("ok")], selected: controller("ok") }, error: null } })).toBe("start");
    expect(decide({ cloud, local: { snapshot: { controllers: [controller("missing")], selected: controller("missing") }, error: null } })).toBe("as_today");
    expect(decide({ cloud, local: { snapshot: null, error: "unreachable" } })).toBe("as_today");
  });
});
