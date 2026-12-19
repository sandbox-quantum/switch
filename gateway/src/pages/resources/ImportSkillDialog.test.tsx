import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../../data/gatewayCall";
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

  const pickFile = (file: File) => {
    const input = document.querySelector('input[accept=".zip,.md"]') as HTMLInputElement;
    fireEvent.change(input, { target: { files: [file] } });
  };
  const dropzone = () => screen.getByRole("dialog").querySelector("[aria-busy]") as HTMLElement;
  const SKILL_MD = "---\nname: release-notes\ndescription: Write release notes\n---\n\n# Release\n";
  const HEADER_MESSAGE = /doesn't have a skill header \(name and description at the top\)/i;
  const preview = (over: Record<string, unknown> = {}) => ({
    requires_confirmation: true,
    preview_sha256: "sha-1",
    slug: "release-notes",
    suggested_slug: "release-notes",
    existing_skill_id: null,
    title: "Release",
    description: "Write release notes",
    source_kind: "folder",
    files: [{ path: "SKILL.md", size_bytes: 60 }],
    total_size_bytes: 60,
    skipped_files: [],
    ...over,
  });
  const reimportPreview = {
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
  };

  it("renders the dropzone with server limit, no Continue and no GitHub input", async () => {
    render(<ImportSkillDialog open onClose={vi.fn()} />);
    expect(screen.getByText(/Drop a folder, a \.zip or a skill's \.md file here/i)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Continue" })).toBeNull();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeTruthy();
    expect(screen.queryByLabelText(/GitHub link/i)).toBeNull();
    await waitFor(() => {
      expect(screen.getByText(/up to 10 MB/i)).toBeTruthy();
    });
  });

  it("goes straight to the preview when a lone .md is picked, whatever its name or case", async () => {
    importSkillMock.mockResolvedValueOnce(preview());
    render(<ImportSkillDialog open onClose={vi.fn()} />);
    const file = new File([SKILL_MD], "Notes.MD", { type: "text/markdown" });
    pickFile(file);

    expect(await screen.findByRole("button", { name: /^Import 1 file$/i })).toBeTruthy();
    expect(screen.getByText("From Notes.MD")).toBeTruthy();
    expect(importSkillMock).toHaveBeenCalledWith(
      { kind: "md", file },
      expect.objectContaining({ preview: true }),
    );

    // Back returns to an empty step 1.
    fireEvent.click(screen.getByRole("button", { name: /← Back/i }));
    expect(screen.getByText(/Drop a folder, a \.zip or a skill's \.md file here/i)).toBeTruthy();
    expect(screen.queryByText("Notes.MD")).toBeNull();
  });

  it("shows a spinner and takes no other pick while the check runs", async () => {
    importSkillMock.mockReturnValueOnce(new Promise(() => {}));
    render(<ImportSkillDialog open onClose={vi.fn()} />);
    pickFile(new File(["PK"], "bundle.zip", { type: "application/zip" }));

    expect(await screen.findByText("Reading files…")).toBeTruthy();
    expect(dropzone().getAttribute("aria-busy")).toBe("true");
    pickFile(new File(["PK"], "other.zip", { type: "application/zip" }));
    expect(importSkillMock).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["no header", "# Just notes\n"],
    ["a name but no description", "---\nname: notes\n---\n\n# Notes\n"],
  ])("keeps a .md with %s on step 1, showing the file and asking if it is a skill", async (_label, content) => {
    render(<ImportSkillDialog open onClose={vi.fn()} />);
    pickFile(new File([content], "notes.md", { type: "text/markdown" }));

    expect(await screen.findByText(HEADER_MESSAGE)).toBeTruthy();
    expect(screen.getByText("notes.md")).toBeTruthy();
    expect(importSkillMock).not.toHaveBeenCalled();
  });

  it.each([
    ["no description", { description: "" }],
    ["no name, so the default one", { slug: "imported-skill", suggested_slug: "imported-skill" }],
  ])("shows the header message when the server finds %s in the .md", async (_label, over) => {
    importSkillMock.mockResolvedValueOnce(preview(over));
    render(<ImportSkillDialog open onClose={vi.fn()} />);
    pickFile(new File([SKILL_MD], "notes.md", { type: "text/markdown" }));

    expect(await screen.findByText(HEADER_MESSAGE)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /^Import 1 file$/i })).toBeNull();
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

      expect(await screen.findByText(shown)).toBeTruthy();
      expect(screen.getByText("notes.md")).toBeTruthy();
    },
  );

  it("refuses a dropped .txt, then checks the next pick straight away", async () => {
    importSkillMock.mockResolvedValueOnce(preview());
    render(<ImportSkillDialog open onClose={vi.fn()} />);
    const txt = new File(["hello"], "notes.txt", { type: "text/plain" });
    fireEvent.drop(dropzone(), {
      dataTransfer: { items: [{ webkitGetAsEntry: () => null }], files: [txt] },
    });

    expect(
      await screen.findByText(/Only a folder, a \.zip archive, or a \.md skill file/i),
    ).toBeTruthy();
    expect(screen.getByText("notes.txt")).toBeTruthy();
    expect(screen.getByText(/Drop another item, or/)).toBeTruthy();

    pickFile(new File([SKILL_MD], "release.md", { type: "text/markdown" }));
    expect(await screen.findByRole("button", { name: /^Import 1 file$/i })).toBeTruthy();
  });

  it("clears a refused pick with ×", async () => {
    render(<ImportSkillDialog open onClose={vi.fn()} />);
    pickFile(new File(["# Just notes\n"], "notes.md", { type: "text/markdown" }));
    expect(await screen.findByText(HEADER_MESSAGE)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Clear selection" }));
    expect(screen.queryByText(HEADER_MESSAGE)).toBeNull();
    expect(screen.queryByText("notes.md")).toBeNull();
    expect(screen.getByText(/Drop a folder, a \.zip or a skill's \.md file here/i)).toBeTruthy();
  });

  it("refuses a .md bigger than a SKILL.md may be, before reading it", async () => {
    render(<ImportSkillDialog open onClose={vi.fn()} />);
    await waitFor(() => expect(loadSkillLimitsMock).toHaveBeenCalled());
    const big = new File([SKILL_MD + "x".repeat(64 * 1024)], "big.md", { type: "text/markdown" });
    const text = vi.spyOn(big, "text");
    pickFile(big);

    expect(
      await screen.findByText(/That file is too big for a skill \(more than 64 KB\)/),
    ).toBeTruthy();
    expect(screen.getByText("big.md")).toBeTruthy();
    expect(text).not.toHaveBeenCalled();
    expect(importSkillMock).not.toHaveBeenCalled();
  });

  it("shows a folder that can't be read the same way", async () => {
    render(<ImportSkillDialog open onClose={vi.fn()} />);
    const folderInput = document.querySelector("input[webkitdirectory]") as HTMLInputElement;
    const stray = new File(["# hi"], "README.md");
    Object.defineProperty(stray, "webkitRelativePath", { value: "docs/README.md" });
    fireEvent.change(folderInput, { target: { files: [stray] } });

    expect(await screen.findByText(/no SKILL\.md in that folder/i)).toBeTruthy();
    expect(screen.getByText("docs")).toBeTruthy();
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
    pickFile(new File(["PK"], "bundle.zip", { type: "application/zip" }));

    expect(await screen.findByText(/skills were found in subfolders/i)).toBeTruthy();
    expect(screen.getByText("skills/alpha")).toBeTruthy();
    expect(screen.getByText("skills/beta")).toBeTruthy();
    expect(screen.getByText("bundle.zip")).toBeTruthy();
  });

  it("threads preview_sha256 into confirm and handles 409 preview_changed", async () => {
    importSkillMock.mockResolvedValueOnce(preview({ slug: "release", suggested_slug: "release" }));
    importSkillMock.mockRejectedValueOnce(
      new ApiError(
        409,
        { error_code: "preview_changed", message: "The skill files changed since the preview." },
        "The skill files changed since the preview.",
      ),
    );
    render(<ImportSkillDialog open onClose={vi.fn()} />);
    pickFile(new File(["PK"], "release.zip", { type: "application/zip" }));

    fireEvent.click(await screen.findByRole("button", { name: /^Import 1 file$/i }));

    expect(await screen.findByText(/changed since the preview/i)).toBeTruthy();
    expect(importSkillMock).toHaveBeenLastCalledWith(
      expect.objectContaining({ kind: "zip" }),
      expect.objectContaining({ confirm: true, previewSha256: "sha-1" }),
    );
    expect(screen.getByText("release.zip")).toBeTruthy();
  });

  it("snapshots a dropped .zip before await and resets file input values on change", async () => {
    importSkillMock.mockResolvedValue(preview());
    render(<ImportSkillDialog open onClose={vi.fn()} />);
    const zipFile = new File(["PK"], "dropped.zip", { type: "application/zip" });

    // Simulate browser clearing DataTransfer.files after the synchronous drop handler returns.
    let filesSnapshot: File[] = [zipFile];
    const fakeDataTransfer = {
      items: [{ webkitGetAsEntry: () => null }],
      get files() {
        return filesSnapshot;
      },
    };
    fireEvent.drop(dropzone(), { dataTransfer: fakeDataTransfer });
    filesSnapshot = [];

    await waitFor(() => {
      expect(importSkillMock).toHaveBeenCalledWith(
        { kind: "zip", file: zipFile },
        expect.objectContaining({ preview: true }),
      );
    });

    // Hidden inputs must clear value so re-picking the same file fires onChange.
    fireEvent.click(await screen.findByRole("button", { name: /← Back/i }));
    const zipInput = document.querySelector('input[accept=".zip,.md"]') as HTMLInputElement;
    fireEvent.change(zipInput, { target: { files: [zipFile] } });
    expect(zipInput.value).toBe("");
  });

  it("resets re-import target when clicking Back after Replace mine instead", async () => {
    importSkillMock.mockResolvedValueOnce(
      preview({ slug: "alpha", suggested_slug: "alpha-2", existing_skill_id: "sk-alpha" }),
    );
    reimportSkillMock.mockResolvedValueOnce(reimportPreview);
    importSkillMock.mockResolvedValueOnce(preview({ slug: "beta", suggested_slug: "beta" }));

    render(<ImportSkillDialog open onClose={vi.fn()} />);
    pickFile(new File(["PK"], "alpha.zip", { type: "application/zip" }));
    fireEvent.click(await screen.findByText(/Replace mine instead/i));
    fireEvent.click(await screen.findByRole("button", { name: /← Back/i }));

    // Picking a different zip must call importSkill (not reimportSkill).
    pickFile(new File(["PK"], "beta.zip", { type: "application/zip" }));

    await waitFor(() => {
      expect(importSkillMock).toHaveBeenCalledTimes(2);
      expect(reimportSkillMock).toHaveBeenCalledTimes(1);
    });
  });

  it("re-imports from a lone .md", async () => {
    reimportSkillMock.mockResolvedValueOnce(reimportPreview);
    render(
      <ImportSkillDialog
        open
        reimportTarget={{ id: "sk-rel", title: "Release", slug: "release-notes" }}
        onClose={vi.fn()}
      />,
    );
    const file = new File([SKILL_MD], "release.md", { type: "text/markdown" });
    pickFile(file);

    expect(await screen.findByText(/replaced with the 1 file from release\.md/i)).toBeTruthy();
    expect(reimportSkillMock).toHaveBeenCalledWith(
      "sk-rel",
      { kind: "md", file },
      expect.objectContaining({ confirm: false }),
    );
  });

  it("takes no other pick while a dropped folder is still being read", async () => {
    render(<ImportSkillDialog open onClose={vi.fn()} />);
    // A folder whose listing never comes back.
    const folder = {
      isDirectory: true,
      isFile: false,
      name: "slow",
      createReader: () => ({ readEntries: () => {} }),
    };
    fireEvent.drop(dropzone(), {
      dataTransfer: { items: [{ webkitGetAsEntry: () => folder }], files: [] },
    });

    await waitFor(() => expect(dropzone().getAttribute("aria-busy")).toBe("true"));
    pickFile(new File([SKILL_MD], "notes.md", { type: "text/markdown" }));
    expect(importSkillMock).not.toHaveBeenCalled();
  });

  it("asks for a letter or number when the .md's name has none", async () => {
    render(<ImportSkillDialog open onClose={vi.fn()} />);
    pickFile(new File(["---\nname: 技能\ndescription: d\n---\n"], "skill.md", { type: "text/markdown" }));

    expect(await screen.findByText("This skill's name needs at least one letter or number.")).toBeTruthy();
    expect(importSkillMock).not.toHaveBeenCalled();
  });

  it("gives a .md over the upload limit the skill's own size message", async () => {
    render(<ImportSkillDialog open onClose={vi.fn()} />);
    await waitFor(() => expect(loadSkillLimitsMock).toHaveBeenCalled());
    const huge = new File(["x"], "huge.md", { type: "text/markdown" });
    Object.defineProperty(huge, "size", { value: 11 * 1024 * 1024 });
    pickFile(huge);

    expect(
      await screen.findByText(/That file is too big for a skill \(more than 64 KB\)/),
    ).toBeTruthy();
  });

  it("does nothing with a drop when the dialog closed while it was being read", async () => {
    const { rerender } = render(<ImportSkillDialog open onClose={vi.fn()} />);
    const md = new File([SKILL_MD], "notes.md", { type: "text/markdown" });
    // Checking a picked .md starts by reading it.
    const read = vi.spyOn(md, "text");
    fireEvent.drop(dropzone(), {
      dataTransfer: { items: [{ webkitGetAsEntry: () => null }], files: [md] },
    });
    rerender(<ImportSkillDialog open={false} onClose={vi.fn()} />);

    await act(async () => {});
    expect(read).not.toHaveBeenCalled();
  });
});
