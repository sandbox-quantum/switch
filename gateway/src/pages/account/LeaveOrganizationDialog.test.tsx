import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { LeavePreview } from "@switch-console/switch-client/contracts/account";
import { useAuth } from "../../data/AuthContext";
import { answerFetch } from "../../test/answerFetch";
import LeaveOrganizationDialog from "./LeaveOrganizationDialog";

vi.mock("../../data/AuthContext", () => ({ useAuth: vi.fn() }));

const refresh = vi.fn(async () => {});

/** Signed in to a workspace of `organizationId`. */
function signedIn(organizationId: string) {
  vi.mocked(useAuth).mockReturnValue({
    session: {
      user: { id: "u1", name: "Ana", email: "ana@example.test", is_operator: false },
      tenant: { id: "w1", name: "Acme HQ", organization_id: organizationId },
    },
    refresh,
  } as unknown as ReturnType<typeof useAuth>);
}

const NOTHING_OWNED = {
  agents: [],
  machines: 0,
  cloud_boxes: 0,
  service_connections: 0,
  handed_over: {}, rooms_kept: 0,
};

function preview(overrides: Partial<LeavePreview> = {}): LeavePreview {
  return {
    organization: { id: "org-1", name: "Acme" },
    linked: true,
    workspaces: [
      {
        id: "w1",
        name: "Acme HQ",
        handed_over_to: { id: "u2", name: "Bo Admin", email: "bo@example.test" },
      },
    ],
    belongings: NOTHING_OWNED,
    refusal: null,
    ...overrides,
  };
}

const OWNS = {
  agents: ["notes-bot"],
  machines: 1,
  cloud_boxes: 1,
  service_connections: 2,
  handed_over: { room: 3 },
  rooms_kept: 0,
};

const LEFT = { ok: true, warning: null, deleted: null };

const onLeft = vi.fn();
const onClose = vi.fn();

function renderDialog() {
  render(
    <MemoryRouter initialEntries={["/settings/account"]}>
      <Routes>
        <Route
          path="/settings/account"
          element={
            <LeaveOrganizationDialog
              organization={{ id: "org-1", name: "Acme" }}
              onLeft={onLeft}
              onClose={onClose}
            />
          }
        />
        <Route path="/" element={<p>Wherever the session now stands</p>} />
      </Routes>
    </MemoryRouter>,
  );
}

async function openDialog() {
  renderDialog();
  const dialog = within(await screen.findByRole("dialog", { name: "Leave Acme?" }));
  await waitFor(() => expect(dialog.queryByRole("status")).toBeNull());
  return dialog;
}

const leaveButton = (dialog: ReturnType<typeof within>) =>
  dialog.getByRole("button", { name: "Leave" }) as HTMLButtonElement;

const posted = (calls: ReturnType<typeof answerFetch>) =>
  calls.filter((c) => c.method === "POST" && c.path === "/organizations/org-1/leave");

const postUrls = () =>
  vi
    .mocked(fetch)
    .mock.calls.filter(([, init]) => init?.method === "POST")
    .map(([url]) => String(url));

