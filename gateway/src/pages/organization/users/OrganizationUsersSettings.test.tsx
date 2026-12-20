import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useAuth } from "../../../data/AuthContext";
import type {
  CurrentOrganization,
  OrganizationMemberEntry,
  OrganizationWorkspace,
} from "@switch-console/switch-client/contracts/workspace";
import { answerFetch } from "../../../test/answerFetch";
import OrganizationUsersSettings from "./OrganizationUsersSettings";

vi.mock("../../../components/DataTable", () => import("../../../test/FakeDataTable"));
vi.mock("../../../data/AuthContext", () => ({ useAuth: vi.fn() }));

const ORGANIZATION: CurrentOrganization = {
  id: "org-1",
  slug: "acme",
  name: "Acme",
  role: "org_admin",
  members_from_directory: false,
  directory_takes_changes: false,
  administers: true,
  can_manage_members: true,
};

function member(
  overrides: Partial<OrganizationMemberEntry> & { user_id: string; name: string },
): OrganizationMemberEntry {
  return {
    email: `${overrides.name.toLowerCase()}@example.com`,
    role: "member",
    created_at: "2026-01-01",
    warning: null,
    service_account: false,
    can_change_role: true,
    change_role_blocked_reason: null,
    can_grant_org_admin: true,
    can_remove: true,
    remove_blocked_reason: null,
    workspaces: [],
    ...overrides,
  };
}

function workspace(id: string, name: string, archived = false): OrganizationWorkspace {
  return {
    id,
    slug: id,
    name,
    role: "admin",
    organization_role: "org_admin",
    organization_id: "org-1",
    archived_at: archived ? "2026-02-01T00:00:00Z" : null,
    created_at: "2026-01-01",
    users: 1,
    agents: 0,
    rooms: 0,
    admins: [],
    can_archive: false,
    archive_blocked_reason: null,
    can_restore: archived,
  };
}

const ME = member({
  user_id: "me",
  name: "Me",
  role: "org_admin",
  workspaces: [{ id: "w1", name: "Core", role: "admin", archived: false, remove_blocked_reason: null }],
});
const BOB = member({
  user_id: "bob",
  name: "Bob",
  workspaces: [
    { id: "w1", name: "Core", role: "member", archived: false, remove_blocked_reason: null },
    { id: "w3", name: "Old", role: "admin", archived: true, remove_blocked_reason: null },
  ],
});
const LONE = member({ user_id: "lone", name: "Lone", role: "org_admin", workspaces: [] });
const DRIFTER = member({ user_id: "drifter", name: "Drifter", workspaces: [] });

const WORKSPACES = [workspace("w1", "Core"), workspace("w2", "Lab"), workspace("w3", "Old", true)];

function signedIn() {
  vi.mocked(useAuth).mockReturnValue({
    session: {
      user: { id: "me", name: "Me", email: "me@example.com", is_operator: false },
      tenant: workspace("w1", "Core"),
      tenants: [],
      state: "ready",
      can_create_workspace: true,
      can_add_workspace: true,
      invite_email_enabled: false,
      can_manage_connector_apps: false,
    },
    refresh: vi.fn(async () => {}),
  } as unknown as ReturnType<typeof useAuth>);
}

function renderPage(organization = ORGANIZATION) {
  const onChanged = vi.fn();
  render(
    <MemoryRouter>
      <OrganizationUsersSettings organization={organization} onChanged={onChanged} />
    </MemoryRouter>,
  );
  return onChanged;
}

function openMenu(name: string) {
  fireEvent.click(screen.getByRole("button", { name: `Actions for ${name}` }));
  return screen.getByRole("menu");
}

function menuItems(name: string): { label: string; reason: string | null }[] {
  const menu = openMenu(name);
  const items = within(menu)
    .getAllByRole("menuitem")
    .map((item) => ({
      label: item.querySelector(".MuiListItemText-primary")?.textContent ?? "",
      reason:
        item.getAttribute("aria-disabled") === "true"
          ? (item.querySelector(".MuiListItemText-secondary")?.textContent ?? "")
          : null,
    }));
  fireEvent.keyDown(menu, { key: "Escape" });
  return items;
}

function choose(label: string, option: string) {
  fireEvent.mouseDown(screen.getByRole("combobox", { name: label }));
  fireEvent.click(within(screen.getByRole("listbox")).getByText(option));
}

