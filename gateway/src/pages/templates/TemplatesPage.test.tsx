import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { userEvent } from "@testing-library/user-event";
import type { ChatHost } from "@switch-console/chat-ui/host";
import { withChatHost } from "@switch-console/chat-ui/testing";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { TemplateSummary } from "../../data/api";
import { useAuth } from "../../data/AuthContext";
import { ALL_OFF, type FeatureFlags } from "../../data/featureFlags";
import TemplatesPage from "./TemplatesPage";

vi.mock("../../data/AuthContext", () => ({ useAuth: vi.fn() }));

const template = (over: Partial<TemplateSummary>): TemplateSummary => ({
  id: "t-1",
  owner_id: "u-1",
  owner_name: "Ada",
  official: false,
  name: "Standup",
  description: "A daily standup room",
  kind: "room",
  use_case: null,
  agent_count: 2,
  room_count: 1,
  read_visibility: "public",
  write_visibility: "private",
  can_edit: true,
  can_manage: true,
  run_blocked_reason: null,
  run_count: 3,
  last_run_at: null,
  version: 1,
  size_bytes: 10,
  created_at: "2026-11-01 09:00:00+00:00",
  updated_at: "2026-11-01 09:00:00+00:00",
  ...over,
});

const official = (id: string, over: Partial<TemplateSummary> = {}): TemplateSummary =>
  template({
    id: `official:${id}`,
    owner_id: null,
    owner_name: "Switch",
    official: true,
    name: id,
    description: `The ${id} template`,
    can_edit: false,
    can_manage: false,
    run_count: 0,
    created_at: "",
    updated_at: "",
    ...over,
  });

const EXPERT = official("Switch expert", { kind: "agent", use_case: "support", agent_count: 1, room_count: 1 });
const MINE = template({ id: "mine", name: "Standup", use_case: "engineering", run_count: 3 });
const THEIRS = template({
  id: "theirs",
  name: "Retro",
  owner_id: "u-2",
  owner_name: "Bob",
  can_edit: false,
  can_manage: false,
  kind: "group",
  agent_count: 1,
  room_count: 2,
  run_count: 7,
});

const originalLocation = window.location;
const assign = vi.fn();

beforeEach(() => {
  Object.defineProperty(window, "location", {
    configurable: true,
    writable: true,
    value: { ...originalLocation, assign },
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  assign.mockClear();
  Object.defineProperty(window, "location", { configurable: true, writable: true, value: originalLocation });
});

function signIn(features: FeatureFlags = ALL_OFF) {
  vi.mocked(useAuth).mockReturnValue({
    user: { id: "u-1" },
    session: { tenant: { id: "ten-1", name: "Acme" } },
    capabilities: { features },
  } as unknown as ReturnType<typeof useAuth>);
}

type Answer = { status: number; body: unknown };

/** The page over a server that answers each `METHOD /path` from `routes`
 * (the listing by default), with the template page behind it. */
function showWith(
  listing: TemplateSummary[] | Answer,
  routes: Record<string, Answer> = {},
  features = ALL_OFF,
  chatHost: Partial<ChatHost> | null = null,
) {
  signIn(features);
  const calls: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const [path, query] = String(input).replace(/^\/gateway/, "").split("?");
      const key = `${init?.method ?? "GET"} ${path}`;
      calls.push(query ? `${key}?${query}` : key);
      const answer =
        routes[key] ??
        (key === "GET /templates"
          ? Array.isArray(listing)
            ? { status: 200, body: listing }
            : listing
          : { status: 404, body: { detail: `unmocked ${key}` } });
      const body = typeof answer.body === "string" ? answer.body : JSON.stringify(answer.body);
      return new Response(body, { status: answer.status });
    }),
  );
  const page = (
    <MemoryRouter initialEntries={["/templates"]}>
      <Routes>
        <Route path="/templates" element={<TemplatesPage />} />
        <Route path="/templates/:id" element={<p>Template page</p>} />
      </Routes>
    </MemoryRouter>
  );
  render(chatHost ? withChatHost(page, chatHost) : page);
  return calls;
}

