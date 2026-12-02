import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { answerFetch } from "../test/answerFetch";
import WorkspaceMenu from "./WorkspaceMenu";

const auth = vi.hoisted(() => ({ membersFromDirectory: false }));

const ACME = {
  id: "t1",
  slug: "acme",
  name: "Acme",
  role: "admin",
  organization_role: "org_admin",
  organization_id: "o1",
  archived_at: null,
};

vi.mock("../data/AuthContext", () => ({
  useAuth: () => ({
    session: { tenant: ACME, tenants: [ACME] },
    capabilities: {
      administersWorkspace: true,
      membersFromDirectory: auth.membersFromDirectory,
    },
  }),
}));

function renderMenu() {
  render(
    <WorkspaceMenu
      anchor={document.body}
      onClose={() => {}}
      organizations={[{ id: "o1", name: "Acme Org" }]}
      organizationsError={null}
      onSwitch={() => {}}
      onInvite={() => {}}
    />,
  );
}

describe("WorkspaceMenu", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    auth.membersFromDirectory = false;
  });

  it("lets an admin invite people to the current workspace", async () => {
    answerFetch({ "GET /tenants/counts": [200, []] });
    renderMenu();

    expect(await screen.findByText("Invite people to Acme")).toBeTruthy();
  });

  it("offers no invite where the organization's members come from a directory", async () => {
    auth.membersFromDirectory = true;
    answerFetch({ "GET /tenants/counts": [200, []] });
    renderMenu();

    expect(await screen.findByText("Acme")).toBeTruthy();
    expect(screen.queryByText("Invite people to Acme")).toBeNull();
  });
});
