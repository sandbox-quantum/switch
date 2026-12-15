import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it } from "vitest";
import SkillFilesEditor, {
  type EditableCompanionFile,
  makeWebCompanionRow,
} from "./SkillFilesEditor";

function Harness({ initial }: { initial: EditableCompanionFile[] }) {
  const [rows, setRows] = useState(initial);
  return <SkillFilesEditor rows={rows} mainContent="# Skill\n" onChange={setRows} />;
}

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
});
