import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import SkillFilesEditor, {
  type EditableCompanionFile,
  makeWebCompanionRow,
} from "./SkillFilesEditor";
import { DEFAULT_SKILL_LIMITS, type SkillLimits } from "./skillFiles";

function Harness({
  initial,
  limits,
}: {
  initial: EditableCompanionFile[];
  limits?: SkillLimits;
}) {
  const [rows, setRows] = useState(initial);
  return (
    <SkillFilesEditor rows={rows} mainContent="# Skill\n" limits={limits} onChange={setRows} />
  );
}

const dropFiles = (files: File[]) => {
  fireEvent.drop(screen.getByRole("group", { name: "Drop files to add them" }), {
    dataTransfer: { files, types: ["Files"] },
  });
};

describe("SkillFilesEditor", () => {
  afterEach(() => {
    cleanup();
  });

  it("opens inline rename from the overflow menu without losing focus and restores focus on Escape", async () => {
    render(<Harness initial={[makeWebCompanionRow("notes.md", "# Notes")]} />);

    const moreBtn = screen.getByLabelText(/Actions for notes\.md/i);
    fireEvent.click(moreBtn);

    const renameItem = await screen.findByRole("menuitem", { name: "Rename" });
    fireEvent.click(renameItem);

    const input = await screen.findByDisplayValue("notes.md");
    expect(input).toBeTruthy();

    fireEvent.keyDown(input, { key: "Escape" });

    await waitFor(() => {
      expect(screen.queryByDisplayValue("notes.md")).toBeNull();
      const rowToggle = screen.getByRole("button", { name: /Open notes\.md/i });
      expect(document.activeElement).toBe(rowToggle);
    });
  });

  it("allows runnable scripts and refuses SKILL.md/x.md", async () => {
    render(<Harness initial={[makeWebCompanionRow("scripts/run.sh", "#!/bin/sh\necho hi\n")]} />);
    expect(screen.getByText("scripts/run.sh")).toBeTruthy();
    expect(screen.queryByText(/text and script files/i)).toBeNull();

    render(<Harness initial={[makeWebCompanionRow("SKILL.md/x.md", "bad")]} />);
    expect(screen.getByText(/can't also be a folder/i)).toBeTruthy();
  });

  it("detects Unicode casefold clashes with pathCollisionKey and refuses dot-files", async () => {
    render(<Harness initial={[makeWebCompanionRow("straße.md", "# Old")]} />);
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    const clashFile = new File(["# New"], "STRASSE.md", { type: "text/markdown" });
    const dotFile = new File(["# Dot"], ".hidden.md", { type: "text/markdown" });

    fireEvent.change(input, { target: { files: [clashFile, dotFile] } });

    await waitFor(() => {
      expect(screen.getByText(/Replace STRASSE\.md\?/i)).toBeTruthy();
      expect(screen.getByText(/\.hidden\.md/)).toBeTruthy();
    });
  });

  it("adds files dropped on the empty section, with the limits shown from the start", async () => {
    render(<Harness initial={[]} />);
    expect(screen.getByText("Up to 20 files, 256 KB in total.")).toBeTruthy();

    dropFiles([
      new File(["# A"], "a.md", { type: "text/markdown" }),
      new File(["echo b"], "b.sh", { type: "text/plain" }),
    ]);

    expect(await screen.findByText("a.md")).toBeTruthy();
    expect(screen.getByText("b.sh")).toBeTruthy();
    expect(screen.getByText(/2 of 20/)).toBeTruthy();
  });

  it("asks before replacing a dropped file whose name clashes", async () => {
    render(<Harness initial={[makeWebCompanionRow("notes.md", "# Old")]} />);
    dropFiles([new File(["# New"], "Notes.md", { type: "text/markdown" })]);

    expect(await screen.findByText(/Replace Notes\.md\?/i)).toBeTruthy();
  });

  it("ignores a drop when the section is full", async () => {
    render(
      <Harness
        initial={[makeWebCompanionRow("notes.md", "# Notes")]}
        limits={{ ...DEFAULT_SKILL_LIMITS, maxExtraFiles: 1 }}
      />,
    );
    const zone = screen.getByRole("group", { name: "Drop files to add them" });
    expect(zone.getAttribute("aria-disabled")).toBe("true");

    // A drop that's taken starts reading the file synchronously.
    const file = new File(["# B"], "b.md", { type: "text/markdown" });
    const read = vi.spyOn(file, "arrayBuffer");
    dropFiles([file]);
    expect(read).not.toHaveBeenCalled();
  });
});
