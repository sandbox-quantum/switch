import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useAuth } from "../../data/AuthContext";
import AcceptInvitePage, { joinSentence } from "./AcceptInvitePage";

vi.mock("../../data/AuthContext", () => ({ useAuth: vi.fn() }));

type Answer = [number, unknown];

function answer(routes: Record<string, Answer>) {
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input).replace(/^\/gateway/, "");
    const [status, body] = routes[`${init?.method ?? "GET"} ${path}`] ?? [
      404,
      { detail: `unmocked ${path}` },
    ];
    return new Response(JSON.stringify(body), { status });
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

const MEMBERSHIP = {
  id: "w1",
  slug: "acme",
  name: "Acme",
  role: "admin",
  organization_role: "member",
  organization_id: "o1",
  archived_at: null,
};

beforeEach(() => {
  vi.mocked(useAuth).mockReturnValue({ refresh: vi.fn() } as unknown as ReturnType<
    typeof useAuth
  >);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  window.sessionStorage.clear();
  window.localStorage.clear();
});

describe("joinSentence", () => {
  it("names the workspace, its organization and the role", () => {
    expect(
      joinSentence({ workspace_name: "Acme", organization_name: "Acme Inc", role: "member", joins_organization: false }),
    ).toBe("Join Acme in Acme Inc as Member");
    expect(joinSentence({ workspace_name: "Old", organization_name: null, role: "admin", joins_organization: false })).toBe(
      "Join Old as Workspace admin",
    );
  });

  it("names an organization called as its workspace only once", () => {
    expect(
      joinSentence({
        workspace_name: "Simon's Switch",
        organization_name: "Simon's Switch",
        role: "member",
        joins_organization: false,
      }),
    ).toBe("Join Simon's Switch as Member");
  });

  it("names only the organization an organization invite link joins", () => {
    expect(
      joinSentence({
        workspace_name: "Default",
        organization_name: "Acme Inc",
        role: "member",
        joins_organization: true,
      }),
    ).toBe("Join Acme Inc as Member");
  });
});

