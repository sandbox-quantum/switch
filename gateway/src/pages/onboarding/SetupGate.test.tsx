import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import SetupGate from "./SetupGate";
import { preferReducedMotion } from "../../test/reducedMotion";

/** The accept button once the license has loaded, so a press is not lost on a button still disabled. */
async function acceptLicenseButton(): Promise<HTMLElement> {
  const button = await screen.findByRole("button", { name: "I have reviewed and accept the license" });
  await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
  return button;
}

// Before each test, since some unstub every global after theirs.
beforeEach(() => preferReducedMotion());

const account = vi.hoisted(() => ({
  teamSurvey: vi.fn(),
  answerTeamSurvey: vi.fn(),
  licenseAcceptance: vi.fn(),
  license: vi.fn(),
  acceptLicense: vi.fn(),
}));
vi.mock("../../data/clients", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../data/clients")>();
  Object.assign(actual.accountClient, {
    teamSurvey: account.teamSurvey,
    answerTeamSurvey: account.answerTeamSurvey,
    licenseAcceptance: account.licenseAcceptance,
    license: account.license,
    acceptLicense: account.acceptLicense,
  });
  return actual;
});

const auth = vi.hoisted(() => ({
  capabilities: { features: { hosted_agents: true } as Record<string, boolean> },
  user: { id: "u1", email: "ada@example.com" },
  session: { organizations_in_directory: false },
  logout: vi.fn(),
  linkNotice: null,
  dismissLinkNotice: vi.fn(),
}));
vi.mock("../../data/AuthContext", () => ({ useAuth: () => auth }));

const choices = {
  company_size: ["1-10", "11-50", "51-200", "201-1,000", "1,000+"],
  role: ["AI / ML Engineer", "Platform / DevOps", "Other"],
  use_cases: ["Coding agents for my team", "Agents in Slack or Teams", "Internal tools"],
  heard_from: ["Search engine", "A colleague or friend", "Other"],
};
const answers = {
  company_size: "51-200",
  role: "AI / ML Engineer",
  use_cases: ["Agents in Slack or Teams", "Internal tools"],
  heard_from: null,
};

function server({
  answered,
  accepted,
  asked = true,
}: {
  answered: boolean;
  accepted: string | null;
  asked?: boolean;
}) {
  account.teamSurvey.mockResolvedValue({ choices, answers: answered ? answers : null, answered_at: null, asked });
  account.answerTeamSurvey.mockImplementation(async (given) => ({ choices, answers: given, answered_at: "now", asked }));
  account.licenseAcceptance.mockResolvedValue({ version: "v2", accepted_version: accepted, accepted_at: null });
  account.license.mockResolvedValue({ version: "v2", text: "Software: Agent Switch\nThe terms." });
  account.acceptLicense.mockImplementation(async (version) => ({
    version: "v2",
    accepted_version: version,
    accepted_at: "now",
  }));
}

function renderGate() {
  return render(
    <SetupGate>
      <p>The dashboard</p>
    </SetupGate>,
  );
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  window.sessionStorage.clear();
  auth.capabilities.features.hosted_agents = true;
  auth.session.organizations_in_directory = false;
});

