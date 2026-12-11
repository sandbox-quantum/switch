import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import SkillImportDialog from "./SkillImportDialog";

const api = vi.hoisted(() => ({
  loadSettings: vi.fn(),
  importSkill: vi.fn(),
  reimportSkill: vi.fn(),
  loadSkill: vi.fn(),
}));

vi.mock("../../data/api", async () => {
  const actual = await vi.importActual<typeof import("../../data/api")>("../../data/api");
  return {
    ...actual,
    loadWorkspaceSkillsSettings: () => api.loadSettings(),
    importSkill: (input: unknown) => api.importSkill(input),
    reimportSkill: (id: string, input: unknown) => api.reimportSkill(id, input),
    loadSkill: (id: string) => api.loadSkill(id),
  };
});
import { ApiError, type SkillDetail } from "../../data/api";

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

  it("previews and confirms a GitHub import", async () => {
    api.loadSettings.mockResolvedValue({
      github_import_enabled: true,
      workspace_github_import_enabled: true,
      org_github_import_enabled: true,
      server_flag_enabled: true,
      disabled_by: null,
    });
    const createdSkill: SkillDetail = {
      id: "skill-1",
      slug: "demo",
      title: "Demo Skill",
      description: "Helpful skill",
      owner_id: "u1",
      owner_name: "Alice",
      attached_agents_count: 0,
      file_count: 1,
      source_url: "https://github.com/acme/demo",
      source_kind: "github",
      imported_at: "2026-12-11T00:00:00Z",
      trust_status: "clean",
      trust_note: null,
      created_at: "2026-12-11T00:00:00Z",
      updated_at: "2026-12-11T00:00:00Z",
      content: "---\nname: demo\ndescription: Helpful skill\n---\n# Demo\n",
      files: {},
      attached_agents: [],
      edited_since_import: false,
    };
    api.importSkill
      .mockResolvedValueOnce({
        status: "confirmation_required",
        slug: "demo",
        title: "Demo Skill",
        description: "Helpful skill",
        files: [{ path: "SKILL.md", size_bytes: 55 }],
        skipped_files: [],
        file_count: 1,
        source_kind: "github",
        source_url: "https://github.com/acme/demo",
        preview_sha256: "sha-v1",
        skill: null,
      })
      .mockResolvedValueOnce({
        status: "imported",
        slug: "demo",
        title: "Demo Skill",
        description: "Helpful skill",
        files: [{ path: "SKILL.md", size_bytes: 55 }],
        skipped_files: [],
        file_count: 1,
        source_kind: "github",
        source_url: "https://github.com/acme/demo",
        preview_sha256: "sha-v1",
        skill: createdSkill,
      });

    const onImported = vi.fn();
    render(<SkillImportDialog open onClose={() => {}} onImported={onImported} />);

    const urlField = await screen.findByLabelText("GitHub link");
    fireEvent.change(urlField, { target: { value: "https://github.com/acme/demo" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    expect(await screen.findByText('Import "demo"')).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Import 1 file" }));

    await waitFor(() => expect(onImported).toHaveBeenCalledWith(createdSkill));
    expect(api.importSkill).toHaveBeenLastCalledWith(
      expect.objectContaining({ confirm: true, previewSha256: "sha-v1" }),
    );
  });

  it("re-runs preview automatically on 409 preview_changed during re-import confirm", async () => {
    api.loadSettings.mockResolvedValue({
      github_import_enabled: true,
      workspace_github_import_enabled: true,
      org_github_import_enabled: true,
      server_flag_enabled: true,
      disabled_by: null,
    });
    const target: SkillDetail = {
      id: "skill-42",
      slug: "demo",
      title: "Demo Skill",
      description: "v1",
      owner_id: "u1",
      owner_name: "Alice",
      attached_agents_count: 0,
      file_count: 1,
      source_url: "https://github.com/acme/demo",
      source_kind: "github",
      imported_at: "2026-12-11T00:00:00Z",
      trust_status: "clean",
      trust_note: null,
      created_at: "2026-12-11T00:00:00Z",
      updated_at: "2026-12-11T00:00:00Z",
      content: "---\nname: demo\ndescription: v1\n---\n# V1\n",
      files: {},
      attached_agents: [],
      edited_since_import: false,
    };

    api.reimportSkill
      // 1. Initial preview
      .mockResolvedValueOnce({
        status: "confirmation_required",
        diff: { changed: 1, added: 0, removed: 0 },
        edited_since_import: false,
        renamed_from: null,
        files: [{ path: "SKILL.md", size_bytes: 40 }],
        skipped_files: [],
        source_url: "https://github.com/acme/demo",
        source_kind: "github",
        preview_sha256: "stale-sha",
        skill: null,
      })
      // 2. Confirm fails with 409 preview_changed
      .mockRejectedValueOnce(
        new ApiError(
          409,
          { code: "preview_changed", message: "The skill or source changed." },
          "The skill or source changed.",
        ),
      )
      // 3. Automatic re-preview returns updated diff & sha
      .mockResolvedValueOnce({
        status: "confirmation_required",
        diff: { changed: 1, added: 2, removed: 0 },
        edited_since_import: true,
        renamed_from: null,
        files: [{ path: "SKILL.md", size_bytes: 45 }],
        skipped_files: [],
        source_url: "https://github.com/acme/demo",
        source_kind: "github",
        preview_sha256: "fresh-sha",
        skill: null,
      });

    render(
      <SkillImportDialog open reimportTarget={target} onClose={() => {}} onImported={() => {}} />,
    );

    await screen.findByLabelText("GitHub link");
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(await screen.findByText('Replace "Demo Skill"?')).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Replace skill" }));

    expect(
      await screen.findByText(/changed while you were reviewing/i),
    ).toBeTruthy();
    expect(
      screen.getByText("1 file changes, 2 are new and 0 are removed."),
    ).toBeTruthy();
    expect(api.reimportSkill).toHaveBeenCalledTimes(3);
  });

  it("shows clickable candidate_paths when a GitHub repo contains multiple skills", async () => {
    api.loadSettings.mockResolvedValue({
      github_import_enabled: true,
      workspace_github_import_enabled: true,
      org_github_import_enabled: true,
      server_flag_enabled: true,
      disabled_by: null,
    });
    api.importSkill
      .mockRejectedValueOnce(
        new ApiError(
          400,
          {
            code: "multiple_skills_found",
            message: "Multiple skills found in this repository.",
            candidate_paths: ["skills/alpha", "skills/beta"],
          },
          "Multiple skills found in this repository.",
        ),
      )
      .mockResolvedValueOnce({
        status: "confirmation_required",
        slug: "alpha",
        title: "Alpha",
        description: "",
        files: [{ path: "SKILL.md", size_bytes: 20 }],
        skipped_files: [],
        file_count: 1,
        source_kind: "github",
        source_url: "https://github.com/acme/repo/tree/HEAD/skills/alpha",
        preview_sha256: "sha-alpha",
        skill: null,
      });

    render(<SkillImportDialog open onClose={() => {}} onImported={() => {}} />);

    const urlField = await screen.findByLabelText("GitHub link");
    fireEvent.change(urlField, { target: { value: "https://github.com/acme/repo" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    const alphaBtn = await screen.findByRole("button", { name: "skills/alpha" });
    expect(screen.getByRole("button", { name: "skills/beta" })).toBeTruthy();

    fireEvent.click(alphaBtn);
    expect(await screen.findByText('Import "alpha"')).toBeTruthy();
    expect(api.importSkill).toHaveBeenLastCalledWith(
      expect.objectContaining({
        source: "github",
        url: "https://github.com/acme/repo/tree/HEAD/skills/alpha",
      }),
    );
  });

  it("shows an error with Retry when workspace skills settings fail to load", async () => {
    api.loadSettings
      .mockRejectedValueOnce(new Error("network down"))
      .mockResolvedValueOnce({
        github_import_enabled: true,
        workspace_github_import_enabled: true,
        org_github_import_enabled: true,
        server_flag_enabled: true,
        disabled_by: null,
      });

    render(<SkillImportDialog open onClose={() => {}} onImported={() => {}} />);

    expect(
      await screen.findByText("Could not check GitHub import settings."),
    ).toBeTruthy();
    expect(screen.queryByText(/turned off/)).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByLabelText("GitHub link")).toBeTruthy();
  });

  it("shows the design copy when skill_md_missing is returned", async () => {
    api.loadSettings.mockResolvedValue({
      github_import_enabled: true,
      workspace_github_import_enabled: true,
      org_github_import_enabled: true,
      server_flag_enabled: true,
      disabled_by: null,
    });
    api.importSkill.mockRejectedValueOnce(
      new ApiError(
        400,
        { code: "skill_md_missing", message: "No SKILL.md found" },
        "No SKILL.md found",
      ),
    );

    render(<SkillImportDialog open onClose={() => {}} onImported={() => {}} />);

    const urlField = await screen.findByLabelText("GitHub link");
    fireEvent.change(urlField, { target: { value: "https://github.com/acme/empty" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    expect(await screen.findByText("There's no SKILL.md in that folder.")).toBeTruthy();
  });

  it("joins candidate_paths onto an existing GitHub tree subfolder URL", async () => {
    api.loadSettings.mockResolvedValue({
      github_import_enabled: true,
      workspace_github_import_enabled: true,
      org_github_import_enabled: true,
      server_flag_enabled: true,
      disabled_by: null,
    });
    api.importSkill
      .mockRejectedValueOnce(
        new ApiError(
          400,
          {
            code: "multiple_skills_found",
            message: "Multiple skills found.",
            candidate_paths: ["a", "b"],
          },
          "Multiple skills found.",
        ),
      )
      .mockResolvedValueOnce({
        status: "confirmation_required",
        slug: "a",
        title: "Skill A",
        description: "",
        files: [{ path: "SKILL.md", size_bytes: 20 }],
        skipped_files: [],
        file_count: 1,
        source_kind: "github",
        source_url: "https://github.com/acme/repo/tree/main/skills/a",
        preview_sha256: "sha-a",
        skill: null,
      });

    render(<SkillImportDialog open onClose={() => {}} onImported={() => {}} />);

    const urlField = await screen.findByLabelText("GitHub link");
    fireEvent.change(urlField, {
      target: { value: "https://github.com/acme/repo/tree/main/skills" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    const aBtn = await screen.findByRole("button", { name: "a" });
    fireEvent.click(aBtn);

    expect(await screen.findByText('Import "a"')).toBeTruthy();
    expect(api.importSkill).toHaveBeenLastCalledWith(
      expect.objectContaining({
        source: "github",
        url: "https://github.com/acme/repo/tree/main/skills/a",
      }),
    );
  });

  it("renders candidate_paths as plain text (not buttons) for zip uploads", async () => {
    api.loadSettings.mockResolvedValue({
      github_import_enabled: false,
      workspace_github_import_enabled: true,
      org_github_import_enabled: true,
      server_flag_enabled: false,
      disabled_by: "server_flag",
    });
    api.importSkill.mockRejectedValueOnce(
      new ApiError(
        400,
        {
          code: "multiple_skills_found",
          message: "Multiple skills found.",
          candidate_paths: ["pack/alpha", "pack/beta"],
        },
        "Multiple skills found.",
      ),
    );

    render(<SkillImportDialog open onClose={() => {}} onImported={() => {}} />);
    await waitFor(() => expect(screen.queryByText(/Checking GitHub import settings/)).toBeNull());

    const zipInput = document.querySelector(
      'input[accept=".zip,application/zip"]',
    ) as HTMLInputElement;
    const zipFile = new File(["PK\x05\x06"], "bundle.zip", { type: "application/zip" });
    fireEvent.change(zipInput, { target: { files: [zipFile] } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    expect(await screen.findByText("Import one skill folder at a time.")).toBeTruthy();
    expect(screen.getByText(/pack\/alpha/)).toBeTruthy();
    expect(screen.getByText(/pack\/beta/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "pack/alpha" })).toBeNull();
  });
});
