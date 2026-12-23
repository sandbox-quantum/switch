import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, RouterProvider, createMemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Session } from "@switch-console/switch-client/contracts/workspace";
import type { SkillSummary } from "@switch-console/switch-client/contracts/skills";
import { useAuth } from "../../data/AuthContext";
import { answerFetch as answer } from "../../test/answerFetch";
import ResourcesPage from "./ResourcesPage";

vi.mock("../../data/AuthContext", () => ({ useAuth: vi.fn() }));

function skill(id: string, extra: Partial<SkillSummary> = {}): SkillSummary {
  return {
    id,
    slug: id,
    title: "Release checklist",
    description: "Verify, tag, and announce a release.",
    owner_id: "u1",
    owner_name: "Ada",
    attached_agents_count: 2,
    file_count: 1,
    created_at: "2026-12-09T10:00:00+00:00",
    updated_at: "2026-12-09T11:00:00+00:00",
    ...extra,
  };
}

describe("Resources → Skills tab", () => {
  beforeEach(() => {
    const tenant = { id: "t1", slug: "acme", name: "Acme", role: "member" };
    vi.mocked(useAuth).mockReturnValue({
      session: { user: { id: "u1", name: "Ada" }, tenant, tenants: [tenant], state: "ready" } as unknown as Session,
      capabilities: { administersWorkspace: false, features: { skills: true } },
    } as unknown as ReturnType<typeof useAuth>);
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("renders the user's skills with short name, description, and agent count", async () => {
    answer({
      "GET /skills": [200, [skill("release-checklist")]],
    });
    render(
      <MemoryRouter initialEntries={["/resources?tab=skills"]}>
        <ResourcesPage />
      </MemoryRouter>,
    );
    await waitFor(() => expect(screen.getByText("Release checklist")).toBeTruthy());
    expect(screen.getByText("release-checklist")).toBeTruthy();
    expect(screen.getByText("Verify, tag, and announce a release.")).toBeTruthy();
    expect(screen.getByRole("button", { name: /New skill/i })).toBeTruthy();
  });

  it("lists the copies the user keeps, marked and with whose skill each was", async () => {
    const calls = answer({
      "GET /skills": [
        200,
        [
          skill("triage", {
            title: "Triage",
            can_edit: false,
            read_visibility: "private",
            attached_agents_count: 1,
            kept: { owner_name: "Grace Hopper", owner_in_workspace: true, kept_at: "2026-12-11T09:00:00Z", reason: "unshared" },
          }),
        ],
      ],
    });
    render(
      <MemoryRouter initialEntries={["/resources?tab=skills"]}>
        <ResourcesPage />
      </MemoryRouter>,
    );
    const row = (await screen.findByText("Triage")).closest<HTMLElement>('[role="row"]')!;
    expect(within(row).getByText("No longer updated")).toBeTruthy();
    expect(within(row).getByText("Grace Hopper")).toBeTruthy();
    expect(calls.find((call) => call.path === "/skills")?.query).toBe("scope=all&include_kept=true");
  });

  it("files a kept copy under its original owner in the owner filter", async () => {
    answer({
      "GET /skills": [
        200,
        [
          skill("alpha", { title: "Alpha", can_edit: true, read_visibility: "private" }),
          skill("triage", {
            title: "Triage",
            can_edit: false,
            read_visibility: "private",
            kept: {
              owner_id: "u2",
              owner_name: "Grace Hopper",
              owner_in_workspace: true,
              kept_at: "2026-12-11T09:00:00Z",
              reason: "unshared",
            },
          }),
          skill("zeta", { title: "Zeta", owner_id: "u2", owner_name: "Grace Hopper", can_edit: false, read_visibility: "public" }),
        ],
      ],
    });
    render(
      <MemoryRouter initialEntries={["/resources?tab=skills"]}>
        <ResourcesPage />
      </MemoryRouter>,
    );
    await screen.findByText("Triage");
    const user = userEvent.setup();
    await user.click(screen.getByRole("combobox", { name: "Owner" }));
    const options = within(await screen.findByRole("listbox")).getAllByRole("option");
    expect(options.map((o) => o.textContent)).toEqual(["All owners", "You", "Grace Hopper"]);
    await user.click(options[2]!);
    await waitFor(() => expect(screen.queryByText("Alpha")).toBeNull());
    expect(screen.getByText("Triage")).toBeTruthy();
    expect(screen.getByText("Zeta")).toBeTruthy();
  });

  it("says what the page before had to say once, and forgets it so a reload doesn't", async () => {
    answer({ "GET /skills": [200, []] });
    const router = createMemoryRouter([{ path: "/resources", element: <ResourcesPage /> }], {
      initialEntries: [
        { pathname: "/resources", search: "?tab=skills", state: { notice: 'Deleted "Triage" for everyone.' } },
      ],
    });
    render(<RouterProvider router={router} />);
    await screen.findByText('Deleted "Triage" for everyone.');
    await waitFor(() =>
      expect((router.state.location.state as { notice?: string } | null)?.notice).toBeUndefined(),
    );
  });

  it("lists what other people share beside the user's own, saying whose each is", async () => {
    answer({
      "GET /skills": [
        200,
        [
          skill("release-checklist", { can_edit: true, read_visibility: "private" }),
          skill("triage", {
            title: "Triage",
            owner_id: "u2",
            owner_name: "Grace Hopper",
            can_edit: false,
            read_visibility: "public",
          }),
        ],
      ],
    });
    render(
      <MemoryRouter initialEntries={["/resources?tab=skills"]}>
        <ResourcesPage />
      </MemoryRouter>,
    );
    const theirs = (await screen.findByText("Triage")).closest<HTMLElement>('[role="row"]')!;
    expect(within(theirs).getByText("Shared")).toBeTruthy();
    expect(within(theirs).getByText("Grace Hopper")).toBeTruthy();
    const mine = screen.getByText("Release checklist").closest<HTMLElement>('[role="row"]')!;
    expect(within(mine).getByText("Private")).toBeTruthy();
    expect(within(mine).getByText("You")).toBeTruthy();
    // The list asks for everyone's shared skills, not only the user's own.
    expect(vi.mocked(fetch).mock.calls.map(([url]) => String(url))).toContain("/gateway/skills?scope=all&include_kept=true");
  });

  it("renders the empty state when the user has no skills yet", async () => {
    answer({
      "GET /skills": [200, []],
    });
    render(
      <MemoryRouter initialEntries={["/resources?tab=skills"]}>
        <ResourcesPage />
      </MemoryRouter>,
    );
    await waitFor(() => expect(screen.getByText("No skills yet")).toBeTruthy());
  });

  it("shows an error alert instead of empty state when loading fails", async () => {
    answer({
      "GET /skills": [503, { detail: "Skills service unavailable." }],
    });
    render(
      <MemoryRouter initialEntries={["/resources?tab=skills"]}>
        <ResourcesPage />
      </MemoryRouter>,
    );
    await waitFor(() => expect(screen.getByText(/Skills service unavailable/)).toBeTruthy());
    expect(screen.queryByText("No skills yet")).toBeNull();
  });

  it("shows an admin, while sharing is off, what it hides, and a member only that it is off", async () => {
    const hidden = skill("triage", {
      title: "Triage",
      owner_id: "u2",
      owner_name: "Grace Hopper",
      can_edit: false,
      read_visibility: "public",
      hidden_by_sharing_off: true,
      attached_agents_count: 1,
    });
    const tenant = { id: "t1", slug: "acme", name: "Acme", role: "admin" };
    for (const admin of [true, false]) {
      vi.mocked(useAuth).mockReturnValue({
        session: { user: { id: "u1", name: "Ada" }, tenant, tenants: [tenant], state: "ready" } as unknown as Session,
        capabilities: { administersWorkspace: admin, features: { skills: true } },
      } as unknown as ReturnType<typeof useAuth>);
      answer({
        "GET /skills/sharing-setting": [200, { members_can_share_skills: false }],
        "GET /skills?scope=all&include_kept=true": [200, [skill("release-checklist", { can_edit: true })]],
        "GET /skills?scope=hidden": [200, [hidden]],
      });
      render(
        <MemoryRouter initialEntries={["/resources?tab=skills"]}>
          <ResourcesPage />
        </MemoryRouter>,
      );
      await screen.findByText(/^Skill sharing is off for this workspace\. Skills shared by other people/);
      if (admin) {
        const group = await screen.findByRole("region", { name: "Hidden while sharing is off" });
        expect(within(group).getByText("Triage")).toBeTruthy();
        // No agent has it while sharing is off, as the heading says.
        expect(within(group).getByText(/^Grace Hopper · updated/)).toBeTruthy();
        expect(group.textContent).not.toMatch(/your agents/);
      } else {
        await screen.findByText("Release checklist");
        expect(screen.queryByText("Hidden while sharing is off")).toBeNull();
      }
      cleanup();
      vi.unstubAllGlobals();
    }
  });
});
