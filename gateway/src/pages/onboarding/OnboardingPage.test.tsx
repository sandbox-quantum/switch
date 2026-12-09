import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useAuth } from "../../data/AuthContext";
import OnboardingPage from "./OnboardingPage";
import { preferReducedMotion } from "../../test/reducedMotion";

/** The accept button once the license has loaded, so a press is not lost on a button still disabled. */
async function acceptLicenseButton(): Promise<HTMLElement> {
  const button = await screen.findByRole("button", { name: "I have reviewed and accept the license" });
  await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
  return button;
}

// Before each test, since some unstub every global after theirs.
beforeEach(() => preferReducedMotion());

vi.mock("../../data/AuthContext", () => ({ useAuth: vi.fn() }));

type Answer = [number, unknown];

/** Answers each `METHOD /path` from `routes`, the answers of one route in
 * turn when it has several; anything else is a 404. */
function answer(routes: Record<string, Answer | Answer[]>) {
  const asked: string[] = [];
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const key = `${init?.method ?? "GET"} ${String(input).replace(/^\/gateway/, "")}`;
    asked.push(key);
    const route = routes[key];
    const answers =
      route === undefined ? [] : Array.isArray(route[0]) ? (route as Answer[]) : [route as Answer];
    const turn = asked.filter((k) => k === key).length - 1;
    const [status, body] = answers[Math.min(turn, answers.length - 1)] ?? [
      404,
      { detail: `unmocked ${key}` },
    ];
    return new Response(JSON.stringify(body), { status });
  });
  vi.stubGlobal("fetch", fetchMock);
  return asked;
}

function signedIn(isOperator: boolean) {
  vi.mocked(useAuth).mockReturnValue({
    session: {
      user: { id: "u1", name: "Op", email: "op@example.com", is_operator: isOperator },
      tenant: null,
      tenants: [],
      state: "needs_workspace",
      can_create_workspace: false,
    },
    refresh: vi.fn(),
    capabilities: { features: {} },
  } as unknown as ReturnType<typeof useAuth>);
}

const NONE_LEFT: Answer = [200, []];

/** Nobody invited them. */
const NO_OFFERS = { "GET /invitations/mine": NONE_LEFT };

const realLocation = window.location;

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  Object.defineProperty(window, "location", { value: realLocation, configurable: true });
});

function captureNavigation(): { assign: ReturnType<typeof vi.fn> } {
  const location = { assign: vi.fn() };
  Object.defineProperty(window, "location", { value: location, configurable: true });
  return location;
}

