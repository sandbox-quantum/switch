import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Invitation, Member } from "../../data/api";
import { formatDateTime } from "../../theme/format";
import InviteLinksSection from "./InviteLinksSection";
import { announceInvitationCreated } from "./invitationEvents";

vi.mock("../../components/DataTable", () => import("../../test/FakeDataTable"));

const FUTURE = "2999-01-01T00:00:00Z";
const PAST = "2000-01-01T00:00:00Z";

function invitation(overrides: Partial<Invitation> & { id: string }): Invitation {
  return {
    role: "member",
    email: null,
    expires_at: FUTURE,
    uses_remaining: 1,
    revoked_at: null,
    created_by: "ann",
    created_at: "2026-11-01T00:00:00Z",
    ...overrides,
  };
}

const MEMBERS = [{ user_id: "ann", name: "Ann" }] as Member[];

const LINKS = [
  invitation({ id: "old", email: "old@example.com", created_at: "2026-11-01T00:00:00Z" }),
  invitation({ id: "new", role: "admin", created_at: "2026-11-05T00:00:00Z", created_by: "gone" }),
  invitation({ id: "expired", email: "late@example.com", expires_at: PAST }),
  invitation({ id: "used", email: "used@example.com", uses_remaining: 0 }),
  invitation({ id: "revoked", email: "rev@example.com", revoked_at: "2026-11-02T00:00:00Z" }),
];

