import userEvent from "@testing-library/user-event";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { OVER_COUNT_TEXT } from "@switch-console/chat-ui/model/room-skills";
import type { AgentRoomSkills, RoomSkillStatus } from "@switch-console/switch-client/contracts/skills";
import { answerFetch as answer, type Answer } from "../../test/answerFetch";
import AgentSkillsSection from "./AgentSkillsSection";

vi.mock("../../data/AuthContext", () => ({
  useAuth: () => ({
    user: { id: "u1", name: "Ada Lovelace" },
    capabilities: { administersWorkspace: false, features: { skills: true } },
  }),
}));

const ROOM_SKILLS: AgentRoomSkills[] = [
  {
    room_id: "r-inc",
    room_name: "incident-response",
    bridge: "Slack",
    skills: [
      {
        id: "sk-1",
        name: "incident-runbook",
        slug: "incident-runbook",
        title: "Incident Runbook",
        description: "Triage checklist.",
        owner: { id: "u2", name: "Maya Chen" },
        shared: true,
        only_owner_agents: false,
        has_scripts: true,
        status: "sent",
      },
      {
        id: "sk-2",
        name: "repo-health",
        slug: "repo-health",
        title: "Repo Health",
        description: "Audit repos.",
        owner: { id: "u1", name: "Ada Lovelace" },
        shared: false,
        only_owner_agents: true,
        has_scripts: false,
        status: "own_skill_same_name",
      },
      {
        id: "sk-3",
        name: "ops-helper",
        slug: "ops-helper",
        title: "Ops Helper",
        description: "Needs update.",
        owner: { id: "u3", name: null },
        shared: true,
        only_owner_agents: false,
        has_scripts: false,
        status: "device_needs_update",
      },
      {
        id: "sk-4",
        name: "broken-load",
        slug: "broken-load",
        title: "Broken Load",
        description: "Could not load.",
        owner: { id: "u2", name: "Maya Chen" },
        shared: true,
        only_owner_agents: false,
        has_scripts: false,
        status: "device_problem",
      },
    ],
  },
  {
    room_id: "r-old",
    room_name: "archive-triage",
    bridge: null,
    skills: [
      {
        id: "sk-5",
        name: "legacy-notes",
        slug: "legacy-notes",
        title: "Legacy Notes",
        description: "Old room.",
        owner: { id: "u2", name: "Maya Chen" },
        shared: true,
        only_owner_agents: false,
        has_scripts: false,
        status: "over_count",
      },
    ],
  },
];

