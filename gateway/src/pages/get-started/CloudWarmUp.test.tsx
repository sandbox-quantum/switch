import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const auth = vi.hoisted(() => ({
  current: {
    user: { id: "me" },
    session: { tenant: { id: "t1" } },
    capabilities: { features: { hosted_agents: true, agent_management: true } as Record<string, boolean> },
  },
}));
vi.mock("../../data/AuthContext", () => ({ useAuth: () => auth.current }));

const managementClient = vi.hoisted(() => ({
  managedAgents: vi.fn(),
}));
vi.mock("../../data/clients", () => ({ managementClient }));


const onboarding = vi.hoisted(() => ({
  fetchHostedMachines: vi.fn(),
  ensureCloudMachine: vi.fn(),
  wakeCloudMachine: vi.fn(),
  wakeOnReturn: vi.fn(),
}));
vi.mock("./onboarding", () => onboarding);

const KEY = "switch.get-started.sent:me:t1";

/** Every page the gate let through, in order. */
const drawn: string[] = [];

function Where() {
  const location = useLocation();
  drawn.push(location.pathname);
  return <span data-testid="where">{location.pathname}</span>;
}

/** Links on, as the page under the gate would follow them. */
function Moves() {
  const navigate = useNavigate();
  return (
    <>
      <button onClick={() => navigate("/")}>Home</button>
      <button onClick={() => navigate("/chats/agents/a1")}>Chat</button>
    </>
  );
}

async function renderGateAt(path: string) {
  const { FirstVisitGate } = await import("./CloudWarmUp");
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route
          path="*"
          element={
            <FirstVisitGate>
              <Where />
              <Moves />
            </FirstVisitGate>
          }
        />
      </Routes>
    </MemoryRouter>,
  );
}

async function renderWarmUp() {
  const { default: CloudWarmUp } = await import("./CloudWarmUp");
  return render(<CloudWarmUp />);
}

