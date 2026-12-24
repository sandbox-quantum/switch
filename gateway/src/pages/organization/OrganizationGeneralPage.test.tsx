import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useAuth } from "../../data/AuthContext";
import type { CurrentOrganization } from "@switch-console/switch-client/contracts/workspace";
import { useOrganizationRenamed } from "../../data/organizationEvents";
import { answerFetch } from "../../test/answerFetch";
import { OrganizationGeneralPage } from "./OrganizationPage";

vi.mock("../../data/AuthContext", () => ({ useAuth: vi.fn() }));

const ORGANIZATION: CurrentOrganization = {
  id: "org-1",
  slug: "acme",
  name: "Acme",
  role: "org_admin",
  members_from_directory: false,
  directory_takes_changes: false,
  administers: true,
  can_manage_members: false,
};

function Listener({ heard }: { heard: () => void }) {
  useOrganizationRenamed(heard);
  return null;
}

describe("OrganizationGeneralPage", () => {
  beforeEach(() => {
    vi.mocked(useAuth).mockReturnValue({
      session: { user: { id: "me", name: "Me", email: "me@example.com", is_operator: false } },
    } as unknown as ReturnType<typeof useAuth>);
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("renames the organization and tells the top bar", async () => {
    const calls = answerFetch({
      "GET /organizations/current": [
        [200, ORGANIZATION],
        [200, { ...ORGANIZATION, name: "Acme Labs" }],
      ],
      "PATCH /organizations/current": [200, { id: "org-1", name: "Acme Labs" }],
    });
    const heard = vi.fn();
    render(
      <>
        <Listener heard={heard} />
        <OrganizationGeneralPage />
      </>,
    );

    fireEvent.click(await screen.findByRole("button", { name: "Rename organization" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Organization name" }), {
      target: { value: "  Acme Labs  " },
    });
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Update" })));

    await waitFor(() =>
      expect(calls.find((c) => c.method === "PATCH")?.body).toEqual({ name: "Acme Labs" }),
    );
    expect(heard).toHaveBeenCalledTimes(1);
    expect(await screen.findByText("Organization renamed to Acme Labs.")).toBeTruthy();
  });

  it("is read-only for someone who is not its admin", async () => {
    answerFetch({
      "GET /organizations/current": [
        200,
        { ...ORGANIZATION, role: null, administers: false, can_manage_members: false },
      ],
    });
    render(<OrganizationGeneralPage />);

    expect(await screen.findByText("Only an org admin can change this.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Rename organization" })).toBeNull();
  });

  it("keeps the local rules where Switch keeps the name", async () => {
    const calls = answerFetch({
      "GET /organizations/current": [200, ORGANIZATION],
      "PATCH /organizations/current": [200, { id: "org-1", name: 'The "Best" Org' }],
    });
    render(<OrganizationGeneralPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Rename organization" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Organization name" }), {
      target: { value: 'The "Best" Org' },
    });
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Update" })));

    await waitFor(() =>
      expect(calls.find((c) => c.method === "PATCH")?.body).toEqual({
        name: 'The "Best" Org',
      }),
    );
  });

  describe("an organization whose name its account settings keep", () => {
    const LINKED: CurrentOrganization = {
      ...ORGANIZATION,
      members_from_directory: true,
      directory_takes_changes: true,
    };
    const PENDING_RENAME = "switch.pendingOrganizationRename";
    const originalLocation = window.location;

    beforeEach(() => {
      window.sessionStorage.clear();
      Object.defineProperty(window, "location", {
        configurable: true,
        writable: true,
        value: { ...originalLocation, href: "", pathname: "/settings/org" },
      });
    });

    afterEach(() => {
      Object.defineProperty(window, "location", {
        configurable: true,
        writable: true,
        value: originalLocation,
      });
    });

    const typeName = async (name: string) => {
      fireEvent.click(await screen.findByRole("button", { name: "Rename organization" }));
      fireEvent.change(screen.getByRole("textbox", { name: "Organization name" }), {
        target: { value: name },
      });
    };

    it("shows what is wrong with the name as it is typed, and sends none of it", async () => {
      const calls = answerFetch({ "GET /organizations/current": [200, LINKED] });
      render(<OrganizationGeneralPage />);

      await typeName('The "Best" Org');

      expect(screen.getByText('A name can\'t contain " or \\.')).toBeTruthy();
      const update = screen.getByRole("button", { name: "Update" }) as HTMLButtonElement;
      expect(update.disabled).toBe(true);
      fireEvent.keyDown(screen.getByRole("textbox", { name: "Organization name" }), {
        key: "Enter",
      });
      expect(calls.some((c) => c.method === "PATCH")).toBe(false);
    });

    it("sends the name it checked, normalized", async () => {
      const calls = answerFetch({
        "GET /organizations/current": [
          [200, LINKED],
          [200, { ...LINKED, name: "Café" }],
        ],
        "PATCH /organizations/current": [200, { id: "org-1", name: "Café" }],
      });
      render(<OrganizationGeneralPage />);

      await typeName("  Cafe\u0301  ");
      await act(async () => fireEvent.click(screen.getByRole("button", { name: "Update" })));

      await waitFor(() =>
        expect(calls.find((c) => c.method === "PATCH")?.body).toEqual({ name: "Café" }),
      );
    });

    it("shows the account service's refusal under the field, keeping what was typed", async () => {
      answerFetch({
        "GET /organizations/current": [200, LINKED],
        "PATCH /organizations/current": [422, { detail: "That name is already in use." }],
      });
      render(<OrganizationGeneralPage />);

      await typeName("Acme Labs");
      await act(async () => fireEvent.click(screen.getByRole("button", { name: "Update" })));

      expect(await screen.findByText("That name is already in use.")).toBeTruthy();
      const field = screen.getByRole("textbox", { name: "Organization name" }) as HTMLInputElement;
      expect(field.value).toBe("Acme Labs");
      expect(window.location.href).toBe("");
    });

    it("sends the admin to sign in there, keeping the name", async () => {
      answerFetch({
        "GET /organizations/current": [200, LINKED],
        "PATCH /organizations/current": [
          403,
          {
            detail: {
              error: "directory_sign_in_required",
              message: "Confirm your sign-in.",
              organization_id: "org_EXAMPLE",
            },
          },
        ],
      });
      render(<OrganizationGeneralPage />);

      await typeName("  Acme Labs  ");
      await act(async () => fireEvent.click(screen.getByRole("button", { name: "Update" })));

      await waitFor(() =>
        expect(window.location.href).toBe(
          "/gateway/auth/oidc/login?next=%2Fsettings%2Forg&organization_id=org_EXAMPLE",
        ),
      );
      expect(JSON.parse(window.sessionStorage.getItem(PENDING_RENAME)!)).toMatchObject({
        change: "Acme Labs",
        organizationId: "org-1",
        askedBy: "me",
      });
    });

    it("renames once on coming back from the sign-in", async () => {
      window.sessionStorage.setItem(
        PENDING_RENAME,
        JSON.stringify({
          change: "Acme Labs",
          organizationId: "org-1",
          askedBy: "me",
          savedAt: Date.now(),
        }),
      );
      const calls = answerFetch({
        "GET /organizations/current": [
          [200, LINKED],
          [200, { ...LINKED, name: "Acme Labs" }],
        ],
        "PATCH /organizations/current": [200, { id: "org-1", name: "Acme Labs" }],
      });
      render(<OrganizationGeneralPage />);

      expect(await screen.findByText("Organization renamed to Acme Labs.")).toBeTruthy();
      expect(calls.filter((c) => c.method === "PATCH").map((c) => c.body)).toEqual([
        { name: "Acme Labs" },
      ]);
      expect(window.sessionStorage.getItem(PENDING_RENAME)).toBeNull();
    });

    it("shows a rename that still asks for a sign-in on coming back as a failure", async () => {
      window.sessionStorage.setItem(
        PENDING_RENAME,
        JSON.stringify({
          change: "Acme Labs",
          organizationId: "org-1",
          askedBy: "me",
          savedAt: Date.now(),
        }),
      );
      answerFetch({
        "GET /organizations/current": [200, LINKED],
        "PATCH /organizations/current": [
          403,
          { detail: { error: "directory_sign_in_required", message: "Confirm your sign-in." } },
        ],
      });
      render(<OrganizationGeneralPage />);

      expect(await screen.findByText("Confirm your sign-in.")).toBeTruthy();
      expect(window.location.href).toBe("");
    });

    it("is read-only where Switch can't send the rename there", async () => {
      answerFetch({
        "GET /organizations/current": [200, { ...LINKED, directory_takes_changes: false }],
      });
      render(<OrganizationGeneralPage />);

      expect(
        await screen.findByText(
          "Rename this organization in your organization's account settings.",
        ),
      ).toBeTruthy();
      expect(screen.queryByRole("button", { name: "Rename organization" })).toBeNull();
    });
  });
});
