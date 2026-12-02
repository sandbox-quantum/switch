import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../data/api";
import ContactSupportDialog, {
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
    session: { tenant: { id: "t1", name: "Acme" } },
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
    expect(thanks.textContent).toContain("We'll look into this and get back to you.");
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
    expect(link.getAttribute("href")).toBe(mailtoLink("Help me", "Two words"));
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
  it("writes spaces as %20, which every mail app reads", () => {
    expect(mailtoLink("Agent stops", "Line one\nline two")).toBe(
      `mailto:${SUPPORT_EMAIL}?subject=Agent%20stops&body=Line%20one%0Aline%20two`,
    );
  });
});