function baseRoutes(roomSkillsAnswer: Answer | Answer[]) {
  return answer({
    "GET /skills/sharing-setting": [200, { members_can_share_skills: true }],
    "GET /skills/removal-notices": [200, []],
    "GET /agents/a1/skills": [200, []],
    "GET /skills": [200, []],
    "GET /agents/a1/room-skills": roomSkillsAnswer,
  });
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("AgentSkillsSection — From rooms", () => {
  it("renders Only in #room cards in a region landmark with device wording, owner labels, and Manage in room link", async () => {
    baseRoutes([200, ROOM_SKILLS]);
    render(
      <MemoryRouter>
        <AgentSkillsSection agentId="a1" agentName="Scout" />
      </MemoryRouter>,
    );

    expect(await screen.findByText("Only in #incident-response")).toBeTruthy();
    expect(screen.getByRole("region", { name: "From rooms" })).toBeTruthy();
    expect(screen.getByText("Attached to this agent")).toBeTruthy();
    expect(screen.getByText("From rooms")).toBeTruthy();
    expect(screen.getByText("Sent to the agent")).toBeTruthy();
    expect(screen.getByText("Not sent · agent’s own skill wins")).toBeTruthy();
    expect(
      screen.getByText("Not sent in #incident-response because Scout has its own repo-health skill attached above."),
    ).toBeTruthy();
    expect(screen.getByText("Only your agents")).toBeTruthy();
    expect(screen.getByText("Yours · Audit repos.")).toBeTruthy();
    expect(screen.getByText("By Maya Chen · includes scripts · Triage checklist.")).toBeTruthy();
    expect(screen.getByText("By a former member · Needs update.")).toBeTruthy();
    expect(screen.getByText("Needs a device update")).toBeTruthy();
    expect(screen.getByText("Not sent · couldn’t be loaded on the device")).toBeTruthy();
    expect(screen.getByText(OVER_COUNT_TEXT)).toBeTruthy();

    const manageLinks = screen.getAllByRole("link", { name: /Manage in room/i });
    expect(manageLinks[0]?.getAttribute("href")).toBe("/chats/rooms/r-inc?tab=resources");
  });

  it("covers remaining statuses and falls back to neutral 'Not sent' for an unknown status", async () => {
    baseRoutes([
      200,
      [
        {
          room_id: "r-edge",
          room_name: "edge-cases",
          bridge: null,
          skills: [
            {
              id: "sk-room-clash",
              name: "dup-slug",
              slug: "dup-slug",
              title: "Dup Slug",
              description: "Clashed in room.",
              owner: { id: "u2", name: "Maya Chen" },
              shared: true,
              only_owner_agents: false,
              has_scripts: false,
              status: "room_skill_same_name",
            },
            {
              id: "sk-unavail",
              name: "corrupt",
              slug: "corrupt",
              title: "Corrupt Skill",
              description: "Missing file.",
              owner: { id: "u2", name: "Maya Chen" },
              shared: true,
              only_owner_agents: false,
              has_scripts: false,
              status: "skill_unavailable",
            },
            {
              id: "sk-index",
              name: "index-only",
              slug: "index-only",
              title: "Index Only",
              description: "On demand.",
              owner: { id: "u2", name: "Maya Chen" },
              shared: true,
              only_owner_agents: false,
              has_scripts: false,
              status: "index_only",
            },
            {
              id: "sk-no-access",
              name: "restricted",
              slug: "restricted",
              title: "Restricted Skill",
              description: "No access.",
              owner: { id: "u2", name: "Maya Chen" },
              shared: false,
              only_owner_agents: false,
              has_scripts: false,
              status: "owner_cannot_use",
            },
            {
              id: "sk-future",
              name: "future-status",
              slug: "future-status",
              title: "Future Status Skill",
              description: "Newer server status.",
              owner: { id: "u2", name: "Maya Chen" },
              shared: true,
              only_owner_agents: false,
              has_scripts: false,
              status: "some_future_status" as unknown as RoomSkillStatus,
            },
          ],
        },
      ],
    ]);
    render(
      <MemoryRouter>
        <AgentSkillsSection agentId="a1" agentName="Scout" />
      </MemoryRouter>,
    );

    expect(await screen.findByText("Only in #edge-cases")).toBeTruthy();
    expect(screen.getByText("Not sent · same name in room")).toBeTruthy();
    expect(
      screen.getByText("Not sent in #edge-cases because another skill named dup-slug was attached there earlier."),
    ).toBeTruthy();
    expect(screen.getByText("Not sent · couldn’t be loaded")).toBeTruthy();
    expect(screen.getByText("Not sent: this skill couldn't be loaded. Its owner can open it to fix it.")).toBeTruthy();
    expect(screen.getByText("Available via read_skill")).toBeTruthy();
    expect(screen.getByText("Not sent · owner can’t access")).toBeTruthy();
    expect(screen.getByText("Future Status Skill")).toBeTruthy();
    expect(screen.getByText("Not sent")).toBeTruthy();
  });

  it("shows empty state when no rooms have skills", async () => {
    baseRoutes([200, []]);
    render(
      <MemoryRouter>
        <AgentSkillsSection agentId="a1" agentName="Scout" />
      </MemoryRouter>,
    );

    expect(await screen.findByText("None of Scout’s rooms have skills attached yet.")).toBeTruthy();
  });

  it("shows error with Retry on 404 Agent not found instead of hiding From rooms", async () => {
    baseRoutes([
      [404, { detail: "Agent not found" }],
      [200, []],
    ]);
    render(
      <MemoryRouter>
        <AgentSkillsSection agentId="a1" agentName="Scout" />
      </MemoryRouter>,
    );

    expect(await screen.findByText("Agent not found")).toBeTruthy();
    expect(screen.getByRole("region", { name: "From rooms" })).toBeTruthy();
    expect(screen.queryByText(/None of Scout’s rooms/)).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("None of Scout’s rooms have skills attached yet.")).toBeTruthy();
  });

  it("hides headings until room-skills settles and hides From rooms on older-server 404", async () => {
    let resolveRoom404!: (resp: Response) => void;
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const path = String(input).replace(/^\/gateway/, "").split("?")[0];
        if (path === "/agents/a1/room-skills") {
          return new Promise<Response>((resolve) => {
            resolveRoom404 = resolve;
          });
        }
        if (path === "/skills/sharing-setting") {
          return Promise.resolve(new Response(JSON.stringify({ members_can_share_skills: true }), { status: 200 }));
        }
        return Promise.resolve(new Response(JSON.stringify([]), { status: 200 }));
      }),
    );

    render(
      <MemoryRouter>
        <AgentSkillsSection agentId="a1" agentName="Scout" />
      </MemoryRouter>,
    );

    expect(await screen.findByText("No skills attached.")).toBeTruthy();
    expect(screen.queryByText("Attached to this agent")).toBeNull();
    expect(screen.queryByText("From rooms")).toBeNull();

    resolveRoom404(new Response(JSON.stringify({ detail: "Not Found" }), { status: 404 }));
    await waitFor(() => {
      expect(screen.queryByText("Attached to this agent")).toBeNull();
      expect(screen.queryByText("From rooms")).toBeNull();
    });
  });

  it("drops a stale room-skills response after switching agentId", async () => {
    let resolveA1!: (resp: Response) => void;
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const path = String(input).replace(/^\/gateway/, "").split("?")[0];
        if (path === "/agents/a1/room-skills") {
          return new Promise<Response>((resolve) => {
            resolveA1 = resolve;
          });
        }
        if (path === "/agents/a2/room-skills") {
          return Promise.resolve(
            new Response(
              JSON.stringify([
                {
                  room_id: "r-a2",
                  room_name: "agent-two-room",
                  bridge: null,
                  skills: [
                    {
                      id: "sk-a2",
                      name: "a2-skill",
                      slug: "a2-skill",
                      title: "Agent Two Skill",
                      description: "For a2.",
                      owner: { id: "u1", name: "Ada Lovelace" },
                      shared: true,
                      only_owner_agents: false,
                      has_scripts: false,
                      status: "sent",
                    },
                  ],
                },
              ]),
              { status: 200 },
            ),
          );
        }
        if (path === "/skills/sharing-setting") {
          return Promise.resolve(new Response(JSON.stringify({ members_can_share_skills: true }), { status: 200 }));
        }
        return Promise.resolve(new Response(JSON.stringify([]), { status: 200 }));
      }),
    );

    const { rerender } = render(
      <MemoryRouter>
        <AgentSkillsSection agentId="a1" agentName="Scout" />
      </MemoryRouter>,
    );

    await waitFor(() => expect(resolveA1).toBeDefined());

    rerender(
      <MemoryRouter>
        <AgentSkillsSection agentId="a2" agentName="Helper" />
      </MemoryRouter>,
    );

    expect(await screen.findByText("Only in #agent-two-room")).toBeTruthy();

    // Now resolve the stale a1 request late and let its promise chain settle;
    // a2's room skills must remain on screen.
    resolveA1(new Response(JSON.stringify(ROOM_SKILLS), { status: 200 }));
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(screen.getByText("Only in #agent-two-room")).toBeTruthy();
    expect(screen.queryByText("Only in #incident-response")).toBeNull();
  });
});

