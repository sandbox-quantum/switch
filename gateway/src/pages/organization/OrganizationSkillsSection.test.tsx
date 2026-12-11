import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SKILLS_GITHUB_IMPORT } from "../../data/featureFlags";
import OrganizationSkillsSection from "./OrganizationSkillsSection";

const state = vi.hoisted(() => ({
  flagOn: true,
  loadSettings: vi.fn(),
  updateSettings: vi.fn(),
}));

vi.mock("../../data/AuthContext", () => ({
  useAuth: () => ({
    capabilities: {
      features: { [SKILLS_GITHUB_IMPORT]: state.flagOn },
    },
  }),
}));

vi.mock("../../data/api", () => ({
  loadOrgSkillsSettings: () => state.loadSettings(),
  updateOrgSkillsSettings: (enabled: boolean) => state.updateSettings(enabled),
}));

describe("OrganizationSkillsSection", () => {
  afterEach(() => {
    cleanup();
    state.flagOn = true;
    state.loadSettings.mockReset();
    state.updateSettings.mockReset();
  });

  it("renders nothing when the server feature flag is off", () => {
    state.flagOn = false;
    const { container } = render(<OrganizationSkillsSection orgName="Acme Corp" />);
    expect(container.innerHTML).toBe("");
    expect(state.loadSettings).not.toHaveBeenCalled();
  });

  it("shows the org-off copy with the organization name and lets an admin toggle", async () => {
    state.loadSettings.mockResolvedValue({
      github_import_enabled: false,
      server_flag_enabled: true,
    });
    state.updateSettings.mockResolvedValue({
      github_import_enabled: true,
      server_flag_enabled: true,
    });

    render(<OrganizationSkillsSection orgName="Acme Corp" />);

    const toggle = await screen.findByRole("switch", {
      name: "Allow importing skills from GitHub",
    });
    expect((toggle as HTMLInputElement).checked).toBe(false);
    expect(screen.getByText(/no workspace in Acme Corp can import skills from GitHub/)).toBeTruthy();

    fireEvent.click(toggle);
    await waitFor(() => expect(state.updateSettings).toHaveBeenCalledWith(true));
  });

  it("shows an error with Retry and no switch when loading settings fails", async () => {
    state.loadSettings
      .mockRejectedValueOnce(new Error("Server unavailable"))
      .mockResolvedValueOnce({
        github_import_enabled: true,
        server_flag_enabled: true,
      });

    render(<OrganizationSkillsSection orgName="Acme Corp" />);

    expect(await screen.findByText("Server unavailable")).toBeTruthy();
    expect(screen.queryByRole("switch")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    const toggle = await screen.findByRole("switch", {
      name: "Allow importing skills from GitHub",
    });
    expect((toggle as HTMLInputElement).checked).toBe(true);
  });
});
