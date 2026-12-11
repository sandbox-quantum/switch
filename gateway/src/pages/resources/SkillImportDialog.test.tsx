import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import SkillImportDialog from "./SkillImportDialog";

const api = vi.hoisted(() => ({
  loadSettings: vi.fn(),
  importSkill: vi.fn(),
  reimportSkill: vi.fn(),
  loadSkill: vi.fn(),
}));

vi.mock("../../data/api", () => ({
  loadWorkspaceSkillsSettings: () => api.loadSettings(),
  importSkill: (input: unknown) => api.importSkill(input),
  reimportSkill: (id: string, input: unknown) => api.reimportSkill(id, input),
  loadSkill: (id: string) => api.loadSkill(id),
}));

describe("SkillImportDialog", () => {
  afterEach(() => {
    cleanup();
    api.loadSettings.mockReset();
    api.importSkill.mockReset();
    api.reimportSkill.mockReset();
    api.loadSkill.mockReset();
  });

  it("hides the GitHub field when the server flag is off", async () => {
    api.loadSettings.mockResolvedValue({
      github_import_enabled: false,
      workspace_github_import_enabled: true,
      org_github_import_enabled: true,
      server_flag_enabled: false,
      disabled_by: "server_flag",
    });

    render(<SkillImportDialog open onClose={() => {}} onImported={() => {}} />);

    await waitFor(() => expect(screen.queryByText(/Checking GitHub import settings/)).toBeNull());
    expect(screen.queryByLabelText("GitHub link")).toBeNull();
    expect(screen.queryByText(/turned off/)).toBeNull();
  });

  it("explains when GitHub import is turned off for the organization", async () => {
    api.loadSettings.mockResolvedValue({
      github_import_enabled: false,
      workspace_github_import_enabled: true,
      org_github_import_enabled: false,
      server_flag_enabled: true,
      disabled_by: "organization",
    });

    render(<SkillImportDialog open onClose={() => {}} onImported={() => {}} />);

    expect(
      await screen.findByText("Importing from GitHub is turned off for your organization."),
    ).toBeTruthy();
    expect(screen.queryByLabelText("GitHub link")).toBeNull();
  });

  it("explains when GitHub import is turned off for the workspace", async () => {
    api.loadSettings.mockResolvedValue({
      github_import_enabled: false,
      workspace_github_import_enabled: false,
      org_github_import_enabled: true,
      server_flag_enabled: true,
      disabled_by: "workspace",
    });

    render(<SkillImportDialog open onClose={() => {}} onImported={() => {}} />);

    expect(
      await screen.findByText("Importing from GitHub is turned off for this workspace."),
    ).toBeTruthy();
    expect(screen.queryByLabelText("GitHub link")).toBeNull();
  });

  it("keeps Cancel enabled while fetching from GitHub and drops a late response", async () => {
    api.loadSettings.mockResolvedValue({
      github_import_enabled: true,
      workspace_github_import_enabled: true,
      org_github_import_enabled: true,
      server_flag_enabled: true,
      disabled_by: null,
    });

    let resolveFetch!: (value: unknown) => void;
    api.importSkill.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveFetch = resolve;
        }),
    );

    const onClose = vi.fn();
    render(<SkillImportDialog open onClose={onClose} onImported={() => {}} />);

    const urlField = await screen.findByLabelText("GitHub link");
    fireEvent.change(urlField, { target: { value: "https://github.com/acme/skills" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    await screen.findByRole("button", { name: "Fetching from GitHub…" });
    const cancelBtn = screen.getByRole("button", { name: "Cancel" });
    expect((cancelBtn as HTMLButtonElement).disabled).toBe(false);

    fireEvent.click(cancelBtn);
    expect(onClose).toHaveBeenCalledTimes(1);

    await act(async () => {
      resolveFetch({
        status: "confirmation_required",
        slug: "demo",
        title: "Demo",
        description: "",
        files: [{ path: "SKILL.md", size_bytes: 12 }],
        skipped_files: [],
        file_count: 1,
        source_kind: "github",
        source_url: "https://github.com/acme/skills",
        preview_sha256: "abc",
      });
      await Promise.resolve();
    });
    expect(screen.queryByText(/Import "demo"/)).toBeNull();
  });
});
