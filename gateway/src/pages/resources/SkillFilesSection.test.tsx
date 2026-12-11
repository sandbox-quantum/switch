import { Dialog } from "@mui/material";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import SkillFilesSection, { type EditableSkillFile } from "./SkillFilesSection";

function Harness({ initial }: { initial: EditableSkillFile[] }) {
  const [rows, setRows] = useState<EditableSkillFile[]>(initial);
  return <SkillFilesSection mainContent="# Main" rows={rows} onChange={setRows} />;
}

describe("SkillFilesSection", () => {
  afterEach(() => {
    cleanup();
  });

  it("commits a rename cleanly after a previous rename was cancelled with Escape", () => {
    render(<Harness initial={[{ id: "r1", path: "alpha.md", content: "hello" }]} />);

    fireEvent.click(screen.getByRole("button", { name: "Rename" }));
    const firstInput = screen.getByDisplayValue("alpha.md");
    fireEvent.change(firstInput, { target: { value: "cancelled.md" } });
    fireEvent.keyDown(firstInput, { key: "Escape" });

    expect(screen.getByText("alpha.md")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Rename" }));
    const secondInput = screen.getByDisplayValue("alpha.md");
    fireEvent.change(secondInput, { target: { value: "beta.md" } });
    fireEvent.keyDown(secondInput, { key: "Enter" });

    expect(screen.getByText("beta.md")).toBeTruthy();
    expect(screen.queryByText("alpha.md")).toBeNull();
  });

  it("keeps an unnamed new file on blur with a validation error, and removes it on Escape", () => {
    render(<Harness initial={[]} />);

    fireEvent.click(screen.getByRole("button", { name: "New file" }));
    const nameInput = screen.getByPlaceholderText("references/notes.md");
    fireEvent.blur(nameInput);

    expect(screen.getByText("Give the file a name.")).toBeTruthy();
    expect(screen.getByText("(unnamed file)")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Rename" }));
    const retryInput = screen.getByPlaceholderText("references/notes.md");
    fireEvent.keyDown(retryInput, { key: "Escape" });

    expect(screen.queryByText("(unnamed file)")).toBeNull();
  });

  it("renders the rename input outside the toggle button so Space does not collapse the row", () => {
    render(<Harness initial={[{ id: "r1", path: "alpha.md", content: "hello" }]} />);

    fireEvent.click(screen.getByText("alpha.md"));
    expect(screen.getByDisplayValue("hello")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Rename" }));
    const input = screen.getByDisplayValue("alpha.md");
    expect(input.closest("button")).toBeNull();

    fireEvent.keyDown(input, { key: " " });
    expect(screen.getByDisplayValue("hello")).toBeTruthy();
  });

  it("opens and keeps focus on the rename input when triggered from the narrow-screen overflow menu", () => {
    render(<Harness initial={[{ id: "r1", path: "alpha.md", content: "hello" }]} />);

    fireEvent.click(screen.getByLabelText("Actions for alpha.md"));
    fireEvent.click(screen.getByRole("menuitem", { name: "Rename" }));

    const input = screen.getByDisplayValue("alpha.md");
    expect(input).toBeTruthy();
    expect(document.activeElement).toBe(input);
  });

  it("restores focus to the narrow-screen overflow button when Escape closes the menu", () => {
    render(<Harness initial={[{ id: "r1", path: "alpha.md", content: "hello" }]} />);

    const trigger = screen.getByLabelText("Actions for alpha.md");
    // Simulate a narrow (< 600px) viewport where the overflow button is visible and focusable.
    trigger.style.display = "inline-flex";
    fireEvent.click(trigger);
    const menu = screen.getByRole("menu");
    fireEvent.keyDown(menu, { key: "Escape" });

    expect(document.activeElement).toBe(trigger);
  });

  it("cancels rename on Escape without closing an enclosing Dialog", () => {
    const onDialogClose = vi.fn();
    render(
      <Dialog open onClose={onDialogClose}>
        <Harness initial={[{ id: "r1", path: "alpha.md", content: "hello" }]} />
      </Dialog>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Rename" }));
    const input = screen.getByDisplayValue("alpha.md");
    fireEvent.change(input, { target: { value: "changed.md" } });
    fireEvent.keyDown(input, { key: "Escape" });

    expect(screen.getByText("alpha.md")).toBeTruthy();
    expect(onDialogClose).not.toHaveBeenCalled();
  });
});