describe("AcceptInvitePage", () => {
  it("says why an invite link refuses this account's address", async () => {
    answer({
      "POST /invitations/preview": [
        403,
        {
          detail:
            "This invite link is only for certain email addresses. Sign in with your work email address, or ask an admin of the organization to invite you.",
        },
      ],
    });
    render(<AcceptInvitePage token="tok" />);

    expect(await screen.findByText(/only for certain email addresses/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Continue" })).toBeTruthy();
  });

  it("says when an organization removed you, as accepting a link is refused", async () => {
    answer({
      "POST /invitations/preview": [
        200,
        { workspace_name: "Acme", organization_name: "Acme", role: "member", joins_organization: false },
      ],
      "POST /invitations/accept": [
        409,
        {
          detail:
            "You were removed from this organization. Ask an admin to invite you again. Nothing was changed.",
        },
      ],
    });
    render(<AcceptInvitePage token="tok" />);
    fireEvent.click(await screen.findByRole("button", { name: "Accept invitation" }));

    expect(await screen.findByText(/You were removed from this organization/)).toBeTruthy();
  });

  it("says what the invitation is to before accepting", async () => {
    answer({
      "POST /invitations/preview": [
        200,
        { workspace_name: "Acme", organization_name: "Acme Inc", role: "admin", joins_organization: false },
      ],
    });
    render(<AcceptInvitePage token="tok" />);

    expect(await screen.findByText("Join Acme in Acme Inc as Workspace admin?")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Accept invitation" })).toBeTruthy();
  });

  it("asks an unconfirmed address to confirm itself, and sends the link", async () => {
    const fetchMock = answer({
      "POST /invitations/preview": [
        403,
        { detail: { error: "email_unverified", message: "Confirm your email address first." } },
      ],
      "POST /auth/email/confirmation": [
        200,
        { status: "sent", email: "ivy@example.com", retry_after_seconds: 300 },
      ],
    });
    render(<AcceptInvitePage token="tok" />);

    expect(await screen.findByText("Confirm your email address first.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Accept invitation" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Email me a confirmation link" }));

    expect(await screen.findByText(/Check ivy@example.com for an email from Switch Rooms/)).toBeTruthy();
    expect(screen.getByText(/brings you back to this invitation/)).toBeTruthy();
    expect(
      fetchMock.mock.calls.some(([input]) => String(input).endsWith("/auth/email/confirmation")),
    ).toBe(true);
  });

  it("says a link already went out as information, not an error", async () => {
    answer({
      "POST /invitations/preview": [
        403,
        { detail: { error: "email_unverified", message: "Confirm your email address first." } },
      ],
      "POST /auth/email/confirmation": [
        200,
        { status: "already_sent", email: "ivy@example.com", retry_after_seconds: 170 },
      ],
    });
    render(<AcceptInvitePage token="tok" />);

    fireEvent.click(await screen.findByRole("button", { name: "Email me a confirmation link" }));

    const info = await screen.findByText(
      /We sent a link to ivy@example.com; you can send another in 3 minutes\./,
    );
    expect(info.className).toContain("bg-background-info");
    expect(screen.queryByRole("button", { name: "Email me a confirmation link" })).toBeNull();
  });

  it("shows why the server won't send another link", async () => {
    answer({
      "POST /invitations/preview": [
        403,
        { detail: { error: "email_unverified", message: "Confirm your email address first." } },
      ],
      "POST /auth/email/confirmation": [
        429,
        {
          detail: {
            error: "too_many_unanswered",
            message: "10 confirmation links have been sent to ivy@example.com and none was opened.",
          },
        },
      ],
    });
    render(<AcceptInvitePage token="tok" />);

    fireEvent.click(await screen.findByRole("button", { name: "Email me a confirmation link" }));

    expect(await screen.findByText(/none was opened/)).toBeTruthy();
  });

  it("names the account's own address, keeps the invitation for the link's tab, and offers Not now", async () => {
    vi.mocked(useAuth).mockReturnValue({
      refresh: vi.fn(),
      session: { user: { id: "u1", name: "Ivy", email: "ivy@example.com", is_operator: false } },
    } as unknown as ReturnType<typeof useAuth>);
    answer({
      "POST /invitations/preview": [
        403,
        { detail: { error: "email_unverified", message: "Confirm your email address first." } },
      ],
      "POST /auth/email/confirmation": [
        200,
        { status: "sent", email: "ivy@example.com", retry_after_seconds: 300 },
      ],
    });
    render(<AcceptInvitePage token="tok" />);

    expect(
      await screen.findByText("To accept this invitation, confirm that ivy@example.com is yours."),
    ).toBeTruthy();
    expect(screen.getByRole("button", { name: "Not now" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Email me a confirmation link" }));

    await screen.findByText(/Check ivy@example.com/);
    expect(JSON.parse(window.localStorage.getItem("switch.inviteAwaitingConfirmation")!)).toMatchObject({
      token: "tok",
      userId: "u1",
    });
  });

  it("shows the server's words when the mail relay refuses the link, and keeps no invitation", async () => {
    vi.mocked(useAuth).mockReturnValue({
      refresh: vi.fn(),
      session: {
        user: { id: "u1", name: "Ivy", email: "ivy@example.com", is_operator: false },
        support_email: "help@example.com",
      },
    } as unknown as ReturnType<typeof useAuth>);
    answer({
      "POST /invitations/preview": [
        403,
        { detail: { error: "email_unverified", message: "Confirm your email address first." } },
      ],
      "POST /auth/email/confirmation": [
        502,
        { detail: "We couldn't send the email. Try again later, or contact help@example.com if it keeps happening." },
      ],
    });
    render(<AcceptInvitePage token="tok" />);

    fireEvent.click(await screen.findByRole("button", { name: "Email me a confirmation link" }));

    expect(
      await screen.findByText(
        "We couldn't send the email. Try again later, or contact help@example.com if it keeps happening.",
      ),
    ).toBeTruthy();
    expect(window.localStorage.getItem("switch.inviteAwaitingConfirmation")).toBeNull();
  });

  it("offers the identity provider's sign-in to an account with a password, keeping the invitation", async () => {
    const logout = vi.fn(async () => window.sessionStorage.clear());
    vi.mocked(useAuth).mockReturnValue({
      refresh: vi.fn(),
      logout,
      session: { user: { id: "u1", name: "Ivy", email: "ivy@example.com", is_operator: false } },
    } as unknown as ReturnType<typeof useAuth>);
    window.sessionStorage.setItem("switch.pendingInvite", "tok");
    answer({
      "POST /invitations/preview": [
        403,
        { detail: { error: "email_unverified", message: "Confirm your email address first." } },
      ],
      "GET /auth/me": [200, { id: "u1", name: "Ivy", email: "ivy@example.com", has_password: true }],
      "GET /auth/config": [
        200,
        { password_login_enabled: true, oidc_enabled: true, oidc_provider_label: "WorkOS", oidc_login_options: [] },
      ],
    });
    render(<AcceptInvitePage token="tok" />);

    expect(await screen.findByText(/Usually sign in with WorkOS\?/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Sign out and continue with WorkOS" }));

    await waitFor(() => expect(logout).toHaveBeenCalled());
    await waitFor(() => expect(window.sessionStorage.getItem("switch.pendingInvite")).toBe("tok"));
  });

  it("offers no other sign-in to an account without a password", async () => {
    vi.mocked(useAuth).mockReturnValue({
      refresh: vi.fn(),
      session: { user: { id: "u1", name: "Ivy", email: "ivy@example.com", is_operator: false } },
    } as unknown as ReturnType<typeof useAuth>);
    answer({
      "POST /invitations/preview": [
        403,
        { detail: { error: "email_unverified", message: "Confirm your email address first." } },
      ],
      "GET /auth/me": [200, { id: "u1", name: "Ivy", email: "ivy@example.com", has_password: false }],
      "GET /auth/config": [
        200,
        { password_login_enabled: true, oidc_enabled: true, oidc_provider_label: "WorkOS", oidc_login_options: [] },
      ],
    });
    render(<AcceptInvitePage token="tok" />);

    await screen.findByText(/confirm that ivy@example.com is yours/);
    // Both reads answered, and still no offer.
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.queryByText(/Usually sign in with/)).toBeNull();
  });

  it("shows why an invitation won't work, and offers no accept", async () => {
    answer({
      "POST /invitations/preview": [
        403,
        { detail: "This invitation no longer works: whoever made it no longer administers this workspace. Ask a workspace admin for a new one." },
      ],
    });
    render(<AcceptInvitePage token="tok" />);

    expect(await screen.findByText(/whoever made it no longer administers/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Accept invitation" })).toBeNull();
  });

  it("says so when you're already in the workspace at that role", async () => {
    answer({
      "POST /invitations/preview": [
        200,
        { workspace_name: "Acme", organization_name: "Acme Inc", role: "member", joins_organization: false },
      ],
      "POST /invitations/accept": [200, { ...MEMBERSHIP, already_member: true }],
    });
    render(<AcceptInvitePage token="tok" />);

    fireEvent.click(await screen.findByRole("button", { name: "Accept invitation" }));

    expect(
      await screen.findByText("You're already in Acme as Workspace admin, so nothing changed."),
    ).toBeTruthy();
    expect(screen.getByRole("button", { name: "Open the workspace" })).toBeTruthy();
  });
});
