import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useLayoutEffect } from "react";
import { MemoryRouter, RouterProvider, createMemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { SkillDetail, SkillSummary } from "@switch-console/switch-client/contracts/skills";
import { type Answer, answerFetch as answer } from "../../test/answerFetch";
import AgentSkillsSection from "../agents/AgentSkillsSection";
import AttachSkillDialog from "./AttachSkillDialog";
import SkillDetailPage from "./SkillDetailPage";
import SkillsTab from "./SkillsTab";
import { useRemoveFromWorkspace } from "./skillSharingParts";

const auth = vi.hoisted(() => ({ admin: false }));
vi.mock("../../data/AuthContext", () => ({
  useAuth: () => ({ capabilities: { administersWorkspace: auth.admin, features: { skills: true } } }),
}));

const CONTENT = "---\nname: release-notes\ndescription: Write the release notes.\n---\n\nSteps.\n";

function skill(over: Partial<SkillDetail> = {}): SkillDetail {
  return {
    id: "s1",
    slug: "release-notes",
    title: "Release notes",
    description: "Write the release notes.",
    owner_id: "u1",
    owner_name: "Grace Hopper",
    owner_in_workspace: true,
    read_visibility: "private",
    can_edit: true,
    has_scripts: false,
    attached_agents_count: 0,
    others_agents_count: 0,
    others_people_count: 0,
    kept: null,
    file_count: 1,
    created_at: "2026-12-09T10:00:00+00:00",
    updated_at: "2026-12-09T11:00:00+00:00",
    content: CONTENT,
    files: {},
    attached_agents: [],
    ...over,
  };
}

/** Someone else's skill, as the viewer sees it. */
const theirs = (over: Partial<SkillDetail> = {}) =>
  skill({
    owner_id: "u2",
    owner_name: "Ada Lovelace",
    read_visibility: "public",
    can_edit: false,
    others_agents_count: null,
    others_people_count: null,
    ...over,
  });

function openSkill(id = "s1") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createMemoryRouter(
    [
      { path: "/resources/skills/:id", element: <SkillDetailPage /> },
      { path: "/resources", element: <p>The skills list</p> },
    ],
    { initialEntries: [`/resources/skills/${id}`] },
  );
  render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}

const shortName = () => screen.getByRole<HTMLInputElement>("textbox", { name: /^Short name/ });
const save = () => screen.getByRole<HTMLButtonElement>("button", { name: "Save changes" });
const openMoreMenu = async () => {
  fireEvent.click(await screen.findByRole("button", { name: "More actions" }));
};

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  auth.admin = false;
});

describe("a skill's page, for its owner", () => {
  it("asks before sharing, then holds the short name where it is", async () => {
    const calls = answer({
      "GET /skills/s1": [200, skill()],
      "POST /skills/s1/share": [200, skill({ read_visibility: "public" })],
    });
    openSkill();

    fireEvent.click(await screen.findByRole("button", { name: "Shared" }));
    const dialog = await screen.findByRole("dialog", { name: 'Share "Release notes"?' });
    // Nothing is shared until the question is answered.
    expect(calls.some((call) => call.method === "POST")).toBe(false);
    expect(dialog.textContent).toContain("Every change you save reaches their agents.");
    fireEvent.click(within(dialog).getByRole("button", { name: "Share" }));

    await screen.findByText(/^Locked while the skill is shared/);
    // The page is hidden from assistive technology until the dialog has gone.
    await waitFor(() => expect(shortName().readOnly).toBe(true));
    // No scripts, so the callout doesn't speak of any.
    expect(screen.getByText("Changes you save reach their agents too").parentElement?.textContent).toMatch(
      /reach their agents too\.$/,
    );

    // The SKILL.md header can't rename it either: the field stays, and saving is refused.
    fireEvent.change(screen.getByRole("textbox", { name: /^SKILL\.md/ }), {
      target: { value: CONTENT.replace("name: release-notes", "name: notes") },
    });
    expect(shortName().value).toBe("release-notes");
    expect(screen.getAllByText(/The name in SKILL\.md must stay/).length).toBeGreaterThanOrEqual(1);
    expect(save().disabled).toBe(true);
  });

  it("says whose agents keep a copy before making a skill private", async () => {
    const shared = skill({ read_visibility: "public", others_agents_count: 5, others_people_count: 3 });
    const calls = answer({
      "GET /skills/s1": [200, shared],
      "POST /skills/s1/unshare": [200, skill()],
    });
    openSkill();

    fireEvent.click(await screen.findByRole("button", { name: "Private" }));
    const dialog = await screen.findByRole("dialog", { name: 'Make "Release notes" private?' });
    expect(dialog.textContent).toContain("It's on 5 agents of 3 other people. They keep the version they have now");
    fireEvent.click(within(dialog).getByRole("button", { name: "Make private" }));

    await waitFor(() => expect(shortName().readOnly).toBe(false));
    expect(calls.filter((call) => call.method === "POST").map((call) => call.path)).toEqual(["/skills/s1/unshare"]);
  });
});

