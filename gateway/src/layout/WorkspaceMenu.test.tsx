import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { answerFetch } from "../test/answerFetch";
import WorkspaceMenu from "./WorkspaceMenu";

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
  }),
}));

function renderMenu(inviteTarget: string | null) {
  render(
    <WorkspaceMenu
      anchor={document.body}
      onClose={() => {}}
      organizations={[{ id: "o1", name: "Acme Org" }]}
      organizationsError={null}
      onSwitch={() => {}}
      inviteTarget={inviteTarget}
      onInvite={() => {}}
    />,
  );
}

describe("WorkspaceMenu", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("offers to invite people to where an invitation takes them", async () => {
    answerFetch({ "GET /tenants/counts": [200, []] });
    renderMenu("Acme Org");

    expect(await screen.findByText("Invite people to Acme Org")).toBeTruthy();
  });

  it("offers no invite to someone who may not invite", async () => {
    answerFetch({ "GET /tenants/counts": [200, []] });
    renderMenu(null);

    expect(await screen.findByText("Acme")).toBeTruthy();
    expect(screen.queryByText(/Invite people/)).toBeNull();
  });
});
