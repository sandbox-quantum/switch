import { cleanup, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useAuth } from "../../../data/AuthContext";
import { answerFetch } from "../../../test/answerFetch";
import ClusterPage, { READ_ONLY_BANNER } from "./ClusterPage";
import { HEALTHY, NEEDS_ATTENTION, NOT_REPORTED_YET } from "./clusterFixture";

vi.mock("../../../data/AuthContext", () => ({ useAuth: vi.fn() }));

function show() {
  return render(
    <MemoryRouter>
      <ClusterPage />
    </MemoryRouter>,
  );
}

describe("ClusterPage", () => {
  beforeEach(() => {
    vi.mocked(useAuth).mockReturnValue({
      session: { user: { id: "u1", is_operator: false }, tenant: { organization_id: "org-1" } },
    } as unknown as ReturnType<typeof useAuth>);
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("C2-1 reads the organization's cluster with GETs only, and shows six cards", async () => {
    // A self-check from just now: an older one would be stale.
    const fresh = { ...HEALTHY, selfcheck: { ...HEALTHY.selfcheck, ran_at: new Date().toISOString() } };
    const calls = answerFetch({ "GET /org/org-1/cluster": [200, fresh] });
    show();
    expect(await screen.findByText("Healthy")).toBeTruthy();
    expect(screen.getByText("AWS account acme-switch (…9012) · eu-west-2")).toBeTruthy();
    expect(screen.getByText(READ_ONLY_BANNER)).toBeTruthy();
    for (const title of ["Health", "Version", "Devices", "Cost", "Last self-check", "Problems"]) {
      expect(screen.getByRole("region", { name: title })).toBeTruthy();
    }
    expect(calls.every((c) => c.method === "GET")).toBe(true);
    expect(within(screen.getByRole("region", { name: "Problems" })).getByText(/None right now/)).toBeTruthy();
  });

  it("W-2 shows Needs attention and the problems", async () => {
    answerFetch({ "GET /org/org-1/cluster": [200, NEEDS_ATTENTION] });
    show();
    expect(await screen.findByText("Needs attention")).toBeTruthy();
    const problems = screen.getByRole("region", { name: "Problems" });
    expect(within(problems).getByText(/A device someone is using isn't running/)).toBeTruthy();
  });

  it("W-2 shows the empty state before the cluster reports, and C10-1 no $0", async () => {
    answerFetch({ "GET /org/org-1/cluster": [200, NOT_REPORTED_YET] });
    show();
    expect(await screen.findByText("Your cluster hasn't reported yet. It appears here a few minutes after install.")).toBeTruthy();
    const cost = screen.getByRole("region", { name: "Cost" });
    expect(within(cost).getByText("Cost isn't connected yet.")).toBeTruthy();
    expect(cost.textContent).not.toMatch(/\$/);
  });

  it("C13-1 says it couldn't read the cluster when Core refuses, with a retry", async () => {
    answerFetch({ "GET /org/org-1/cluster": [500, { detail: "boom" }] });
    show();
    expect(await screen.findByText(/Couldn't read your cluster's status: boom/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Try again" })).toBeTruthy();
  });

  it("C10-1 a whole-account cost is titled so, with its tag read out", async () => {
    const wide = { ...HEALTHY, cost: { ...HEALTHY.cost, state: "account_wide", note: "account_wide" } };
    answerFetch({ "GET /org/org-1/cluster": [200, wide] });
    show();
    const card = await screen.findByRole("region", { name: "Cost: whole AWS account" });
    expect(screen.queryByRole("region", { name: "Cost" })).toBeNull();
    expect(within(card).getByText("Not just Switch")).toBeTruthy();
    expect(within(card).getByText(/everything billed to this AWS account/)).toBeTruthy();
    expect(card.textContent).not.toMatch(/Estimate/);
  });

  it("W-2 shows no EKS, Helm or Terraform on screen", async () => {
    answerFetch({ "GET /org/org-1/cluster": [200, NEEDS_ATTENTION] });
    const { container } = show();
    await screen.findByText("Needs attention");
    expect(container.textContent).not.toMatch(/\b(EKS|Helm|Terraform)\b/);
  });

  it("links to how to update", async () => {
    const fresh = { ...HEALTHY, selfcheck: { ...HEALTHY.selfcheck, ran_at: new Date().toISOString() } };
    answerFetch({ "GET /org/org-1/cluster": [200, fresh] });
    show();
    await screen.findByText("Healthy");
    expect(screen.getByRole("link", { name: "How to update or change it →" }).getAttribute("href")).toBe("/settings/org/self-deploy");
    expect(screen.getByRole("link", { name: "How to update or roll back →" }).getAttribute("href")).toBe("/settings/org/self-deploy#update");
  });
});
