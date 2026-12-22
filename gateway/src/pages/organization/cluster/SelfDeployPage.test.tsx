import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import SelfDeployPage, { COMMANDS } from "./SelfDeployPage";

describe("SelfDeployPage", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("C4-1 says what's needed and the time, about 20 minutes hands-on", () => {
    const { container } = render(<SelfDeployPage />);
    const text = container.textContent ?? "";
    expect(text).toMatch(/about 20 minutes of your time/);
    expect(text).toMatch(/1 hour 30 to 1 hour 50/);
    for (const need of ["AWS account", "web address", "company sign-in", "AI models", "terminal"]) {
      expect(text).toContain(need);
    }
    expect(text).not.toMatch(/15 minutes of your time/);
  });

  it("C5-1 each command's copy button copies exactly it", async () => {
    const writeText = vi.fn(() => Promise.resolve());
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    render(<SelfDeployPage />);
    for (const command of Object.values(COMMANDS)) {
      await act(async () => fireEvent.click(screen.getByRole("button", { name: `Copy “${command}”` })));
      expect(writeText).toHaveBeenLastCalledWith(command);
    }
  });

  it("C6-1 asks for no key or token, and has no field at all", () => {
    const { container } = render(<SelfDeployPage />);
    expect(container.querySelectorAll("input, textarea, select")).toHaveLength(0);
  });

  it("C6-2 / W-2 names nothing internal, and no EKS, Helm or Terraform", () => {
    const { container } = render(<SelfDeployPage />);
    expect(container.textContent).not.toMatch(/napoleon|sbt-infra|qsg|\b\d{12}\b|\b(EKS|Helm|Terraform)\b/i);
  });
});
