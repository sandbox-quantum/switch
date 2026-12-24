import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AgentDetail } from "@switch-console/switch-client/contracts/agents";
import { OWNER_ONLY_POLICY } from "@switch-console/switch-client/contracts/addressing";
import AgentAddressingSetting from "./AgentAddressingSetting";
import { agentDetail, agentListEntry } from "../../test/agentFixtures";
import { roomSummary } from "../../test/roomFixtures";

vi.mock("../../data/AuthContext", () => ({
  useAuth: () => ({ user: { id: "u1", name: "ada", email: "ada@example.com", is_operator: false } }),
}));

const agent = agentDetail({
  id: "a1",
  name: "helper",
  owner_id: "u1",
  addressing_policy: OWNER_ONLY_POLICY,
  can_widen_addressing: true,
});

/** The setting for `agent`, with what Switch answers: the pickers' lists, and the policy it saves. */
function show(
  overrides: Partial<AgentDetail>,
  canEdit: boolean,
  answers: Record<string, [number, unknown]> = {},
  at = "/chats/agents/a1?section=settings",
) {
  const sent: { method: string; path: string; body: unknown }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input);
      const method = init?.method ?? "GET";
      if (method !== "GET") sent.push({ method, path, body: JSON.parse(String(init?.body)) });
      const [status, body] =
        answers[`${method} ${path}`] ??
        (path === "/gateway/collaborations"
          ? [200, [{ bridge_id: "b1", display_name: "Slack" }]]
          : path === "/gateway/agents"
            ? [200, [agentListEntry({ id: "a2", name: "planner" })]]
            : path === "/gateway/agents/a1/addressing-policy"
              ? [200, agent]
              : [200, []]);
      return new Response(JSON.stringify(body), { status });
    }),
  );
  const onUpdated = vi.fn();
  render(
    <MemoryRouter initialEntries={[at]}>
      <AgentAddressingSetting agent={{ ...agent, ...overrides }} canEdit={canEdit} onUpdated={onUpdated} />
      <Address />
    </MemoryRouter>,
  );
  return { sent, onUpdated };
}

/** The address the page is at, to see what the setting leaves in it. */
function Address() {
  const { search } = useLocation();
  return <output aria-label="address">{search}</output>;
}

const address = () => screen.getByRole("status", { name: "address" }).textContent;

