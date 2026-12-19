import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../data/gatewayCall";
import ContactSupportDialog, {
  MAILTO_MAX,
  SUPPORT_EMAIL,
  mailtoLink,
} from "./ContactSupportDialog";

// A plain function rather than a `vi.fn`, which keeps a promise of its own
// for each result and would report a rejection the dialog handled.
const api = vi.hoisted(() => ({
  calls: [] as unknown[],
  answer: (): Promise<unknown> =>
    Promise.resolve({ sent_to: "support@switchagents.ai" }),
}));
vi.mock("../data/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../data/api")>()),
  sendSupportRequest: (input: unknown) => {
    api.calls.push(input);
    return api.answer();
  },
}));
vi.mock("../data/AuthContext", () => ({
  useAuth: () => ({
    user: { id: "u1", name: "Ada", email: "ada@example.com" },
    session: {
      tenant: { id: "t1", name: "Acme" },
      support_email: "help@example.test",
    },
  }),
}));

function fill(subject: string, message: string) {
  fireEvent.change(screen.getByRole("textbox", { name: /Subject/ }), {
    target: { value: subject },
  });
  fireEvent.change(screen.getByRole("textbox", { name: /Message/ }), {
    target: { value: message },
  });
}

const send = () => screen.getByRole("button", { name: "Send" });

beforeEach(() => {
  api.calls = [];
  api.answer = () => Promise.resolve({ sent_to: SUPPORT_EMAIL });
});
afterEach(cleanup);

