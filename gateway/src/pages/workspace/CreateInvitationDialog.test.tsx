import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import CreateInvitationDialog, { splitEmails } from "./CreateInvitationDialog";
import { useInvitationCreated } from "./invitationEvents";

const created = {
  id: "i1",
  role: "member",
  email: "bo@example.com",
  expires_at: "2030-01-01",
  uses_remaining: 1,
  revoked_at: null,
  created_by: "u1",
  created_at: "2029-12-25",
  token: "tok123",
};

/** Answers each create with the address it was asked for, its own token, and
 * `delivery` (or the server's refusal, for an address in `refuse`). */
function answerCreates(delivery: string, refuse: Record<string, string> = {}) {
  const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
    const body = JSON.parse(String(init?.body)) as { email: string | null };
    if (body.email !== null && body.email in refuse)
      return new Response(JSON.stringify({ detail: refuse[body.email] }), { status: 429 });
    return new Response(
      JSON.stringify({
        ...created,
        email: body.email,
        token: `tok-${body.email ?? "anyone"}`,
        email_delivery: body.email === null ? "not_requested" : delivery,
      }),
      { status: 201 },
    );
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function sentBodies(fetchMock: ReturnType<typeof answerCreates>) {
  return fetchMock.mock.calls.map(
    ([, init]) => JSON.parse(String((init as RequestInit).body)) as Record<string, unknown>,
  );
}

function pick(label: string, option: string) {
  fireEvent.mouseDown(screen.getByRole("combobox", { name: label }));
  fireEvent.click(within(screen.getByRole("listbox")).getByText(option));
}

function renderDialog(emailEnabled: boolean, onClose = () => {}) {
  render(
    <CreateInvitationDialog
      open
      tenantId="t1"
      fromOrganization={false}
      workspaceName="Acme"
      emailEnabled={emailEnabled}
      onClose={onClose}
    />,
  );
}

function typeEmails(text: string) {
  const input = screen.getByRole("combobox", { name: "Emails" });
  fireEvent.change(input, { target: { value: text } });
  fireEvent.blur(input);
}

describe("splitEmails", () => {
  it("splits a pasted list on commas, semicolons and white space", () => {
    expect(splitEmails(" a@x.com, b@x.com;c@x.com\nd@x.com ")).toEqual([
      "a@x.com",
      "b@x.com",
      "c@x.com",
      "d@x.com",
    ]);
  });
});

describe("CreateInvitationDialog", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("asks only for e-mails and a role, and offers no expiry or uses", () => {
    renderDialog(true);

    expect(screen.getByRole("combobox", { name: "Emails" })).toBeTruthy();
    expect(screen.getByRole("combobox", { name: "Role" }).textContent).toBe("Member");
    expect(screen.queryByRole("combobox", { name: "Link expires after" })).toBeNull();
    expect(screen.queryByLabelText("Uses")).toBeNull();
    expect((screen.getByRole("button", { name: "Send invite" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("sends one single-use, week-long invite per address, and says who was e-mailed", async () => {
    const fetchMock = answerCreates("sent");
    const heard = vi.fn();
    function Listener() {
      useInvitationCreated(heard);
      return null;
    }
    render(<Listener />);
    renderDialog(true);
    typeEmails("alex@acme.com, dana@acme.com");
    pick("Role", "Workspace admin");

    fireEvent.click(screen.getByRole("button", { name: "Send invites" }));

    expect(await screen.findByText(/Invites emailed to 2 people: alex@acme.com, dana@acme.com/)).toBeTruthy();
    expect(sentBodies(fetchMock)).toEqual([
      { role: "admin", email: "alex@acme.com", expires_in_hours: 168, uses_remaining: 1 },
      { role: "admin", email: "dana@acme.com", expires_in_hours: 168, uses_remaining: 1 },
    ]);
    // Nothing to pass on: each person has their link in their inbox.
    expect(screen.queryByDisplayValue(/\/invite#token=/)).toBeNull();
    expect(heard).toHaveBeenCalledTimes(1);
  });

  it("counts an address still being typed, and drops repeats", async () => {
    const fetchMock = answerCreates("sent");
    renderDialog(true);
    typeEmails("bo@example.com");
    fireEvent.change(screen.getByRole("combobox", { name: "Emails" }), {
      target: { value: "BO@example.com" },
    });

    fireEvent.click(screen.getByRole("button", { name: "Send invite" }));

    expect(await screen.findByText(/Invite emailed to bo@example.com/)).toBeTruthy();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("won't send while an entry isn't an e-mail address", () => {
    renderDialog(true);
    typeEmails("bo@example.com, not-an-address");

    expect(screen.getByText("Not an email address: not-an-address")).toBeTruthy();
    expect((screen.getByRole("button", { name: "Send invites" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("says up front that a server without mail sends nothing, then gives a link per person", async () => {
    answerCreates("not_configured");
    renderDialog(false);
    expect(screen.getByText(/Email isn't set up on this server, so nothing is sent/)).toBeTruthy();
    typeEmails("alex@acme.com dana@acme.com");

    fireEvent.click(screen.getByRole("button", { name: "Create invites" }));

    expect(await screen.findByText(/Email isn't set up on this server, so nothing was sent/)).toBeTruthy();
    expect(screen.getByDisplayValue(/\/invite#token=tok-alex%40acme.com$/)).toBeTruthy();
    expect(screen.getByDisplayValue(/\/invite#token=tok-dana%40acme.com$/)).toBeTruthy();
    // Laid out as a shareable link is, without uses: an e-mail invite is for one person.
    expect(screen.getByText("Join as Member · Expires 1 Jan 2030")).toBeTruthy();
    expect(screen.getByText(/Send each person their link yourself; they're only shown here once\./)).toBeTruthy();

    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    fireEvent.click(screen.getByRole("button", { name: "Copy all" }));
    await waitFor(() => expect(writeText).toHaveBeenCalled());
    const copied = (writeText.mock.calls[0] as unknown as [string])[0];
    // Copied, "Done" becomes the main button.
    expect(screen.getByRole("button", { name: "Done" }).className).toContain("MuiButton-contained");
    expect(copied.split("\n")).toEqual([
      expect.stringMatching(/^alex@acme.com - .*\/invite#token=tok-alex%40acme.com$/),
      expect.stringMatching(/^dana@acme.com - .*\/invite#token=tok-dana%40acme.com$/),
    ]);
  });

  it("gives the link for an e-mail that failed to send", async () => {
    answerCreates("failed");
    renderDialog(true);
    typeEmails("bo@example.com");

    fireEvent.click(screen.getByRole("button", { name: "Send invite" }));

    expect(await screen.findByText(/The email couldn.t be sent/)).toBeTruthy();
    expect(screen.getByDisplayValue(/\/invite#token=tok-bo%40example.com$/)).toBeTruthy();
  });

  it("names each address the server refused, such as past the daily e-mail limit", async () => {
    answerCreates("sent", { "dana@acme.com": "This workspace has sent its daily limit of 20 invitation e-mails" });
    renderDialog(true);
    typeEmails("alex@acme.com, dana@acme.com");

    fireEvent.click(screen.getByRole("button", { name: "Send invites" }));

    expect(await screen.findByText(/Invite emailed to alex@acme.com/)).toBeTruthy();
    expect(screen.getByText(/dana@acme.com: This workspace has sent its daily limit/)).toBeTruthy();
  });

  it("makes a shareable link with its role, expiry and uses, and back again", async () => {
    const fetchMock = answerCreates("sent");
    renderDialog(true);

    fireEvent.click(screen.getByRole("button", { name: "Get a shareable link" }));
    expect(screen.queryByRole("combobox", { name: "Emails" })).toBeNull();
    pick("Role", "Workspace admin");
    pick("Link expires after", "30 days");
    fireEvent.change(screen.getByLabelText("Uses"), { target: { value: "25" } });
    fireEvent.click(screen.getByRole("button", { name: "Create link" }));

    expect(await screen.findByDisplayValue(/\/invite#token=tok-anyone$/)).toBeTruthy();
    // What the link grants, as the server made it, and that it won't be shown again.
    expect(screen.getByText("Joins as Member · Expires 1 Jan 2030 · 1 use")).toBeTruthy();
    expect(screen.getByText("Shown once. Copy it before you close this.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Copy link" })).toBeTruthy();
    expect(sentBodies(fetchMock)).toEqual([
      { role: "admin", email: null, expires_in_hours: 720, uses_remaining: 25 },
    ]);
  });

  it("defaults a shareable link to 7 days and 10 uses, and checks the uses", () => {
    renderDialog(true);
    fireEvent.click(screen.getByRole("button", { name: "Get a shareable link" }));

    expect(screen.getByRole("combobox", { name: "Link expires after" }).textContent).toBe("7 days");
    expect((screen.getByLabelText("Uses") as HTMLInputElement).value).toBe("10");
    fireEvent.change(screen.getByLabelText("Uses"), { target: { value: "500" } });
    expect((screen.getByRole("button", { name: "Create link" }) as HTMLButtonElement).disabled).toBe(true);

    fireEvent.click(screen.getByRole("button", { name: "Invite by email" }));
    expect(screen.getByRole("combobox", { name: "Emails" })).toBeTruthy();
  });

  it("can't be closed while invites are being made, since links are shown only once", async () => {
    let answer: (response: Response) => void = () => {};
    vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((resolve) => (answer = resolve))));
    const onClose = vi.fn();
    renderDialog(false, onClose);
    typeEmails("bo@example.com");

    fireEvent.click(screen.getByRole("button", { name: "Create invite" }));

    expect((screen.getByRole("button", { name: "Cancel" }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: "Close" }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    expect(onClose).not.toHaveBeenCalled();
    answer(new Response(JSON.stringify({ ...created, email_delivery: "not_configured" }), { status: 201 }));
    expect(await screen.findByDisplayValue(/\/invite#token=tok123$/)).toBeTruthy();
  });

  it("closes from the corner, as from Cancel", () => {
    const onClose = vi.fn();
    renderDialog(false, onClose);
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
