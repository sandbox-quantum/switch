import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Me } from "@switch-console/switch-client/contracts/account";
import { useAuth } from "../../data/AuthContext";
import AccountPage from "./AccountPage";
import { WAIT_LIMIT_MS, WAIT_POLL_MS, WAIT_SLOW_MS } from "./DeleteAccountDialog";

vi.mock("../../data/AuthContext", () => ({ useAuth: vi.fn() }));

const auth = {
  logout: vi.fn(async () => {}),
  recheck: vi.fn(async () => {}),
  finishSignOut: vi.fn(),
};

function signedIn() {
  vi.mocked(useAuth).mockReturnValue(auth as unknown as ReturnType<typeof useAuth>);
}

const me = (overrides: Partial<Me> = {}): Me => ({
  id: "u1",
  name: "Ada Lovelace",
  email: "ada@example.test",
  role: "user",
  created_at: "2026-11-01",
  has_password: true,
  ...overrides,
});

interface Call {
  method: string;
  path: string;
  query: string;
  body: unknown;
}

/** Each `METHOD /path` answers its body with 200, or `[status, body]`. */
function answer(routes: Record<string, unknown>): Call[] {
  const allRoutes: Record<string, unknown> = {
    "GET /auth/config": { password_login_enabled: true, account_deletion_enabled: true },
    ...routes,
  };
  const calls: Call[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const [path, query = ""] = String(input).replace(/^\/gateway/, "").split("?");
      const method = init?.method ?? "GET";
      calls.push({
        method,
        path,
        query,
        body: init?.body ? JSON.parse(String(init.body)) : undefined,
      });
      const key = `${method} ${path}`;
      if (!(key in allRoutes))
        return new Response(JSON.stringify({ detail: `unmocked ${key}` }), { status: 404 });
      const found = allRoutes[key];
      // A function answers each call afresh: a deletion that waits, then finishes.
      const route = typeof found === "function" ? (found as () => unknown)() : found;
      const [status, body] = Array.isArray(route) ? route : [200, route];
      return new Response(JSON.stringify(body), { status });
    }),
  );
  return calls;
}