describe("SetupGate", () => {
  it("shows the dashboard as it is, asking nothing, where the dashboard neither onboards people nor keeps organizations in WorkOS", () => {
    auth.capabilities.features.hosted_agents = false;
    server({ answered: false, accepted: null });
    renderGate();
    expect(screen.getByText("The dashboard")).toBeTruthy();
    expect(account.teamSurvey).not.toHaveBeenCalled();
    expect(account.licenseAcceptance).not.toHaveBeenCalled();
  });

  it("asks for the license where the dashboard keeps organizations in WorkOS but does not onboard people, then shows the dashboard", async () => {
    auth.capabilities.features.hosted_agents = false;
    auth.session.organizations_in_directory = true;
    server({ answered: false, accepted: null });
    renderGate();
    expect(await screen.findByRole("heading", { name: "Review the license" })).toBeTruthy();
    fireEvent.click(await acceptLicenseButton());
    await waitFor(() => expect(account.acceptLicense).toHaveBeenCalledWith("v2"));
    expect(await screen.findByText("The dashboard")).toBeTruthy();
    expect(account.teamSurvey).not.toHaveBeenCalled();
  });

  it("asks nothing about the team where the dashboard keeps organizations in WorkOS but does not onboard people", async () => {
    auth.capabilities.features.hosted_agents = false;
    auth.session.organizations_in_directory = true;
    server({ answered: false, accepted: "v2" });
    renderGate();
    expect(await screen.findByText("The dashboard")).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "Tell us about your team" })).toBeNull();
    expect(account.teamSurvey).not.toHaveBeenCalled();
  });

  it("tells someone who accepted an older license that it has changed, where the dashboard keeps organizations in WorkOS but does not onboard people", async () => {
    auth.capabilities.features.hosted_agents = false;
    auth.session.organizations_in_directory = true;
    server({ answered: false, accepted: "v1" });
    renderGate();
    expect(await screen.findByText(/The license Switch is offered under has changed/)).toBeTruthy();
    fireEvent.click(await acceptLicenseButton());
    expect(await screen.findByText("The dashboard")).toBeTruthy();
  });

  it("shows the dashboard to someone who answered and accepted the current license", async () => {
    server({ answered: true, accepted: "v2" });
    renderGate();
    expect(await screen.findByText("The dashboard")).toBeTruthy();
  });

  it("asks the person who set up the organization about the team, as sign-up's last step", async () => {
    server({ answered: false, accepted: "v2" });
    renderGate();
    expect(await screen.findByRole("heading", { name: "Tell us about your team" })).toBeTruthy();
    expect(screen.getByText("Team").closest("li")?.getAttribute("aria-current")).toBe("step");
    const pick = (group: string, choice: string) =>
      fireEvent.click(within(screen.getByRole("radiogroup", { name: group })).getByRole("radio", { name: choice }));
    pick("Company size", "1-10");
    pick("Company size", "51-200");
    pick("Your role", "AI / ML Engineer");
    expect(screen.queryByText("Number of AI agents")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    const submit = (await screen.findByRole("button", { name: "Continue" })) as HTMLButtonElement;
    expect(submit.disabled).toBe(true);
    fireEvent.click(screen.getByRole("checkbox", { name: "Coding agents for my team" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "Agents in Slack or Teams" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "Internal tools" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "Coding agents for my team" }));
    expect(submit.disabled).toBe(false);
    fireEvent.click(submit);
    await waitFor(() => expect(account.answerTeamSurvey).toHaveBeenCalledWith(answers));
    expect(await screen.findByText("The dashboard")).toBeTruthy();
    expect(account.acceptLicense).not.toHaveBeenCalled();
  });

  it("asks someone who joined an organization only for the license, and nothing about the team", async () => {
    server({ answered: false, accepted: null, asked: false });
    renderGate();
    expect(await screen.findByRole("heading", { name: "Review the license" })).toBeTruthy();
    expect(screen.getByText(/First things first – the license/)).toBeTruthy();
    expect(screen.queryByRole("list", { name: "Sign-up steps" })).toBeNull();
    expect(await screen.findByText(/The terms\./)).toBeTruthy();
    fireEvent.click(await acceptLicenseButton());
    await waitFor(() => expect(account.acceptLicense).toHaveBeenCalledWith("v2"));
    expect(await screen.findByText("The dashboard")).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "Tell us about your team" })).toBeNull();
  });

  it("asks for the license before the team where both are still to do", async () => {
    server({ answered: false, accepted: null });
    renderGate();
    expect(await screen.findByRole("heading", { name: "Review the license" })).toBeTruthy();
    expect(await screen.findByText(/The terms\./)).toBeTruthy();
    fireEvent.click(await acceptLicenseButton());
    expect(await screen.findByRole("heading", { name: "Tell us about your team" })).toBeTruthy();
  });

  it("asks someone who accepted an older license to accept the new one, and nothing else", async () => {
    server({ answered: true, accepted: "v1" });
    renderGate();
    expect(await screen.findByText(/The license Switch is offered under has changed/)).toBeTruthy();
    expect(screen.queryByRole("list", { name: "Sign-up steps" })).toBeNull();
    fireEvent.click(await acceptLicenseButton());
    expect(await screen.findByText("The dashboard")).toBeTruthy();
    expect(account.answerTeamSurvey).not.toHaveBeenCalled();
  });

  it("never tells someone who has not accepted any license yet that it has changed", async () => {
    // The survey was answered before, and the gate loads again: a reload, or
    // coming back to the page, before the license was accepted.
    server({ answered: true, accepted: null });
    renderGate();
    expect(
      await screen.findByText(/^First things first – the license/),
    ).toBeTruthy();
    expect(screen.queryByText(/has changed/)).toBeNull();
    fireEvent.click(await acceptLicenseButton());
    await waitFor(() => expect(account.acceptLicense).toHaveBeenCalledWith("v2"));
    expect(await screen.findByText("The dashboard")).toBeTruthy();
  });

  it("never sends a press again on its own: it says the acceptance didn't arrive and asks again", async () => {
    server({ answered: true, accepted: null });
    // The first press never got an answer: the page loaded again under it.
    account.acceptLicense.mockImplementationOnce(() => new Promise(() => {}));
    renderGate();
    await screen.findByText(/The terms\./);
    fireEvent.click(await acceptLicenseButton());
    await waitFor(() => expect(account.acceptLicense).toHaveBeenCalledTimes(1));
    // The page goes away and loads again; the console says so both times,
    // with nothing of the person.
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    cleanup();
    renderGate();
    expect(
      await screen.findByText("We didn’t get your acceptance, please press Accept again."),
    ).toBeTruthy();
    // Consent comes only from a press the person sees go through.
    expect(account.acceptLicense).toHaveBeenCalledTimes(1);
    expect(window.sessionStorage.getItem("switch.license.accepting:u1")).toBeNull();
    const logged = warn.mock.calls.map((call) => JSON.stringify(call)).join("\n");
    expect(logged).toContain("License accept pending when the license page loaded again");
    expect(logged).toContain("License page closed with an accept pending");
    expect(logged).not.toContain("u1");
    expect(logged).not.toContain("ada@example.com");
    warn.mockRestore();
    fireEvent.click(await acceptLicenseButton());
    expect(await screen.findByText("The dashboard")).toBeTruthy();
    expect(account.acceptLicense).toHaveBeenCalledTimes(2);
  });

  it("says when a click couldn't be recorded, and never resends it on its own after that", async () => {
    server({ answered: true, accepted: null });
    account.acceptLicense.mockRejectedValueOnce(new Error("Not signed in"));
    renderGate();
    await screen.findByText(/The terms\./);
    fireEvent.click(await acceptLicenseButton());
    expect(
      await screen.findByText(
        "Couldn't record that you accepted the license (Not signed in). Press accept again to try once more.",
      ),
    ).toBeTruthy();
    expect(window.sessionStorage.getItem("switch.license.accepting:u1")).toBeNull();
    cleanup();
    renderGate();
    await screen.findByText(/The terms\./);
    expect(account.acceptLicense).toHaveBeenCalledTimes(1);
  });

  it("asks nothing again of someone whose click the server recorded before the page loaded again", async () => {
    window.sessionStorage.setItem("switch.license.accepting:u1", "v2");
    server({ answered: true, accepted: "v2" });
    renderGate();
    expect(await screen.findByText("The dashboard")).toBeTruthy();
    expect(account.acceptLicense).not.toHaveBeenCalled();
    await waitFor(() => expect(window.sessionStorage.getItem("switch.license.accepting:u1")).toBeNull());
  });

  it("shows why the license can't be shown, and offers nothing to accept", async () => {
    server({ answered: true, accepted: "v1" });
    account.license.mockRejectedValue(new Error("This server can't read the license it is offered under"));
    renderGate();
    expect(
      await screen.findByText("Couldn't load the license: This server can't read the license it is offered under"),
    ).toBeTruthy();
    const accept = screen.getByRole("button", { name: "I have reviewed and accept the license" });
    expect((accept as HTMLButtonElement).disabled).toBe(true);
    expect(screen.queryByText("The dashboard")).toBeNull();
  });

  it("says so when the answers cannot be saved, and stays on the questions", async () => {
    server({ answered: false, accepted: "v2" });
    account.answerTeamSurvey.mockRejectedValue(new Error("company_size: must be one of: 1-10"));
    renderGate();
    await screen.findByRole("heading", { name: "Tell us about your team" });
    for (const [group, choice] of [
      ["Company size", "1-10"],
      ["Your role", "Other"],
    ])
      fireEvent.click(within(screen.getByRole("radiogroup", { name: group })).getByRole("radio", { name: choice }));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    fireEvent.click(await screen.findByRole("checkbox", { name: "Internal tools" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(
      await screen.findByText("Couldn't save your answers: company_size: must be one of: 1-10"),
    ).toBeTruthy();
    expect(screen.queryByText("The dashboard")).toBeNull();
  });

  it("says so when it cannot tell whether the account is set up, and tries again", async () => {
    server({ answered: true, accepted: "v2" });
    account.licenseAcceptance.mockRejectedValueOnce(new Error("database unavailable"));
    renderGate();
    expect(await screen.findByText("database unavailable")).toBeTruthy();
    expect(screen.queryByText("The dashboard")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText("The dashboard")).toBeTruthy();
  });

  it("asks how they heard about Switch, and sends the answer when given", async () => {
    server({ answered: false, accepted: "v2" });
    renderGate();
    await screen.findByRole("heading", { name: "Tell us about your team" });
    const pick = (group: string, choice: string) =>
      fireEvent.click(within(screen.getByRole("radiogroup", { name: group })).getByRole("radio", { name: choice }));
    pick("Company size", "51-200");
    pick("Your role", "AI / ML Engineer");
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    fireEvent.click(await screen.findByRole("checkbox", { name: "Internal tools" }));
    pick("How did you hear about Switch? (optional)", "A colleague or friend");
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    await waitFor(() =>
      expect(account.answerTeamSurvey).toHaveBeenCalledWith(
        expect.objectContaining({ heard_from: "A colleague or friend" }),
      ),
    );
  });
});