describe("ContactSupportDialog", () => {
  it("says who it is from and that the workspace goes with it", () => {
    render(<ContactSupportDialog open onClose={() => {}} />);
    expect(screen.getByDisplayValue("Ada <ada@example.com>")).toBeTruthy();
    expect(screen.getByText(/your workspace \(Acme\)/)).toBeTruthy();
    const docs = screen.getByRole("link", { name: /Browse the docs instead/ });
    expect(docs.getAttribute("href")).toContain("docs.switchagents.ai");
  });

  it("sends only once there is a subject and a message", async () => {
    render(<ContactSupportDialog open onClose={() => {}} />);
    expect(send().hasAttribute("disabled")).toBe(true);
    fill("  Agent stops replying ", "   ");
    expect(send().hasAttribute("disabled")).toBe(true);
    fill("  Agent stops replying ", " It went quiet. ");
    fireEvent.click(send());
    const thanks = await screen.findByText(/Thank you for getting in touch/);
    expect(thanks.textContent).toContain(
      "We'll look into this and get back to you.",
    );
    // Nothing about how it travels: no address, no e-mail.
    expect(thanks.textContent).not.toMatch(/@|e-?mail/i);
    expect(api.calls).toEqual([
      {
        subject: "Agent stops replying",
        message: "It went quiet.",
        page: window.location.pathname,
      },
    ]);
  });

  it("shows the server's reason when it is over the limit, and keeps the draft", async () => {
    api.answer = () =>
      Promise.reject(
        new ApiError(
          429,
          "x",
          "You've sent 5 messages to support in the last hour. Try again in 12 minutes.",
        ),
      );
    render(<ContactSupportDialog open onClose={() => {}} />);
    fill("Subject", "Message");
    fireEvent.click(send());
    expect(await screen.findByText(/Try again in 12 minutes/)).toBeTruthy();
    expect(
      screen.queryByRole("link", { name: "Open in your e-mail app" }),
    ).toBeNull();
    expect(screen.getByDisplayValue("Subject")).toBeTruthy();
    expect(send().hasAttribute("disabled")).toBe(false);
  });

  it("offers the person's own mail app when the server cannot send", async () => {
    api.answer = () =>
      Promise.reject(
        new ApiError(
          503,
          "x",
          `This server can't send e-mail. Write to ${SUPPORT_EMAIL} instead.`,
        ),
      );
    render(<ContactSupportDialog open onClose={() => {}} />);
    fill("Help me", "Two words");
    fireEvent.click(send());
    const link = await screen.findByRole("link", {
      name: "Open in your e-mail app",
    });
    // To the address the server named, not the dashboard's default.
    expect(link.getAttribute("href")).toBe(
      mailtoLink("help@example.test", "Help me", "Two words").href,
    );
  });

  it("offers the mail app when the server cannot be reached at all", async () => {
    api.answer = () => Promise.reject(new TypeError("Failed to fetch"));
    render(<ContactSupportDialog open onClose={() => {}} />);
    fill("Help me", "Offline");
    fireEvent.click(send());
    expect(await screen.findByText(/Check you are online/)).toBeTruthy();
    expect(screen.getByText(/help@example.test/)).toBeTruthy();
    expect(
      screen.getByRole("link", { name: "Open in your e-mail app" }),
    ).toBeTruthy();
  });

  it("says so when a long message opens in the mail app cut short", async () => {
    api.answer = () => Promise.reject(new TypeError("Failed to fetch"));
    render(<ContactSupportDialog open onClose={() => {}} />);
    fill("Help me", "word ".repeat(1000));
    fireEvent.click(send());
    const link = await screen.findByRole("link", {
      name: "Open in your e-mail app",
    });
    expect(link.getAttribute("href")!.length).toBeLessThanOrEqual(MAILTO_MAX);
    expect(screen.getByText(/paste the rest/)).toBeTruthy();
  });

  it("forgets the error, but keeps the draft, when opened again", async () => {
    api.answer = () =>
      Promise.reject(new ApiError(429, "x", "Try again in 12 minutes."));
    const { rerender } = render(
      <ContactSupportDialog open onClose={() => {}} />,
    );
    fill("Kept", "Also kept");
    fireEvent.click(send());
    await screen.findByText(/Try again in 12 minutes/);
    rerender(<ContactSupportDialog open={false} onClose={() => {}} />);
    rerender(<ContactSupportDialog open onClose={() => {}} />);
    await waitFor(() =>
      expect(screen.queryByText(/Try again in 12 minutes/)).toBeNull(),
    );
    expect(screen.getByDisplayValue("Kept")).toBeTruthy();
    expect(screen.getByDisplayValue("Also kept")).toBeTruthy();
  });

  it("sends with Enter in the subject, or Ctrl+Enter in the message", async () => {
    render(<ContactSupportDialog open onClose={() => {}} />);
    fill("Subject", "Message");
    fireEvent.submit(screen.getByRole("textbox", { name: /Subject/ }));
    await screen.findByText(/Thank you for getting in touch/);
    expect(api.calls).toHaveLength(1);
    cleanup();

    render(<ContactSupportDialog open onClose={() => {}} />);
    fill("Subject", "Message");
    const body = screen.getByRole("textbox", { name: /Message/ });
    fireEvent.keyDown(body, { key: "Enter" });
    expect(api.calls).toHaveLength(1);
    fireEvent.keyDown(body, { key: "Enter", ctrlKey: true });
    await waitFor(() => expect(api.calls).toHaveLength(2));
  });

  it("starts afresh when opened again after sending", async () => {
    const { rerender } = render(
      <ContactSupportDialog open onClose={() => {}} />,
    );
    fill("Subject", "Message");
    fireEvent.click(send());
    await screen.findByText(/Thank you for getting in touch/);
    rerender(<ContactSupportDialog open={false} onClose={() => {}} />);
    rerender(<ContactSupportDialog open onClose={() => {}} />);
    await waitFor(() =>
      expect(screen.getByRole("textbox", { name: /Subject/ })).toBeTruthy(),
    );
    expect(
      (screen.getByRole("textbox", { name: /Subject/ }) as HTMLInputElement)
        .value,
    ).toBe("");
  });
});

describe("mailtoLink", () => {
  it("writes spaces as %20 and line breaks as CRLF", () => {
    expect(
      mailtoLink(SUPPORT_EMAIL, "Agent stops", "Line one\nline two"),
    ).toEqual({
      href: `mailto:${SUPPORT_EMAIL}?subject=Agent%20stops&body=Line%20one%0D%0Aline%20two`,
      shortened: false,
    });
  });

  it("cuts a long message to fit, and says so in it", () => {
    const { href, shortened } = mailtoLink(
      SUPPORT_EMAIL,
      "Long",
      "é".repeat(5000),
    );
    expect(shortened).toBe(true);
    expect(href.length).toBeLessThanOrEqual(MAILTO_MAX);
    expect(decodeURIComponent(href)).toContain("paste the rest");
  });
});