describe("a skill's page, for everyone else", () => {
  it("shows a shared skill read-only, and opens the copy a duplicate makes", async () => {
    const warning = "This skill is skipped at delivery: no description.";
    answer({
      "GET /skills/s1": [200, theirs({ delivery_warning: warning })],
      "POST /skills/s1/duplicate": [200, skill({ id: "s2", slug: "release-notes-copy" })],
      "GET /skills/s2": [200, skill({ id: "s2", slug: "release-notes-copy" })],
    });
    openSkill();

    await screen.findByText(/^Only Ada Lovelace can change this skill\./);
    expect(screen.queryByRole("button", { name: "Save changes" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Delete" })).toBeNull();
    expect(shortName().readOnly).toBe(true);
    screen.getByRole("button", { name: /Attach to agents/ });
    // The server's sentence tells the owner how to fix it. A reader is told who can.
    screen.getByText("This skill can't reach agents right now. Its owner needs to fix it.");
    expect(screen.queryByText(warning)).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Duplicate to my Library" }));
    // The copy is the viewer's own: it opens editable, and says what it gave up.
    await screen.findByText(
      "Duplicated to your Library. \"Release notes\" is now yours and private. It won't get Ada Lovelace's updates. Tool permissions and hooks from its header aren't copied: edit it to add them.",
    );
    expect(shortName().value).toBe("release-notes-copy");
    expect(shortName().readOnly).toBe(false);
    expect(screen.queryByRole("button", { name: "Save changes" })).toBeNull();
  });

  it("opens a kept copy from the Library with Detach on each agent, and no Attach", async () => {
    const calls = answer({
      "GET /skills/s1": [
        200,
        theirs({
          read_visibility: "private",
          attached_agents: [{ id: "a1", name: "scout" }],
          kept: { owner_name: "Ada Lovelace", owner_in_workspace: true, kept_at: "2026-12-11T09:00:00Z", reason: "unshared" },
        }),
      ],
      "DELETE /agents/a1/skills/s1": [204, null],
    });
    const router = openSkill();

    await screen.findByText(/If Ada Lovelace shares it again, your agents go back to the live skill\./);
    expect(screen.queryByRole("button", { name: /Attach/ })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Remove from scout" }));
    const dialog = await screen.findByRole("dialog", { name: "Detach \u201cRelease notes\u201d?" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Detach" }));
    // Off its last agent the copy is gone: back to the list.
    await waitFor(() => expect(router.state.location.pathname).toBe("/resources"));
    expect(calls.some((call) => call.method === "DELETE" && call.path === "/agents/a1/skills/s1")).toBe(true);
  });

  it("keeps showing the skill it moved on to when the one before answers late", async () => {
    let answerFirst = (_: Response) => {};
    const first = new Promise<Response>((resolve) => (answerFirst = resolve));
    const body = (value: SkillDetail) => new Response(JSON.stringify(value), { status: 200 });
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) =>
        String(input).includes("/skills/s1") ? first : body(skill({ id: "s2", slug: "triage" })),
      ),
    );
    const router = openSkill();
    await router.navigate("/resources/skills/s2");
    await waitFor(() => expect(shortName().value).toBe("triage"));

    answerFirst(body(theirs()));
    await first;
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(shortName().value).toBe("triage");
    expect(shortName().readOnly).toBe(false);
  });

  it("says a skill isn't available once its owner stopped sharing it", async () => {
    answer({ "GET /skills/s1": [404, { detail: "Skill not found." }] });
    openSkill();

    await screen.findByText("This skill isn't available. Its owner may have stopped sharing it.");
    expect(screen.queryByText("Skill not found.")).toBeNull();
  });
});

describe("attaching a shared skill to several agents", () => {
  const renderAttach = (ui: React.ReactElement) => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    return render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
  };

  it("names the agents that got it when it stops being shared partway", async () => {
    const agent = (agent_id: string, name: string) => ({
      agent_id,
      name,
      display_name: null,
      controller_supports_skills: true,
      can_edit: true,
    });
    answer({
      "GET /agents/avatar-settings": [200, { third_party_avatars_enabled: false }],
      "GET /management/agents": [200, [agent("a1", "Scout"), agent("a2", "Triage")]],
      "GET /agents/a1/skills": [200, []],
      "GET /agents/a2/skills": [200, []],
      "POST /agents/a1/skills/s1": [200, theirs()],
      "POST /agents/a2/skills/s1": [404, { detail: "Skill not found." }],
    });
    const onDone = vi.fn();
    const onClose = vi.fn();
    renderAttach(<AttachSkillDialog skill={theirs()} onClose={onClose} onDone={onDone} />);

    const input = await screen.findByRole<HTMLInputElement>("combobox", { name: "Add agents" });
    await waitFor(() => expect(input.disabled).toBe(false));
    for (const name of ["Scout", "Triage"]) {
      fireEvent.change(input, { target: { value: name } });
      fireEvent.click(await screen.findByRole("option", { name: new RegExp(name) }));
    }
    fireEvent.click(screen.getByRole("button", { name: "Attach to 2 agents" }));

    await screen.findByText(
      "Attached to Scout before the skill stopped being shared. It keeps a copy, which won't get updates.",
    );
    // The page behind hears the skill is gone only once this has been read.
    expect(onDone).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    expect(onDone).toHaveBeenCalledWith("gone");
    expect(onClose).not.toHaveBeenCalled();
  });
});

describe("an agent's Skills section", () => {
  it("asks before detaching a kept copy, and won't offer a skill of the same short name", async () => {
    const keptCopy: SkillSummary = theirs({
      id: "k1",
      read_visibility: "private",
      attached_agents_count: 1,
      kept: { owner_name: "Ada Lovelace", owner_in_workspace: true, kept_at: "2026-12-11T09:00:00Z", reason: "unshared" },
    });
    const calls = answer({
      "GET /agents/a1/skills": [200, [keptCopy]],
      // Ada shared it again since: the same short name, a different skill.
      "GET /skills": [200, [theirs({ id: "s9" }), skill({ id: "s3", slug: "triage", title: "Triage" })]],
      "DELETE /agents/a1/skills/k1": [204, null],
    });
    render(
      <MemoryRouter>
        <AgentSkillsSection agentId="a1" agentName="Scout" />
      </MemoryRouter>,
    );

    await screen.findByText(/^Ada Lovelace stopped sharing it on 2026-12-11\./);
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Skill to attach" }));
    const clash = await screen.findByRole("option", { name: /^Release notes \(release-notes\) · Ada Lovelace/ });
    expect(clash.getAttribute("aria-disabled")).toBe("true");
    expect(clash.textContent).toContain("same name as an attached skill");
    expect(screen.getByRole("option", { name: "Triage (triage)" }).getAttribute("aria-disabled")).toBeNull();
    fireEvent.keyDown(screen.getByRole("listbox"), { key: "Escape" });

    fireEvent.click(screen.getByRole("button", { name: "Detach Release notes", hidden: true }));
    const dialog = await screen.findByRole("dialog", { name: "Detach \u201cRelease notes\u201d?" });
    expect(dialog.textContent).toContain("you won't be able to attach it again");
    expect(calls.some((call) => call.method === "DELETE")).toBe(false);
    fireEvent.click(within(dialog).getByRole("button", { name: "Detach" }));
    await waitFor(() => expect(calls.some((call) => call.method === "DELETE" && call.path === "/agents/a1/skills/k1")).toBe(true));
  });

  it("doesn't tell an agent holding a kept copy that there are no skills", async () => {
    answer({
      "GET /agents/a1/skills": [
        200,
        [
          theirs({
            id: "k1",
            read_visibility: "private",
            kept: { owner_name: "Ada Lovelace", owner_in_workspace: true, kept_at: "2026-12-11T09:00:00Z", reason: "unshared" },
          }),
        ],
      ],
      "GET /skills": [200, []],
    });
    render(
      <MemoryRouter>
        <AgentSkillsSection agentId="a1" agentName="Scout" />
      </MemoryRouter>,
    );
    expect(await screen.findByText(/No other skills to attach right now\./)).toBeTruthy();
    expect(screen.queryByText(/No skills to attach yet/)).toBeNull();
  });

  it("says under each skill that didn't reach the agent's device why, and what to do", async () => {
    answer({
      "GET /agents/a1/skills": [
        200,
        [
          skill({ id: "s1", status: "sent" }),
          skill({ id: "s2", slug: "triage", title: "Triage", status: "device_needs_update", device_code: "launcher_outdated" }),
          skill({ id: "s3", slug: "big", title: "Big", status: "device_problem", device_code: "fetch_failed" }),
          // A status a newer server sends that this page doesn't know: nothing said.
          skill({ id: "s4", slug: "later", title: "Later", status: "index_only" }),
        ],
      ],
      "GET /skills": [200, []],
    });
    render(
      <MemoryRouter>
        <AgentSkillsSection agentId="a1" agentName="Scout" />
      </MemoryRouter>,
    );
    await screen.findByText("Not loaded: this device needs an update to load this skill.");
    screen.getByText("Not loaded yet: this device couldn't download this skill. Switch will try again.");
    expect(document.querySelectorAll("[data-skill-delivery]")).toHaveLength(2);
  });

  it("says what the device said of the agent's skills, with none attached", async () => {
    answer({ "GET /agents/a1/skills": [200, []], "GET /skills": [200, []] });
    render(
      <MemoryRouter>
        <AgentSkillsSection
          agentId="a1"
          agentName="Scout"
          managedAgent={{ controller_id: "c1", controller_supports_skills: true, skills_note: "config_too_large" }}
        />
      </MemoryRouter>,
    );
    await screen.findByText(/^This agent's settings are too large for this device/);
    screen.getByText("No skills attached.");
  });

  it("says nothing about the agent's skills until they have loaded", async () => {
    answer({
      "GET /agents/a1/skills": [[500, { detail: "Server error" }], [200, []]],
      "GET /skills": [200, []],
      "GET /skills/sharing-setting": [200, { members_can_share_skills: true }],
      "GET /skills/removal-notices": [200, []],
    });
    render(
      <MemoryRouter>
        <AgentSkillsSection agentId="a1" agentName="Scout" />
      </MemoryRouter>,
    );

    const retry = await screen.findByRole("button", { name: "Retry" });
    // "None attached" would be a guess.
    expect(screen.queryByText(/^No skills/)).toBeNull();
    fireEvent.click(retry);
    await screen.findByText(/^No skills to attach yet\./);
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("says a skill stopped being shared while it sat in the picker, and stops offering it", async () => {
    answer({
      "GET /agents/a1/skills": [200, []],
      // Offered when the picker loaded; private again by the time it is attached.
      "GET /skills": [[200, [theirs()]], [200, []]],
      "POST /agents/a1/skills/s1": [404, { detail: "Skill not found" }],
    });
    render(
      <MemoryRouter>
        <AgentSkillsSection agentId="a1" agentName="Scout" />
      </MemoryRouter>,
    );

    fireEvent.mouseDown(await screen.findByRole("combobox", { name: "Skill to attach" }));
    fireEvent.click(await screen.findByRole("option", { name: /^Release notes/ }));
    fireEvent.click(screen.getByRole("button", { name: "Attach skill" }));

    await screen.findByText("This skill isn't available. Its owner may have stopped sharing it.");
    expect(screen.queryByText("Skill not found")).toBeNull();
    await screen.findByText(/^No skills to attach yet\./);
  });
});

describe("with the workspace's skill sharing off", () => {
  const off: Record<string, Answer> = {
    "GET /skills/sharing-setting": [200, { members_can_share_skills: false }],
  };

  it("greys out sharing a private skill, and says why", async () => {
    answer({ ...off, "GET /skills/s1": [200, skill()] });
    openSkill();
    await screen.findByText("Your workspace admin has turned off skill sharing.");
    expect(screen.getByRole<HTMLButtonElement>("button", { name: "Shared" }).disabled).toBe(true);
  });

  it("tells the owner of a shared skill that nobody else has it right now", async () => {
    answer({ ...off, "GET /skills/s1": [200, skill({ read_visibility: "public" })] });
    openSkill();
    await screen.findByText(
      "Skill sharing is off for this workspace, so nobody else can see or use this skill right now.",
    );
    // Making it private is still theirs to do.
    expect(screen.getByRole<HTMLButtonElement>("button", { name: "Private" }).disabled).toBe(false);
  });

  it("shows an admin a hidden skill to remove, and nothing to attach or copy", async () => {
    auth.admin = true;
    answer({ ...off, "GET /skills/s1": [200, theirs({ hidden_by_sharing_off: true })] });
    openSkill();
    await screen.findByText("Hidden while skill sharing is off. Only workspace admins can see this page.");
    await openMoreMenu();
    expect(await screen.findByRole("menuitem", { name: "Delete for everyone…" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Attach/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /Duplicate to my Library/ })).toBeNull();
  });
});

describe("Delete for everyone", () => {
  it("is offered to an admin on a shared skill, asks with the counts, and removes it", async () => {
    auth.admin = true;
    const calls = answer({
      "GET /skills/s1": [200, theirs()],
      "GET /skills/s1/removal-preview": [200, { title: "Release notes", agents_count: 1, people_count: 1 }],
      "POST /skills/s1/remove-from-workspace": [200, { agents_count: 1, people_count: 1, source_deleted: true }],
    });
    const router = openSkill();
    await openMoreMenu();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Delete for everyone…" }));
    const dialog = await screen.findByRole("dialog", { name: 'Delete "Release notes" for everyone?' });
    expect(dialog.textContent).toContain(
      "It will be deleted for its owner and taken off 1 agent belonging to 1 person, including any frozen copies. This can't be undone.",
    );
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete for everyone" }));
    await waitFor(() => expect(router.state.location.pathname).toBe("/resources"));
    expect(calls.some((call) => call.method === "POST" && call.path === "/skills/s1/remove-from-workspace")).toBe(
      true,
    );
  });

  it("is offered to an admin on their own shared skill only once other people have it", async () => {
    auth.admin = true;
    answer({ "GET /skills/s1": [200, skill({ read_visibility: "public" })] });
    openSkill();
    await openMoreMenu();
    await screen.findByRole("menuitem", { name: "Delete skill" });
    expect(screen.queryByRole("menuitem", { name: "Delete for everyone…" })).toBeNull();
    cleanup();

    answer({
      "GET /skills/s1": [200, skill({ read_visibility: "public", others_agents_count: 2, others_people_count: 1 })],
    });
    openSkill();
    await openMoreMenu();
    expect(await screen.findByRole("menuitem", { name: "Delete for everyone…" })).toBeTruthy();
  });

  it("is not offered to a member", async () => {
    answer({ "GET /skills/s1": [200, theirs()] });
    openSkill();
    await screen.findByRole("button", { name: /Attach to agents/ });
    expect(screen.queryByRole("button", { name: "More actions" })).toBeNull();
  });

  it("leaves a page that says an admin removed the skill", async () => {
    answer({
      "GET /skills/s1": [404, { detail: "Skill not found" }],
      "GET /skills/removal-notices": [
        200,
        [
          {
            id: "n1",
            skill_id: "s1",
            skill_title: "Release notes",
            skill_slug: "release-notes",
            was_owner: false,
            agents: [],
            removed_at: "2026-12-14T10:00:00+00:00",
          },
        ],
      ],
    });
    openSkill();
    await screen.findByText("Removed by a workspace admin");
    expect(screen.getByText(/^This skill was removed from the workspace on /)).toBeTruthy();
  });
});

describe("when the sharing state can't be read", () => {
  it("says so, rather than taking it for sharing on and no notices", async () => {
    answer({
      "GET /agents/a1/skills": [200, []],
      "GET /skills": [200, []],
      "GET /skills/sharing-setting": [500, { detail: "Server error" }],
      "GET /skills/removal-notices": [500, { detail: "Server error" }],
    });
    render(
      <MemoryRouter>
        <AgentSkillsSection agentId="a1" agentName="Scout" />
      </MemoryRouter>,
    );
    await screen.findByText(/^Couldn't check whether skill sharing is on/);
    expect(screen.getByText(/^Couldn't load the notices of removed skills/)).toBeTruthy();
  });
});

describe("attaching from the skill page", () => {
  it("offers Attach to agents on your own skill and attaches an old-controller agent with a warning", async () => {
    const calls = answer({
      "GET /skills/s1": [200, skill()],
      "GET /management/agents": [
        200,
        [
          {
            agent_id: "a-old",
            name: "ops-helper",
            display_name: "Ops helper",
            can_edit: true,
            controller_supports_skills: false,
            controller_kind: "console",
            controller_name: "Studio Mac",
          },
        ],
      ],
      "GET /agents/avatar-settings": [200, { third_party_avatars_enabled: false }],
      "GET /agents/a-old/skills": [200, []],
      "POST /agents/a-old/skills/s1": [201, skill()],
    });
    openSkill();
    const attachBtn = await screen.findByRole("button", { name: /Attach to agents/ });
    expect(screen.getByText("None of your agents have this skill yet.")).toBeTruthy();
    expect(
      screen.getByText(
        /This is the only text an agent reads to decide whether to use this skill, so say when it should be used\./,
      ),
    ).toBeTruthy();
    fireEvent.click(attachBtn);

    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByText("Agents you pick get this skill, and every change you save after that."),
    ).toBeTruthy();
    expect(within(dialog).queryByRole("status")).toBeNull();

    const input = within(dialog).getByRole<HTMLInputElement>("combobox", { name: "Add agents" });
    await waitFor(() => expect(input.disabled).toBe(false));
    const listbox = await within(dialog).findByRole("listbox", { name: "Your agents" });
    expect(dialog.contains(listbox)).toBe(true);
    fireEvent.click(await within(dialog).findByRole("option", { name: /Ops helper/ }));
    expect(within(dialog).getByRole("listbox", { name: "Your agents" })).toBeTruthy();
    expect(within(dialog).getByRole("status").textContent).toContain(
      "Ops helper won't use it until Switch Console on Studio Mac is updated. It'll still be attached now.",
    );
    fireEvent.click(within(dialog).getByRole("button", { name: "Attach to 1 agent" }));
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.path === "/agents/a-old/skills/s1")).toBe(true));
    await screen.findByText(
      "Attached to Ops helper. Ops helper gets it once Switch Console on Studio Mac is updated.",
    );

    cleanup();
    answer({
      "GET /skills/s1": [200, skill({ has_scripts: true })],
      "GET /management/agents": [200, []],
    });
    openSkill();
    fireEvent.click(await screen.findByRole("button", { name: /Attach to agents/ }));
    const scriptsDialog = await screen.findByRole("dialog");
    expect(scriptsDialog.textContent).toContain(
      "Includes scripts. Agents you pick get this skill, and every change you save after that.",
    );
  });

  it("does not clobber a concurrent save when refreshAgents resolves with stale skill fields", async () => {
    const initial = skill({ title: "Release notes", attached_agents: [] });
    const saved = skill({ title: "Release notes v2", attached_agents: [] });
    const staleRefresh = skill({
      title: "Release notes",
      attached_agents: [{ id: "a1", name: "helper", display_name: "Helper", controller_supports_skills: true }],
      attached_agents_count: 1,
    });
    let releaseStaleRefresh!: () => void;
    let getSkillCount = 0;
    answer({
      "GET /skills/s1": [
        [200, initial],
        [200, staleRefresh],
      ],
      "GET /management/agents": [
        200,
        [{ agent_id: "a1", name: "helper", display_name: "Helper", can_edit: true, controller_supports_skills: true }],
      ],
      "GET /agents/avatar-settings": [200, { third_party_avatars_enabled: false }],
      "GET /agents/a1/skills": [200, []],
      "POST /agents/a1/skills/s1": [201, staleRefresh],
      "PATCH /skills/s1": [200, saved],
    });
    const baseFetch = globalThis.fetch;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        if ((init?.method ?? "GET") === "GET" && String(input).endsWith("/skills/s1")) {
          getSkillCount += 1;
          if (getSkillCount === 2) {
            await new Promise<void>((resolve) => {
              releaseStaleRefresh = resolve;
            });
          }
        }
        return baseFetch(input, init);
      }),
    );
    openSkill();
    fireEvent.click(await screen.findByRole("button", { name: /Attach to agents/ }));
    const input = await screen.findByRole<HTMLInputElement>("combobox", { name: "Add agents" });
    await waitFor(() => expect(input.disabled).toBe(false));
    fireEvent.change(input, { target: { value: "Helper" } });
    fireEvent.click(await screen.findByRole("option", { name: /Helper/ }));
    fireEvent.click(screen.getByRole("button", { name: "Attach to 1 agent" }));
    await waitFor(() => expect(getSkillCount).toBe(2));

    // Save a title change while refreshAgents's GET is still in flight.
    fireEvent.change(screen.getByRole("textbox", { name: /^Title/ }), { target: { value: "Release notes v2" } });
    fireEvent.click(save());
    await screen.findByRole("heading", { name: "Release notes v2" });

    // Stale refreshAgents resolves with the pre-save title and the new attached agent.
    releaseStaleRefresh();
    await screen.findByText("Helper");
    expect(screen.getByRole("heading", { name: "Release notes v2" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Save changes" })).toBeNull();
  });

  it("drops out-of-order refreshAgents responses and picks up updated content when clean", async () => {
    const initial = skill({ title: "Release notes", attached_agents: [] });
    const firstRefresh = skill({
      title: "Release notes (older)",
      attached_agents: [{ id: "a1", name: "helper", display_name: "Helper", controller_supports_skills: true }],
      attached_agents_count: 1,
    });
    const secondRefresh = skill({
      title: "Release notes (latest)",
      attached_agents: [
        { id: "a1", name: "helper", display_name: "Helper", controller_supports_skills: true },
        { id: "a2", name: "scout", display_name: "Scout", controller_supports_skills: true },
      ],
      attached_agents_count: 2,
    });
    let releaseFirstRefresh!: () => void;
    let getSkillCount = 0;
    answer({
      "GET /skills/s1": [
        [200, initial],
        [200, firstRefresh],
        [200, secondRefresh],
      ],
      "GET /management/agents": [
        200,
        [
          { agent_id: "a1", name: "helper", display_name: "Helper", can_edit: true, controller_supports_skills: true },
          { agent_id: "a2", name: "scout", display_name: "Scout", can_edit: true, controller_supports_skills: true },
        ],
      ],
      "GET /agents/avatar-settings": [200, { third_party_avatars_enabled: false }],
      "GET /agents/a1/skills": [200, []],
      "GET /agents/a2/skills": [200, []],
      "POST /agents/a1/skills/s1": [201, firstRefresh],
      "POST /agents/a2/skills/s1": [201, secondRefresh],
    });
    const baseFetch = globalThis.fetch;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        if ((init?.method ?? "GET") === "GET" && String(input).endsWith("/skills/s1")) {
          getSkillCount += 1;
          if (getSkillCount === 2) {
            const resp = await baseFetch(input, init);
            await new Promise<void>((resolve) => {
              releaseFirstRefresh = resolve;
            });
            return resp;
          }
        }
        return baseFetch(input, init);
      }),
    );
    openSkill();
    fireEvent.click(await screen.findByRole("button", { name: /Attach to agents/ }));
    const input1 = await screen.findByRole<HTMLInputElement>("combobox", { name: "Add agents" });
    await waitFor(() => expect(input1.disabled).toBe(false));
    fireEvent.change(input1, { target: { value: "Helper" } });
    fireEvent.click(await screen.findByRole("option", { name: /Helper/ }));
    fireEvent.click(screen.getByRole("button", { name: "Attach to 1 agent" }));
    await waitFor(() => expect(getSkillCount).toBe(2));

    // Trigger a second refresh via a second attach while the first refresh is still in flight.
    fireEvent.click(screen.getByRole("button", { name: /Attach to agents/ }));
    const input2 = await screen.findByRole<HTMLInputElement>("combobox", { name: "Add agents" });
    await waitFor(() => expect(input2.disabled).toBe(false));
    fireEvent.change(input2, { target: { value: "Scout" } });
    fireEvent.click(await screen.findByRole("option", { name: /Scout/ }));
    fireEvent.click(screen.getByRole("button", { name: "Attach to 1 agent" }));
    await screen.findByRole("heading", { name: "Release notes (latest)" });
    expect(screen.getByText("Scout")).toBeTruthy();

    // Now the older refresh resolves late: it must be ignored.
    releaseFirstRefresh();
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.getByRole("heading", { name: "Release notes (latest)" })).toBeTruthy();
    expect(screen.getByText("Scout")).toBeTruthy();
  });
});

