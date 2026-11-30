import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Me } from "../../data/api";
import { useAuth } from "../../data/AuthContext";
import AccountPage from "./AccountPage";

vi.mock("../../data/AuthContext", () => ({ useAuth: vi.fn() }));

const auth = {
  logout: vi.fn(async () => {}),
  logoutEverywhere: vi.fn(async () => {}),
  finishSignOut: vi.fn(),
  recheck: vi.fn(async () => {}),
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
      if (!(key in routes))
        return new Response(JSON.stringify({ detail: `unmocked ${key}` }), { status: 404 });
      const route = routes[key];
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
    const signOutEverywhere = await screen.findByRole("button", { name: "Sign out of all devices" });
    const row = signOutEverywhere.parentElement as HTMLElement;
    expect(within(row).getByRole("button", { name: "Sign out" })).toBeTruthy();
    expect(getComputedStyle(row).flexWrap).toBe("wrap");
    expect(getComputedStyle(row).flexShrink).toBe("0");
    expect(getComputedStyle(row).maxWidth).toBe("100%");
    expect(getComputedStyle(signOutEverywhere).whiteSpace).toBe("nowrap");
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

  it("signs out of this browser, holding both buttons while it does", async () => {
    signedIn();
    answer({ "GET /auth/me": me() });
    render(<AccountPage />);
    const card = within(await screen.findByRole("region", { name: "Sign out" }));
    fireEvent.click(card.getByRole("button", { name: "Sign out" }));
    expect(auth.logout).toHaveBeenCalledTimes(1);
    expect(
      (card.getByRole("button", { name: "Sign out of all devices" }) as HTMLButtonElement).disabled,
    ).toBe(true);
    fireEvent.click(card.getByRole("button", { name: "Sign out of all devices" }));
    expect(auth.logoutEverywhere).not.toHaveBeenCalled();
  });

  it("signs out of every device", async () => {
    signedIn();
    answer({ "GET /auth/me": me() });
    render(<AccountPage />);
    const card = within(await screen.findByRole("region", { name: "Sign out" }));
    fireEvent.click(card.getByRole("button", { name: "Sign out of all devices" }));
    expect(auth.logoutEverywhere).toHaveBeenCalledTimes(1);
    expect((card.getByRole("button", { name: "Sign out" }) as HTMLButtonElement).disabled).toBe(
      true,
    );
  });

  it("says so when signing out of every device fails, and lets you try again", async () => {
    signedIn();
    auth.logoutEverywhere.mockRejectedValueOnce(new Error("Internal Server Error"));
    answer({ "GET /auth/me": me() });
    render(<AccountPage />);
    const card = within(await screen.findByRole("region", { name: "Sign out" }));
    fireEvent.click(card.getByRole("button", { name: "Sign out of all devices" }));
    expect((await card.findByRole("alert")).textContent).toBe(
      "Couldn't sign out of every device: Internal Server Error",
    );
    const again = card.getByRole("button", {
      name: "Sign out of all devices",
    }) as HTMLButtonElement;
    expect(again.disabled).toBe(false);
    fireEvent.click(again);
    expect(auth.logoutEverywhere).toHaveBeenCalledTimes(2);
    await waitFor(() => expect(card.queryByRole("alert")).toBeNull());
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
  it("says up front what stands in the way, in place of the form", async () => {
    signedIn();
    const reason =
      "You're the only organization admin of Acme Group, which has other users. Make one of them an organization admin first.";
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
    expect(await dialog.findByText("Your account is deleted")).toBeTruthy();
    expect(calls.filter((c) => c.method === "DELETE")).toHaveLength(1);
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
    expect(
      dialog.getByText(
        /A workspace only you are in is deleted too, unless something is still in it/,
      ),
    ).toBeTruthy();
    const confirm = dialog.getByRole("button", { name: "Delete account" }) as HTMLButtonElement;
    expect(confirm.disabled).toBe(true);
    fireEvent.change(field, { target: { value: "ada@example" } });
    expect(confirm.disabled).toBe(true);
    fireEvent.change(field, { target: { value: " ADA@example.test " } });
    expect(confirm.disabled).toBe(false);
    fireEvent.click(confirm);
    expect(await dialog.findByText("Your account is deleted")).toBeTruthy();
    expect(calls.find((c) => c.method === "DELETE")?.body).toEqual({ email: "ADA@example.test" });
    expect(calls.find((c) => c.path === "/auth/me/deletion")?.query).toBe("");
    expect(auth.finishSignOut).not.toHaveBeenCalled();
    fireEvent.click(dialog.getByRole("button", { name: "Done" }));
    expect(auth.finishSignOut).toHaveBeenCalledWith({ endSessionUrl: null, notice: null });
    expect(auth.logout).not.toHaveBeenCalled();
  });

  it("resets a test account on a test server, then signs out on closing", async () => {
    signedIn();
    const calls = answer({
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
    expect(await dialog.findByText("Your test account is reset")).toBeTruthy();
    expect(calls.find((c) => c.path === "/auth/me/reset-test-account")?.body).toEqual({
      email: "ada@example.test",
    });
    // The reset's own check: a cloud machine doesn't stop a reset, which tears it down.
    expect(calls.find((c) => c.path === "/auth/me/deletion")?.query).toBe("mode=reset");
    expect(calls.some((c) => c.method === "DELETE")).toBe(false);
    fireEvent.click(dialog.getByRole("button", { name: "Done" }));
    // Signed out where the reset says, ending the WorkOS sign-in too.
    expect(auth.finishSignOut).toHaveBeenCalledWith({
      endSessionUrl: "https://auth.example.test/logout",
      notice: null,
    });
  });

  it("says what a test-account reset waits on, keeping the dialog and the session", async () => {
    signedIn();
    answer({
      "GET /auth/config": { password_login_enabled: true, test_account_reset_enabled: true },
      "GET /auth/me": me(),
      "GET /auth/me/deletion": { refusal: null },
      "POST /auth/me/reset-test-account": {
        finished: false,
        waiting: "Your cloud machine is being torn down.",
      },
    });
    render(<AccountPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Reset test account" }));
    const dialog = within(await screen.findByRole("dialog"));
    fireEvent.change(await dialog.findByLabelText("Type ada@example.test to confirm"), {
      target: { value: "ada@example.test" },
    });
    fireEvent.click(dialog.getByRole("button", { name: "Reset test account" }));
    expect(
      await dialog.findByText(
        "Your cloud machine is being torn down. Confirm again in a minute to finish it.",
      ),
    ).toBeTruthy();
    expect(dialog.queryByText("Your test account is reset")).toBeNull();
    expect(dialog.queryByRole("alert")).toBeNull();
    expect(auth.finishSignOut).not.toHaveBeenCalled();
  });

  it("offers no test-account reset outside test servers", async () => {
    signedIn();
    answer({ "GET /auth/me": me() });
    render(<AccountPage />);
    await screen.findByRole("button", { name: "Delete account" });
    expect(screen.queryByRole("button", { name: "Reset test account" })).toBeNull();
  });

  it("finishes signing out where the deletion says, ending the WorkOS sign-in too", async () => {
    signedIn();
    answer({
      "GET /auth/me": me(),
      "GET /auth/me/deletion": { refusal: null },
      "DELETE /auth/me": { ok: true, end_session_url: "https://auth.example.test/logout" },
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
    expect(auth.logout).not.toHaveBeenCalled();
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
    expect(await dialog.findByText("Your account is deleted")).toBeTruthy();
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