describe("AgentSkillsSection — From rooms after an attach", () => {
  const triage = {
    id: "sk-t",
    slug: "triage",
    title: "Triage",
    description: "Sort it.",
    owner_id: "u1",
    read_visibility: "private",
    can_edit: true,
    attached_agents_count: 0,
    file_count: 0,
    created_at: "2026-12-01T00:00:00Z",
    updated_at: "2026-12-01T00:00:00Z",
  };

  async function attachTriage() {
    await userEvent.click(await screen.findByRole("combobox"));
    await userEvent.click(await screen.findByRole("option", { name: /Triage/ }));
    fireEvent.click(screen.getByRole("button", { name: "Attach skill" }));
  }

  it("asks an older server nothing more, and never flashes From rooms", async () => {
    const calls = answer({
      "GET /skills/sharing-setting": [200, { members_can_share_skills: true }],
      "GET /skills/removal-notices": [200, []],
      "GET /agents/a1/skills": [200, []],
      "GET /skills": [200, [triage]],
      "POST /agents/a1/skills/sk-t": [201, triage],
      "GET /agents/a1/room-skills": [404, { detail: "Not Found" }],
    });
    render(
      <MemoryRouter>
        <AgentSkillsSection agentId="a1" agentName="Scout" />
      </MemoryRouter>,
    );
    await attachTriage();
    await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
    await waitFor(() => expect(calls.filter((c) => c.path === "/agents/a1/skills").length).toBe(2));
    expect(calls.filter((c) => c.path === "/agents/a1/room-skills")).toHaveLength(1);
    expect(screen.queryByText("From rooms")).toBeNull();
  });

  it("keeps the room cards on screen while they are read again", async () => {
    let roomReads = 0;
    let release!: () => void;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const path = String(input).replace(/^\/gateway/, "").split("?")[0];
        const json = (body: unknown, status = 200) =>
          new Response(JSON.stringify(body), { status });
        if (path === "/agents/a1/room-skills") {
          roomReads += 1;
          if (roomReads === 1) return json(ROOM_SKILLS);
          await new Promise<void>((resolve) => {
            release = resolve;
          });
          return json(ROOM_SKILLS);
        }
        if (path === "/skills/sharing-setting") return json({ members_can_share_skills: true });
        if (path === "/skills") return json([triage]);
        if (init?.method === "POST") return json(triage, 201);
        return json([]);
      }),
    );
    render(
      <MemoryRouter>
        <AgentSkillsSection agentId="a1" agentName="Scout" />
      </MemoryRouter>,
    );
    expect(await screen.findByText("Only in #incident-response")).toBeTruthy();
    await attachTriage();
    await waitFor(() => expect(roomReads).toBe(2));
    expect(screen.getByText("Only in #incident-response")).toBeTruthy();
    release();
  });
});