describe("OnboardingPage", () => {
  it.each([false, true])(
    "asks for an invite link, platform operator or not (%s), and offers no workspace by email domain",
    async (isOperator) => {
      const asked = answer({ "GET /organizations/without-workspace": NONE_LEFT, ...NO_OFFERS });
      signedIn(isOperator);
      render(<OnboardingPage />, { wrapper: MemoryRouter });

      expect(await screen.findByText(/Ask a workspace admin for an invite link/)).toBeTruthy();
      await waitFor(() =>
        expect([...asked].sort()).toEqual([
          "GET /invitations/mine",
          "GET /organizations/without-workspace",
        ]),
      );
    },
  );

  it("offers to leave an organization they're left in with no workspace", async () => {
    const asked = answer({
      "GET /organizations/without-workspace": [
        [200, [{ id: "o1", name: "Acme Inc" }]],
        [200, []],
      ],
      "POST /organizations/o1/leave?delete_owned=false": [200, { ok: true, warning: null, deleted: null }],
      ...NO_OFFERS,
    });
    signedIn(false);
    render(<OnboardingPage />, { wrapper: MemoryRouter });

    const notice = await screen.findByText(
      "You're still in Acme Inc, though in none of its workspaces.",
    );
    const alert = notice.closest('[role="alert"]') as HTMLElement;
    fireEvent.click(within(alert).getByRole("button", { name: "Leave" }));
    const dialog = await screen.findByRole("dialog", { name: "Leave Acme Inc?" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Leave" }));

    expect(await screen.findByText("You left Acme Inc.")).toBeTruthy();
    expect(asked).toContain("POST /organizations/o1/leave?delete_owned=false");
    expect(screen.queryByText(/You're still in Acme Inc/)).toBeNull();
  });

  it("accepts an invitation addressed to them, opening its workspace", async () => {
    const asked = answer({
      "GET /organizations/without-workspace": NONE_LEFT,
      "GET /invitations/mine": [
        200,
        [
          {
            id: "i1",
            tenant_id: "t1",
            tenant_slug: "acme",
            tenant_name: "Acme",
            role: "member",
            expires_at: "2099-01-01T00:00:00Z",
            invited_by: "Ada",
            created_at: "2026-01-01T00:00:00Z",
          },
        ],
      ],
      "POST /invitations/mine/accept": [200, { id: "t1", name: "Acme", role: "member", already_member: false }],
    });
    const location = captureNavigation();
    signedIn(false);
    render(<OnboardingPage />, { wrapper: MemoryRouter });

    expect(await screen.findByText("Ada invited you as member")).toBeTruthy();
    expect(screen.getByText(/^You can join these\./)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /Acme.*Accept/ }));

    await waitFor(() => expect(location.assign).toHaveBeenCalledWith("/"));
    const sent = vi.mocked(fetch).mock.calls.find(([url]) => String(url).endsWith("/invitations/mine/accept"));
    expect(JSON.parse(String(sent?.[1]?.body))).toEqual({ tenant_id: "t1", invitation_id: "i1" });
    expect(asked).toContain("POST /invitations/mine/accept");
  });

  it("says when it could not check for invitations, and checks again on Retry", async () => {
    const asked = answer({
      "GET /organizations/without-workspace": NONE_LEFT,
      "GET /invitations/mine": [
        [500, { detail: "The invitations could not be read." }],
        [200, []],
      ],
    });
    signedIn(false);
    render(<OnboardingPage />, { wrapper: MemoryRouter });

    expect(await screen.findByText("The invitations could not be read.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(screen.queryByText("The invitations could not be read.")).toBeNull());
    expect(asked.filter((key) => key === "GET /invitations/mine")).toHaveLength(2);
  });
});

describe("OnboardingPage where the dashboard onboards people", () => {
  it("asks a new person for the license, then the organization's name, as sign-up's steps", async () => {
    const asked = answer({
      "GET /organizations/without-workspace": NONE_LEFT,
      ...NO_OFFERS,
      "GET /auth/me/license": [200, { version: "v2", accepted_version: null, accepted_at: null }],
      "GET /license": [200, { version: "v2", text: "The Switch license." }],
      "PUT /auth/me/license": [
        200,
        { version: "v2", accepted_version: "v2", accepted_at: "2026-11-30T00:00:00Z" },
      ],
    });
    vi.mocked(useAuth).mockReturnValue({
      session: {
        user: { id: "u1", name: "Ada", email: "ada@example.com", is_operator: false },
        tenant: null,
        tenants: [],
        state: "needs_workspace",
        can_create_workspace: true,
      },
      refresh: vi.fn(),
      capabilities: { features: { hosted_agents: true } },
    } as unknown as ReturnType<typeof useAuth>);
    render(<OnboardingPage />, { wrapper: MemoryRouter });

    expect(await screen.findByRole("heading", { name: "Review the license" })).toBeTruthy();
    expect(screen.getByText("License").closest("li")?.getAttribute("aria-current")).toBe("step");
    expect(screen.queryByLabelText("Organization name")).toBeNull();
    expect(await screen.findByText("The Switch license.")).toBeTruthy();
    fireEvent.click(await acceptLicenseButton());

    expect(await screen.findByLabelText("Organization name")).toBeTruthy();
    expect(screen.getByText("Organization").closest("li")?.getAttribute("aria-current")).toBe("step");
    expect(asked).toContain("PUT /auth/me/license");
  });

  it("goes straight to the organization for someone who accepted the license before", async () => {
    answer({
      "GET /organizations/without-workspace": NONE_LEFT,
      ...NO_OFFERS,
      "GET /auth/me/license": [200, { version: "v2", accepted_version: "v2", accepted_at: null }],
    });
    vi.mocked(useAuth).mockReturnValue({
      session: {
        user: { id: "u1", name: "Ada", email: "ada@example.com", is_operator: false },
        tenant: null,
        tenants: [],
        state: "needs_workspace",
        can_create_workspace: true,
      },
      refresh: vi.fn(),
      capabilities: { features: { hosted_agents: true } },
    } as unknown as ReturnType<typeof useAuth>);
    render(<OnboardingPage />, { wrapper: MemoryRouter });

    expect(await screen.findByLabelText("Organization name")).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "Review the license" })).toBeNull();
  });

  it("asks for the organization's name and the invite link one at a time", async () => {
    answer({
      "GET /organizations/without-workspace": NONE_LEFT,
      ...NO_OFFERS,
      "GET /auth/me/license": [200, { version: "v2", accepted_version: "v2", accepted_at: null }],
    });
    vi.mocked(useAuth).mockReturnValue({
      session: {
        user: { id: "u1", name: "Ada", email: "ada@example.com", is_operator: false },
        tenant: null,
        tenants: [],
        state: "needs_workspace",
        can_create_workspace: true,
      },
      refresh: vi.fn(),
      capabilities: { features: { hosted_agents: true } },
    } as unknown as ReturnType<typeof useAuth>);
    render(<OnboardingPage />, { wrapper: MemoryRouter });

    expect(await screen.findByLabelText("Organization name")).toBeTruthy();
    expect(screen.queryByText(/one workspace of the same name/)).toBeNull();
    expect(screen.queryByLabelText("Invite link")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Join with invite link" }));

    expect(await screen.findByLabelText("Invite link")).toBeTruthy();
    expect(screen.queryByLabelText("Organization name")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Create organization" }));
    expect(await screen.findByLabelText("Organization name")).toBeTruthy();
  });
});

describe("OnboardingPage where organizations are kept in the shared account", () => {
  const ACCEPTED = {
    "GET /auth/me/license": [
      200,
      { version: "v2", accepted_version: "v2", accepted_at: "2026-11-30T00:00:00Z" },
    ] as Answer,
  };

  function signedInHere(canCreate: boolean) {
    vi.mocked(useAuth).mockReturnValue({
      session: {
        user: { id: "u1", name: "Ada", email: "ada@example.com", is_operator: false },
        tenant: null,
        tenants: [],
        state: "needs_workspace",
        can_create_workspace: canCreate,
        organizations_in_directory: true,
      },
      refresh: vi.fn(),
      capabilities: { features: {} },
    } as unknown as ReturnType<typeof useAuth>);
  }

  it("asks for the license first, then sets up the organization", async () => {
    const asked = answer({
      "GET /organizations/without-workspace": NONE_LEFT,
      ...NO_OFFERS,
      "GET /auth/me/license": [200, { version: "v2", accepted_version: null, accepted_at: null }],
      "GET /license": [200, { version: "v2", text: "The Switch license." }],
      "PUT /auth/me/license": [
        200,
        { version: "v2", accepted_version: "v2", accepted_at: "2026-11-30T00:00:00Z" },
      ],
    });
    signedInHere(true);
    render(<OnboardingPage />, { wrapper: MemoryRouter });

    expect(await screen.findByRole("heading", { name: "Review the license" })).toBeTruthy();
    expect(screen.queryByLabelText(/^Organization name/)).toBeNull();
    // Where the dashboard doesn't onboard people nothing follows the
    // organization, so there are no sign-up steps.
    expect(screen.queryByLabelText("Sign-up steps")).toBeNull();
    fireEvent.click(await acceptLicenseButton());

    expect(await screen.findByRole("heading", { name: "Welcome to Switch Rooms!" })).toBeTruthy();
    expect(asked).toContain("PUT /auth/me/license");
  });

  it("offers no invite link, as people join through the account's own invitations", async () => {
    answer({ "GET /organizations/without-workspace": NONE_LEFT, ...NO_OFFERS, ...ACCEPTED });
    signedInHere(true);
    render(<OnboardingPage />, { wrapper: MemoryRouter });

    expect(await screen.findByText("Create a new organization for your team.")).toBeTruthy();
    expect(screen.queryByText(/invited to/)).toBeNull();
    expect(screen.queryByLabelText("Invite link")).toBeNull();
    expect(screen.queryByRole("button", { name: /invite/i })).toBeNull();
  });

  it("sets up the organization by its name, as Switch Trust asks it", async () => {
    const bodies: unknown[] = [];
    answer({ "GET /organizations/without-workspace": NONE_LEFT, ...NO_OFFERS, ...ACCEPTED });
    const fetchMock = vi.mocked(fetch);
    const answerOthers = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation(async (input, init) => {
      if (String(input).endsWith("/organizations") && init?.method === "POST") {
        bodies.push(JSON.parse(String(init.body)));
        return new Response(
          JSON.stringify({
            detail:
              "You've already created an organization, Acme, and each person creates one. Nothing was changed.",
          }),
          { status: 409 },
        );
      }
      return answerOthers(input, init);
    });
    signedInHere(true);
    render(<OnboardingPage />, { wrapper: MemoryRouter });

    expect(await screen.findByRole("heading", { name: "Welcome to Switch Rooms!" })).toBeTruthy();
    fireEvent.change(screen.getByLabelText(/^Organization name/), {
      target: { value: "  Acme  " },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create organization" }));

    expect(await screen.findByText(/already created an organization, Acme/)).toBeTruthy();
    expect(bodies).toEqual([{ name: "Acme" }]);
  });

  it("refuses a name the account would refuse before asking it", async () => {
    answer({ "GET /organizations/without-workspace": NONE_LEFT, ...NO_OFFERS, ...ACCEPTED });
    signedInHere(true);
    render(<OnboardingPage />, { wrapper: MemoryRouter });

    const field = await screen.findByLabelText(/^Organization name/);
    fireEvent.change(field, { target: { value: 'Acme "Labs"' } });

    expect(screen.getByText(/A name can't contain " or/)).toBeTruthy();
    expect((screen.getByRole("button", { name: "Create organization" }) as HTMLButtonElement).disabled).toBe(
      true,
    );

    fireEvent.change(field, { target: { value: "Acme\u200B" } });

    expect(screen.getByText("A name can't contain invisible characters.")).toBeTruthy();
  });

  it("sends the name as it is checked: composed and trimmed", async () => {
    const bodies: unknown[] = [];
    answer({ "GET /organizations/without-workspace": NONE_LEFT, ...NO_OFFERS, ...ACCEPTED });
    const fetchMock = vi.mocked(fetch);
    const answerOthers = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation(async (input, init) => {
      if (String(input).endsWith("/organizations") && init?.method === "POST") {
        bodies.push(JSON.parse(String(init.body)));
        return new Response(JSON.stringify({ detail: "Refused." }), { status: 409 });
      }
      return answerOthers(input, init);
    });
    signedInHere(true);
    render(<OnboardingPage />, { wrapper: MemoryRouter });

    fireEvent.change(await screen.findByLabelText(/^Organization name/), {
      target: { value: "  Cafe\u0301  " },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create organization" }));

    expect(await screen.findByText("Refused.")).toBeTruthy();
    expect(bodies).toEqual([{ name: "Caf\u00e9" }]);
  });

  it("offers a fresh sign-in when creating asks for one", async () => {
    answer({
      "GET /organizations/without-workspace": NONE_LEFT,
      ...NO_OFFERS,
      ...ACCEPTED,
      "POST /organizations": [
        403,
        {
          detail: {
            error: "directory_sign_in_required",
            message: "Your sign-in has ended. Sign in again to create an organization.",
            access_ended: false,
            organization_id: null,
          },
        },
      ],
    });
    signedInHere(true);
    render(<OnboardingPage />, { wrapper: MemoryRouter });

    fireEvent.change(await screen.findByLabelText(/^Organization name/), {
      target: { value: "Acme" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create organization" }));

    const again = await screen.findByRole("button", { name: "Sign in again" });
    const location = captureNavigation();
    fireEvent.click(again);
    expect(location.assign).toHaveBeenCalledWith("/gateway/auth/oidc/login?next=%2F");
  });

  it("tells someone who may not create one that they aren't in one yet", async () => {
    answer({ "GET /organizations/without-workspace": NONE_LEFT, ...NO_OFFERS });
    signedInHere(false);
    render(<OnboardingPage />, { wrapper: MemoryRouter });

    expect(
      await screen.findByRole("heading", { name: "You're not in an organization yet" }),
    ).toBeTruthy();
    const location = captureNavigation();
    fireEvent.click(screen.getByRole("button", { name: "Sign in again" }));
    expect(location.assign).toHaveBeenCalledWith("/gateway/auth/oidc/login?next=%2F");
    expect(screen.queryByLabelText(/^Organization name/)).toBeNull();
    expect(screen.queryByLabelText("Invite link")).toBeNull();
  });
});

describe("OnboardingPage when the shared account's organizations can't be read", () => {
  it("offers to try again rather than creating one", async () => {
    answer({ "GET /organizations/without-workspace": NONE_LEFT, ...NO_OFFERS });
    const refresh = vi.fn();
    vi.mocked(useAuth).mockReturnValue({
      session: {
        user: { id: "u1", name: "Ada", email: "ada@example.com", is_operator: false },
        tenant: null,
        tenants: [],
        state: "needs_workspace",
        can_create_workspace: false,
        organizations_in_directory: true,
        organizations_unreadable: true,
      },
      refresh,
      capabilities: { features: {} },
    } as unknown as ReturnType<typeof useAuth>);
    render(<OnboardingPage />, { wrapper: MemoryRouter });

    expect(
      await screen.findByRole("heading", { name: "Couldn't check your organizations" }),
    ).toBeTruthy();
    expect(screen.queryByLabelText(/^Organization name/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(refresh).toHaveBeenCalled();
  });
});

describe("OnboardingPage for someone in an organization Switch couldn't connect", () => {
  it("says so and offers signing in again rather than creating one", async () => {
    answer({ "GET /organizations/without-workspace": NONE_LEFT, ...NO_OFFERS });
    vi.mocked(useAuth).mockReturnValue({
      session: {
        user: { id: "u1", name: "Ada", email: "ada@example.com", is_operator: false },
        tenant: null,
        tenants: [],
        state: "needs_workspace",
        can_create_workspace: false,
        organizations_in_directory: true,
        organizations_unreadable: false,
        in_unfollowed_organization: true,
      },
      refresh: vi.fn(),
      capabilities: { features: {} },
    } as unknown as ReturnType<typeof useAuth>);
    render(<OnboardingPage />, { wrapper: MemoryRouter });

    expect(
      await screen.findByRole("heading", { name: "Switch Rooms couldn't connect your organization" }),
    ).toBeTruthy();
    expect(screen.getByText("If signing in again does not work, please contact support.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Sign in again" })).toBeTruthy();
    expect(screen.queryByLabelText(/^Organization name/)).toBeNull();
  });
});