describe("when something the page does in place fails", () => {
  const notice = {
    id: "n1",
    skill_id: "s9",
    skill_title: "Postmortem",
    skill_slug: "postmortem",
    was_owner: false,
    agents: [],
    removed_at: "2026-12-14T10:00:00+00:00",
  };

  it("says a notice couldn't be dismissed, shows it again, and retries the dismiss", async () => {
    const calls = answer({
      "GET /skills": [200, []],
      "GET /skills/sharing-setting": [200, { members_can_share_skills: true }],
      "GET /skills/removal-notices": [200, [notice]],
      "DELETE /skills/removal-notices/n1": [
        [500, { detail: "Server error" }],
        [204, null],
      ],
    });
    render(
      <MemoryRouter>
        <SkillsTab refreshKey={0} />
      </MemoryRouter>,
    );
    fireEvent.click(await screen.findByRole("button", { name: "Dismiss" }));
    const line = await screen.findByText("Couldn't dismiss the notice: Server error");
    expect(await screen.findByRole("button", { name: "Dismiss" })).toBeTruthy();
    // Retry on that line tries the dismiss again, and the line goes once it works.
    const retry = within(line.closest('[role="alert"]') as HTMLElement).getByRole("button", { name: "Retry" });
    fireEvent.click(retry);
    await waitFor(() => expect(screen.queryByText("Couldn't dismiss the notice: Server error")).toBeNull());
    await waitFor(() => expect(calls.filter((call) => call.method === "DELETE")).toHaveLength(2));
  });

  it("says Delete for everyone's counts couldn't be read below the header, not in it", async () => {
    auth.admin = true;
    answer({
      "GET /skills/s1": [200, theirs()],
      "GET /skills/s1/removal-preview": [404, { detail: "Skill not found" }],
    });
    openSkill();
    const more = await screen.findByRole("button", { name: "More actions" });
    fireEvent.click(more);
    fireEvent.click(await screen.findByRole("menuitem", { name: "Delete for everyone…" }));
    const alert = await screen.findByText("Skill not found");
    expect(more.parentElement?.contains(alert)).toBe(false);
  });

  it("says the skill couldn't be read again after attaching it", async () => {
    answer({
      "GET /skills/s1": [
        [200, theirs()],
        [500, { detail: "Server error" }],
      ],
      "GET /management/agents": [
        200,
        [{ agent_id: "a1", name: "Scout", display_name: null, controller_supports_skills: true, can_edit: true }],
      ],
      "GET /agents/avatar-settings": [200, { third_party_avatars_enabled: false }],
      "GET /agents/a1/skills": [200, []],
      "POST /agents/a1/skills/s1": [200, theirs()],
    });
    openSkill();
    fireEvent.click(await screen.findByRole("button", { name: /Attach to agents/ }));
    const input = await screen.findByRole<HTMLInputElement>("combobox", { name: "Add agents" });
    await waitFor(() => expect(input.disabled).toBe(false));
    fireEvent.change(input, { target: { value: "Scout" } });
    fireEvent.click(await screen.findByRole("option", { name: /Scout/ }));
    fireEvent.click(screen.getByRole("button", { name: "Attach to 1 agent" }));
    await screen.findByText("Server error");
  });
});