const tab = (name: RegExp) => screen.getByRole("tab", { name });
/** The cards on screen, by the template each opens; a dialog open over them
 * hides them from the accessibility tree, not from the page. */
const cards = () =>
  screen.queryAllByRole("button", { name: /^Open /, hidden: true }).map((b) => b.getAttribute("aria-label")!.slice(5));

/** Opens a card's menu and returns it. */
async function menuOf(name: string) {
  await userEvent.setup().click(await screen.findByRole("button", { name: `${name} actions` }));
  return screen.findByRole("menu");
}

describe("TemplatesPage", () => {
  it("shows every template as a card, with how many each tab holds", async () => {
    showWith([EXPERT, MINE, THEIRS]);

    await waitFor(() => expect(cards()).toEqual(["Switch expert", "Standup", "Retro"]));
    expect(screen.getByRole("heading", { name: "Templates" })).toBeTruthy();
    expect(
      screen.getByText(
        "Templates create agents and rooms on this workspace. Pick one, fill in what it asks, and everything it describes is created in one go, or nothing is.",
      ),
    ).toBeTruthy();
    expect(tab(/^All/).textContent).toBe("All3");
    expect(tab(/^Official/).textContent).toBe("Official1");
    expect(tab(/^Workspace/).textContent).toBe("Workspace2");
    expect(tab(/^Yours/).textContent).toBe("Yours1");
    expect(screen.getByRole("status").textContent).toBe("3 templates shown");
  });

  it("says on each card its kind and whose it is", async () => {
    showWith([EXPERT, MINE, template({ id: "gone", name: "Unread", owner_name: null })]);

    const card = (name: string) => screen.getByRole("button", { name: `Open ${name}` }).parentElement!;
    await waitFor(() => expect(cards()).toHaveLength(3));
    expect(within(card("Standup")).getByText("Room")).toBeTruthy();
    expect(within(card("Standup")).getByText("Ada")).toBeTruthy();
    expect(within(card("Unread")).getByText("Former member")).toBeTruthy();
    expect(within(card("Switch expert")).getByText("Agent")).toBeTruthy();
    expect(within(card("Switch expert")).getByText("Switch AI")).toBeTruthy();
  });

  it("narrows the cards and the counts with the search, and the cards with the kind chips", async () => {
    showWith([EXPERT, MINE, THEIRS]);
    await waitFor(() => expect(cards()).toHaveLength(3));

    fireEvent.change(screen.getByLabelText("Search templates by name, description and author"), {
      target: { value: "bob" },
    });
    expect(cards()).toEqual(["Retro"]);
    fireEvent.change(screen.getByLabelText("Search templates by name, description and author"), {
      target: { value: "" },
    });

    const kinds = within(screen.getByLabelText("Show templates of these kinds"));
    fireEvent.click(kinds.getByRole("button", { name: "Groups" }));
    expect(cards()).toEqual(["Retro"]);
    fireEvent.click(kinds.getByRole("button", { name: "Agents" }));
    expect(cards()).toEqual(["Switch expert", "Retro"]);
    expect(kinds.getByRole("button", { name: "Agents" }).getAttribute("aria-pressed")).toBe("true");
  });

  it("shows only the viewer's own on Yours", async () => {
    showWith([EXPERT, MINE, THEIRS]);
    await waitFor(() => expect(cards()).toHaveLength(3));

    fireEvent.click(tab(/^Yours/));
    expect(tab(/^Yours/).getAttribute("aria-selected")).toBe("true");
    expect(cards()).toEqual(["Standup"]);
    fireEvent.click(tab(/^Official/));
    expect(cards()).toEqual(["Switch expert"]);
  });

  it("says when nothing matches, and when none are yours yet", async () => {
    showWith([EXPERT]);
    await waitFor(() => expect(cards()).toHaveLength(1));

    fireEvent.click(tab(/^Yours/));
    expect(screen.getByText("None of yours yet. Create a template and it shows up here.")).toBeTruthy();
    fireEvent.click(tab(/^All/));
    fireEvent.change(screen.getByLabelText("Search templates by name, description and author"), {
      target: { value: "nothing like it" },
    });
    expect(screen.getByText("No template matches.")).toBeTruthy();
    expect(cards()).toEqual([]);
  });

  it("offers on each card's menu what the server says the viewer may do", async () => {
    showWith([EXPERT, MINE, THEIRS]);
    await waitFor(() => expect(cards()).toHaveLength(3));
    const itemsOf = async (name: string) => {
      const menu = await menuOf(name);
      const items = within(menu)
        .getAllByRole("menuitem")
        .map((item) => [item.textContent, item.getAttribute("aria-disabled") === "true"]);
      fireEvent.keyDown(menu, { key: "Escape" });
      await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
      return items;
    };

    expect(await itemsOf("Standup")).toEqual([
      ["Use template", false],
      ["Edit template", false],
      ["Duplicate as my own", false],
      ["Delete template…", false],
    ]);
    expect(await itemsOf("Retro")).toEqual([
      ["Use template", false],
      ["Edit template“Retro” belongs to Bob. Only they or a workspace admin can change it.", true],
      ["Duplicate as my own", false],
      ["Delete template…“Retro” belongs to Bob. Only they or a workspace admin can delete it.", true],
    ]);
    expect(await itemsOf("Switch expert")).toEqual([
      ["Use template", false],
      ["Edit templateMaintained by Switch. Duplicate it to make your own version.", true],
      ["Duplicate as my own", false],
    ]);
  });

  it("opens a template from its card", async () => {
    showWith([EXPERT, MINE]);
    fireEvent.click(await screen.findByRole("button", { name: "Open Switch expert" }));
    expect(await screen.findByText("Template page")).toBeTruthy();
  });

  it("opens the run dialog from a card's Use template", async () => {
    showWith([EXPERT, MINE], {
      "GET /templates/mine/content": { status: 200, body: "room:\n  name: standup\n" },
    });
    fireEvent.click(within(await menuOf("Standup")).getByRole("menuitem", { name: "Use template" }));

    const dialog = await screen.findByRole("dialog", { name: "Use Standup" });
    expect(within(dialog).getByText(/Template running from the web is in early development/)).toBeTruthy();
    expect(within(dialog).getByRole("button", { name: "Run template" })).toBeTruthy();
  });

  it("does not list a template a person should not run", async () => {
    const reason = "Switch Console sets up your switch-buddy for you.";
    showWith([MINE, official("switch-buddy", { kind: "agent", run_blocked_reason: reason })]);

    expect(await screen.findByText("Standup")).toBeTruthy();
    expect(screen.queryByText("switch-buddy")).toBeNull();
  });

  it("deletes a template after asking", async () => {
    const calls = showWith([MINE], { "DELETE /templates/mine": { status: 200, body: { deleted_id: "mine" } } });
    fireEvent.click(within(await menuOf("Standup")).getByRole("menuitem", { name: "Delete template…" }));
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Delete" }));

    await waitFor(() => expect(calls).toContain("DELETE /templates/mine"));
  });

  it("duplicates a template under a copy name the viewer does not use, as a private one", async () => {
    showWith([MINE, THEIRS], {
      "GET /templates/theirs/content": { status: 200, body: "room:\n  name: retro\n" },
      "POST /templates/validate": { status: 200, body: { ok: true, blocked: false, errors: [], warnings: [] } },
    });
    fireEvent.click(within(await menuOf("Retro")).getByRole("menuitem", { name: "Duplicate as my own" }));

    const dialog = await screen.findByRole("dialog", { name: "Duplicate template" });
    expect((within(dialog).getByLabelText("Name") as HTMLInputElement).value).toBe("Retro (copy)");
    expect((within(dialog).getByLabelText("Document") as HTMLInputElement).value).toBe("room:\n  name: retro\n");
    expect(within(dialog).getByLabelText("Access").textContent).toMatch(/private/i);
  });

  it("asks switch-buddy in a new chat where the dashboard has chats, or writes the YAML here", async () => {
    const ask = vi.fn();
    showWith([MINE], {}, { ...ALL_OFF, agent_management: true, switch_buddy: true }, { useAskBuddy: () => ask });
    const user = userEvent.setup();
    const menuItems = async () => {
      await user.click(await screen.findByRole("button", { name: "Create template" }));
      return within(await screen.findByRole("menu"));
    };

    let menu = await menuItems();
    expect(menu.getAllByRole("menuitem").map((i) => i.textContent)).toEqual([
      "Ask switch-buddyOpens a chat to write it",
      "Write the YAML herePaste it in or load a file",
    ]);
    fireEvent.click(menu.getByRole("menuitem", { name: /Ask switch-buddy/ }));
    expect(ask).toHaveBeenCalledWith("Help me create a template.");

    menu = await menuItems();
    fireEvent.click(menu.getByRole("menuitem", { name: /Write the YAML here/ }));
    expect(await screen.findByRole("dialog", { name: "New template" })).toBeTruthy();
  });

  it("offers no switch-buddy to someone who has none yet", async () => {
    showWith([MINE], {}, { ...ALL_OFF, agent_management: true, switch_buddy: true }, { useAskBuddy: () => null });
    await userEvent.setup().click(await screen.findByRole("button", { name: "Create template" }));
    const items = within(await screen.findByRole("menu")).getAllByRole("menuitem");
    expect(items.map((i) => i.textContent)).toEqual(["Write the YAML herePaste it in or load a file"]);
  });

  it("asks switch-buddy in Switch Console where the dashboard has no chats", async () => {
    showWith([MINE], {}, { ...ALL_OFF, agent_management: true, switch_buddy: true });
    await userEvent.setup().click(await screen.findByRole("button", { name: "Create template" }));
    const menu = within(await screen.findByRole("menu"));
    expect(menu.getAllByRole("menuitem").map((i) => i.textContent)).toEqual([
      "Ask switch-buddyOpens your chat with it in Switch Console",
      "Write the YAML herePaste it in or load a file",
    ]);
    fireEvent.click(menu.getByRole("menuitem", { name: /Ask switch-buddy/ }));
    fireEvent.click(
      within(await screen.findByRole("dialog", { name: "Ask switch-buddy" })).getByRole("button", {
        name: "Open in Switch Console",
      }),
    );
    expect(assign).toHaveBeenLastCalledWith(
      `switchdash://open/buddy?server=${encodeURIComponent(window.location.origin)}&workspace=ten-1`,
    );
  });

  it("offers no switch-buddy where it is not served", async () => {
    showWith([MINE], {}, { ...ALL_OFF, agent_management: true });
    await userEvent.setup().click(await screen.findByRole("button", { name: "Create template" }));
    const items = within(await screen.findByRole("menu")).getAllByRole("menuitem");
    expect(items.map((i) => i.textContent)).toEqual(["Write the YAML herePaste it in or load a file"]);
  });

  it("shows the server's reason the catalogue did not load, instead of the cards", async () => {
    showWith({ status: 500, body: { detail: "database unavailable" } });
    expect(await screen.findByText("Could not load templates: database unavailable")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Try again" })).toBeTruthy();
    expect(screen.queryByText(/No template here yet/)).toBeNull();
  });

  it("keeps the cards, and says why, when a refresh after an action fails", async () => {
    signIn();
    let listed = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const path = String(input).split("?")[0];
        const method = init?.method ?? "GET";
        if (path === "/gateway/templates" && method === "GET") {
          listed += 1;
          return listed === 1
            ? new Response(JSON.stringify([MINE]), { status: 200 })
            : new Response(JSON.stringify({ detail: "database unavailable" }), { status: 500 });
        }
        if (path === "/gateway/templates/mine" && method === "DELETE") {
          return new Response(JSON.stringify({ deleted_id: "mine" }), { status: 200 });
        }
        throw new Error(`unexpected ${method} ${path}`);
      }),
    );
    render(
      <MemoryRouter>
        <TemplatesPage />
      </MemoryRouter>,
    );
    fireEvent.click(within(await menuOf("Standup")).getByRole("menuitem", { name: "Delete template…" }));
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Delete" }));

    expect(await screen.findByText("Could not refresh templates: database unavailable")).toBeTruthy();
    expect(cards()).toEqual(["Standup"]);
  });
});
