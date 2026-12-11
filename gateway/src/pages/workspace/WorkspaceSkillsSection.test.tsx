import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SKILLS_GITHUB_IMPORT } from "../../data/featureFlags";
import WorkspaceSkillsSection from "./WorkspaceSkillsSection";

const state = vi.hoisted(() => ({
  flagOn: true,
  administersWorkspace: true,
  loadSettings: vi.fn(),
  updateSettings: vi.fn(),
}));

vi.mock("../../data/AuthContext", () => ({
  useAuth: () => ({
    session: {
      tenant: { id: "t1", name: "Core" },
      organization: { id: "o1", name: "Acme Corp" },
    },
    capabilities: {
      administersWorkspace: state.administersWorkspace,
      features: { [SKILLS_GITHUB_IMPORT]: state.flagOn },
    },
  }),
}));

vi.mock("../../data/api", () => ({
  loadWorkspaceSkillsSettings: () => state.loadSettings(),
  updateWorkspaceSkillsSettings: (enabled: boolean) => state.updateSettings(enabled),
}));

describe("WorkspaceSkillsSection", () => {
  afterEach(() => {
    cleanup();
    state.flagOn = true;
    state.administersWorkspace = true;
    state.loadSettings.mockReset();
    state.updateSettings.mockReset();
  });

  it("renders nothing when the server feature flag is off", () => {
    state.flagOn = false;
    const { container } = render(<WorkspaceSkillsSection />);
    expect(container.innerHTML).toBe("");
    expect(state.loadSettings).not.toHaveBeenCalled();
  });

  it("disables the switch when turned off at the organization level", async () => {
    state.loadSettings.mockResolvedValue({
      github_import_enabled: false,
      workspace_github_import_enabled: true,
      org_github_import_enabled: false,
      server_flag_enabled: true,
      disabled_by: "organization",
      organization_name: "Acme Corp",
    });

    render(<WorkspaceSkillsSection />);

    const toggle = await screen.findByRole("switch", {
      name: "Allow importing skills from GitHub",
    });
    expect((toggle as HTMLInputElement).disabled).toBe(true);
    expect((toggle as HTMLInputElement).checked).toBe(false);
    expect(screen.getByText(/Turned off for every workspace in Acme Corp/)).toBeTruthy();
  });

  it("renders the switch read-only for a workspace member", async () => {
    state.administersWorkspace = false;
    state.loadSettings.mockResolvedValue({
      github_import_enabled: true,
      workspace_github_import_enabled: true,
      org_github_import_enabled: true,
      server_flag_enabled: true,
      disabled_by: null,
    });

    render(<WorkspaceSkillsSection />);

    const toggle = await screen.findByRole("switch", {
      name: "Allow importing skills from GitHub",
    });
    expect((toggle as HTMLInputElement).disabled).toBe(true);
    expect((toggle as HTMLInputElement).checked).toBe(true);
  });

  it("lets a workspace admin toggle GitHub import", async () => {
    state.loadSettings.mockResolvedValue({
      github_import_enabled: true,
      workspace_github_import_enabled: true,
      org_github_import_enabled: true,
      server_flag_enabled: true,
      disabled_by: null,
    });
    state.updateSettings.mockResolvedValue({
      github_import_enabled: false,
      workspace_github_import_enabled: false,
      org_github_import_enabled: true,
      server_flag_enabled: true,
      disabled_by: "workspace",
    });

    render(<WorkspaceSkillsSection />);

    const toggle = await screen.findByRole("switch", {
      name: "Allow importing skills from GitHub",
    });
    expect((toggle as HTMLInputElement).disabled).toBe(false);
    fireEvent.click(toggle);
    await waitFor(() => expect(state.updateSettings).toHaveBeenCalledWith(false));
  });

  it("shows an error with Retry and no switch when loading settings fails", async () => {
    state.loadSettings
      .mockRejectedValueOnce(new Error("Workspace settings failed"))
      .mockResolvedValueOnce({
        github_import_enabled: true,
        workspace_github_import_enabled: true,
        org_github_import_enabled: true,
        server_flag_enabled: true,
        disabled_by: null,
      });

    render(<WorkspaceSkillsSection />);

    expect(await screen.findByText("Workspace settings failed")).toBeTruthy();
    expect(screen.queryByRole("switch")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    const toggle = await screen.findByRole("switch", {
      name: "Allow importing skills from GitHub",
    });
    expect((toggle as HTMLInputElement).checked).toBe(true);
  });
});