/** Whether `later` comes after `earlier` on the page. */
const follows = (earlier: Element, later: Element) =>
  (earlier.compareDocumentPosition(later) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0;

const OWNER_ONLY_WIDENS = /Only its owner can let more people or agents talk to this agent\./;

async function choose(label: string) {
  await userEvent.click(screen.getByRole("combobox"));
  await userEvent.click(await screen.findByRole("option", { name: label }));
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("AgentAddressingSetting", () => {
  it("offers Switch Console's four answers, not Open and Restricted", async () => {
    show({}, true);
    expect(screen.getByText("Who can talk to your agent")).toBeTruthy();
    expect(screen.getByRole("combobox").textContent).toContain("Only me");
    await userEvent.click(screen.getByRole("combobox"));
    expect((await screen.findAllByRole("option")).map((option) => option.textContent)).toEqual([
      "Me and my agents (default)",
      "Only me",
      "Anyone",
      "Custom rules",
    ]);
    expect(screen.queryByText(/Restricted/)).toBeNull();
  });

  it("saves each answer through the agent's addressing-policy route", async () => {
    const { sent, onUpdated } = show({}, true);
    await choose("Me and my agents (default)");
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toEqual({
      method: "PUT",
      path: "/gateway/agents/a1/addressing-policy",
      body: {
        policy: {
          rules: [{ rooms: "*", room_groups: "*", users: [], agents: [], owner: true, owner_agents: true }],
        },
      },
    });
    await waitFor(() => expect(onUpdated).toHaveBeenCalled());
    await choose("Anyone");
    await waitFor(() => expect(sent).toHaveLength(2));
    expect(sent[1]!.body).toEqual({ policy: null });
    expect(screen.getByRole("combobox").textContent).toContain("Anyone");
  });

  it("saves a custom rule naming an agent from Switch's own list", async () => {
    const { sent } = show({}, true);
    await choose("Custom rules");
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]!.body).toEqual({ policy: OWNER_ONLY_POLICY });
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    // The chooser, then Rooms, Room groups, Users and Agents.
    await userEvent.click(screen.getAllByRole("combobox")[4]!);
    await userEvent.click(await screen.findByRole("option", { name: "Specific" }));
    await userEvent.type(screen.getByPlaceholderText("Search or type a agents value…"), "plan");
    await userEvent.click(await screen.findByRole("button", { name: "planner" }));
    await waitFor(() => expect(sent).toHaveLength(3));
    expect(sent[2]!.body).toEqual({
      policy: { rules: [{ ...OWNER_ONLY_POLICY.rules[0], agents: ["a2"] }] },
    });
  });

  it("says what Switch refused", async () => {
    show({ can_widen_addressing: false }, true, {
      "PUT /gateway/agents/a1/addressing-policy": [
        403,
        { detail: "Only the agent's owner can let more people or agents address it." },
      ],
    });
    expect(screen.getByText(/Only its owner can let more people or agents talk to this agent/)).toBeTruthy();
    await choose("Anyone");
    expect(
      await screen.findByText("Only the agent's owner can let more people or agents address it."),
    ).toBeTruthy();
  });

  it("warns the owner about a messaging app they have no account on", async () => {
    show({}, true);
    expect(await screen.findByText(/you have not linked a messaging account on/)).toBeTruthy();
    expect(screen.getByText(/Slack/)).toBeTruthy();
  });

  it("shows someone who may not edit the agent its policy with nothing to change it with", async () => {
    show({ owner_id: "u2", addressing_policy: { rules: [{ ...OWNER_ONLY_POLICY.rules[0]!, agents: ["a2"] }] } }, false);
    expect(screen.getByText("Custom rules")).toBeTruthy();
    expect(await screen.findByText("planner")).toBeTruthy();
    expect(screen.queryByRole("combobox")).toBeNull();
    expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Add rule" })).toBeNull();
    expect(screen.queryByText(/you have not linked a messaging account/)).toBeNull();
  });

  it("speaks of its owner to someone viewing another person's agent", async () => {
    // A workspace admin may open anyone's agent; "Only me" would read as the admin.
    show({ owner_id: "u2" }, true);
    expect(screen.getByText("Who can talk to this agent")).toBeTruthy();
    expect(screen.queryByText("Who can talk to your agent")).toBeNull();
    expect(screen.getByRole("combobox").textContent).toContain("Only its owner");
    expect(
      screen.getByText("Only its owner, in person. Agents cannot talk to it, including their own."),
    ).toBeTruthy();
    await userEvent.click(screen.getByRole("combobox"));
    expect((await screen.findAllByRole("option")).map((option) => option.textContent)).toEqual([
      "Its owner and their agents (default)",
      "Only its owner",
      "Anyone",
      "Custom rules",
    ]);
  });

  it("names the owner in someone else's agent's rules as its owner", async () => {
    show({ owner_id: "u2", addressing_policy: { rules: [{ ...OWNER_ONLY_POLICY.rules[0]!, agents: ["a2"] }] } }, false);
    expect(await screen.findByText("planner")).toBeTruthy();
    expect(document.body.textContent).toContain("Users: Its owner");
    expect(document.body.textContent).not.toContain("Me (the agent’s owner)");
  });

  it("says when a list to choose from could not be loaded", async () => {
    show({}, true, { "GET /gateway/room-groups": [500, { detail: "Room groups are down." }] });
    expect(await screen.findByText("Couldn't load the room groups to choose from: Room groups are down.")).toBeTruthy();
  });

  it("shows a rule the address suggests as a draft, and writes it only on Save", async () => {
    const { sent } = show({}, true, {}, "/chats/agents/a1?section=settings&allow_agent=a2");
    const draft = await screen.findByRole("region", { name: "Suggested rule" });
    expect(draft.textContent).toContain(
      "This link suggests letting planner talk to it in any room. Nothing changes until you save.",
    );
    expect(follows(screen.getByText("Who can talk to your agent"), draft)).toBe(true);
    expect(follows(screen.getByText(/^Rules say exactly who can talk to it/), draft)).toBe(true);
    expect(follows(draft, screen.getByText("Rule 1"))).toBe(true);
    expect(sent).toHaveLength(0);
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]!.body).toEqual({
      policy: {
        rules: [
          OWNER_ONLY_POLICY.rules[0],
          { rooms: "*", room_groups: "*", users: [], agents: ["a2"], owner: false, owner_agents: false },
        ],
      },
    });
    await waitFor(() => expect(address()).toBe("?section=settings"));
  });

  it("drops a suggested rule from the address on Discard, writing nothing", async () => {
    const { sent } = show(
      {},
      true,
      { "GET /gateway/rooms": [200, [roomSummary({ id: "r1", name: "general" })]] },
      "/chats/agents/a1?section=settings&allow_agent=a2&in_room=r1",
    );
    expect((await screen.findByRole("region", { name: "Suggested rule" })).textContent).toContain(
      "letting planner talk to it in general.",
    );
    await userEvent.click(screen.getByRole("button", { name: "Discard" }));
    expect(address()).toBe("?section=settings");
    expect(screen.queryByRole("region", { name: "Suggested rule" })).toBeNull();
    expect(sent).toHaveLength(0);
  });

  it("says why a suggested rule can't be added, for someone who may not let more in, once", async () => {
    show({ can_widen_addressing: false }, true, {}, "/chats/agents/a1?section=settings&allow_agent=a2");
    const reason = await screen.findByText(OWNER_ONLY_WIDENS, { selector: "li" });
    expect(screen.getAllByText(OWNER_ONLY_WIDENS)).toHaveLength(1);
    expect(follows(screen.getByText("Who can talk to your agent"), reason)).toBe(true);
    expect(follows(screen.getByText(/^Only you, in person/), reason)).toBe(true);
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(screen.getAllByText(OWNER_ONLY_WIDENS)).toHaveLength(1);
    expect(screen.getByText(/You can remove rules, or restrict it to its owner/)).toBeTruthy();
  });

  it("says why a malformed suggestion can't be read, and drops it on Dismiss", async () => {
    show({}, true, {}, "/chats/agents/a1?section=settings&in_room=r1");
    const alert = screen.getByRole("alert");
    expect(alert.textContent).toContain("This link suggests letting nobody talk to the agent.");
    expect(follows(screen.getByText("Who can talk to your agent"), alert)).toBe(true);
    await userEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(address()).toBe("?section=settings");
  });

  it("keeps the owner note beside a suggestion refused for another reason", async () => {
    show({ can_widen_addressing: false }, true, {}, "/chats/agents/a1?section=settings&in_room=r1");
    expect(screen.getByRole("alert").textContent).toContain("This link suggests letting nobody talk to the agent.");
    expect(screen.getAllByText(OWNER_ONLY_WIDENS)).toHaveLength(1);
    expect(screen.getByText(/You can remove rules, or restrict it to its owner/)).toBeTruthy();
  });
});
