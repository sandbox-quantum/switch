import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { answer, signedInAs } from "../../test/signedIn";
import ApiKeysPage from "./ApiKeysPage";
import { apiKey } from "./testFixtures";

vi.mock("../../data/AuthContext", () => ({ useAuth: vi.fn() }));

const MINE = apiKey("mine", { owner_id: "u1", owner_name: "Ada" });
const THEIRS = apiKey("theirs", { owner_id: "u2", owner_name: "Grace", can_reveal: false });
const THEIR_AGENT = apiKey("their-agent", {
  type: "agent",
  label: "helper",
  owner_id: "u2",
  owner_name: "Grace",
  agent_id: "a2",
  agent_name: "helper-renamed",
  can_reveal: false,
  can_delete: false,
});

/** A key's row in the table, found by what the list calls it. */
async function row(label: string): Promise<HTMLElement> {
  return (await screen.findByText(label, { selector: "td" })).closest("tr") as HTMLElement;
}

function type(input: HTMLElement, text: string) {
  fireEvent.change(input, { target: { value: text } });
}

describe("ApiKeysPage", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("shows an admin every key in the workspace, with whose each is, and copying only their own", async () => {
    signedInAs("admin");
    const calls = answer({ "GET /api-keys/workspace": [200, [MINE, THEIRS, THEIR_AGENT]] });
    render(<ApiKeysPage />);

    expect(await screen.findByText("The keys in Acme. Only a key's owner can copy it.")).toBeTruthy();
    expect(calls.map((call) => call.path)).toEqual(["/api-keys/workspace"]);
    expect(screen.getAllByText("Owner").length).toBeGreaterThan(0);
    const theirs = within(await row("theirs"));
    expect(theirs.getByText("Grace")).toBeTruthy();
    expect(theirs.queryByRole("button", { name: "Copy theirs" })).toBeNull();
    expect(theirs.getByRole("button", { name: "Delete theirs" })).toBeTruthy();
    expect(within(await row("mine")).getByRole("button", { name: "Copy mine" })).toBeTruthy();
    // Someone else's agent key, by its agent's name now: nothing to do with it.
    expect(within(await row("helper-renamed")).queryByRole("button")).toBeNull();
  });

  it("shows a member only their own keys, with no owner column", async () => {
    signedInAs("member");
    const calls = answer({ "GET /api-keys": [200, [MINE]] });
    render(<ApiKeysPage />);

    expect(await screen.findByText("Your keys in Acme.")).toBeTruthy();
    expect(calls.map((call) => call.path)).toEqual(["/api-keys"]);
    const mine = within(await row("mine"));
    expect(mine.getByRole("button", { name: "Copy mine" })).toBeTruthy();
    expect(mine.getByRole("button", { name: "Delete mine" })).toBeTruthy();
    expect(screen.queryByText("Owner")).toBeNull();
    expect(screen.getByText("No agent has a key yet. An agent gets its own key when it's added.")).toBeTruthy();
    expect(screen.getByText("Keys for adding agents")).toBeTruthy();
  });

  it("names an agent key whose agent is gone", async () => {
    signedInAs("member");
    answer({
      "GET /api-keys": [200, [apiKey("left", { type: "agent", label: "old-helper", owner_id: "u1" })]],
    });
    render(<ApiKeysPage />);

    expect(await screen.findByText("old-helper (agent deleted)")).toBeTruthy();
  });

  it("deletes someone else's key after asking, saying whose it is", async () => {
    signedInAs("admin");
    const calls = answer({
      "GET /api-keys/workspace": [[200, [MINE, THEIRS]], [200, [MINE]]],
      "DELETE /api-keys/theirs": [200, { ok: true }],
    });
    render(<ApiKeysPage />);

    fireEvent.click(within(await row("theirs")).getByRole("button", { name: "Delete theirs" }));
    const asking = within(await row("theirs"));
    expect(asking.getByText("Delete Grace's key?")).toBeTruthy();
    fireEvent.click(asking.getByRole("button", { name: "Delete" }));

    await waitFor(() => expect(screen.queryByText("theirs", { selector: "td" })).toBeNull());
    expect(calls.some((call) => call.method === "DELETE" && call.path === "/api-keys/theirs")).toBe(true);
  });

  it("says why a delete was refused, and reads the keys again", async () => {
    signedInAs("member");
    const calls = answer({
      "GET /api-keys": [200, [MINE]],
      "DELETE /api-keys/mine": [404, { detail: "That key is already gone." }],
    });
    render(<ApiKeysPage />);

    fireEvent.click(within(await row("mine")).getByRole("button", { name: "Delete mine" }));
    fireEvent.click(within(await row("mine")).getByRole("button", { name: "Delete" }));

    expect(await screen.findByText(/Could not delete the key\..*already gone/)).toBeTruthy();
    expect(calls.filter((call) => call.path === "/api-keys").length).toBeGreaterThan(1);
  });

  it("copies a key, and says so when the browser refuses", async () => {
    signedInAs("member");
    answer({
      "GET /api-keys": [200, [MINE]],
      "GET /api-keys/mine/reveal": [200, { key: "the-secret" }],
    });
    const writeText = vi.fn().mockResolvedValueOnce(undefined).mockRejectedValueOnce(new Error("denied"));
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    render(<ApiKeysPage />);

    fireEvent.click(within(await row("mine")).getByRole("button", { name: "Copy mine" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith("the-secret"));

    fireEvent.click(within(await row("mine")).getByRole("button", { name: "Copy mine" }));
    expect(await screen.findByText(/Could not copy the key\..*denied/)).toBeTruthy();
  });

  it("makes a key that lasts the time picked, and shows it once to copy", async () => {
    signedInAs("member");
    const calls = answer({
      "GET /api-keys": [[200, []], [200, [apiKey("made", { label: "Build box" })]]],
      "POST /api-keys": [
        200,
        { id: "made", label: "Build box", key: "sk_the_whole_key", created_at: "2026-11-30T00:00:00Z", expires_at: "2027-11-30T00:00:00Z" },
      ],
    });
    render(<ApiKeysPage />);

    type(await screen.findByLabelText("New key's label"), "Build box");
    fireEvent.click(screen.getByRole("button", { name: "Never" }));
    expect(screen.getByText(/A key that never expires keeps working/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "1 year" }));
    fireEvent.click(screen.getByRole("button", { name: /Create API key/ }));

    expect(await screen.findByText("sk_the_whole_key")).toBeTruthy();
    expect(screen.getByText(/Expires 2027-11-30\./)).toBeTruthy();
    expect(calls.find((call) => call.method === "POST")?.body).toEqual({ label: "Build box", expires_in_days: 365 });
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    expect(screen.queryByText("sk_the_whole_key")).toBeNull();
  });

  it("lists retired keys apart, never to copy, and deletable once no agent holds one", async () => {
    signedInAs("admin");
    const GONE = apiKey("gone", {
      type: "retired",
      label: "server-connector:gone (retired)",
      owner_id: "u2",
      owner_name: "Grace",
      can_reveal: false,
    });
    const HELD = apiKey("held", {
      type: "retired",
      label: "stranded (retired)",
      owner_id: "u2",
      owner_name: "Grace",
      agent_id: "a3",
      agent_name: "stranded",
      can_reveal: false,
      can_delete: false,
    });
    answer({ "GET /api-keys/workspace": [200, [MINE, GONE, HELD]] });
    render(<ApiKeysPage />);

    expect(await screen.findByText("Retired keys")).toBeTruthy();
    const gone = within(await row("server-connector:gone (retired)"));
    expect(gone.getByText("No agent")).toBeTruthy();
    expect(gone.queryByRole("button", { name: /^Copy/ })).toBeNull();
    expect(gone.getByRole("button", { name: "Delete server-connector:gone (retired)" })).toBeTruthy();
    const held = within(await row("stranded (retired)"));
    expect(held.getByText("stranded: delete the agent first")).toBeTruthy();
    expect(held.queryByRole("button")).toBeNull();
  });

  it("shows no retired section when nothing is retired", async () => {
    signedInAs("member");
    answer({ "GET /api-keys": [200, [MINE]] });
    render(<ApiKeysPage />);

    await row("mine");
    expect(screen.queryByText("Retired keys")).toBeNull();
  });

  it("says when the keys can't be read, with a way to try again", async () => {
    signedInAs("member");
    const calls = answer({ "GET /api-keys": [[500, { detail: "Database unavailable" }], [200, [MINE]]] });
    render(<ApiKeysPage />);

    expect(await screen.findByText(/Couldn't load the API keys: .*Database unavailable/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await row("mine");
    expect(calls.filter((call) => call.path === "/api-keys")).toHaveLength(2);
  });
});
