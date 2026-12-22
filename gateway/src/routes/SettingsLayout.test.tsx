import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Session } from "@switch-console/switch-client/contracts/workspace";
import { useAuth } from "../data/AuthContext";
import { capabilitiesOf } from "../data/capabilities";
import { ALL_OFF } from "../data/featureFlags";
import { SettingsLayout } from "./SettingsLayout";

vi.mock("../data/AuthContext", () => ({ useAuth: vi.fn() }));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

/** A window `width` pixels wide, as far as CSS media queries go: jsdom has no
 * `matchMedia`. */
function windowWidth(width: number): void {
  vi.stubGlobal("matchMedia", (query: string) => {
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    const min = /min-width:\s*([\d.]+)px/.exec(query);
    const matches =
      (max === null || width <= Number(max[1])) && (min === null || width >= Number(min[1]));
    return {
      matches,
      media: query,
      onchange: null,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
      dispatchEvent: () => false,
    };
  });
}

/** Ada, signed in to Acme, a workspace of an organization she may or may not
 * administer. */
function signedIn(role: "admin" | "member", organizationAdmin: boolean): void {
  const tenant = {
    id: "t1",
    slug: "acme",
    name: "Acme",
    role,
    organization_role: organizationAdmin ? "org_admin" : null,
    organization_id: "o1",
  };
  const session = {
    user: { id: "u1", name: "Ada", email: "ada@example.com", is_operator: false },
    tenant,
    tenants: [tenant],
    state: "ready",
  } as unknown as Session;
  vi.mocked(useAuth).mockReturnValue({
    session,
    capabilities: capabilitiesOf(
      session,
      { id: "t1", slug: "acme", name: "Acme", role, administers: role === "admin" } as never,
      ALL_OFF,
    ),
  } as unknown as ReturnType<typeof useAuth>);
}

function Page() {
  const { pathname } = useLocation();
  return <p>page {pathname}</p>;
}

function openAt(address: string, area: "workspace" | "organization") {
  render(
    <MemoryRouter initialEntries={[address]}>
      <Routes>
        <Route element={<SettingsLayout area={area} />}>
          <Route path="*" element={<Page />} />
        </Route>
      </Routes>
    </MemoryRouter>,
  );
}

describe("the settings shell", () => {
  it("keeps the menu beside the page on a wide window", () => {
    windowWidth(1280);
    signedIn("admin", true);
    openAt("/settings/org/users", "organization");
    const nav = screen.getByRole("navigation", { name: "Organization settings" });
    expect(within(nav).getByRole("link", { name: "Users" })).toBeTruthy();
    expect(screen.queryByRole("combobox")).toBeNull();
    expect(screen.getByText("page /settings/org/users")).toBeTruthy();
  });

  it("makes the menu a dropdown above the page on a phone, on the current page", () => {
    windowWidth(375);
    signedIn("admin", true);
    openAt("/settings/org/users", "organization");
    const picker = screen.getByRole("combobox", { name: "Organization settings: page" });
    expect((picker as HTMLSelectElement).value).toBe("/settings/org/users");
    expect(screen.queryByRole("link", { name: "Users" })).toBeNull();
    // The page is still there, below the dropdown, not in a column beside a menu.
    expect(screen.getByText("page /settings/org/users")).toBeTruthy();
    const nav = screen.getByRole("navigation", { name: "Organization settings" });
    expect(nav.contains(picker)).toBe(true);
  });

  it("opens the page picked, from the keyboard", async () => {
    windowWidth(375);
    signedIn("admin", true);
    openAt("/settings/org/users", "organization");
    const picker = screen.getByRole("combobox", { name: "Organization settings: page" });
    picker.focus();
    expect(document.activeElement).toBe(picker);
    await userEvent.selectOptions(picker, "Workspaces");
    expect(screen.getByText("page /settings/org/workspaces")).toBeTruthy();
    expect((picker as HTMLSelectElement).value).toBe("/settings/org/workspaces");
  });

  it("lists only the pages this person may open, in the menu's groups", () => {
    windowWidth(375);
    signedIn("member", false);
    openAt("/settings/general", "workspace");
    const picker = screen.getByRole("combobox", { name: "Settings: page" });
    const labels = within(picker)
      .getAllByRole("option")
      .map((option) => option.textContent);
    expect(labels).toContain("General");
    expect(labels).toContain("Your account");
    // A workspace admin's page, and the way into organization settings, are hidden.
    expect(labels).not.toContain("Message routing");
    expect(labels).not.toContain("Organization settings");
    expect(
      Array.from(picker.querySelectorAll("optgroup")).map((group) => group.label),
    ).toEqual(["This workspace", "Your account"]);
  });

  it("offers a workspace admin who runs the organization every row, the way in included", () => {
    windowWidth(375);
    signedIn("admin", true);
    openAt("/settings/general", "workspace");
    const picker = screen.getByRole("combobox", { name: "Settings: page" });
    const labels = within(picker)
      .getAllByRole("option")
      .map((option) => option.textContent);
    expect(labels).toContain("Message routing");
    expect(labels).toContain("Organization settings");
  });

  it("shows a hidden page's row in neither shape", () => {
    signedIn("member", false);
    for (const width of [375, 1280]) {
      windowWidth(width);
      openAt("/settings/general", "workspace");
      expect(screen.queryByRole("link", { name: "Message routing" })).toBeNull();
      expect(screen.queryByRole("option", { name: "Message routing" })).toBeNull();
      cleanup();
    }
  });
});
