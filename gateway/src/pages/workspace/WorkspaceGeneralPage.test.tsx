import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import WorkspaceGeneralPage from "./WorkspaceGeneralPage";

vi.mock("./DeleteWorkspaceSection", () => ({ default: () => null }));
vi.mock("./PeopleSection", () => ({ default: () => null }));
vi.mock("./PrivateChannelRoomsSection", () => ({ default: () => null }));
vi.mock("./RetentionSection", () => ({ default: () => null }));

const auth = vi.hoisted(() => ({ membersFromDirectory: false }));

vi.mock("../../data/AuthContext", () => ({
  useAuth: () => ({
    session: { tenant: { id: "t1", name: "Acme" } },
    capabilities: {
      administersWorkspace: true,
      canManageDataProtection: false,
      canDeleteWorkspace: false,
      membersFromDirectory: auth.membersFromDirectory,
      features: {},
    },
    recheck: async () => {},
  }),
}));

describe("WorkspaceGeneralPage", () => {
  afterEach(() => {
    cleanup();
    auth.membersFromDirectory = false;
  });

  it("lets whoever administers the workspace rename it", () => {
    render(<WorkspaceGeneralPage />);

    expect(screen.getByRole("button", { name: "Rename workspace" })).toBeTruthy();
  });

  it("offers no rename where the organization's members come from a directory", () => {
    auth.membersFromDirectory = true;
    render(<WorkspaceGeneralPage />);

    expect(screen.queryByRole("button", { name: "Rename workspace" })).toBeNull();
    expect(screen.getByText(/follows the organization's directory/)).toBeTruthy();
  });
});
