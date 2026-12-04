import { cleanup, fireEvent, render, screen } from "@testing-library/react";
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
});

describe("joinSentence", () => {
  it("names the workspace, its organization and the role", () => {
    expect(
      joinSentence({ workspace_name: "Acme", organization_name: "Acme Inc", role: "member" }),
    ).toBe("Join Acme in Acme Inc as Member");
    expect(joinSentence({ workspace_name: "Old", organization_name: null, role: "admin" })).toBe(
      "Join Old as Workspace admin",
    );
  });

  it("names an organization called as its workspace only once", () => {
    expect(
      joinSentence({
        workspace_name: "Simon's Switch",
        organization_name: "Simon's Switch",
        role: "member",
      }),
    ).toBe("Join Simon's Switch as Member");
  });
});

describe("AcceptInvitePage", () => {
  it("says what the invitation is to before accepting", async () => {
    answer({
      "POST /invitations/preview": [
        200,
        { workspace_name: "Acme", organization_name: "Acme Inc", role: "admin" },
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
    fireEvent.click(screen.getByRole("button", { name: "Send confirmation link" }));

    expect(await screen.findByText(/We sent a confirmation link to ivy@example.com/)).toBeTruthy();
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

    fireEvent.click(await screen.findByRole("button", { name: "Send confirmation link" }));

    const info = await screen.findByText(
      /We sent a link to ivy@example.com; you can send another in 3 minutes\./,
    );
    expect(info.className).toContain("bg-background-info");
    expect(screen.queryByRole("button", { name: "Send confirmation link" })).toBeNull();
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

    fireEvent.click(await screen.findByRole("button", { name: "Send confirmation link" }));

    expect(await screen.findByText(/none was opened/)).toBeTruthy();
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
        { workspace_name: "Acme", organization_name: "Acme Inc", role: "member" },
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