describe("OrganizationUsersSettings", () => {
  beforeEach(signedIn);
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("lists each person with the workspaces they are in and their role there", async () => {
    answerFetch({
      "GET /organizations/current/members": [200, [ME, BOB, LONE, DRIFTER]],
      "GET /organizations/current/workspaces": [200, WORKSPACES],
    });
    renderPage();

    const bob = await screen.findByTestId("row-bob");
    expect(within(bob).getByText("Core")).toBeTruthy();
    expect(within(bob).getByText("Old · Admin (archived)")).toBeTruthy();
    expect(within(screen.getByTestId("row-lone")).getByText("Organization-wide")).toBeTruthy();
    expect(within(screen.getByTestId("row-drifter")).getByText("No workspace")).toBeTruthy();
    expect(within(screen.getByTestId("row-me")).getByText("(you)")).toBeTruthy();
  });

  it("offers what the server says, and says why the rest can't be done", async () => {
    answerFetch({
      "GET /organizations/current/members": [200, [ME, BOB, LONE]],
      "GET /organizations/current/workspaces": [200, WORKSPACES],
    });
    renderPage();
    await screen.findByTestId("row-bob");

    expect(menuItems("Bob")).toEqual([
      { label: "Make Org admin", reason: null },
      { label: "Add to a workspace", reason: null },
      { label: "Change role in a workspace", reason: null },
      { label: "Remove from a workspace", reason: null },
      {
        label: "Remove from organization",
        reason: "Remove them from the organization's workspaces first: Core, Old.",
      },
    ]);
    expect(menuItems("Lone").map((item) => [item.label, item.reason !== null])).toEqual([
      ["Make Member", false],
      ["Add to a workspace", false],
      ["Change role in a workspace", true],
      ["Remove from a workspace", true],
      ["Remove from organization", false],
    ]);
  });

  it("says why the service account stays in the default workspace, both ways it could be removed", async () => {
    const reason = "This is the agent-registration service account. It stays in the default workspace.";
    const robot = member({
      user_id: "robot",
      name: "Robot",
      service_account: true,
      can_grant_org_admin: false,
      can_remove: false,
      remove_blocked_reason: reason,
      workspaces: [{ id: "w1", name: "Core", role: "member", archived: false, remove_blocked_reason: reason }],
    });
    answerFetch({
      "GET /organizations/current/members": [200, [ME, robot]],
      "GET /organizations/current/workspaces": [200, WORKSPACES],
    });
    renderPage();
    await screen.findByTestId("row-robot");

    const items = menuItems("Robot");
    expect(items.find((item) => item.label === "Remove from a workspace")?.reason).toBe(reason);
    expect(items.find((item) => item.label === "Remove from organization")?.reason).toBe(reason);
  });

  it("tells the only org admin to make someone else one first, not to step down", async () => {
    const reason = "This is the organization's only org admin. Make someone else an org admin first.";
    const onlyMe = {
      ...ME,
      can_change_role: false,
      change_role_blocked_reason: reason,
      can_remove: false,
      remove_blocked_reason: reason,
    };
    answerFetch({
      "GET /organizations/current/members": [200, [onlyMe, BOB]],
      "GET /organizations/current/workspaces": [200, WORKSPACES],
    });
    renderPage();
    await screen.findByTestId("row-me");

    expect(menuItems("Me")).toEqual([
      { label: "Step down to Member", reason },
      { label: "Add to a workspace", reason: null },
      {
        label: "Change role in a workspace",
        reason: "An org admin administers every workspace already; their role in one is not changed here.",
      },
      {
        label: "Leave a workspace",
        reason: `An org admin stays in every workspace while they are one. ${reason}`,
      },
      { label: "Leave organization", reason },
    ]);
  });

  it("greys Invite users with the reason while every workspace is archived", async () => {
    answerFetch({
      "GET /organizations/current/members": [200, [ME, BOB]],
      "GET /organizations/current/workspaces": [200, [workspace("w3", "Old", true)]],
    });
    renderPage();
    await screen.findByTestId("row-bob");

    const invite = screen.getByRole("button", { name: "Invite users" }) as HTMLButtonElement;
    expect(invite.disabled).toBe(true);
    expect(invite.parentElement?.getAttribute("aria-label")).toBe("Every workspace in the organization is archived.");
  });

  it("says why no one can be added to a workspace while the workspaces can't be read", async () => {
    answerFetch({
      "GET /organizations/current/members": [200, [ME, BOB]],
      "GET /organizations/current/workspaces": [500, { detail: "Could not reach the database." }],
    });
    renderPage();
    await screen.findByTestId("row-bob");

    await waitFor(() =>
      expect(menuItems("Bob").find((item) => item.label === "Add to a workspace")?.reason).toBe(
        "The organization's workspaces couldn't be loaded.",
      ),
    );
  });

  it("adds someone to a workspace they are not in, as the role picked", async () => {
    const calls = answerFetch({
      "GET /organizations/current/members": [200, [ME, BOB]],
      "GET /organizations/current/workspaces": [200, WORKSPACES],
      "POST /organizations/current/workspaces/w2/members": [
        201,
        { id: "w2", name: "Lab", role: "admin", archived: false, remove_blocked_reason: null },
      ],
    });
    renderPage();
    await screen.findByTestId("row-bob");

    fireEvent.click(within(openMenu("Bob")).getByText("Add to a workspace"));
    // Only Lab: Bob is in Core, and Old is archived.
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Workspace" }));
    expect(within(screen.getByRole("listbox")).getAllByRole("option").map((o) => o.textContent)).toEqual([
      "Lab",
    ]);
    fireEvent.click(within(screen.getByRole("listbox")).getByText("Lab"));
    fireEvent.click(screen.getByRole("radio", { name: /Workspace admin/ }));
    fireEvent.click(screen.getByRole("button", { name: "Add" }));

    await waitFor(() =>
      expect(calls.find((c) => c.method === "POST")).toEqual({
        method: "POST",
        path: "/organizations/current/workspaces/w2/members",
        body: { user_id: "bob", role: "admin" },
      }),
    );
    const added = await screen.findByText("Added Bob to Lab as Workspace admin.");
    // A plain success is the snackbar's, not a notice left on the page.
    expect(added.closest(".MuiAlert-root")).toBeNull();
  });

  it("changes someone's role in one of their workspaces", async () => {
    const calls = answerFetch({
      "GET /organizations/current/members": [200, [ME, BOB]],
      "GET /organizations/current/workspaces": [200, WORKSPACES],
      "PATCH /organizations/current/workspaces/w1/members/bob": [
        200,
        { id: "w1", name: "Core", role: "admin", archived: false, remove_blocked_reason: null },
      ],
    });
    renderPage();
    await screen.findByTestId("row-bob");

    fireEvent.click(within(openMenu("Bob")).getByText("Change role in a workspace"));
    choose("Workspace", "Core");
    fireEvent.click(screen.getByRole("radio", { name: /Workspace admin/ }));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(calls.find((c) => c.method === "PATCH")?.body).toEqual({ role: "admin" }),
    );
    expect(await screen.findByText("Bob is now Workspace admin of Core.")).toBeTruthy();
  });

  it("removes someone from a workspace once it has said who receives what they own", async () => {
    const calls = answerFetch({
      "GET /organizations/current/members": [200, [ME, BOB]],
      "GET /organizations/current/workspaces": [200, WORKSPACES],
      "GET /organizations/current/workspaces/w1/members/bob/removal": [
        200,
        { handed_over_to: { user_id: "me", name: "Me", email: "me@example.com" } },
      ],
      "DELETE /organizations/current/workspaces/w1/members/bob": [
        200,
        { ok: true, warning: null, handed_over_to: null, handed_over: {} },
      ],
    });
    renderPage();
    await screen.findByTestId("row-bob");

    fireEvent.click(within(openMenu("Bob")).getByText("Remove from a workspace"));
    choose("Workspace", "Core");
    expect(await screen.findByText(/Bob will lose access to Core/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Remove" }));

    await waitFor(() => expect(calls.some((c) => c.method === "DELETE")).toBe(true));
    expect(await screen.findByText(/Removed Bob from Core\./)).toBeTruthy();
  });

  it("removes someone who owns agents in a workspace once the second confirmation lists them", async () => {
    const calls = answerFetch({
      "GET /organizations/current/members": [200, [ME, BOB]],
      "GET /organizations/current/workspaces": [200, WORKSPACES],
      "GET /organizations/current/workspaces/w1/members/bob/removal": [
        200,
        { handed_over_to: { user_id: "me", name: "Me", email: "me@example.com" } },
      ],
      "DELETE /organizations/current/workspaces/w1/members/bob": [
        [
          409,
          {
            detail: {
              error: "owns_agents",
              message: "Removing them would delete the agents they own in this workspace: scout.",
              owned: { agents: ["scout"], machines: 0, cloud_boxes: 0, service_connections: 0, handed_over: {} },
            },
          },
        ],
        [
          200,
          {
            ok: true,
            warning: null,
            handed_over_to: null,
            handed_over: {},
            deleted: { agents: 1, machines: 0, cloud_boxes: 0 },
          },
        ],
      ],
    });
    renderPage();
    await screen.findByTestId("row-bob");

    fireEvent.click(within(openMenu("Bob")).getByText("Remove from a workspace"));
    choose("Workspace", "Core");
    expect(await screen.findByText(/Bob will lose access to Core/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Remove" }));

    const dialog = await screen.findByRole("dialog", {
      name: "Remove Bob and delete everything of theirs here?",
    });
    expect(within(dialog).getByText(/Bob owns agents in Core\./)).toBeTruthy();
    expect(within(dialog).getByText("1 agent: scout")).toBeTruthy();
    expect(within(dialog).queryByText(/cloud box/)).toBeNull();
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete and remove" }));

    expect(await screen.findByText(/Removed Bob from Core\./)).toBeTruthy();
    const deletes = vi
      .mocked(fetch)
      .mock.calls.filter(([, init]) => init?.method === "DELETE")
      .map(([url]) => String(url));
    expect(deletes).toHaveLength(2);
    expect(deletes[1]).toContain("delete_owned=true");
    expect(calls.filter((c) => c.method === "DELETE")).toHaveLength(2);
  });

  it("makes someone Org admin once confirmed", async () => {
    const calls = answerFetch({
      "GET /organizations/current/members": [200, [ME, DRIFTER]],
      "GET /organizations/current/workspaces": [200, WORKSPACES],
      "PATCH /organizations/current/members/drifter": [
        200,
        { ...DRIFTER, role: "org_admin", warning: null },
      ],
    });
    const onChanged = renderPage();
    await screen.findByTestId("row-drifter");

    fireEvent.click(within(openMenu("Drifter")).getByText("Make Org admin"));
    fireEvent.click(screen.getByRole("button", { name: "Make Org admin" }));

    await waitFor(() =>
      expect(calls.find((c) => c.method === "PATCH")?.body).toEqual({ role: "org_admin" }),
    );
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
  });

  it("makes an invite link to the workspace picked, through the organization", async () => {
    const calls = answerFetch({
      "GET /organizations/current/members": [200, [ME]],
      "GET /organizations/current/workspaces": [200, WORKSPACES],
      "POST /organizations/current/workspaces/w2/invitations": [
        201,
        {
          id: "i1",
          role: "member",
          email: null,
          expires_at: "2030-01-01",
          uses_remaining: 1,
          revoked_at: null,
          created_by: "me",
          created_at: "2029-12-25",
          token: "tok",
          email_delivery: "not_requested",
        },
      ],
    });
    renderPage();
    await screen.findByTestId("row-me");

    fireEvent.click(screen.getByRole("button", { name: "Invite users" }));
    // The archived workspace is not offered.
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Workspace" }));
    expect(within(screen.getByRole("listbox")).queryByText("Old")).toBeNull();
    fireEvent.click(within(screen.getByRole("listbox")).getByText("Lab"));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    fireEvent.click(screen.getByRole("button", { name: "Get a shareable link" }));
    choose("Role", "Member");
    fireEvent.click(screen.getByRole("button", { name: "Create link" }));

    await waitFor(() =>
      expect(calls.some((c) => c.path === "/organizations/current/workspaces/w2/invitations")).toBe(
        true,
      ),
    );
  });

  it("shows the platform operator nothing to manage while the organization has an admin", async () => {
    answerFetch({});
    renderPage({ ...ORGANIZATION, role: null, administers: false, can_manage_members: false });

    expect(
      await screen.findByText(/you can manage this organization's users only while it has no admin/),
    ).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Invite users" })).toBeNull();
  });

  describe("where changes go to the organization's account settings", () => {
    const TRUST = { ...ORGANIZATION, members_from_directory: true, directory_takes_changes: true };
    const ADMIN_BOB = { ...BOB, role: "org_admin" as const };
    const sent = (calls: ReturnType<typeof answerFetch>, method: string) =>
      calls.filter((c) => c.method === method).length;

    it("shows the roles as Switch Trust names them", async () => {
      answerFetch({
        "GET /organizations/current/members": [200, [ME, DRIFTER]],
        "GET /organizations/current/workspaces": [200, WORKSPACES],
      });
      renderPage(TRUST);

      expect(within(await screen.findByTestId("row-me")).getByText("Admin")).toBeTruthy();
      expect(within(screen.getByTestId("row-drifter")).getByText("Member")).toBeTruthy();
      expect(menuItems("Drifter").map((i) => i.label)).toContain("Make Admin");
    });

    it("says a promotion gives billing permissions in Switch Trust, and sends nothing on cancel", async () => {
      const calls = answerFetch({
        "GET /organizations/current/members": [200, [ME, DRIFTER]],
        "GET /organizations/current/workspaces": [200, WORKSPACES],
      });
      renderPage(TRUST);
      await screen.findByTestId("row-drifter");

      fireEvent.click(within(openMenu("Drifter")).getByText("Make Admin"));
      const dialog = await screen.findByRole("dialog");
      expect(within(dialog).getByText(/Org Admin in Switch Trust, with billing permissions/)).toBeTruthy();
      fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));

      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      expect(sent(calls, "PATCH")).toBe(0);
    });

    it("says a demotion makes the person a Viewer in Switch Trust, and sends it once confirmed", async () => {
      const calls = answerFetch({
        "GET /organizations/current/members": [200, [ME, ADMIN_BOB]],
        "GET /organizations/current/workspaces": [200, WORKSPACES],
        "PATCH /organizations/current/members/bob": [200, { ...BOB, warning: null }],
      });
      renderPage(TRUST);
      await screen.findByTestId("row-bob");

      fireEvent.click(within(openMenu("Bob")).getByText("Make Member"));
      const dialog = await screen.findByRole("dialog");
      expect(within(dialog).getByText(/earlier Switch Trust role is not kept/)).toBeTruthy();
      fireEvent.click(within(dialog).getByRole("button", { name: "Make Member" }));

      await waitFor(() =>
        expect(calls.find((c) => c.method === "PATCH")?.body).toEqual({ role: "member" }),
      );
    });

    it("invites through the account settings, with no workspace to pick or change", async () => {
      answerFetch({
        "GET /organizations/current/members": [200, [ME, BOB]],
        "GET /organizations/current/invitations": [200, []],
      });
      renderPage(TRUST);
      await screen.findByTestId("row-bob");

      expect(menuItems("Bob").map((i) => i.label)).toEqual([
        "Make Admin",
        "Remove from organization",
      ]);
      fireEvent.click(screen.getByRole("button", { name: "Invite users" }));
      const dialog = await screen.findByRole("dialog", { name: "Invite users to Acme" });
      expect(screen.queryByRole("combobox", { name: "Workspace" })).toBeNull();
      // It opens on a link, the organization's own, for Members; an e-mail
      // invitation is the other way.
      expect(within(dialog).getByRole("button", { name: "Create link" })).toBeTruthy();
      expect(within(dialog).getByRole("button", { name: "Invite by email" })).toBeTruthy();
    });

    it("says a removal also removes the person from Switch Trust", async () => {
      answerFetch({
        "GET /organizations/current/members": [200, [ME, DRIFTER]],
        "GET /organizations/current/workspaces": [200, WORKSPACES],
      });
      renderPage(TRUST);
      await screen.findByTestId("row-drifter");

      fireEvent.click(within(openMenu("Drifter")).getByText("Remove from organization"));
      const dialog = await screen.findByRole("dialog");
      expect(within(dialog).getByText(/removed from the organization in Switch Trust/)).toBeTruthy();
    });

    it("removes someone who is in its workspaces, saying they leave those too", async () => {
      const calls = answerFetch({
        "GET /organizations/current/members": [200, [ME, BOB]],
        "GET /organizations/current/workspaces": [200, WORKSPACES],
        "DELETE /organizations/current/members/bob": [200, { ok: true, warning: null }],
      });
      renderPage(TRUST);
      await screen.findByTestId("row-bob");

      const remove = menuItems("Bob").find((i) => i.label === "Remove from organization");
      expect(remove?.reason).toBeNull();
      fireEvent.click(within(openMenu("Bob")).getByText("Remove from organization"));
      const dialog = await screen.findByRole("dialog");
      expect(within(dialog).getByText(/They also leave its workspaces.*: Core, Old\./)).toBeTruthy();
      fireEvent.click(within(dialog).getByRole("button", { name: "Remove" }));

      await waitFor(() => expect(sent(calls, "DELETE")).toBe(1));
    });

    it("opens the leave preview from your own row, leaving through the leave flow", async () => {
      const calls = answerFetch({
        "GET /organizations/current/members": [200, [ME, ADMIN_BOB]],
        "GET /organizations/org-1/leave": [
          200,
          {
            organization: { id: "org-1", name: "Acme" },
            linked: true,
            workspaces: [
              {
                id: "w1",
                name: "Core",
                handed_over_to: { id: "bob", name: "Bob", email: "bob@example.com" },
              },
            ],
            belongings: { agents: [], machines: 0, cloud_boxes: 0, service_connections: 0, handed_over: {} },
            refusal: null,
          },
        ],
        "POST /organizations/org-1/leave": [200, { ok: true, warning: null, deleted: null }],
      });
      renderPage(TRUST);
      await screen.findByTestId("row-me");

      const leave = menuItems("Me").find((i) => i.label === "Leave organization");
      expect(leave?.reason).toBeNull();
      fireEvent.click(within(openMenu("Me")).getByText("Leave organization"));
      const dialog = within(await screen.findByRole("dialog", { name: "Leave Acme?" }));
      expect(await dialog.findByText(/what you own there passes to Bob \(bob@example\.com\)/)).toBeTruthy();
      expect(dialog.getByText(/removed from it there as well/)).toBeTruthy();
      fireEvent.click(dialog.getByRole("button", { name: "Leave" }));

      await waitFor(() => expect(sent(calls, "POST")).toBe(1));
      expect(sent(calls, "DELETE")).toBe(0);
      expect(vi.mocked(useAuth).mock.results[0].value.refresh).toHaveBeenCalled();
    });

    it("keeps the plain confirmation for leaving where the members are Switch's own", async () => {
      const calls = answerFetch({
        "GET /organizations/current/members": [200, [{ ...ME, workspaces: [] }, ADMIN_BOB]],
        "GET /organizations/current/workspaces": [200, WORKSPACES],
        "DELETE /organizations/current/members/me": [200, { ok: true, warning: null }],
      });
      renderPage();
      await screen.findByTestId("row-me");

      fireEvent.click(within(openMenu("Me")).getByText("Leave organization"));
      const dialog = within(await screen.findByRole("dialog", { name: "Leave Acme?" }));
      fireEvent.click(dialog.getByRole("button", { name: "Leave" }));

      await waitFor(() => expect(sent(calls, "DELETE")).toBe(1));
      expect(calls.some((c) => c.path === "/organizations/org-1/leave")).toBe(false);
    });

    it("says nothing of Switch Trust where changes stay in Switch", async () => {
      answerFetch({
        "GET /organizations/current/members": [200, [ME, DRIFTER]],
        "GET /organizations/current/workspaces": [200, WORKSPACES],
      });
      renderPage({ ...TRUST, directory_takes_changes: false });
      await screen.findByTestId("row-drifter");

      fireEvent.click(within(openMenu("Drifter")).getByText("Remove from organization"));
      const dialog = await screen.findByRole("dialog");
      expect(within(dialog).queryByText(/Switch Trust/)).toBeNull();
    });

    describe("someone who owns agents", () => {
      const OWNS_AGENTS = {
        detail: {
          error: "owns_agents",
          message: "Removing them would delete the agents they own in the organization's workspaces: scout, writer.",
          owned: {
            agents: ["scout", "writer"],
            machines: 1,
            cloud_boxes: 1,
            service_connections: 2,
            handed_over: { room: 3, reference: 1 },
          },
        },
      };
      const deleteUrls = () =>
        vi
          .mocked(fetch)
          .mock.calls.filter(([, init]) => init?.method === "DELETE")
          .map(([url]) => String(url));

      async function refusedOnce() {
        const calls = answerFetch({
          "GET /organizations/current/members": [200, [ME, BOB]],
          "GET /organizations/current/workspaces": [200, WORKSPACES],
          "DELETE /organizations/current/members/bob": [
            [409, OWNS_AGENTS],
            [200, { ok: true, warning: null, deleted: { agents: 2, machines: 1, cloud_boxes: 1 } }],
          ],
        });
        renderPage(TRUST);
        await screen.findByTestId("row-bob");
        fireEvent.click(within(openMenu("Bob")).getByText("Remove from organization"));
        fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Remove" }));
        return calls;
      }

      it("asks again, listing everything of theirs that goes, and removes them deleting it", async () => {
        const calls = await refusedOnce();

        const dialog = await screen.findByRole("dialog", {
          name: "Remove Bob and delete everything of theirs here?",
        });
        expect(within(dialog).getByText("2 agents: scout, writer")).toBeTruthy();
        expect(within(dialog).getByText("1 connected device, disconnected")).toBeTruthy();
        expect(within(dialog).getByText("Their cloud box and its files")).toBeTruthy();
        expect(within(dialog).getByText(/2 connected services, and the access their agents had/)).toBeTruthy();
        expect(within(dialog).getByText(/3 rooms, 1 reference/)).toBeTruthy();
        expect(within(dialog).getByText("This can't be undone.")).toBeTruthy();
        expect(screen.queryByRole("alert")).toBeNull();
        fireEvent.click(within(dialog).getByRole("button", { name: "Delete and remove" }));

        await waitFor(() => expect(sent(calls, "DELETE")).toBe(2));
        const [first, second] = deleteUrls();
        expect(first).not.toContain("delete_owned");
        expect(second).toContain("delete_owned=true");
        await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      });

      it("deletes nothing when the second confirmation is cancelled", async () => {
        const calls = await refusedOnce();

        const dialog = await screen.findByRole("dialog", {
          name: "Remove Bob and delete everything of theirs here?",
        });
        fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));

        await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
        expect(sent(calls, "DELETE")).toBe(1);
        expect(deleteUrls().some((url) => url.includes("delete_owned"))).toBe(false);
      });
    });
  });

  describe("inviting where the members come from the organization's account settings", () => {
    const LINKED = { ...ORGANIZATION, members_from_directory: true, directory_takes_changes: true };
    const PENDING = {
      id: "invitation_1",
      email: "pat@example.com",
      role: "member" as const,
      state: "pending",
      created_at: "2026-11-01T00:00:00Z",
      expires_at: "2999-11-08T00:00:00Z",
    };
    const ACCEPTED = { ...PENDING, id: "invitation_2", email: "old@example.com", state: "accepted" };
    const recently = () => new Date(Date.now() - 3 * 86_400_000).toISOString();

    // The dialog opens on the shareable link there; e-mail is one press away.
    function typeEmails(dialog: HTMLElement, text: string) {
      fireEvent.click(within(dialog).getByRole("button", { name: "Invite by email" }));
      const box = within(dialog).getByRole("combobox", { name: "Emails" });
      fireEvent.change(box, { target: { value: text } });
      fireEvent.blur(box);
    }

    it("invites several addresses at once with a role, warning that Org Admin brings billing", async () => {
      const calls = answerFetch({
        "GET /organizations/current/members": [200, [ME]],
        "GET /organizations/current/workspaces": [200, WORKSPACES],
        "GET /organizations/current/invitations": [[200, []], [200, [PENDING]]],
        "POST /organizations/current/invitations": [201, PENDING],
      });
      renderPage(LINKED);
      await screen.findByTestId("row-me");

      fireEvent.click(screen.getByRole("button", { name: "Invite users" }));
      const dialog = await screen.findByRole("dialog", { name: "Invite users to Acme" });
      typeEmails(dialog, "pat@example.com, sam@example.com");
      expect(within(dialog).getByRole("combobox", { name: "Role" }).textContent).toBe("Member");
      choose("Role", "Admin");
      expect(within(dialog).getByText(/also becomes Org Admin in Switch Trust, with billing/)).toBeTruthy();
      choose("Role", "Member");
      expect(within(dialog).queryByText(/billing/)).toBeNull();
      // The account settings send the e-mail: nothing about mail not being set up.
      expect(within(dialog).queryByText(/isn't set up/)).toBeNull();
      fireEvent.click(within(dialog).getByRole("button", { name: "Send invites" }));

      expect(
        await within(dialog).findByText(
          "Invites emailed to 2 people: pat@example.com, sam@example.com.",
        ),
      ).toBeTruthy();
      expect(calls.filter((c) => c.method === "POST").map((c) => c.body)).toEqual([
        { email: "pat@example.com", role: "member" },
        { email: "sam@example.com", role: "member" },
      ]);
      // No link to pass on where the account settings give none.
      expect(within(dialog).queryByDisplayValue(/invite/)).toBeNull();
      expect(await screen.findByTestId("row-invitation_1")).toBeTruthy();
    });

    it("shows each address's invite link to send too, in case the email lands in spam", async () => {
      const writeText = vi.fn().mockResolvedValue(undefined);
      Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
      const link = (n: number) => `https://app.example.test/invite?invitation_token=tok${n}`;
      answerFetch({
        "GET /organizations/current/members": [200, [ME]],
        "GET /organizations/current/workspaces": [200, WORKSPACES],
        "GET /organizations/current/invitations": [200, []],
        "POST /organizations/current/invitations": [
          [201, { ...PENDING, accept_url: link(1) }],
          [201, { ...PENDING, id: "invitation_3", email: "sam@example.com", accept_url: link(2) }],
        ],
      });
      renderPage(LINKED);
      await screen.findByTestId("row-me");

      fireEvent.click(screen.getByRole("button", { name: "Invite users" }));
      const dialog = await screen.findByRole("dialog", { name: "Invite users to Acme" });
      typeEmails(dialog, "pat@example.com, sam@example.com");
      fireEvent.click(within(dialog).getByRole("button", { name: "Send invites" }));

      expect(await within(dialog).findByText(/Invites emailed to 2 people/)).toBeTruthy();
      expect(within(dialog).getByDisplayValue(link(1))).toBeTruthy();
      expect(within(dialog).getByDisplayValue(link(2))).toBeTruthy();
      expect(within(dialog).getByText(/You can also send each person their link yourself/)).toBeTruthy();
      fireEvent.click(within(dialog).getByRole("button", { name: "Copy all" }));
      await waitFor(() =>
        expect(writeText).toHaveBeenCalledWith(
          `pat@example.com - ${link(1)}\nsam@example.com - ${link(2)}`,
        ),
      );
    });

    it("makes an invite link for Members, limited to the domains given", async () => {
      const ACTIVE_LINK = {
        id: "link_1",
        uses_remaining: 10,
        allowed_domains: ["acme.com"],
        created_by: "me",
        created_by_name: "Me",
        created_at: "2026-12-01T00:00:00Z",
        expires_at: "2999-12-08T00:00:00Z",
        revoked_at: null,
      };
      const calls = answerFetch({
        "GET /organizations/current/members": [200, [ME]],
        "GET /organizations/current/workspaces": [200, WORKSPACES],
        "GET /organizations/current/invitations": [200, []],
        "GET /organizations/current/invitation-links": [[200, []], [200, [ACTIVE_LINK]]],
        "POST /organizations/current/invitation-links": [201, { ...ACTIVE_LINK, token: "tok_link" }],
      });
      renderPage(LINKED);
      await screen.findByTestId("row-me");
      expect(await screen.findByText("No active invite links")).toBeTruthy();

      fireEvent.click(screen.getByRole("button", { name: "Invite users" }));
      const dialog = await screen.findByRole("dialog", { name: "Invite users to Acme" });
      expect(within(dialog).getByText(/joins Acme as a Member/)).toBeTruthy();
      expect(within(dialog).queryByRole("combobox", { name: "Role" })).toBeNull();
      fireEvent.mouseDown(within(dialog).getByRole("combobox", { name: "Link expires after" }));
      const expiries = within(screen.getByRole("listbox"))
        .getAllByRole("option")
        .map((o) => o.textContent);
      expect(expiries).toEqual(["1 day", "7 days", "30 days"]);
      fireEvent.click(within(screen.getByRole("listbox")).getByText("7 days"));

      fireEvent.change(within(dialog).getByLabelText("Uses"), { target: { value: "51" } });
      expect(within(dialog).getByText("From 1 to 50")).toBeTruthy();
      expect(
        (within(dialog).getByRole("button", { name: "Create link" }) as HTMLButtonElement).disabled,
      ).toBe(true);
      fireEvent.change(within(dialog).getByLabelText("Uses"), { target: { value: "10" } });

      const domains = within(dialog).getByRole("combobox", { name: "Limit to email domains (optional)" });
      fireEvent.change(domains, { target: { value: "not a domain" } });
      fireEvent.blur(domains);
      expect(within(dialog).getByText(/Not an email domain/)).toBeTruthy();
      fireEvent.click(within(dialog).getAllByTestId("CancelIcon")[0]);
      fireEvent.click(within(dialog).getAllByTestId("CancelIcon")[0]);
      fireEvent.click(within(dialog).getAllByTestId("CancelIcon")[0]);
      fireEvent.change(domains, { target: { value: "acme.com" } });
      fireEvent.blur(domains);
      fireEvent.click(within(dialog).getByRole("button", { name: "Create link" }));

      expect(await within(dialog).findByDisplayValue(/\/invite#token=tok_link$/)).toBeTruthy();
      expect(within(dialog).getByText(/Joins as Member · .* · 10 uses · Only for acme\.com/)).toBeTruthy();
      expect(
        calls.filter((c) => c.method === "POST").map((c) => c.body),
      ).toEqual([{ expires_in_hours: 168, uses_remaining: 10, allowed_domains: ["acme.com"] }]);
      // The list is read again with the new link in it.
      expect(await screen.findByTestId("row-link_1")).toBeTruthy();
    });

    it("lists invite links with what is left of each, and revokes one once confirmed", async () => {
      const LINK = {
        id: "link_1",
        uses_remaining: 3,
        allowed_domains: null,
        created_by: "me",
        created_by_name: "Me",
        created_at: "2026-12-01T00:00:00Z",
        expires_at: "2999-12-08T00:00:00Z",
        revoked_at: null,
      };
      const calls = answerFetch({
        "GET /organizations/current/members": [200, [ME]],
        "GET /organizations/current/workspaces": [200, WORKSPACES],
        "GET /organizations/current/invitations": [200, []],
        "GET /organizations/current/invitation-links": [
          [200, [LINK]],
          [200, [{ ...LINK, revoked_at: "2026-12-02T00:00:00Z" }]],
        ],
        "DELETE /organizations/current/invitation-links/link_1": [204, null],
      });
      renderPage(LINKED);

      const row = await screen.findByTestId("row-link_1");
      expect(within(row).getByText("Any email")).toBeTruthy();
      expect(within(row).getByText("3")).toBeTruthy();
      expect(within(row).getByText("Active")).toBeTruthy();
      fireEvent.click(within(row).getByRole("button", { name: "Actions for the invite link" }));
      fireEvent.click(screen.getByText("Revoke link"));
      const confirm = await screen.findByRole("dialog", { name: "Revoke this invite link?" });
      fireEvent.click(within(confirm).getByRole("button", { name: "Revoke" }));

      expect(await screen.findByText(/Invite link revoked/)).toBeTruthy();
      expect(calls.filter((c) => c.method === "DELETE").map((c) => c.path)).toEqual([
        "/organizations/current/invitation-links/link_1",
      ]);
    });

    it("stays on the form with what the account settings refuse, in their words", async () => {
      answerFetch({
        "GET /organizations/current/members": [200, [ME]],
        "GET /organizations/current/workspaces": [200, WORKSPACES],
        "GET /organizations/current/invitations": [200, []],
        "POST /organizations/current/invitations": [
          409,
          { detail: "Your organization's account settings refused: a pending invitation exists." },
        ],
      });
      renderPage(LINKED);
      await screen.findByTestId("row-me");

      fireEvent.click(screen.getByRole("button", { name: "Invite users" }));
      const dialog = await screen.findByRole("dialog", { name: "Invite users to Acme" });
      typeEmails(dialog, "pat@example.com");
      fireEvent.click(within(dialog).getByRole("button", { name: "Send invite" }));

      expect(
        await within(dialog).findByText(
          "Your organization's account settings refused: a pending invitation exists.",
        ),
      ).toBeTruthy();
      expect(within(dialog).getByText("pat@example.com")).toBeTruthy();
    });

    it("lists pending invitations to send again or revoke, not accepted ones", async () => {
      const calls = answerFetch({
        "GET /organizations/current/members": [200, [ME]],
        "GET /organizations/current/workspaces": [200, WORKSPACES],
        "GET /organizations/current/invitations": [
          [200, [PENDING, ACCEPTED]],
          [200, [{ ...PENDING, expires_at: "2999-11-15T00:00:00Z" }, ACCEPTED]],
          [200, [ACCEPTED]],
        ],
        "POST /organizations/current/invitations/invitation_1/resend": [204, null],
        "DELETE /organizations/current/invitations/invitation_1": [204, null],
      });
      renderPage(LINKED);

      const row = await screen.findByTestId("row-invitation_1");
      expect(screen.queryByTestId("row-invitation_2")).toBeNull();
      expect(within(row).getByText("Member")).toBeTruthy();
      expect(within(row).getByText("Active")).toBeTruthy();
      fireEvent.click(within(row).getByRole("button", { name: "Actions for the invite for pat@example.com" }));
      fireEvent.click(screen.getByText("Resend invite"));
      expect(await screen.findByText("Invitation sent to pat@example.com again.")).toBeTruthy();

      fireEvent.click(
        within(await screen.findByTestId("row-invitation_1")).getByRole("button", {
          name: "Actions for the invite for pat@example.com",
        }),
      );
      fireEvent.click(screen.getByText("Revoke invite"));
      const confirm = await screen.findByRole("dialog");
      fireEvent.click(within(confirm).getByRole("button", { name: "Revoke" }));

      await waitFor(() => expect(screen.queryByTestId("row-invitation_1")).toBeNull());
      expect(calls.filter((c) => c.method !== "GET").map((c) => `${c.method} ${c.path}`)).toEqual([
        "POST /organizations/current/invitations/invitation_1/resend",
        "DELETE /organizations/current/invitations/invitation_1",
      ]);
    });

    it("copies a pending invitation's link from the list, where the account settings give one", async () => {
      const writeText = vi.fn().mockResolvedValue(undefined);
      Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
      const link = "https://app.example.test/invite?invitation_token=tok1";
      answerFetch({
        "GET /organizations/current/members": [200, [ME]],
        "GET /organizations/current/workspaces": [200, WORKSPACES],
        "GET /organizations/current/invitations": [
          200,
          [{ ...PENDING, accept_url: link }, { ...PENDING, id: "invitation_4", email: "no@example.com" }],
        ],
      });
      renderPage(LINKED);

      const row = await screen.findByTestId("row-invitation_1");
      fireEvent.click(within(row).getByRole("button", { name: "Actions for the invite for pat@example.com" }));
      fireEvent.click(screen.getByText("Copy invite link"));
      expect(await screen.findByText("Invite link for pat@example.com copied.")).toBeTruthy();
      expect(writeText).toHaveBeenCalledWith(link);

      // None given, none offered.
      fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });
      const other = screen.getByTestId("row-invitation_4");
      fireEvent.click(within(other).getByRole("button", { name: "Actions for the invite for no@example.com" }));
      expect(await screen.findByText("Resend invite")).toBeTruthy();
      expect(screen.queryByText("Copy invite link")).toBeNull();
    });

    it("keeps recently expired invitations in view, resending one as a new invitation", async () => {
      const LAPSED = { ...PENDING, state: "expired", expires_at: recently(), role: "org_admin" as const };
      const calls = answerFetch({
        "GET /organizations/current/members": [200, [ME]],
        "GET /organizations/current/workspaces": [200, WORKSPACES],
        "GET /organizations/current/invitations": [[200, [LAPSED]], [200, [LAPSED]]],
        "POST /organizations/current/invitations": [201, { ...PENDING, id: "invitation_3" }],
      });
      renderPage(LINKED);

      const row = await screen.findByTestId("row-invitation_1");
      expect(within(row).getByText("Expired")).toBeTruthy();
      fireEvent.click(within(row).getByRole("button", { name: "Actions for the invite for pat@example.com" }));
      expect(screen.queryByText("Revoke invite")).toBeNull();
      fireEvent.click(screen.getByText("Resend invite"));

      expect(await screen.findByText("Invitation sent to pat@example.com.")).toBeTruthy();
      expect(calls.find((c) => c.method === "POST")?.body).toEqual({
        email: "pat@example.com",
        role: "org_admin",
      });
    });

    const SIGN_IN_AGAIN: [number, unknown] = [
      403,
      {
        detail: {
          error: "directory_sign_in_required",
          message: "Sign in to your organization again.",
          organization_id: "org_EXAMPLE",
        },
      },
    ];

    function revokeFromMenu(row: HTMLElement) {
      fireEvent.click(within(row).getByRole("button", { name: "Actions for the invite for pat@example.com" }));
      fireEvent.click(screen.getByText("Revoke invite"));
    }

    it("keeps a refused revoke's confirmation open, showing why", async () => {
      answerFetch({
        "GET /organizations/current/members": [200, [ME]],
        "GET /organizations/current/invitations": [200, [PENDING]],
        "DELETE /organizations/current/invitations/invitation_1": [
          409,
          { detail: "Your organization's account settings refused: it was already accepted." },
        ],
      });
      renderPage(LINKED);

      revokeFromMenu(await screen.findByTestId("row-invitation_1"));
      const confirm = await screen.findByRole("dialog");
      fireEvent.click(within(confirm).getByRole("button", { name: "Revoke" }));

      expect(await within(confirm).findByText(/refused: it was already accepted/)).toBeTruthy();
      expect(screen.getByRole("dialog")).toBe(confirm);
      expect(screen.getByTestId("row-invitation_1")).toBeTruthy();
      expect(screen.queryByText(/revoked\./)).toBeNull();
    });

    it("offers the organization sign-in when reading the invitations asks for it", async () => {
      answerFetch({
        "GET /organizations/current/members": [200, [ME]],
        "GET /organizations/current/invitations": SIGN_IN_AGAIN,
      });
      renderPage(LINKED);

      expect(await screen.findByText("Sign in to your organization again.")).toBeTruthy();
      expect(screen.getByRole("link", { name: "Sign in" }).getAttribute("href")).toContain(
        "organization_id=org_EXAMPLE",
      );
      expect(screen.queryByText("No active invitations")).toBeNull();
    });

    it("says the invitations are being read until they are", async () => {
      answerFetch({
        "GET /organizations/current/members": [200, [ME]],
        "GET /organizations/current/invitations": [200, []],
      });
      renderPage(LINKED);

      expect(await screen.findByLabelText("Reading the invitations")).toBeTruthy();
      expect(await screen.findByText("No active invitations")).toBeTruthy();
      expect(screen.queryByLabelText("Reading the invitations")).toBeNull();
    });

    describe("across the admin's sign-in to the organization", () => {
      const originalLocation = window.location;
      const LOGIN = "/gateway/auth/oidc/login?next=%2Fsettings%2Forg%2Fusers&organization_id=org_EXAMPLE";
      const kept = () => JSON.parse(window.sessionStorage.getItem("switch.pendingOrganizationInvitation")!);
      const keep = (change: unknown) =>
        window.sessionStorage.setItem(
          "switch.pendingOrganizationInvitation",
          JSON.stringify({ change, organizationId: "org-1", askedBy: "me", savedAt: Date.now() }),
        );

      beforeEach(() => {
        window.sessionStorage.clear();
        Object.defineProperty(window, "location", {
          configurable: true,
          writable: true,
          value: { ...originalLocation, href: "", pathname: "/settings/org/users" },
        });
      });
      afterEach(() => {
        Object.defineProperty(window, "location", { configurable: true, writable: true, value: originalLocation });
      });

      it("sends the admin to sign in, keeping the addresses not yet invited", async () => {
        const calls = answerFetch({
          "GET /organizations/current/members": [200, [ME]],
          "GET /organizations/current/invitations": [200, []],
          "POST /organizations/current/invitations": [[201, PENDING], SIGN_IN_AGAIN],
        });
        renderPage(LINKED);
        await screen.findByTestId("row-me");

        fireEvent.click(screen.getByRole("button", { name: "Invite users" }));
        const dialog = await screen.findByRole("dialog", { name: "Invite users to Acme" });
        typeEmails(dialog, "pat@example.com, sam@example.com, kim@example.com");
        choose("Role", "Admin");
        fireEvent.click(within(dialog).getByRole("button", { name: "Send invites" }));

        await waitFor(() => expect(window.location.href).toBe(LOGIN));
        // The first went; the one refused and the one after it are kept.
        expect(calls.filter((c) => c.method === "POST")).toHaveLength(2);
        expect(kept()).toMatchObject({
          change: { invite: { emails: ["sam@example.com", "kim@example.com"], role: "org_admin" } },
          organizationId: "org-1",
          askedBy: "me",
        });
      });

      it("sends kept invitations on coming back", async () => {
        keep({ invite: { emails: ["pat@example.com", "sam@example.com"], role: "member" } });
        const calls = answerFetch({
          "GET /organizations/current/members": [200, [ME]],
          "GET /organizations/current/invitations": [200, [PENDING]],
          "POST /organizations/current/invitations": [201, PENDING],
        });
        renderPage(LINKED);

        expect(await screen.findByText("Invitation sent to pat@example.com, sam@example.com.")).toBeTruthy();
        expect(calls.filter((c) => c.method === "POST").map((c) => c.body)).toEqual([
          { email: "pat@example.com", role: "member" },
          { email: "sam@example.com", role: "member" },
        ]);
        expect(window.sessionStorage.getItem("switch.pendingOrganizationInvitation")).toBeNull();
      });

      it("sends one kept by a page from before several could be sent", async () => {
        keep({ invite: { email: "pat@example.com", role: "member" } });
        const calls = answerFetch({
          "GET /organizations/current/members": [200, [ME]],
          "GET /organizations/current/invitations": [200, [PENDING]],
          "POST /organizations/current/invitations": [201, PENDING],
        });
        renderPage(LINKED);

        expect(await screen.findByText("Invitation sent to pat@example.com.")).toBeTruthy();
        expect(calls.find((c) => c.method === "POST")?.body).toEqual({ email: "pat@example.com", role: "member" });
      });

      it("sends the admin to sign in for a resend, and resends on coming back", async () => {
        answerFetch({
          "GET /organizations/current/members": [200, [ME]],
          "GET /organizations/current/invitations": [200, [PENDING]],
          "POST /organizations/current/invitations/invitation_1/resend": SIGN_IN_AGAIN,
        });
        renderPage(LINKED);
        const row = await screen.findByTestId("row-invitation_1");
        fireEvent.click(within(row).getByRole("button", { name: "Actions for the invite for pat@example.com" }));
        fireEvent.click(screen.getByText("Resend invite"));

        await waitFor(() => expect(window.location.href).toBe(LOGIN));
        expect(kept().change).toEqual({ resend: { id: "invitation_1", email: "pat@example.com" } });

        cleanup();
        vi.unstubAllGlobals();
        const calls = answerFetch({
          "GET /organizations/current/members": [200, [ME]],
          "GET /organizations/current/invitations": [200, [PENDING]],
          "POST /organizations/current/invitations/invitation_1/resend": [204, null],
        });
        renderPage(LINKED);
        expect(await screen.findByText("Invitation sent to pat@example.com again.")).toBeTruthy();
        expect(calls.filter((c) => c.method === "POST").map((c) => c.path)).toEqual([
          "/organizations/current/invitations/invitation_1/resend",
        ]);
      });

      it("sends the admin to sign in for a revoke, and revokes on coming back", async () => {
        answerFetch({
          "GET /organizations/current/members": [200, [ME]],
          "GET /organizations/current/invitations": [200, [PENDING]],
          "DELETE /organizations/current/invitations/invitation_1": SIGN_IN_AGAIN,
        });
        renderPage(LINKED);
        revokeFromMenu(await screen.findByTestId("row-invitation_1"));
        const confirm = await screen.findByRole("dialog");
        fireEvent.click(within(confirm).getByRole("button", { name: "Revoke" }));

        await waitFor(() => expect(window.location.href).toBe(LOGIN));
        expect(kept().change).toEqual({ revoke: { id: "invitation_1", email: "pat@example.com" } });

        cleanup();
        vi.unstubAllGlobals();
        const calls = answerFetch({
          "GET /organizations/current/members": [200, [ME]],
          "GET /organizations/current/invitations": [[200, [PENDING]], [200, []]],
          "DELETE /organizations/current/invitations/invitation_1": [204, null],
        });
        renderPage(LINKED);
        expect(await screen.findByText("Invitation to pat@example.com revoked.")).toBeTruthy();
        expect(calls.some((c) => c.method === "DELETE")).toBe(true);
      });

      it("shows a kept change that still asks for a sign-in as a failure, without going round again", async () => {
        keep({ revoke: { id: "invitation_1", email: "pat@example.com" } });
        answerFetch({
          "GET /organizations/current/members": [200, [ME]],
          "GET /organizations/current/invitations": [200, [PENDING]],
          "DELETE /organizations/current/invitations/invitation_1": SIGN_IN_AGAIN,
        });
        renderPage(LINKED);

        expect(await screen.findByText("Sign in to your organization again.")).toBeTruthy();
        expect(window.location.href).toBe("");
        expect(screen.getByRole("link", { name: "Sign in" })).toBeTruthy();
      });
    });

    it("can't be cancelled while the invitation is being sent", async () => {
      answerFetch({
        "GET /organizations/current/members": [200, [ME]],
        "GET /organizations/current/invitations": [200, []],
      });
      const answered = vi.mocked(fetch);
      let send!: () => void;
      vi.stubGlobal(
        "fetch",
        vi.fn((input: RequestInfo | URL, init?: RequestInit) =>
          init?.method === "POST"
            ? new Promise<Response>((resolve) => {
                send = () => resolve(new Response(JSON.stringify(PENDING), { status: 201 }));
              })
            : answered(input, init),
        ),
      );
      renderPage(LINKED);
      await screen.findByTestId("row-me");

      fireEvent.click(screen.getByRole("button", { name: "Invite users" }));
      const dialog = await screen.findByRole("dialog", { name: "Invite users to Acme" });
      typeEmails(dialog, "pat@example.com");
      fireEvent.click(within(dialog).getByRole("button", { name: "Send invite" }));

      const cancel = within(dialog).getByRole("button", { name: "Cancel" }) as HTMLButtonElement;
      await waitFor(() => expect(cancel.disabled).toBe(true));
      fireEvent.keyDown(dialog, { key: "Escape" });
      expect(screen.getByRole("dialog", { name: "Invite users to Acme" })).toBeTruthy();

      send();
      expect(await within(dialog).findByText("Invite emailed to pat@example.com.")).toBeTruthy();
    });

    it("keeps workspace invite links where the members are Switch's own", async () => {
      const calls = answerFetch({
        "GET /organizations/current/members": [200, [ME]],
        "GET /organizations/current/workspaces": [200, WORKSPACES],
      });
      renderPage();
      await screen.findByTestId("row-me");

      expect(screen.queryByText("Invitations")).toBeNull();
      expect(calls.some((c) => c.path === "/organizations/current/invitations")).toBe(false);
    });
  });
});