beforeEach(() => signedIn("org-1"));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe("Leaving an organization", () => {
  it("says nothing passes on when no admin is left anywhere to receive it", async () => {
    answerFetch({
      "GET /organizations/org-1/leave": [
        200,
        preview({
          workspaces: [{ id: "w1", name: "Acme HQ", handed_over_to: null }],
          belongings: { ...NOTHING_OWNED, handed_over: { room: 1 } },
        }),
      ],
    });
    const dialog = await openDialog();

    expect(dialog.getByText(/no admin is left there to receive what you own, so it stays yours/)).toBeTruthy();
    expect(dialog.queryByText(/What passes on/)).toBeNull();
  });

  it("names the workspaces left, who receives what you own, and what passes on", async () => {
    answerFetch({
      "GET /organizations/org-1/leave": [
        200,
        preview({
          workspaces: [
            {
              id: "w1",
              name: "Acme HQ",
              handed_over_to: { id: "u2", name: "Bo Admin", email: "bo@example.test" },
            },
            { id: "w2", name: "Lab", handed_over_to: null },
          ],
          belongings: {
            ...NOTHING_OWNED,
            service_connections: 2,
            handed_over: { room: 3, template: 1 },
            rooms_kept: 2,
          },
        }),
      ],
    });
    const dialog = await openDialog();

    expect(dialog.getByText(/what you own there passes to Bo Admin \(bo@example\.test\)/)).toBeTruthy();
    expect(dialog.getByText("Lab")).toBeTruthy();
    expect(dialog.getByText(/no admin is left there to receive what you own, so it stays yours/)).toBeTruthy();
    expect(
      dialog.getByText(
        "2 rooms you started stay as they are, with the people in them; the organization's admins can manage them.",
      ),
    ).toBeTruthy();
    expect(dialog.getByText(/What passes on: 3 rooms, 1 template\./)).toBeTruthy();
    expect(dialog.getByText(/2 connected services are disconnected\./)).toBeTruthy();
  });

  it("offers no deletion when there's nothing to delete, and leaves straight away", async () => {
    const calls = answerFetch({
      "GET /organizations/org-1/leave": [200, preview()],
      "POST /organizations/org-1/leave": [200, LEFT],
    });
    const dialog = await openDialog();

    expect(dialog.queryByRole("checkbox")).toBeNull();
    expect(leaveButton(dialog).disabled).toBe(false);
    fireEvent.click(leaveButton(dialog));

    await waitFor(() => expect(posted(calls)).toHaveLength(1));
    expect(postUrls()[0]).toContain("delete_owned=false");
  });

  it("holds Leave until the deletion of the agents, devices and cloud box is ticked", async () => {
    const calls = answerFetch({
      "GET /organizations/org-1/leave": [200, preview({ belongings: OWNS })],
      "POST /organizations/org-1/leave": [200, { ...LEFT, deleted: { agents: 1, machines: 1, cloud_boxes: 1 } }],
    });
    const dialog = await openDialog();

    const box = dialog.getByRole("checkbox", {
      name: "Also delete your agent notes-bot, 1 connected device and your Switch Cloud box and its files",
    }) as HTMLInputElement;
    expect(box.checked).toBe(false);
    expect(leaveButton(dialog).disabled).toBe(true);
    fireEvent.click(box);
    expect(leaveButton(dialog).disabled).toBe(false);
    fireEvent.click(leaveButton(dialog));

    await waitFor(() => expect(posted(calls)).toHaveLength(1));
    expect(postUrls()[0]).toContain("delete_owned=true");
  });

  it("shows a refusal with Leave disabled", async () => {
    answerFetch({
      "GET /organizations/org-1/leave": [
        200,
        preview({ belongings: OWNS, refusal: "You're the only Org Admin of Acme. Make someone else an Org Admin first." }),
      ],
    });
    const dialog = await openDialog();

    expect(dialog.getByRole("alert").textContent).toContain("Make someone else an Org Admin first.");
    expect(dialog.getByText("You can't leave Acme yet")).toBeTruthy();
    expect(dialog.queryByRole("checkbox")).toBeNull();
    expect(leaveButton(dialog).disabled).toBe(true);
  });

  it("says leaving also leaves Switch Trust only where the organization is linked", async () => {
    answerFetch({ "GET /organizations/org-1/leave": [200, preview({ linked: true })] });
    let dialog = await openDialog();
    expect(dialog.getByText(/If you use Acme with Switch Trust, you're removed from it there as well\./)).toBeTruthy();
    cleanup();

    answerFetch({ "GET /organizations/org-1/leave": [200, preview({ linked: false })] });
    dialog = await openDialog();
    expect(dialog.queryByText(/Switch Trust/)).toBeNull();
  });

  it("asks for the deletion when the server finds agents the preview didn't", async () => {
    const calls = answerFetch({
      "GET /organizations/org-1/leave": [200, preview()],
      "POST /organizations/org-1/leave": [
        [
          409,
          {
            detail: {
              error: "owns_agents",
              message: "Leaving would delete the agents you own in Acme's workspaces: notes-bot.",
              owned: { ...NOTHING_OWNED, agents: ["notes-bot"] },
            },
          },
        ],
        [200, LEFT],
      ],
    });
    const dialog = await openDialog();
    fireEvent.click(leaveButton(dialog));

    expect((await dialog.findByRole("alert")).textContent).toContain("notes-bot");
    const box = dialog.getByRole("checkbox", { name: "Also delete your agent notes-bot" });
    expect(leaveButton(dialog).disabled).toBe(true);
    fireEvent.click(box);
    fireEvent.click(leaveButton(dialog));

    await waitFor(() => expect(posted(calls)).toHaveLength(2));
    expect(postUrls()[1]).toContain("delete_owned=true");
  });

  it("says WorkOS couldn't be reached and nothing changed, keeping Leave to try again", async () => {
    answerFetch({
      "GET /organizations/org-1/leave": [200, preview()],
      "POST /organizations/org-1/leave": [
        503,
        { detail: "WorkOS could not be reached. Nothing was changed." },
      ],
    });
    const dialog = await openDialog();
    fireEvent.click(leaveButton(dialog));

    expect((await dialog.findByRole("alert")).textContent).toBe(
      "WorkOS could not be reached. Nothing was changed. You can try again.",
    );
    expect(leaveButton(dialog).disabled).toBe(false);
    expect(refresh).not.toHaveBeenCalled();
    expect(onLeft).not.toHaveBeenCalled();
  });

  it("reads what stands again after a failure, no longer offering what was already deleted", async () => {
    const calls = answerFetch({
      "GET /organizations/org-1/leave": [
        [200, preview({ belongings: OWNS })],
        [200, preview()],
      ],
      "POST /organizations/org-1/leave": [
        503,
        {
          detail:
            "WorkOS refused to remove your membership (it answered 403). The agents, devices and cloud machines already deleted stay deleted; nothing else was changed.",
        },
      ],
    });
    const dialog = await openDialog();
    fireEvent.click(dialog.getByRole("checkbox"));
    fireEvent.click(leaveButton(dialog));

    expect((await dialog.findByRole("alert")).textContent).toContain(
      "nothing else was changed. You can try again.",
    );
    await waitFor(() => expect(dialog.queryByRole("checkbox")).toBeNull());
    expect(calls.filter((c) => c.method === "GET")).toHaveLength(2);
    expect(leaveButton(dialog).disabled).toBe(false);
  });

  it("shows a refusal that arrives on confirming in place of Leave", async () => {
    answerFetch({
      "GET /organizations/org-1/leave": [200, preview()],
      "POST /organizations/org-1/leave": [409, { detail: "Make someone else an admin of Acme HQ first." }],
    });
    const dialog = await openDialog();
    fireEvent.click(leaveButton(dialog));

    expect((await dialog.findByRole("alert")).textContent).toContain("Make someone else an admin of Acme HQ first.");
    expect(leaveButton(dialog).disabled).toBe(true);
  });

  it("says so when what leaving would do can't be read, with Leave disabled", async () => {
    answerFetch({ "GET /organizations/org-1/leave": [404, { detail: "Organization not found" }] });
    renderDialog();
    const dialog = within(await screen.findByRole("dialog"));

    expect((await dialog.findByRole("alert")).textContent).toContain("Organization not found");
    expect(leaveButton(dialog).disabled).toBe(true);
  });

  it("follows the session to wherever it now stands after leaving the organization you're in", async () => {
    answerFetch({
      "GET /organizations/org-1/leave": [200, preview()],
      "POST /organizations/org-1/leave": [200, LEFT],
    });
    const dialog = await openDialog();
    fireEvent.click(leaveButton(dialog));

    expect(await screen.findByText("Wherever the session now stands")).toBeTruthy();
    expect(refresh).toHaveBeenCalledTimes(1);
    expect(onLeft).toHaveBeenCalledWith("Acme");
  });

  it("stays on the page after leaving an organization the session isn't in", async () => {
    signedIn("org-2");
    answerFetch({
      "GET /organizations/org-1/leave": [200, preview()],
      "POST /organizations/org-1/leave": [200, LEFT],
    });
    const dialog = await openDialog();
    fireEvent.click(leaveButton(dialog));

    await waitFor(() => expect(onLeft).toHaveBeenCalledWith("Acme"));
    expect(refresh).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("Wherever the session now stands")).toBeNull();
  });

  it("shows what couldn't be revoked before moving on", async () => {
    answerFetch({
      "GET /organizations/org-1/leave": [200, preview()],
      "POST /organizations/org-1/leave": [
        200,
        { ...LEFT, warning: "Switch couldn't revoke your sign-in at GitHub." },
      ],
    });
    const dialog = await openDialog();
    fireEvent.click(leaveButton(dialog));

    const left = within(await screen.findByRole("dialog", { name: "You left Acme" }));
    expect(left.getByRole("alert").textContent).toContain("couldn't revoke your sign-in at GitHub");
    expect(onLeft).not.toHaveBeenCalled();
    fireEvent.click(left.getByRole("button", { name: "Continue" }));

    expect(await screen.findByText("Wherever the session now stands")).toBeTruthy();
    expect(onLeft).toHaveBeenCalledWith("Acme");
  });

  it("changes nothing when cancelled", async () => {
    const calls = answerFetch({ "GET /organizations/org-1/leave": [200, preview({ belongings: OWNS })] });
    const dialog = await openDialog();
    fireEvent.click(dialog.getByRole("button", { name: "Cancel" }));

    expect(onClose).toHaveBeenCalledTimes(1);
    expect(posted(calls)).toHaveLength(0);
  });
});
