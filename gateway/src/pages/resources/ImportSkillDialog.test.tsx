import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../../data/api";
import ImportSkillDialog from "./ImportSkillDialog";

const loadSkillLimitsMock = vi.fn();
const importSkillMock = vi.fn();
const reimportSkillMock = vi.fn();

vi.mock("../../data/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../data/api")>();
  return {
    ...actual,
    loadSkillLimits: (...args: unknown[]) => loadSkillLimitsMock(...args),
    importSkill: (...args: unknown[]) => importSkillMock(...args),
    reimportSkill: (...args: unknown[]) => reimportSkillMock(...args),
  };
});

describe("ImportSkillDialog", () => {
  afterEach(() => {
    cleanup();
  });

  beforeEach(() => {
    vi.clearAllMocks();
    loadSkillLimitsMock.mockResolvedValue({
      upload_max_bytes: 10 * 1024 * 1024,
      max_skill_bytes: 64 * 1024,
      max_file_bytes: 64 * 1024,
      max_total_bytes: 256 * 1024,
      max_extra_files: 20,
      max_skills_per_agent: 16,
    });
  });

  it("renders the dropzone with server limit and no GitHub input", async () => {
    render(<ImportSkillDialog open onClose={vi.fn()} />);
    expect(screen.getByText(/Drop a folder, a \.zip or a skill's \.md file here/i)).toBeTruthy();
    expect(screen.queryByLabelText(/GitHub link/i)).toBeNull();
    await waitFor(() => {
      expect(screen.getByText(/up to 10 MB/i)).toBeTruthy();
    });
  });

  it("displays candidate_paths when multiple skills are found in subfolders", async () => {
    importSkillMock.mockRejectedValueOnce(
      new ApiError(
        400,
        {
          error_code: "multiple_skills_found",
          message: "No SKILL.md at the root, but skills were found in subfolders.",
          candidate_paths: ["skills/alpha", "skills/beta"],
        },
        "No SKILL.md at the root, but skills were found in subfolders.",
      ),
    );

    render(<ImportSkillDialog open onClose={vi.fn()} />);
    const zipInput = document.querySelector('input[accept=".zip,.md"]') as HTMLInputElement;
    const file = new File(["PK"], "bundle.zip", { type: "application/zip" });
    fireEvent.change(zipInput, { target: { files: [file] } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    await waitFor(() => {
      expect(screen.getByText(/skills were found in subfolders/i)).toBeTruthy();
      expect(screen.getByText("skills/alpha")).toBeTruthy();
      expect(screen.getByText("skills/beta")).toBeTruthy();
    });
  });

  it("threads preview_sha256 into confirm and handles 409 preview_changed", async () => {
    importSkillMock.mockResolvedValueOnce({
      requires_confirmation: true,
      preview_sha256: "sha-abc-123",
      slug: "release",
      suggested_slug: "release",
      existing_skill_id: null,
      title: "Release",
      description: "Steps",
      source_kind: "zip",
      files: [{ path: "SKILL.md", size_bytes: 42 }],
      total_size_bytes: 42,
      skipped_files: [],
    });
    importSkillMock.mockRejectedValueOnce(
      new ApiError(
        409,
        {
          error_code: "preview_changed",
          message: "The skill files changed since the preview.",
        },
        "The skill files changed since the preview.",
      ),
    );

    render(<ImportSkillDialog open onClose={vi.fn()} />);
    const zipInput = document.querySelector('input[accept=".zip,.md"]') as HTMLInputElement;
    const file = new File(["PK"], "release.zip", { type: "application/zip" });
    fireEvent.change(zipInput, { target: { files: [file] } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    await waitFor(() => {
      expect(screen.getByText(/Import "release"/i)).toBeTruthy();
    });

    fireEvent.click(screen.getByRole("button", { name: /^Import 1 file$/i }));

    await waitFor(() => {
      expect(importSkillMock).toHaveBeenLastCalledWith(
        expect.objectContaining({ kind: "zip" }),
        expect.objectContaining({ confirm: true, previewSha256: "sha-abc-123" }),
      );
      expect(screen.getByText(/changed since the preview/i)).toBeTruthy();
    });
  });

  it("snapshots dropped .zip before await and resets file input values on change", async () => {
    render(<ImportSkillDialog open onClose={vi.fn()} />);
    const dropzone = screen.getByText(/Drop a folder, a \.zip or a skill's \.md file here/i).closest("div")!;
    const zipFile = new File(["PK"], "dropped.zip", { type: "application/zip" });

    // Simulate browser clearing DataTransfer.files after the synchronous drop handler returns.
    let filesSnapshot: File[] = [zipFile];
    const fakeDataTransfer = {
      items: [{ webkitGetAsEntry: () => null }],
      get files() {
        return filesSnapshot;
      },
    };
    fireEvent.drop(dropzone, { dataTransfer: fakeDataTransfer });
    filesSnapshot = [];

    await waitFor(() => {
      expect(screen.getByText(/Selected: dropped\.zip/i)).toBeTruthy();
    });

    // Hidden inputs must clear value so re-picking the same file fires onChange.
    const zipInput = document.querySelector('input[accept=".zip,.md"]') as HTMLInputElement;
    fireEvent.change(zipInput, { target: { files: [zipFile] } });
    expect(zipInput.value).toBe("");
  });

  it("resets re-import target when clicking Back after Replace mine instead", async () => {
    importSkillMock.mockResolvedValueOnce({
      requires_confirmation: true,
      preview_sha256: "sha-1",
      slug: "alpha",
      suggested_slug: "alpha-2",
      existing_skill_id: "sk-alpha",
      title: "Alpha",
      description: "",
      source_kind: "zip",
      files: [{ path: "SKILL.md", size_bytes: 20 }],
      total_size_bytes: 20,
      skipped_files: [],
    });
    reimportSkillMock.mockResolvedValueOnce({
      requires_confirmation: true,
      preview_sha256: "sha-reimp",
      skill_id: "sk-alpha",
      slug: "alpha",
      title: "Alpha",
      source_kind: "zip",
      file_count: 1,
      total_size_bytes: 20,
      files: [{ path: "SKILL.md", size_bytes: 20 }],
      diff: { changed: 1, added: 0, removed: 0 },
      skipped_files: [],
      renamed_from: null,
      edited_since_import: false,
      description_preserved: false,
      attached_agents: [],
    });
    importSkillMock.mockResolvedValueOnce({
      requires_confirmation: true,
      preview_sha256: "sha-2",
      slug: "beta",
      suggested_slug: "beta",
      existing_skill_id: null,
      title: "Beta",
      description: "",
      source_kind: "zip",
      files: [{ path: "SKILL.md", size_bytes: 20 }],
      total_size_bytes: 20,
      skipped_files: [],
    });

    render(<ImportSkillDialog open onClose={vi.fn()} />);
    const zipInput = document.querySelector('input[accept=".zip,.md"]') as HTMLInputElement;
    fireEvent.change(zipInput, {
      target: { files: [new File(["PK"], "alpha.zip", { type: "application/zip" })] },
    });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    await waitFor(() => {
      expect(screen.getByText(/Replace mine instead/i)).toBeTruthy();
    });
    fireEvent.click(screen.getByText(/Replace mine instead/i));

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /← Back/i })).toBeTruthy();
    });
    fireEvent.click(screen.getByRole("button", { name: /← Back/i }));

    // Picking a different zip and continuing must call importSkill (not reimportSkill).
    fireEvent.change(zipInput, {
      target: { files: [new File(["PK"], "beta.zip", { type: "application/zip" })] },
    });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    await waitFor(() => {
      expect(importSkillMock).toHaveBeenCalledTimes(2);
      expect(reimportSkillMock).toHaveBeenCalledTimes(1);
    });
  });
  const pickFile = (file: File) => {
    const input = document.querySelector('input[accept=".zip,.md"]') as HTMLInputElement;
    fireEvent.change(input, { target: { files: [file] } });
  };
  const SKILL_MD = "---\nname: release-notes\ndescription: Write release notes\n---\n\n# Release\n";
  const HEADER_MESSAGE = /doesn't have a skill header \(name and description at the top\)/i;

  it("imports a lone .md, whatever its name or case, as a one-file skill", async () => {
    importSkillMock.mockResolvedValueOnce({
      requires_confirmation: true,
      preview_sha256: "sha-md",
      slug: "release-notes",
      suggested_slug: "release-notes",
      existing_skill_id: null,
      title: "Release",
      description: "Write release notes",
      source_kind: "folder",
      files: [{ path: "SKILL.md", size_bytes: 60 }],
      total_size_bytes: 60,
      skipped_files: [],
    });
    render(<ImportSkillDialog open onClose={vi.fn()} />);
    const file = new File([SKILL_MD], "Notes.MD", { type: "text/markdown" });
    pickFile(file);
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /^Import 1 file$/i })).toBeTruthy();
    });
    expect(screen.getByText("From Notes.MD")).toBeTruthy();
    expect(importSkillMock).toHaveBeenCalledWith(
      { kind: "md", file },
      expect.objectContaining({ preview: true }),
    );
  });

  it.each([
    ["no header", "# Just notes\n"],
    ["a name but no description", "---\nname: notes\n---\n\n# Notes\n"],
  ])("keeps a .md with %s on step 1 and asks if it is a skill", async (_label, content) => {
    render(<ImportSkillDialog open onClose={vi.fn()} />);
    pickFile(new File([content], "notes.md", { type: "text/markdown" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    await waitFor(() => {
      expect(screen.getByText(HEADER_MESSAGE)).toBeTruthy();
    });
    expect(importSkillMock).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Continue" })).toBeTruthy();
  });

  it("shows the header message when the server finds no description in the .md", async () => {
    importSkillMock.mockResolvedValueOnce({
      requires_confirmation: true,
      preview_sha256: "sha-md",
      slug: "notes",
      suggested_slug: "notes",
      existing_skill_id: null,
      title: "notes",
      description: "",
      source_kind: "folder",
      files: [{ path: "SKILL.md", size_bytes: 60 }],
      total_size_bytes: 60,
      skipped_files: [],
    });
    render(<ImportSkillDialog open onClose={vi.fn()} />);
    pickFile(new File([SKILL_MD], "notes.md", { type: "text/markdown" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    await waitFor(() => {
      expect(screen.getByText(HEADER_MESSAGE)).toBeTruthy();
    });
    expect(screen.queryByRole("button", { name: /^Import 1 file$/i })).toBeNull();
  });

  it("refuses a dropped single file that is not a .zip or .md, dropping the earlier pick", async () => {
    render(<ImportSkillDialog open onClose={vi.fn()} />);
    pickFile(new File([SKILL_MD], "release.md", { type: "text/markdown" }));
    expect(screen.getByText(/Selected: release\.md/i)).toBeTruthy();
    const dropzone = screen.getByText(/Drop a folder, a \.zip/i).closest("div")!;
    const txt = new File(["hello"], "notes.txt", { type: "text/plain" });
    fireEvent.drop(dropzone, {
      dataTransfer: { items: [{ webkitGetAsEntry: () => null }], files: [txt] },
    });

    await waitFor(() => {
      expect(screen.getByText(/Only a folder, a \.zip archive, or a \.md skill file/i)).toBeTruthy();
    });
    expect(screen.queryByText(/Selected:/i)).toBeNull();
    expect((screen.getByRole("button", { name: "Continue" }) as HTMLButtonElement).disabled).toBe(
      true,
    );
  });

  it("re-imports from a lone .md", async () => {
    reimportSkillMock.mockResolvedValueOnce({
      requires_confirmation: true,
      preview_sha256: "sha-reimp",
      skill_id: "sk-rel",
      slug: "release-notes",
      title: "Release",
      source_kind: "folder",
      file_count: 1,
      total_size_bytes: 60,
      files: [{ path: "SKILL.md", size_bytes: 60 }],
      diff: { changed: 1, added: 0, removed: 2 },
      skipped_files: [],
      renamed_from: null,
      edited_since_import: false,
      description_preserved: false,
      attached_agents: [],
    });
    render(
      <ImportSkillDialog
        open
        reimportTarget={{ id: "sk-rel", title: "Release", slug: "release-notes" }}
        onClose={vi.fn()}
      />,
    );
    const file = new File([SKILL_MD], "release.md", { type: "text/markdown" });
    pickFile(file);
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    await waitFor(() => {
      expect(screen.getByText(/replaced with the 1 file from release\.md/i)).toBeTruthy();
    });
    expect(reimportSkillMock).toHaveBeenCalledWith(
      "sk-rel",
      { kind: "md", file },
      expect.objectContaining({ confirm: false }),
    );
  });
  it.each([
    {
      flow: "import",
      reimport: false,
      serverMessage: "Invalid YAML frontmatter in SKILL.md: mapping values are not allowed here",
      shown: HEADER_MESSAGE,
    },
    {
      flow: "re-import",
      reimport: true,
      serverMessage: "SKILL.md frontmatter has duplicate key 'name'",
      shown: HEADER_MESSAGE,
    },
    {
      flow: "import",
      reimport: false,
      serverMessage: "skill description must be at most 1024 characters",
      shown: /at most 1024 characters/,
    },
  ])(
    "on $flow, shows $shown when the server refuses the .md with: $serverMessage",
    async ({ reimport, serverMessage, shown }) => {
      const refusal = new ApiError(
        422,
        { error_code: "invalid_skill_md", message: serverMessage },
        serverMessage,
      );
      (reimport ? reimportSkillMock : importSkillMock).mockRejectedValueOnce(refusal);
      render(
        <ImportSkillDialog
          open
          reimportTarget={reimport ? { id: "sk-rel", title: "Release", slug: "release-notes" } : null}
          onClose={vi.fn()}
        />,
      );
      pickFile(new File([SKILL_MD], "notes.md", { type: "text/markdown" }));
      fireEvent.click(screen.getByRole("button", { name: "Continue" }));

      await waitFor(() => {
        expect(screen.getByText(shown)).toBeTruthy();
      });
      expect(screen.getByRole("button", { name: "Continue" })).toBeTruthy();
    },
  );

  it("refuses a .md bigger than a SKILL.md may be, before reading it", async () => {
    render(<ImportSkillDialog open onClose={vi.fn()} />);
    await waitFor(() => expect(loadSkillLimitsMock).toHaveBeenCalled());
    const big = new File([SKILL_MD + "x".repeat(64 * 1024)], "big.md", { type: "text/markdown" });
    const text = vi.spyOn(big, "text");
    pickFile(big);

    expect(await screen.findByText(/That file is too big for a skill \(more than 64 KB\)/)).toBeTruthy();
    expect(screen.queryByText(/Selected:/i)).toBeNull();
    expect(text).not.toHaveBeenCalled();
  });

  it("drops the earlier pick when a folder can't be read", async () => {
    render(<ImportSkillDialog open onClose={vi.fn()} />);
    pickFile(new File([SKILL_MD], "release.md", { type: "text/markdown" }));
    const folderInput = document.querySelector("input[webkitdirectory]") as HTMLInputElement;
    const stray = new File(["# hi"], "README.md");
    Object.defineProperty(stray, "webkitRelativePath", { value: "docs/README.md" });
    fireEvent.change(folderInput, { target: { files: [stray] } });

    expect(await screen.findByText(/no SKILL\.md in that folder/i)).toBeTruthy();
    expect(screen.queryByText(/Selected:/i)).toBeNull();
  });
});
