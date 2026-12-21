import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AgentRoomSkills } from "@switch-console/switch-client/contracts/skills";
import { answerFetch as answer, type Answer } from "../../test/answerFetch";
import AgentSkillsSection from "./AgentSkillsSection";

vi.mock("../../data/AuthContext", () => ({
  useAuth: () => ({ capabilities: { administersWorkspace: false, features: { skills: true } } }),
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
        owner: { id: "u2", name: "Maya Chen" },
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
    room_name: "old-room",
    bridge: null,
    skills: [
      {
        id: "sk-5",
        name: "legacy",
        slug: "legacy",
        title: "Legacy",
        description: "Over cap.",
        owner: { id: "u1", name: "Ada Lovelace" },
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
  it("renders Only in #room cards with device wording and Manage in room link", async () => {
    baseRoutes([200, ROOM_SKILLS]);
    render(
      <MemoryRouter>
        <AgentSkillsSection agentId="a1" agentName="Scout" />
      </MemoryRouter>,
    );

    expect(await screen.findByText("Only in #incident-response")).toBeTruthy();
    expect(screen.getByText("Attached to this agent")).toBeTruthy();
    expect(screen.getByText("From rooms")).toBeTruthy();
    expect(screen.getByText("Sent to the agent")).toBeTruthy();
    expect(screen.getByText("Not sent · agent’s own skill wins")).toBeTruthy();
    expect(
      screen.getByText("Not sent in #incident-response because Scout has its own repo-health skill attached above."),
    ).toBeTruthy();
    expect(screen.getByText("Only your agents")).toBeTruthy();
    expect(screen.getByText("Needs a device update")).toBeTruthy();
    expect(screen.getByText("Not sent · couldn’t be loaded on the device")).toBeTruthy();
    expect(
      screen.getByText(
        "Not sent: this agent is in more than 1,000 rooms with skills, and this is one of the least recently used.",
      ),
    ).toBeTruthy();

    const manageLinks = screen.getAllByRole("link", { name: /Manage in room/i });
    expect(manageLinks[0]?.getAttribute("href")).toBe("/chats/rooms/r-inc?tab=resources");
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

  it("shows error with Retry instead of empty on load failure", async () => {
    baseRoutes([
      [500, { detail: "Backend down" }],
      [200, []],
    ]);
    render(
      <MemoryRouter>
        <AgentSkillsSection agentId="a1" agentName="Scout" />
      </MemoryRouter>,
    );

    expect(await screen.findByText("Backend down")).toBeTruthy();
    expect(screen.queryByText(/None of Scout’s rooms/)).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("None of Scout’s rooms have skills attached yet.")).toBeTruthy();
  });

  it("hides From rooms against an older server returning 404", async () => {
    baseRoutes([404, { detail: "Not Found" }]);
    render(
      <MemoryRouter>
        <AgentSkillsSection agentId="a1" agentName="Scout" />
      </MemoryRouter>,
    );

    expect(await screen.findByText("No skills attached.")).toBeTruthy();
    await waitFor(() => {
      expect(screen.queryByText("From rooms")).toBeNull();
    });
  });
});
