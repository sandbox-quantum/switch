import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import SelfDeployPage, { COMMANDS, COST_NOTE } from "./SelfDeployPage";

// The self-deploy package's AGENT.md, read through Vite rather than node:fs, which the gateway has no types for.
// The package is on this branch, so a missing file fails the check below rather than skipping it.
const AGENT_MD = Object.values(
  import.meta.glob<string>("../../../../../deploy/self-deploy/AGENT.md", {
    query: "?raw",
    import: "default",
    eager: true,
  }),
)[0];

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

  it("C4-1 shows the cost by size, as estimates, with the note under it", () => {
    render(<SelfDeployPage />);
    const cost = screen.getByRole("region", { name: "What it costs" });
    const rows = within(cost)
      .getAllByRole("row")
      .slice(1)
      .map((r) => r.textContent);
    expect(rows).toEqual([
      "Smallup to 10 peopleabout $1,050–1,450 a month",
      "Mediumup to 50 peopleabout $1,950–3,150 a month",
      "Largeup to 100 peopleabout $3,400–5,400 a month",
    ]);
    expect(cost.textContent).toContain(COST_NOTE);
    expect(cost.textContent).not.toContain("coming soon");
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

  it("C5-1 every command is word for word AGENT.md's", () => {
    expect(AGENT_MD, "deploy/self-deploy/AGENT.md is missing").toBeDefined();
    // AGENT.md's section for the person: the login and the self-check are its two sh blocks, and each
    // sentence is the backticked text after its label.
    const doc = AGENT_MD ?? "";
    const start = doc.indexOf("## What the person says to start each job");
    expect(start).toBeGreaterThanOrEqual(0);
    const rest = doc.slice(start + 1);
    const next = rest.search(/^## /m);
    const section = next === -1 ? rest : rest.slice(0, next);
    const blocks = [...section.matchAll(/```sh\n([\s\S]*?)\n```/g)].map((m) => m[1].trim());
    const said = (label: string) => section.match(new RegExp(`${label}:\\**\\s*\`([^\`]+)\``))?.[1];
    expect({
      logIn: blocks[0],
      install: said("Install"),
      update: said("Update"),
      rollBack: said("Roll back"),
      selfcheck: blocks[1],
    }).toEqual(COMMANDS);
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