function stubFetch(links: Invitation[], delivery = "sent") {
  const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
    if (init?.method === "DELETE") return new Response("{}");
    if (init?.method === "POST") {
      const body = JSON.parse(String(init.body)) as { email: string; role: string };
      return new Response(
        JSON.stringify({
          ...invitation({ id: "fresh", email: body.email, role: body.role as Invitation["role"] }),
          token: "tok-fresh",
          email_delivery: delivery,
        }),
        { status: 201 },
      );
    }
    return new Response(JSON.stringify(links));
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function shownIds() {
  return screen.queryAllByTestId(/^row-/).map((row) => row.dataset.testid?.slice(4));
}

describe("InviteLinksSection", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("lists the active invites and links, newest first, with who made each", async () => {
    stubFetch(LINKS);
    render(<InviteLinksSection tenantId="t1" inOrganization={false} members={MEMBERS} />);

    await waitFor(() => expect(shownIds()).toEqual(["new", "old"]));
    const newest = screen.getByTestId("row-new");
    expect(within(newest).getByText("Shareable link")).toBeTruthy();
    expect(within(newest).getByText("Workspace admin")).toBeTruthy();
    expect(within(newest).getByText("Someone no longer here")).toBeTruthy();
    expect(within(screen.getByTestId("row-old")).getByText("Ann")).toBeTruthy();
    expect(screen.queryByText("Status")).toBeNull();
    // When each was made, to tell links with the same role and expiry apart.
    expect(within(newest).getByText(formatDateTime("2026-11-05T00:00:00Z"))).toBeTruthy();
  });

  it("doesn't guess who made a link before the roster has loaded", async () => {
    stubFetch(LINKS);
    render(<InviteLinksSection tenantId="t1" inOrganization={false} members={null} />);

    await waitFor(() => expect(shownIds()).toEqual(["new", "old"]));
    expect(screen.queryByText("Someone no longer here")).toBeNull();
    expect(screen.queryByText("Ann")).toBeNull();
    // Who made it, unknown yet; and uses, which an e-mail invite doesn't show.
    expect(within(screen.getByTestId("row-old")).getAllByText("—")).toHaveLength(2);
  });

  it("shows the ended links on request, and offers to revoke only active ones", async () => {
    stubFetch(LINKS);
    render(<InviteLinksSection tenantId="t1" inOrganization={false} members={MEMBERS} />);
    await waitFor(() => expect(shownIds()).toHaveLength(2));

    fireEvent.click(screen.getByLabelText("Show ended"));

    expect(shownIds()).toHaveLength(5);
    expect(within(screen.getByTestId("row-expired")).getByText("Expired")).toBeTruthy();
    expect(within(screen.getByTestId("row-used")).getByText("Accepted")).toBeTruthy();
    expect(within(screen.getByTestId("row-revoked")).getByText("Revoked")).toBeTruthy();
    for (const ended of ["used", "revoked"]) {
      expect(within(screen.getByTestId(`row-${ended}`)).queryByRole("button")).toBeNull();
    }
    expect(within(screen.getByTestId("row-old")).getByRole("button", { name: /Actions for/ })).toBeTruthy();
    // An expired e-mail invite can be resent, not revoked.
    fireEvent.click(within(screen.getByTestId("row-expired")).getByRole("button"));
    expect(screen.getByText("Resend invite")).toBeTruthy();
    expect(screen.queryByText("Revoke invite")).toBeNull();
  });

  it("tells a used-up link from an accepted invite, and gives uses only for links", async () => {
    stubFetch([...LINKS, invitation({ id: "spent", uses_remaining: 0 })]);
    render(<InviteLinksSection tenantId="t1" inOrganization={false} members={MEMBERS} />);
    await waitFor(() => expect(shownIds()).toHaveLength(2));
    expect(within(screen.getByTestId("row-old")).getAllByText("—")).toHaveLength(1);
    expect(within(screen.getByTestId("row-new")).getByText("1")).toBeTruthy();

    fireEvent.click(screen.getByLabelText("Show ended"));

    expect(within(screen.getByTestId("row-spent")).getByText("Used up")).toBeTruthy();
    expect(within(screen.getByTestId("row-used")).getByText("Accepted")).toBeTruthy();
  });

  it("names a shareable link in its revoke action", async () => {
    stubFetch(LINKS);
    render(<InviteLinksSection tenantId="t1" inOrganization={false} members={MEMBERS} />);
    await waitFor(() => expect(shownIds()).toHaveLength(2));

    fireEvent.click(screen.getByRole("button", { name: "Actions for the shareable link" }));
    fireEvent.click(screen.getByText("Revoke link"));

    expect(within(screen.getByRole("dialog")).getByText("Revoke this shareable link?")).toBeTruthy();
  });

  it("revokes a link after a confirm, then reads the list again", async () => {
    const fetchMock = stubFetch(LINKS);
    render(<InviteLinksSection tenantId="t1" inOrganization={false} members={MEMBERS} />);
    await waitFor(() => expect(shownIds()).toHaveLength(2));

    fireEvent.click(screen.getByRole("button", { name: "Actions for the invite for old@example.com" }));
    fireEvent.click(screen.getByText("Revoke invite"));
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Revoke" }));

    await waitFor(() =>
      expect(fetchMock.mock.calls.some(([, init]) => init?.method === "DELETE")).toBe(true),
    );
    const [url] = fetchMock.mock.calls.find(([, init]) => init?.method === "DELETE")!;
    expect(url).toContain("/tenants/t1/invitations/old");
    await waitFor(() => expect(fetchMock.mock.calls.filter(([, i]) => !i?.method || i.method === "GET")).toHaveLength(2));
  });

  it("keeps e-mail invites that expired in the last 30 days in view, but not older ones or links", async () => {
    const recently = new Date(Date.now() - 3 * 86_400_000).toISOString();
    stubFetch([
      invitation({ id: "lapsed", email: "lapsed@example.com", expires_at: recently }),
      invitation({ id: "lapsed-link", expires_at: recently }),
      invitation({ id: "long-gone", email: "gone@example.com", expires_at: PAST }),
    ]);
    render(<InviteLinksSection tenantId="t1" inOrganization={false} members={MEMBERS} />);

    await waitFor(() => expect(shownIds()).toEqual(["lapsed"]));
    expect(within(screen.getByTestId("row-lapsed")).getByText("Expired")).toBeTruthy();
  });

  it("drops a lapsed invite from view once a newer one went to the same address", async () => {
    const recently = new Date(Date.now() - 3 * 86_400_000).toISOString();
    stubFetch([
      invitation({ id: "lapsed", email: "Bo@example.com", expires_at: recently, created_at: "2026-11-01T00:00:00Z" }),
      invitation({ id: "fresh", email: "bo@example.com", created_at: "2026-11-20T00:00:00Z" }),
    ]);
    render(<InviteLinksSection tenantId="t1" inOrganization={false} members={MEMBERS} />);

    await waitFor(() => expect(shownIds()).toEqual(["fresh"]));
    fireEvent.click(screen.getByLabelText("Show ended"));
    expect(shownIds()).toEqual(["fresh", "lapsed"]);
  });

  it("resends a live invite as a fresh one to the same address and role, and revokes the old", async () => {
    const fetchMock = stubFetch([invitation({ id: "live", email: "bo@example.com", role: "admin" })]);
    render(<InviteLinksSection tenantId="t1" inOrganization={false} members={MEMBERS} />);
    await waitFor(() => expect(shownIds()).toEqual(["live"]));

    fireEvent.click(screen.getByRole("button", { name: "Actions for the invite for bo@example.com" }));
    fireEvent.click(screen.getByText("Resend invite"));

    expect(await screen.findByText("A new invite was emailed to bo@example.com.")).toBeTruthy();
    const post = fetchMock.mock.calls.find(([, init]) => init?.method === "POST")!;
    expect(JSON.parse(String(post[1]!.body))).toEqual({
      role: "admin",
      email: "bo@example.com",
      expires_in_hours: 168,
      uses_remaining: 1,
    });
    const del = fetchMock.mock.calls.find(([, init]) => init?.method === "DELETE")!;
    expect(del[0]).toContain("/tenants/t1/invitations/live");
  });

  it("resends an expired invite without revoking it, and hands over the link when nothing was e-mailed", async () => {
    const recently = new Date(Date.now() - 86_400_000).toISOString();
    const fetchMock = stubFetch(
      [invitation({ id: "lapsed", email: "bo@example.com", expires_at: recently })],
      "not_configured",
    );
    render(<InviteLinksSection tenantId="t1" inOrganization={false} members={MEMBERS} />);
    await waitFor(() => expect(shownIds()).toEqual(["lapsed"]));

    fireEvent.click(screen.getByRole("button", { name: "Actions for the invite for bo@example.com" }));
    fireEvent.click(screen.getByText("Resend invite"));

    expect(await screen.findByText(/Email isn't set up on this server/)).toBeTruthy();
    expect(screen.getByDisplayValue(/\/invite#token=tok-fresh$/)).toBeTruthy();
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "DELETE")).toBe(false);
  });

  it("reads the list again when a link is made elsewhere on the page", async () => {
    const fetchMock = stubFetch([]);
    render(<InviteLinksSection tenantId="t1" inOrganization={false} members={MEMBERS} />);
    expect(await screen.findByText("No active invitations")).toBeTruthy();

    act(() => announceInvitationCreated());

    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
  });
});