async function openDelete() {
  fireEvent.click(await screen.findByRole("button", { name: "Delete account" }));
  return screen.findByRole("dialog");
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe("Your account", () => {
  it("shows the name to edit and the email only to read", async () => {
    signedIn();
    answer({ "GET /auth/me": me() });
    render(<AccountPage />);
    expect(((await screen.findByLabelText("Display name")) as HTMLInputElement).value).toBe(
      "Ada Lovelace",
    );
    expect((screen.getByLabelText("Email") as HTMLInputElement).value).toBe("ada@example.test");
    expect(screen.getByRole("button", { name: "Change display name" })).toBeTruthy();
    expect(screen.getAllByRole("button").some((b) => /email/i.test(b.textContent ?? ""))).toBe(
      false,
    );
    expect(screen.getByRole("button", { name: "Change password" })).toBeTruthy();
  });

  it("lets a card's buttons wrap onto their own lines on a narrow window, each kept whole", async () => {
    signedIn();
    answer({ "GET /auth/me": me() });
    render(<AccountPage />);
    const signOut = await screen.findByRole("button", { name: "Sign out" });
    const row = signOut.parentElement as HTMLElement;
    expect(getComputedStyle(row).flexWrap).toBe("wrap");
    expect(getComputedStyle(row).flexShrink).toBe("0");
    expect(getComputedStyle(row).maxWidth).toBe("100%");
    expect(getComputedStyle(signOut).whiteSpace).toBe("nowrap");
    // The text gives way to the buttons only down to about 320px; then they
    // drop below it rather than squeezing it a word to a line.
    expect(getComputedStyle(row.previousElementSibling as HTMLElement).flexBasis).toBe("320px");
  });

  it("offers no password change to an account made through single sign-on", async () => {
    signedIn();
    answer({ "GET /auth/me": me({ has_password: false }) });
    render(<AccountPage />);
    await screen.findByLabelText("Display name");
    expect(screen.queryByRole("region", { name: "Password" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Change password" })).toBeNull();
  });

  it("says so when the account can't be read", async () => {
    signedIn();
    answer({ "GET /auth/me": [500, { detail: "Database unavailable" }] });
    render(<AccountPage />);
    expect((await screen.findByRole("alert")).textContent).toContain("Database unavailable");
  });

  it("renames you, and reads the session again for everywhere else the name shows", async () => {
    signedIn();
    const calls = answer({
      "GET /auth/me": me(),
      "PATCH /auth/me": me({ name: "Ada King" }),
    });
    render(<AccountPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Change display name" }));
    fireEvent.change(screen.getByLabelText("Display name"), { target: { value: "  Ada King " } });
    fireEvent.click(screen.getByRole("button", { name: "Update" }));
    expect(await screen.findByText("Display name changed to Ada King.")).toBeTruthy();
    expect((screen.getByLabelText("Display name") as HTMLInputElement).value).toBe("Ada King");
    expect(calls.find((c) => c.method === "PATCH")?.body).toEqual({ name: "Ada King" });
    expect(auth.recheck).toHaveBeenCalledTimes(1);
  });

  it("keeps the edit open with the reason when a rename is refused", async () => {
    signedIn();
    answer({
      "GET /auth/me": me(),
      "PATCH /auth/me": [422, { detail: "Name is too long" }],
    });
    render(<AccountPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Change display name" }));
    fireEvent.change(screen.getByLabelText("Display name"), { target: { value: "Ada King" } });
    fireEvent.click(screen.getByRole("button", { name: "Update" }));
    expect(await screen.findByText("Name is too long")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Update" })).toBeTruthy();
    expect(auth.recheck).not.toHaveBeenCalled();
  });

  it("signs out of this browser, and offers no sign-out of every device", async () => {
    signedIn();
    answer({ "GET /auth/me": me() });
    render(<AccountPage />);
    const card = within(await screen.findByRole("region", { name: "Sign out" }));
    fireEvent.click(card.getByRole("button", { name: "Sign out" }));
    expect(auth.logout).toHaveBeenCalledTimes(1);
    expect(card.getAllByRole("button")).toHaveLength(1);
  });

  it("says so when signing out of this browser fails", async () => {
    signedIn();
    auth.logout.mockRejectedValueOnce(new Error("Network down"));
    answer({ "GET /auth/me": me() });
    render(<AccountPage />);
    const card = within(await screen.findByRole("region", { name: "Sign out" }));
    fireEvent.click(card.getByRole("button", { name: "Sign out" }));
    expect((await card.findByRole("alert")).textContent).toBe("Couldn't sign out: Network down");
    expect((card.getByRole("button", { name: "Sign out" }) as HTMLButtonElement).disabled).toBe(
      false,
    );
  });
});

describe("Deleting your account", () => {
  it("hides the delete account card when the server disables account deletion", async () => {
    signedIn();
    const calls = answer({
      "GET /auth/config": { password_login_enabled: true, account_deletion_enabled: false },
      "GET /auth/me": me(),
    });
    render(<AccountPage />);
    await screen.findByRole("region", { name: "Sign out" });
    await waitFor(() =>
      expect(calls.some((call) => call.method === "GET" && call.path === "/auth/config")).toBe(
        true,
      ),
    );
    // Let the resolved auth config promise flush before asserting absence.
    await act(async () => {});
    expect(screen.queryByRole("button", { name: "Delete account" })).toBeNull();
  });

  it("warns when account options cannot be loaded from the server", async () => {
    signedIn();
    answer({
      "GET /auth/config": [500, { detail: "config unavailable" }],
      "GET /auth/me": me(),
    });
    render(<AccountPage />);
    const alert = await screen.findByText(/Couldn't load account options/);
    expect(alert.textContent).toContain("config unavailable");
    expect(screen.queryByRole("button", { name: "Delete account" })).toBeNull();
  });

    it("finishes signing out where the deletion says, ending the WorkOS sign-in too", async () => {
    signedIn();
    answer({
      "GET /auth/me": me(),
      "GET /auth/me/deletion": { refusal: null },
      "DELETE /auth/me": {
        ok: true,
        finished: true,
        waiting: null,
        end_session_url: "https://auth.example.test/logout",
      },
    });
    render(<AccountPage />);
    const dialog = within(await openDelete());
    fireEvent.change(await dialog.findByLabelText("Type ada@example.test to confirm"), {
      target: { value: "ada@example.test" },
    });
    fireEvent.click(dialog.getByRole("button", { name: "Delete account" }));
    fireEvent.click(await dialog.findByRole("button", { name: "Done" }));
    expect(auth.finishSignOut).toHaveBeenCalledWith({
      endSessionUrl: "https://auth.example.test/logout",
      notice: null,
    });
  });

  it("finishes signing out where a test-account reset says", async () => {
    signedIn();
    answer({
      "GET /auth/config": { password_login_enabled: true, test_account_reset_enabled: true },
      "GET /auth/me": me(),
      "GET /auth/me/deletion": { refusal: null },
      "POST /auth/me/reset-test-account": {
        finished: true,
        waiting: null,
        end_session_url: "https://auth.example.test/logout",
      },
    });
    render(<AccountPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Reset test account" }));
    const dialog = within(await screen.findByRole("dialog"));
    fireEvent.change(await dialog.findByLabelText("Type ada@example.test to confirm"), {
      target: { value: "ada@example.test" },
    });
    fireEvent.click(dialog.getByRole("button", { name: "Reset test account" }));
    fireEvent.click(await dialog.findByRole("button", { name: "Done" }));
    expect(auth.finishSignOut).toHaveBeenCalledWith({
      endSessionUrl: "https://auth.example.test/logout",
      notice: null,
    });
  });

it("says up front what stands in the way, in place of the form", async () => {
    signedIn();
    const reason =
      "You're the only organization admin of Acme Group, which has other users. Make one of them an organization admin, or remove them from it, first.";
    const calls = answer({
      "GET /auth/me": me(),
      "GET /auth/me/deletion": { refusal: reason },
    });
    render(<AccountPage />);
    const dialog = within(await openDelete());
    expect(await dialog.findByText(reason)).toBeTruthy();
    expect(dialog.getByText("You can't delete your account yet")).toBeTruthy();
    expect(dialog.queryByRole("textbox")).toBeNull();
    expect(dialog.queryByRole("button", { name: "Delete account" })).toBeNull();
    fireEvent.click(dialog.getByRole("button", { name: "OK" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(calls.some((c) => c.method === "DELETE")).toBe(false);
  });

  it("sends the deletion once however quickly it's confirmed twice", async () => {
    signedIn();
    const calls = answer({
      "GET /auth/me": me(),
      "GET /auth/me/deletion": { refusal: null },
      "DELETE /auth/me": { ok: true },
    });
    render(<AccountPage />);
    const dialog = within(await openDelete());
    const field = await dialog.findByLabelText("Type ada@example.test to confirm");
    fireEvent.change(field, { target: { value: "ada@example.test" } });
    // Both in one batch, before React renders the first one's busy state.
    act(() => {
      fireEvent.keyDown(field, { key: "Enter" });
      fireEvent.keyDown(field, { key: "Enter" });
    });
    expect(await dialog.findByText("Your account has been deleted")).toBeTruthy();
    expect(calls.filter((c) => c.method === "DELETE")).toHaveLength(1);
  });

  it("offers to delete an organization only you are in, ticked by default", async () => {
    signedIn();
    const calls = answer({
      "GET /auth/me": me(),
      "GET /auth/me/deletion": {
        refusal: null,
        organizations: [{ id: "org-1", name: "Acme", workspaces: ["Acme HQ"] }],
        refusal_with_organizations: null,
      },
      "DELETE /auth/me": { ok: true },
    });
    render(<AccountPage />);
    const dialog = within(await openDelete());
    const box = (await dialog.findByRole("checkbox", { name: "Also delete Acme" })) as HTMLInputElement;
    expect(box.checked).toBe(true);
    expect(dialog.getByText(/Its workspace \(Acme HQ\), rooms, agents and messaging apps/)).toBeTruthy();
    expect(dialog.getByText(/Switch Trust/)).toBeTruthy();
    fireEvent.change(dialog.getByLabelText("Type ada@example.test to confirm"), {
      target: { value: "ada@example.test" },
    });
    fireEvent.click(dialog.getByRole("button", { name: "Delete account" }));
    expect(await dialog.findByText("Your account has been deleted")).toBeTruthy();
    expect(calls.find((c) => c.method === "DELETE")?.body).toEqual({
      email: "ada@example.test",
      delete_organizations: true,
    });
  });

  it("says an unticked organization stays, and keeps it", async () => {
    signedIn();
    const calls = answer({
      "GET /auth/me": me(),
      "GET /auth/me/deletion": {
        refusal: null,
        organizations: [{ id: "org-1", name: "Acme", workspaces: [] }],
        refusal_with_organizations: null,
      },
      "DELETE /auth/me": { ok: true },
    });
    render(<AccountPage />);
    const dialog = within(await openDelete());
    fireEvent.click(await dialog.findByRole("checkbox", { name: "Also delete Acme" }));
    expect(dialog.getByText(/Acme stays, with no members/)).toBeTruthy();
    fireEvent.change(dialog.getByLabelText("Type ada@example.test to confirm"), {
      target: { value: "ada@example.test" },
    });
    fireEvent.click(dialog.getByRole("button", { name: "Delete account" }));
    expect(await dialog.findByText("Your account has been deleted")).toBeTruthy();
    expect(calls.find((c) => c.method === "DELETE")?.body).toEqual({
      email: "ada@example.test",
      delete_organizations: false,
    });
  });

  it("refuses only the choice that is refused", async () => {
    signedIn();
    const keeping = "Acme HQ is connected to Slack and nobody else is in it. Disconnect it first.";
    answer({
      "GET /auth/me": me(),
      "GET /auth/me/deletion": {
        refusal: keeping,
        organizations: [{ id: "org-1", name: "Acme", workspaces: ["Acme HQ"] }],
        refusal_with_organizations: null,
      },
    });
    render(<AccountPage />);
    const dialog = within(await openDelete());
    const box = await dialog.findByRole("checkbox", { name: "Also delete Acme" });
    fireEvent.change(dialog.getByLabelText("Type ada@example.test to confirm"), {
      target: { value: "ada@example.test" },
    });
    const confirm = dialog.getByRole("button", { name: "Delete account" }) as HTMLButtonElement;
    expect(confirm.disabled).toBe(false);
    expect(dialog.queryByText(keeping)).toBeNull();
    fireEvent.click(box);
    expect(dialog.getByText(keeping)).toBeTruthy();
    expect(confirm.disabled).toBe(true);
  });

  it("deletes once the email is typed, then signs out on closing", async () => {
    signedIn();
    const calls = answer({
      "GET /auth/me": me(),
      "GET /auth/me/deletion": { refusal: null },
      "DELETE /auth/me": { ok: true },
    });
    render(<AccountPage />);
    const dialog = within(await openDelete());
    const field = await dialog.findByLabelText("Type ada@example.test to confirm");
    expect(dialog.getByText("This permanently deletes your Switch account.")).toBeTruthy();
    // No cloud machine: no machine lines.
    expect(dialog.queryByText(/all its files will be removed/)).toBeNull();
    expect(dialog.getByText("This can't be undone.")).toBeTruthy();
    const confirm = dialog.getByRole("button", { name: "Delete account" }) as HTMLButtonElement;
    expect(confirm.disabled).toBe(true);
    fireEvent.change(field, { target: { value: "ada@example" } });
    expect(confirm.disabled).toBe(true);
    fireEvent.change(field, { target: { value: " ADA@example.test " } });
    expect(confirm.disabled).toBe(false);
    fireEvent.click(confirm);
    expect(await dialog.findByText("Your account has been deleted")).toBeTruthy();
    expect(calls.find((c) => c.method === "DELETE")?.body).toEqual({
      email: "ADA@example.test",
      delete_organizations: false,
    });
    // It asks for progress, so a deletion still waiting is never read as done.
    expect(calls.find((c) => c.method === "DELETE")?.query).toBe("progress=1");
    expect(calls.find((c) => c.path === "/auth/me/deletion")?.query).toBe("");
    expect(auth.finishSignOut).not.toHaveBeenCalled();
    fireEvent.click(dialog.getByRole("button", { name: "Done" }));
    expect(auth.finishSignOut).toHaveBeenCalledWith({ endSessionUrl: null, notice: null });
  });

  it("resets a test account on a test server, then signs out on closing", async () => {
    signedIn();
    const calls = answer({
      "GET /auth/config": { password_login_enabled: true, test_account_reset_enabled: true },
      "GET /auth/me": me(),
      "GET /auth/me/deletion": { refusal: null },
      "POST /auth/me/reset-test-account": { ok: true },
    });
    render(<AccountPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Reset test account" }));
    const dialog = within(await screen.findByRole("dialog"));
    fireEvent.change(await dialog.findByLabelText("Type ada@example.test to confirm"), {
      target: { value: "ada@example.test" },
    });
    fireEvent.click(dialog.getByRole("button", { name: "Reset test account" }));
    expect(await dialog.findByText("Your test account is reset")).toBeTruthy();
    expect(calls.find((c) => c.path === "/auth/me/reset-test-account")?.body).toEqual({
      email: "ada@example.test",
    });
    // The reset's own check: a cloud machine doesn't stop a reset, which tears it down.
    expect(calls.find((c) => c.path === "/auth/me/deletion")?.query).toBe("mode=reset");
    expect(calls.some((c) => c.method === "DELETE")).toBe(false);
    fireEvent.click(dialog.getByRole("button", { name: "Done" }));
    expect(auth.finishSignOut).toHaveBeenCalledWith({ endSessionUrl: null, notice: null });
  });

  it("finishes a test-account reset by itself while it waits, keeping the session meanwhile", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    signedIn();
    let asked = 0;
    const calls = answer({
      "GET /auth/config": { password_login_enabled: true, test_account_reset_enabled: true },
      "GET /auth/me": me(),
      "GET /auth/me/deletion": { refusal: null, machine: "box" },
      "POST /auth/me/reset-test-account": () =>
        ++asked < 2
          ? { finished: false, waiting: "Your cloud box and its files are still being removed." }
          : { finished: true, waiting: null },
    });
    render(<AccountPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Reset test account" }));
    const dialog = within(await screen.findByRole("dialog"));
    fireEvent.change(await dialog.findByLabelText("Type ada@example.test to confirm"), {
      target: { value: "ada@example.test" },
    });
    fireEvent.click(dialog.getByRole("button", { name: "Reset test account" }));
    expect(await dialog.findByText(/Removing your Switch Cloud box and files first/)).toBeTruthy();
    expect(dialog.queryByRole("alert")).toBeNull();
    expect(auth.finishSignOut).not.toHaveBeenCalled();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(WAIT_POLL_MS);
    });
    expect(await dialog.findByText("Your test account is reset")).toBeTruthy();
    expect(calls.filter((c) => c.path === "/auth/me/reset-test-account")).toHaveLength(2);
    vi.useRealTimers();
  });

  it("offers no test-account reset outside test servers", async () => {
    signedIn();
    answer({ "GET /auth/me": me() });
    render(<AccountPage />);
    await screen.findByRole("button", { name: "Delete account" });
    expect(screen.queryByRole("button", { name: "Reset test account" })).toBeNull();
  });

  it("shows a refusal from the deletion itself as it shows the check's, in place of the form", async () => {
    signedIn();
    const reason =
      "You're the only admin of Acme, which has other users. Make one of them an admin first.";
    answer({
      "GET /auth/me": me(),
      "GET /auth/me/deletion": { refusal: null },
      "DELETE /auth/me": [409, { detail: reason }],
    });
    render(<AccountPage />);
    const dialog = within(await openDelete());
    fireEvent.change(await dialog.findByLabelText("Type ada@example.test to confirm"), {
      target: { value: "ada@example.test" },
    });
    fireEvent.click(dialog.getByRole("button", { name: "Delete account" }));
    expect(await dialog.findByText(reason)).toBeTruthy();
    expect(dialog.getByText("You can't delete your account yet")).toBeTruthy();
    expect(dialog.queryByRole("textbox")).toBeNull();
    expect(dialog.queryByRole("button", { name: "Delete account" })).toBeNull();
    expect(dialog.getByRole("button", { name: "OK" })).toBeTruthy();
    expect(auth.finishSignOut).not.toHaveBeenCalled();
  });

  it("keeps the form, with the reason under it, when the deletion fails for another reason", async () => {
    signedIn();
    answer({
      "GET /auth/me": me(),
      "GET /auth/me/deletion": { refusal: null },
      "DELETE /auth/me": [400, { detail: "That email doesn't match this account." }],
    });
    render(<AccountPage />);
    const dialog = within(await openDelete());
    fireEvent.change(await dialog.findByLabelText("Type ada@example.test to confirm"), {
      target: { value: "ada@example.test" },
    });
    fireEvent.click(dialog.getByRole("button", { name: "Delete account" }));
    expect(await dialog.findByText("That email doesn't match this account.")).toBeTruthy();
    expect(dialog.getByRole("textbox")).toBeTruthy();
    expect(dialog.getByRole("button", { name: "Delete account" })).toBeTruthy();
  });

  it("still lets you go ahead when the check itself fails, saying it didn't run", async () => {
    signedIn();
    answer({
      "GET /auth/me": me(),
      "GET /auth/me/deletion": [500, { detail: "Internal Server Error" }],
      "DELETE /auth/me": { ok: true },
    });
    render(<AccountPage />);
    const dialog = within(await openDelete());
    expect((await dialog.findByText(/Couldn't check beforehand/)).textContent).toContain(
      "Internal Server Error",
    );
    fireEvent.change(dialog.getByLabelText("Type ada@example.test to confirm"), {
      target: { value: "ada@example.test" },
    });
    fireEvent.click(dialog.getByRole("button", { name: "Delete account" }));
    expect(await dialog.findByText("Your account has been deleted")).toBeTruthy();
  });

  it("asks again each time it opens", async () => {
    signedIn();
    const calls = answer({
      "GET /auth/me": me(),
      "GET /auth/me/deletion": { refusal: null },
    });
    render(<AccountPage />);
    const dialog = within(await openDelete());
    await dialog.findByLabelText("Type ada@example.test to confirm");
    fireEvent.click(dialog.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await openDelete();
    await waitFor(() =>
      expect(calls.filter((c) => c.path === "/auth/me/deletion")).toHaveLength(2),
    );
  });
});

describe("Deleting your account removes your cloud machine first", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  async function confirmDeletion() {
    render(<AccountPage />);
    const dialog = within(await openDelete());
    fireEvent.change(await dialog.findByLabelText("Type ada@example.test to confirm"), {
      target: { value: "ada@example.test" },
    });
    fireEvent.click(dialog.getByRole("button", { name: "Delete account" }));
    return dialog;
  }

  it("says the Switch Cloud box and its files go, and to save what's wanted first", async () => {
    signedIn();
    answer({
      "GET /auth/me": me(),
      "GET /auth/me/deletion": { refusal: null, machine: "box", moved_recently: true },
    });
    render(<AccountPage />);
    const dialog = within(await openDelete());
    expect(await dialog.findByText("Delete your account?")).toBeTruthy();
    expect(dialog.getByText(/Your Switch Cloud box and all its files will be removed,/)).toBeTruthy();
    expect(dialog.getByText(/along with your agents and their AI sign-ins/)).toBeTruthy();
    expect(
      dialog.getByText(
        "A copy of your files kept from before your move to a cloud box is deleted soon after.",
      ),
    ).toBeTruthy();
    expect(
      dialog.getByText("Save anything you want to keep first, for example to GitHub."),
    ).toBeTruthy();
  });

  it("names a v1 machine a cloud device, as the dashboard does, leaving out the move line when there was none", async () => {
    signedIn();
    answer({
      "GET /auth/me": me(),
      "GET /auth/me/deletion": { refusal: null, machine: "cloud_machine", moved_recently: false },
    });
    render(<AccountPage />);
    const dialog = within(await openDelete());
    expect(await dialog.findByText(/Your cloud device and all its files will be removed,/)).toBeTruthy();
    expect(dialog.queryByText(/kept from before your move/)).toBeNull();
  });

  it("carries on by itself while the box is removed, with no way to stop it, then signs out", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    signedIn();
    let asked = 0;
    const calls = answer({
      "GET /auth/me": me(),
      "GET /auth/me/deletion": { refusal: null, machine: "box" },
      "DELETE /auth/me": () =>
        ++asked < 3
          ? { ok: false, finished: false, waiting: "Still removing." }
          : { ok: true, finished: true, waiting: null },
    });
    const dialog = await confirmDeletion();
    expect(await dialog.findByText("Deleting your account…")).toBeTruthy();
    const status = dialog.getByRole("status");
    expect(status.textContent).toContain(
      "Removing your Switch Cloud box and files first. This usually takes about a minute. You can keep this window open.",
    );
    // No Cancel, no Delete again, and the close icon held: it can't be stopped half-way.
    expect(dialog.queryByRole("button", { name: "Cancel" })).toBeNull();
    expect(dialog.queryByRole("button", { name: "Delete account" })).toBeNull();
    expect((dialog.getByRole("button", { name: "Close" }) as HTMLButtonElement).disabled).toBe(true);
    for (let i = 0; i < 2; i++)
      await act(async () => {
        await vi.advanceTimersByTimeAsync(WAIT_POLL_MS);
      });
    expect(await dialog.findByText("Your account has been deleted")).toBeTruthy();
    expect(
      dialog.getByText(/Your Switch Cloud box and files have been removed\. Thanks for using Switch\./),
    ).toBeTruthy();
    expect(calls.filter((c) => c.method === "DELETE")).toHaveLength(3);
    expect(auth.finishSignOut).not.toHaveBeenCalled();
    fireEvent.click(dialog.getByRole("button", { name: "Done" }));
    expect(auth.finishSignOut).toHaveBeenCalledWith({ endSessionUrl: null, notice: null });
  });

  it("says it's taking longer after 3 minutes, and stops after 10 with the account kept and Try again", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    signedIn();
    let finish = false;
    const calls = answer({
      "GET /auth/me": me(),
      "GET /auth/me/deletion": { refusal: null, machine: "box" },
      "DELETE /auth/me": () =>
        finish
          ? { ok: true, finished: true, waiting: null }
          : { ok: false, finished: false, waiting: "Still removing." },
    });
    const dialog = await confirmDeletion();
    await dialog.findByText("Deleting your account…");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(WAIT_SLOW_MS + WAIT_POLL_MS);
    });
    expect(dialog.getByRole("status").textContent).toContain(
      "Still removing your Switch Cloud box. This can take a few minutes. Nothing else is deleted until it's gone.",
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(WAIT_LIMIT_MS);
    });
    expect(await dialog.findByText("We couldn't finish deleting your account")).toBeTruthy();
    expect(
      dialog.getByText(
        "Your account hasn't been deleted yet, because your Switch Cloud box isn't fully removed. Try again to finish. If it keeps happening, contact support.",
      ),
    ).toBeTruthy();
    expect(auth.finishSignOut).not.toHaveBeenCalled();
    const before = calls.filter((c) => c.method === "DELETE").length;
    finish = true;
    fireEvent.click(dialog.getByRole("button", { name: "Try again" }));
    expect(await dialog.findByText("Your account has been deleted")).toBeTruthy();
    expect(calls.filter((c) => c.method === "DELETE")).toHaveLength(before + 1);
  });

  it("shows a refusal that arrives while it waits in place of everything, as any refusal", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    signedIn();
    let asked = 0;
    const reason = "Your Switch Cloud box is also used in a workspace you're not a member of.";
    answer({
      "GET /auth/me": me(),
      "GET /auth/me/deletion": { refusal: null, machine: "box" },
      "DELETE /auth/me": () =>
        ++asked < 2
          ? { ok: false, finished: false, waiting: "Still removing." }
          : [409, { detail: reason }],
    });
    const dialog = await confirmDeletion();
    await dialog.findByText("Deleting your account…");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(WAIT_POLL_MS);
    });
    expect(await dialog.findByText(reason)).toBeTruthy();
    expect(dialog.getByRole("button", { name: "OK" })).toBeTruthy();
  });
});

describe("Deleting your account with a cloud box in each workspace", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it("says all your cloud boxes go, in every line", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    signedIn();
    let asked = 0;
    answer({
      "GET /auth/me": me(),
      "GET /auth/me/deletion": { refusal: null, machine: "box", machines: 3 },
      "DELETE /auth/me": () =>
        ++asked < 2
          ? { ok: false, finished: false, waiting: "Still removing." }
          : { ok: true, finished: true, waiting: null },
    });
    render(<AccountPage />);
    const dialog = within(await openDelete());
    expect(
      await dialog.findByText(
        "Your cloud boxes in all your workspaces, and all their files, will be removed,",
      ),
    ).toBeTruthy();
    expect(dialog.queryByText(/Your Switch Cloud box and all its files/)).toBeNull();
    fireEvent.change(dialog.getByLabelText("Type ada@example.test to confirm"), {
      target: { value: "ada@example.test" },
    });
    fireEvent.click(dialog.getByRole("button", { name: "Delete account" }));
    expect((await dialog.findByRole("status")).textContent).toContain(
      "Removing your cloud boxes and files first.",
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(WAIT_POLL_MS);
    });
    expect(
      await dialog.findByText(/Your cloud boxes and files have been removed\./),
    ).toBeTruthy();
  });

  it("keeps the singular for one box", async () => {
    signedIn();
    answer({
      "GET /auth/me": me(),
      "GET /auth/me/deletion": { refusal: null, machine: "box", machines: 1 },
    });
    render(<AccountPage />);
    const dialog = within(await openDelete());
    expect(
      await dialog.findByText(/Your Switch Cloud box and all its files will be removed,/),
    ).toBeTruthy();
  });
});

describe("Your organizations", () => {
  const ORGANIZATIONS = [
    { id: "org-1", slug: "acme", name: "Acme", role: "member" },
    { id: "org-2", slug: "globex", name: "Globex", role: "org_admin" },
  ];

  // A list is answered as `[200, list]`: a bare array reads as `[status, body]`.

  /** Signed in to Acme's workspace, with the session read again on leaving. */
  function signedInToAcme() {
    vi.mocked(useAuth).mockReturnValue({
      ...auth,
      session: { user: { id: "u1" }, tenant: { id: "w1", organization_id: "org-1" } },
      refresh: vi.fn(async () => {}),
    } as unknown as ReturnType<typeof useAuth>);
  }

  async function organizationsCard() {
    const card = within(await screen.findByRole("region", { name: "Your organizations" }));
    await card.findByRole("list", { name: "Organizations" });
    return card;
  }

  it("lists each organization you're in with Leave, those without a workspace too, once each", async () => {
    signedInToAcme();
    answer({
      "GET /auth/me": me(),
      "GET /organizations": [200, ORGANIZATIONS],
      "GET /organizations/without-workspace": [
        200,
        [
          { id: "org-3", name: "Initech" },
          { id: "org-2", name: "Globex" },
        ],
      ],
    });
    render(<AccountPage />);
    const card = await organizationsCard();

    const rows = card.getAllByRole("listitem");
    expect(rows.map((row) => row.getAttribute("aria-label"))).toEqual(["Acme", "Globex", "Initech"]);
    for (const row of rows) {
      expect(within(row).getByRole("button", { name: "Leave" })).toBeTruthy();
    }
    expect(within(rows[2]).getByText("You're in none of its workspaces.")).toBeTruthy();
    expect(within(rows[0]).queryByText("You're in none of its workspaces.")).toBeNull();
  });

  it("opens the leave preview for the organization picked, and lists it no more once left", async () => {
    signedInToAcme();
    let listed = ORGANIZATIONS;
    const calls = answer({
      "GET /auth/me": me(),
      "GET /organizations": () => [200, listed],
      "GET /organizations/without-workspace": [200, []],
      "GET /organizations/org-2/leave": {
        organization: { id: "org-2", name: "Globex" },
        linked: true,
        workspaces: [
          {
            id: "w2",
            name: "Globex HQ",
            handed_over_to: { id: "u9", name: "Cy Admin", email: "cy@example.test" },
          },
        ],
        belongings: { agents: [], machines: 0, cloud_boxes: 0, service_connections: 0, handed_over: {} },
        refusal: null,
      },
      "POST /organizations/org-2/leave": () => {
        listed = ORGANIZATIONS.filter((o) => o.id !== "org-2");
        return { ok: true, warning: null, deleted: null };
      },
    });
    render(
      <MemoryRouter>
        <AccountPage />
      </MemoryRouter>,
    );
    const card = await organizationsCard();
    fireEvent.click(within(card.getByRole("listitem", { name: "Globex" })).getByRole("button", { name: "Leave" }));

    const dialog = within(await screen.findByRole("dialog", { name: "Leave Globex?" }));
    expect(await dialog.findByText(/passes to Cy Admin \(cy@example\.test\)/)).toBeTruthy();
    expect(dialog.getByText(/Switch Trust/)).toBeTruthy();
    fireEvent.click(dialog.getByRole("button", { name: "Leave" }));

    expect(await card.findByText("You left Globex.")).toBeTruthy();
    await waitFor(() => expect(card.queryByRole("listitem", { name: "Globex" })).toBeNull());
    expect(card.getByRole("listitem", { name: "Acme" })).toBeTruthy();
    expect(calls.find((c) => c.method === "POST")?.query).toBe("delete_owned=false");
  });

  it("says so when the organizations can't be read", async () => {
    signedInToAcme();
    answer({
      "GET /auth/me": me(),
      "GET /organizations": [500, { detail: "Database unavailable" }],
      "GET /organizations/without-workspace": [200, []],
    });
    render(<AccountPage />);
    const card = within(await screen.findByRole("region", { name: "Your organizations" }));
    expect((await card.findByRole("alert")).textContent).toBe(
      "Couldn't read which organizations you're in: Database unavailable",
    );
  });
});