beforeEach(() => {
  drawn.length = 0;
  vi.resetModules();
  localStorage.clear();
  onboarding.fetchHostedMachines.mockResolvedValue({ available: true, machines: [] });
  onboarding.ensureCloudMachine.mockResolvedValue({ machine_id: "m-new" });
  onboarding.wakeOnReturn.mockReset().mockResolvedValue(undefined);
  onboarding.wakeCloudMachine.mockResolvedValue(undefined);
  managementClient.managedAgents.mockResolvedValue([]);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("FirstVisitGate", () => {
  it("takes someone with no agents straight to Get started, showing nothing before", async () => {
    let answer: (agents: unknown[]) => void = () => {};
    managementClient.managedAgents.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    await renderGateAt("/");
    expect(screen.queryByTestId("where")).toBeNull();
    answer([]);
    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/get-started"));
    expect(localStorage.getItem(KEY)).not.toBeNull();
    // Not even for the moment the router takes to move.
    expect(drawn.every((path) => path === "/get-started")).toBe(true);
  });

  it("sends someone to Get started once, letting them leave it after", async () => {
    await renderGateAt("/");
    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/get-started"));
    fireEvent.click(screen.getByRole("button", { name: "Chat" }));
    await act(async () => {});
    expect(screen.getByTestId("where").textContent).toBe("/chats/agents/a1");
    fireEvent.click(screen.getByRole("button", { name: "Home" }));
    await act(async () => {});
    expect(screen.getByTestId("where").textContent).toBe("/");
  });

  it("shows the page asked for to someone who already has agents", async () => {
    managementClient.managedAgents.mockResolvedValue([{ agent_id: "a1" }]);
    await renderGateAt("/rooms");
    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/rooms"));
    expect(localStorage.getItem(KEY)).not.toBeNull();
  });

  it("doesn't count a visit where no cloud device could be had", async () => {
    onboarding.fetchHostedMachines.mockResolvedValue({ available: false, machines: [] });
    await renderGateAt("/rooms");
    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/rooms"));
    expect(localStorage.getItem(KEY)).toBeNull();
  });

  it("sends nobody twice", async () => {
    localStorage.setItem(KEY, "2026-01-01");
    await renderGateAt("/rooms");
    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/rooms"));
    expect(managementClient.managedAgents).not.toHaveBeenCalled();
  });

  it("runs as a first visit again once the visit is forgotten (Start over)", async () => {
    localStorage.setItem(KEY, "2026-01-01");
    const { forgetGetStartedVisit } = await import("./CloudWarmUp");
    forgetGetStartedVisit("me", "t1");
    await renderGateAt("/rooms");
    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/get-started"));
  });
});

describe("CloudWarmUp", () => {
  it("wakes the device when the person comes back, at most once a minute", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    try {
      await renderWarmUp();
      expect(onboarding.wakeOnReturn).toHaveBeenCalledTimes(1);
      fireEvent.focus(window);
      expect(onboarding.wakeOnReturn).toHaveBeenCalledTimes(1);
      vi.setSystemTime(Date.now() + 60_000);
      fireEvent.focus(window);
      expect(onboarding.wakeOnReturn).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("wakes the device for someone who never left the page, at a click or a key", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    try {
      await renderWarmUp();
      expect(onboarding.wakeOnReturn).toHaveBeenCalledTimes(1);
      vi.setSystemTime(Date.now() + 60_000);
      fireEvent.pointerDown(document.body);
      expect(onboarding.wakeOnReturn).toHaveBeenCalledTimes(2);
      vi.setSystemTime(Date.now() + 60_000);
      fireEvent.keyDown(document.body);
      expect(onboarding.wakeOnReturn).toHaveBeenCalledTimes(3);
    } finally {
      vi.useRealTimers();
    }
  });

  it("tries again soon after a wake that failed", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    const warned = vi.spyOn(console, "warn").mockImplementation(() => {});
    try {
      onboarding.wakeOnReturn.mockRejectedValueOnce(new Error("offline"));
      await renderWarmUp();
      expect(onboarding.wakeOnReturn).toHaveBeenCalledTimes(1);
      await waitFor(() => expect(warned).toHaveBeenCalled());
      vi.setSystemTime(Date.now() + 15_000);
      fireEvent.focus(window);
      expect(onboarding.wakeOnReturn).toHaveBeenCalledTimes(2);
    } finally {
      warned.mockRestore();
      vi.useRealTimers();
    }
  });

  it("starts a cloud device for someone who has none", async () => {
    await renderWarmUp();
    await waitFor(() => expect(onboarding.ensureCloudMachine).toHaveBeenCalledTimes(1));
  });

  it("starts a stopped device again on a first visit, as signing in starts a new one", async () => {
    const stopped = { machine_id: "m1", desired_state: "stopped" };
    onboarding.fetchHostedMachines.mockResolvedValue({ available: true, machines: [stopped] });
    await renderWarmUp();
    await waitFor(() => expect(onboarding.wakeCloudMachine).toHaveBeenCalledWith(stopped));
    expect(onboarding.ensureCloudMachine).not.toHaveBeenCalled();
  });

  it("claims back a device released while it had no agents", async () => {
    const retained = { machine_id: "m1", desired_state: "retained" };
    onboarding.fetchHostedMachines.mockResolvedValue({ available: true, machines: [retained] });
    await renderWarmUp();
    await waitFor(() => expect(onboarding.ensureCloudMachine).toHaveBeenCalledTimes(1));
  });

  it("leaves the device of someone who already has agents as it is", async () => {
    onboarding.fetchHostedMachines.mockResolvedValue({
      available: true,
      machines: [{ machine_id: "m1", desired_state: "stopped" }],
    });
    managementClient.managedAgents.mockResolvedValue([{ agent_id: "a1" }]);
    await renderWarmUp();
    await waitFor(() => expect(managementClient.managedAgents).toHaveBeenCalled());
    expect(onboarding.wakeCloudMachine).not.toHaveBeenCalled();
  });

  it("does nothing where the server has no cloud devices", async () => {
    onboarding.fetchHostedMachines.mockResolvedValue({ available: false, machines: [] });
    await renderWarmUp();
    await waitFor(() => expect(onboarding.fetchHostedMachines).toHaveBeenCalled());
    expect(onboarding.ensureCloudMachine).not.toHaveBeenCalled();
    expect(managementClient.managedAgents).not.toHaveBeenCalled();
  });

  it("does nothing when hosted machines are unavailable even if machines exist", async () => {
    onboarding.fetchHostedMachines.mockResolvedValue({
      available: false,
      machines: [{ machine_id: "m1", desired_state: "running" }],
    });
    await renderWarmUp();
    await waitFor(() => expect(onboarding.fetchHostedMachines).toHaveBeenCalled());
    expect(onboarding.ensureCloudMachine).not.toHaveBeenCalled();
    expect(onboarding.wakeCloudMachine).not.toHaveBeenCalled();
    expect(managementClient.managedAgents).not.toHaveBeenCalled();
  });
});