describe("sticky save bar on own skill", () => {
  it("stays hidden when clean, discards edits, surfaces save failure, and shows saved state", async () => {
    answer({
      "GET /skills/s1": [200, skill()],
      "PATCH /skills/s1": [
        [500, { detail: "Save failed" }],
        [200, skill({ title: "Updated notes" })],
      ],
    });
    openSkill();
    const titleInput = await screen.findByRole<HTMLInputElement>("textbox", { name: /^Title/ });
    expect(screen.queryByRole("button", { name: "Save changes" })).toBeNull();

    // Editing reveals the bar; Discard asks first, Stay keeps edits, confirming restores and hides bar.
    fireEvent.change(titleInput, { target: { value: "Temporary title" } });
    expect(save()).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    const confirmDialog = await screen.findByRole("dialog", { name: "Discard unsaved changes?" });
    fireEvent.click(within(confirmDialog).getByRole("button", { name: "Stay" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(titleInput.value).toBe("Temporary title");
    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    const confirmDialog2 = await screen.findByRole("dialog", { name: "Discard unsaved changes?" });
    fireEvent.click(within(confirmDialog2).getByRole("button", { name: "Discard" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(titleInput.value).toBe("Release notes");
    expect(screen.queryByRole("button", { name: "Save changes" })).toBeNull();

    // A failed save shows the error inside the bar; editing back to the original hides the error bar.
    fireEvent.change(titleInput, { target: { value: "Updated notes" } });
    fireEvent.click(save());
    expect(await screen.findByText("Save failed")).toBeTruthy();
    fireEvent.change(titleInput, { target: { value: "Release notes" } });
    await waitFor(() => expect(screen.queryByRole("button", { name: "Save changes" })).toBeNull());
    expect(screen.queryByText("Save failed")).toBeNull();

    // Re-editing and saving succeeds and shows All changes saved.
    fireEvent.change(titleInput, { target: { value: "Updated notes" } });
    fireEvent.click(save());
    await waitFor(() =>
      expect(screen.getByRole("status").textContent).toContain("All changes saved"),
    );
    expect(screen.queryByRole("button", { name: "Save changes" })).toBeNull();
  });

  it("shows a device-details error in the agents panel when /management/agents fails", async () => {
    answer({
      "GET /skills/s1": [
        200,
        skill({ attached_agents: [{ id: "a1", name: "scout", display_name: "Scout" }], attached_agents_count: 1 }),
      ],
      "GET /management/agents": [500, { detail: "Backend down" }],
    });
    openSkill();
    await screen.findByText("Scout");
    expect(await screen.findByText("Could not load device details.")).toBeTruthy();
  });

  it("disables Title, Short name, and description while a save is in flight", async () => {
    let releaseSave!: () => void;
    const saveResponse = new Promise<Response>((resolve) => {
      releaseSave = () =>
        resolve(new Response(JSON.stringify(skill({ title: "Updated" })), { status: 200 }));
    });
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        if (init?.method === "PATCH") return saveResponse;
        if (String(input).includes("/skills/s1")) {
          return new Response(JSON.stringify(skill()), { status: 200 });
        }
        return new Response(JSON.stringify([]), { status: 200 });
      }),
    );
    openSkill();
    const titleInput = await screen.findByRole<HTMLInputElement>("textbox", { name: /^Title/ });
    const descInput = screen.getByRole<HTMLInputElement>("textbox", {
      name: /^Description/,
    });

    fireEvent.change(titleInput, { target: { value: "Updated" } });
    fireEvent.click(save());

    await waitFor(() => expect(titleInput.disabled).toBe(true));
    expect(shortName().disabled).toBe(true);
    expect(descInput.disabled).toBe(true);

    releaseSave();
    await waitFor(() => expect(titleInput.disabled).toBe(false));
    expect(shortName().disabled).toBe(false);
    expect(descInput.disabled).toBe(false);
  });

  it("drops a stale detach refresh when navigating from skill A to skill B before detach completes", async () => {
    let releaseDetach!: () => void;
    const detachDone = new Promise<Response>((resolve) => {
      releaseDetach = () => resolve(new Response(null, { status: 204 }));
    });
    let getS1Calls = 0;
    const skillA = skill({
      id: "s1",
      slug: "alpha-skill",
      title: "Alpha skill",
      attached_agents: [{ id: "a1", name: "scout", display_name: "Scout" }],
      attached_agents_count: 1,
    });
    const skillB = skill({
      id: "s2",
      slug: "beta-skill",
      title: "Beta skill",
      attached_agents: [],
      attached_agents_count: 0,
    });
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (init?.method === "DELETE" && url.includes("/agents/a1/skills/s1")) {
          return detachDone;
        }
        if (url.includes("/skills/s1")) {
          getS1Calls += 1;
          return new Response(JSON.stringify(skillA), { status: 200 });
        }
        if (url.includes("/skills/s2")) {
          return new Response(JSON.stringify(skillB), { status: 200 });
        }
        return new Response(JSON.stringify([]), { status: 200 });
      }),
    );

    const router = openSkill("s1");
    await screen.findByText("Scout");
    fireEvent.click(screen.getByRole("button", { name: "Remove from Scout" }));
    const confirmDlg = await screen.findByRole("dialog", { name: "Remove \u201cAlpha skill\u201d from Scout?" });
    fireEvent.click(within(confirmDlg).getByRole("button", { name: "Remove" }));

    // Navigate to skill B while skill A's detach is still in flight.
    await router.navigate("/resources/skills/s2");
    await waitFor(() => expect(shortName().value).toBe("beta-skill"));

    // Now skill A's detach resolves; it must NOT re-fetch s1 or overwrite skill B.
    await act(async () => {
      releaseDetach();
      await detachDone;
    });
    expect(getS1Calls).toBe(1);
    expect(shortName().value).toBe("beta-skill");
    expect(screen.getByRole("heading", { name: "Beta skill" })).toBeTruthy();
  });

  it("links each attached agent row to its agent page in both own-skill and read-only views", async () => {
    const owned = skill({
      attached_agents: [{ id: "a1", name: "scout", display_name: "Scout" }],
      attached_agents_count: 1,
    });
    answer({
      "GET /skills/s1": [200, owned],
      "GET /management/agents": [200, []],
    });
    openSkill("s1");
    const ownLink = await screen.findByRole("link", { name: "Scout" });
    expect(ownLink.getAttribute("href")).toBe("/chats/agents/a1");

    cleanup();
    const shared = theirs({
      attached_agents: [{ id: "a2", name: "helper", display_name: "Helper" }],
      attached_agents_count: 1,
    });
    answer({
      "GET /skills/s1": [200, shared],
      "GET /management/agents": [200, []],
    });
    openSkill("s1");
    const readOnlyLink = await screen.findByRole("link", { name: "Helper" });
    expect(readOnlyLink.getAttribute("href")).toBe("/chats/agents/a2");
  });

  it("discloses includes scripts in AttachSkillDialog for a shared skill with scripts", async () => {
    const shared = theirs({
      id: "s1",
      slug: "triage",
      title: "Triage",
      has_scripts: true,
      attached_agents: [],
    });
    answer({
      "GET /skills/s1": [200, shared],
      "GET /management/agents": [
        200,
        [{ agent_id: "a1", name: "scout", display_name: "Scout", can_edit: true, controller_supports_skills: true }],
      ],
      "GET /agents/a1/skills": [200, []],
    });
    openSkill("s1");
    fireEvent.click(await screen.findByRole("button", { name: /Attach to agents/ }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText(/includes scripts/)).toBeTruthy();
    expect(within(dialog).getByText(/Agents you pick get each update automatically\./)).toBeTruthy();
  });

  it("caps the SKILL.md editor to a fixed 14-row scrollable box in both own-skill and read-only views", async () => {
    const longContent = `${CONTENT}\n${Array.from({ length: 560 }, (_, i) => `Line ${i + 1}`).join("\n")}`;
    answer({
      "GET /skills/s1": [200, skill({ content: longContent, files: { "notes.md": "hello" }, file_count: 2 })],
      "GET /management/agents": [200, []],
    });
    openSkill("s1");
    const ownBox = (await screen.findByRole("textbox", { name: /^SKILL\.md/ })) as HTMLTextAreaElement;
    expect(ownBox.getAttribute("rows")).toBe("14");

    cleanup();
    answer({
      "GET /skills/s1": [200, theirs({ content: longContent, files: { "notes.md": "hello" }, file_count: 2 })],
      "GET /management/agents": [200, []],
    });
    openSkill("s1");
    const readOnlyBox = (await screen.findByRole("textbox", { name: /^SKILL\.md/ })) as HTMLTextAreaElement;
    expect(readOnlyBox.getAttribute("rows")).toBe("14");
  });

  it("shows the validation reason in the save bar when Save is disabled", async () => {
    answer({
      "GET /skills/s1": [200, skill()],
      "GET /management/agents": [200, []],
    });
    openSkill("s1");
    await waitFor(shortName);

    fireEvent.change(shortName(), { target: { value: "BAD NAME" } });
    const bar = screen.getByRole("status");
    expect(within(bar).getByText(/Use lowercase letters, digits, hyphens/i)).toBeTruthy();
    expect(save().disabled).toBe(true);
  });

  it("asks to confirm before removing an agent via ×, does nothing on Cancel, and detaches on Remove", async () => {
    const owned = skill({
      attached_agents: [{ id: "a1", name: "scout", display_name: "Scout" }],
      attached_agents_count: 1,
    });
    const calls = answer({
      "GET /skills/s1": [
        [200, owned],
        [200, skill({ attached_agents: [], attached_agents_count: 0 })],
      ],
      "GET /management/agents": [200, []],
      "DELETE /agents/a1/skills/s1": [204, null],
    });
    openSkill("s1");
    await screen.findByText("Scout");

    fireEvent.click(screen.getByRole("button", { name: "Remove from Scout" }));
    const dialog = await screen.findByRole("dialog", {
      name: "Remove \u201cRelease notes\u201d from Scout?",
    });
    expect(dialog.textContent).toContain("Scout stops getting this skill from its next message.");
    expect(calls.some((c) => c.method === "DELETE")).toBe(false);

    // Cancel leaves the agent attached.
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(calls.some((c) => c.method === "DELETE")).toBe(false);

    // Confirming detaches the agent.
    fireEvent.click(screen.getByRole("button", { name: "Remove from Scout" }));
    const dialog2 = await screen.findByRole("dialog", {
      name: "Remove \u201cRelease notes\u201d from Scout?",
    });
    fireEvent.click(within(dialog2).getByRole("button", { name: "Remove" }));
    await waitFor(() =>
      expect(calls.some((c) => c.method === "DELETE" && c.path === "/agents/a1/skills/s1")).toBe(
        true,
      ),
    );
  });

  it("guards Delete for everyone against stale previews, open dialogs, and wrong skill IDs across :id route changes", async () => {
    auth.admin = true;
    const skillA = skill({
      id: "s1",
      slug: "alpha-skill",
      title: "Alpha skill",
      read_visibility: "public",
      others_agents_count: 2,
    });
    const skillB = skill({
      id: "s2",
      slug: "beta-skill",
      title: "Beta skill",
      read_visibility: "public",
      others_agents_count: 2,
    });
    let releasePreview!: () => void;
    let deferPreview = true;
    const previewDone = new Promise<Response>((resolve) => {
      releasePreview = () =>
        resolve(
          new Response(
            JSON.stringify({ title: "Alpha skill", agents_count: 3, people_count: 2 }),
            { status: 200 },
          ),
        );
    });
    const deleteCalls: string[] = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method ?? "GET").toUpperCase();
        if (method === "GET" && url.includes("/skills/s1/removal-preview")) {
          if (deferPreview) return previewDone;
          return new Response(
            JSON.stringify({ title: "Alpha skill", agents_count: 3, people_count: 2 }),
            { status: 200 },
          );
        }
        if (method === "GET" && url.includes("/skills/s1")) {
          return new Response(JSON.stringify(skillA), { status: 200 });
        }
        if (method === "GET" && url.includes("/skills/s2")) {
          return new Response(JSON.stringify(skillB), { status: 200 });
        }
        if (method === "POST" && url.includes("/remove-from-workspace")) {
          deleteCalls.push(url);
          return new Response(
            JSON.stringify({ agents_count: 0, people_count: 0, source_deleted: true }),
            { status: 200 },
          );
        }
        if (method === "GET" && url.includes("/skills/limits")) {
          return new Response(JSON.stringify({}), { status: 200 });
        }
        if (method === "GET" && url.includes("/skills/sharing-setting")) {
          return new Response(JSON.stringify({ allow_sharing: true }), { status: 200 });
        }
        return new Response(JSON.stringify([]), { status: 200 });
      }),
    );

    // 1. Stale in-flight preview on editable own-skill page: navigating to B before preview returns
    //    must not open A's dialog on B or delete anything.
    const router = openSkill("s1");
    await screen.findByRole("heading", { name: "Alpha skill" });

    await openMoreMenu();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Delete for everyone…" }));

    await router.navigate("/resources/skills/s2");
    await screen.findByRole("heading", { name: "Beta skill" });

    await act(async () => {
      releasePreview();
      await previewDone;
    });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(deleteCalls).toEqual([]);

    // 2. Open dialog on A, then navigate to B: the dialog must close with no POST.
    cleanup();
    deferPreview = false;
    const router2 = openSkill("s1");
    await screen.findByRole("heading", { name: "Alpha skill" });

    await openMoreMenu();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Delete for everyone…" }));
    await screen.findByRole("dialog", { name: 'Delete "Alpha skill" for everyone?' });

    await router2.navigate("/resources/skills/s2");
    await screen.findByRole("heading", { name: "Beta skill" });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(deleteCalls).toEqual([]);

    // 3. Even on the pre-effect render where skillId has changed from s1 to s2 while question is
    //    still for s1, onConfirm must delete question.skillId (s1), never the new route's skillId (s2).
    cleanup();
    let capturedOnConfirm: (() => Promise<void>) | null = null;
    function Harness({ skillId }: { skillId: string }) {
      const { open, dialog } = useRemoveFromWorkspace({
        skillId,
        onRemoved: () => {},
        onError: () => {},
      });
      useLayoutEffect(() => {
        if (skillId === "s2" && dialog) {
          capturedOnConfirm = (dialog as { props: { onConfirm: () => Promise<void> } }).props.onConfirm;
        }
      });
      return (
        <div>
          <button type="button" onClick={open}>
            Open
          </button>
          {dialog}
        </div>
      );
    }
    const { rerender } = render(<Harness skillId="s1" />);
    fireEvent.click(screen.getByRole("button", { name: "Open" }));
    await screen.findByRole("dialog", { name: 'Delete "Alpha skill" for everyone?' });

    rerender(<Harness skillId="s2" />);
    expect(capturedOnConfirm).not.toBeNull();
    await act(async () => {
      await capturedOnConfirm!();
    });
    expect(deleteCalls).toHaveLength(1);
    expect(deleteCalls[0]).toContain("/skills/s1/remove-from-workspace");
  });

  it("marks the skill dirty when an unnamed companion file is added", async () => {
    answer({
      "GET /skills/s1": [200, skill()],
      "GET /management/agents": [200, []],
    });
    openSkill("s1");
    await waitFor(shortName);
    expect(screen.queryByRole("status")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: /New file/i }));
    const bar = await screen.findByRole("status");
    expect(within(bar).getByRole("button", { name: "Discard" })).toBeTruthy();
    expect(within(bar).getByText(/Fix the file errors above before saving/i)).toBeTruthy();
  });
});
