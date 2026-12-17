import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { answerFetch as answer } from "../../test/answerFetch";
import WorkspaceGeneralPage from "./WorkspaceGeneralPage";

const auth = vi.hoisted(() => ({ admin: true }));

vi.mock("../../data/AuthContext", () => ({
  useAuth: () => ({
    session: { tenant: { id: "t1", name: "Acme" } },
    capabilities: {
      administersWorkspace: auth.admin,
      canManageDataProtection: false,
      canDeleteWorkspace: false,
      membersFromDirectory: false,
      features: { skills: true },
    },
    recheck: async () => {},
  }),
}));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  auth.admin = true;
});

describe("Workspace settings › Skills", () => {
  it("asks before turning sharing off, naming how many agents lose skills, then turns it off", async () => {
    const calls = answer({
      "GET /skills/sharing-setting?impact=true": [
        [200, { members_can_share_skills: true, agents_affected: 3 }],
        [200, { members_can_share_skills: false, agents_affected: 3 }],
      ],
      "PUT /skills/sharing-setting": [200, { members_can_share_skills: false }],
    });
    render(<WorkspaceGeneralPage />);

    const toggle = await screen.findByRole("switch", { name: "Members can share skills" });
    await waitFor(() => expect((toggle as HTMLInputElement).disabled).toBe(false));
    fireEvent.click(toggle);
    const dialog = await screen.findByRole("dialog", { name: "Turn off skill sharing?" });
    expect(dialog.textContent).toContain(
      "Skills shared by other people will come off 3 agents until you turn this back on. People keep their own skills.",
    );
    // Nothing changes until the admin answers.
    expect(calls.some((call) => call.method === "PUT")).toBe(false);
    fireEvent.click(within(dialog).getByRole("button", { name: "Turn off" }));

    await screen.findByText("Skill sharing is off.");
    expect(calls.find((call) => call.method === "PUT")?.body).toEqual({ members_can_share_skills: false });
    await waitFor(() => expect((toggle as HTMLInputElement).checked).toBe(false));
  });

  it("is not there for a member", async () => {
    auth.admin = false;
    answer({});
    render(<WorkspaceGeneralPage />);
    await screen.findByText("General");
    expect(screen.queryByText("Members can share skills")).toBeNull();
  });
});
