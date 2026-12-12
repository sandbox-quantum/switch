import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ConnectorApp, ConnectorApps } from "../../data/api";
import ConnectorAppsPage from "./ConnectorAppsPage";
import { PUBLIC_URL_BANNER } from "./connectorApps";
import { app } from "./testFixtures";

const NONE_GOOGLE = app({
  source: "none",
  client_id: null,
  saved_client_id: null,
  secrets: { client_secret: { set: false, last4: null } },
  connected_members: 0,
  workspaces: 0,
  updated_by_name: null,
  updated_at: null,
});

const GITHUB = app({
  slug: "github",
  name: "GitHub",
  kind: "github_app",
  configuration_variables: ["GITHUB_APP_CONFIG_PATH", "GITHUB_APP_PRIVATE_KEY_PATH"],
  fields: { slug: "example-app" },
  secrets: {
    client_secret: { set: true, last4: "cd34" },
    private_key: { set: true, fingerprint: "SHA256:example" },
  },
  redirect_uri: "https://switch.example.test/gateway/provider-connections/github/callback",
  install_url: "https://github.com/apps/example-app/installations/new",
});

const PEM = "-----BEGIN PRIVATE KEY-----\nexample-not-a-real-key-material\n-----END PRIVATE KEY-----\n";

type Call = { path: string; method: string; body: unknown };
type Answer = [number, unknown];

function serve(list: ConnectorApps, answers: Record<string, Answer | (() => Answer)> = {}) {
  const calls: Call[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input);
      const method = init?.method ?? "GET";
      calls.push({ path, method, body: init?.body ? JSON.parse(String(init.body)) : null });
      const key = `${method} ${path.split("?")[0]}`;
      const answer = answers[key] ?? (key === "GET /gateway/connector-apps" ? [200, list] : null);
      const [status, body] =
        answer === null ? [404, { detail: `unmocked ${key}` }] : typeof answer === "function" ? answer() : answer;
      return new Response(JSON.stringify(body), { status });
    }),
  );
  return calls;
}

function listOf(...apps: ConnectorApp[]): ConnectorApps {
  return {
    public_url: "https://switch.example.test",
    apps,
  };
}

/** The app's details, opening its side panel from its row first. */
function card(slug: string) {
  if (screen.queryByTestId(`connector-app-${slug}`) === null)
    fireEvent.click(screen.getByTestId(`app-row-${slug}`));
  return within(screen.getByTestId(`connector-app-${slug}`));
}

describe("ConnectorAppsPage", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("lists every app, what needs setting up first, and who sets themselves up", async () => {
    serve(listOf(GITHUB, NONE_GOOGLE));
    render(<ConnectorAppsPage />);
    expect(await screen.findByText("Not set up")).toBeTruthy();
    const notSetUp = screen.getByRole("region", { name: "Not set up" });
    expect(within(notSetUp).getByRole("button", { name: "Set up Google Workspace" })).toBeTruthy();
    const ready = screen.getByRole("region", { name: "Ready" });
    expect(within(ready).getAllByTestId(/app-row-/).map((row) => row.dataset.testid)).toEqual(["app-row-github"]);
    expect(card("github").getByText("Ready")).toBeTruthy();
    expect(card("github").getByText(/Ends in cd34 · Key SHA256:example/)).toBeTruthy();
    expect(card("github").getByText("Used by 12 people in 3 workspaces")).toBeTruthy();
    expect(screen.queryByText(PUBLIC_URL_BANNER)).toBeNull();
    expect(screen.getByText(/People are sent back to https:\/\/switch\.example\.test\./)).toBeTruthy();
  });

  it("names the other connectors an app serves when it is set up", async () => {
    window.history.pushState({}, "", "/settings/org/connector-apps?set_up=google-workspace");
    serve(listOf(GITHUB, { ...NONE_GOOGLE, serves: ["Google Calendar", "Google Docs"] }));
    render(<ConnectorAppsPage />);
    const serves = within(await screen.findByRole("dialog")).getByTestId("setup-serves");
    expect(within(serves).getAllByText(/^Google /).map((chip) => chip.textContent)).toEqual([
      "Google Calendar",
      "Google Docs",
    ]);
    window.history.pushState({}, "", "/");
  });

  it("names the other connectors that sign in through an app on its panel", async () => {
    window.history.pushState({}, "", "/settings/org/connector-apps?set_up=google-workspace");
    serve(listOf(app({ serves: ["Google Calendar", "Google Docs", "Google Drive"] }), GITHUB));
    render(<ConnectorAppsPage />);
    const panel = await screen.findByRole("region", { name: "Google Workspace app" });
    const serves = within(panel).getByTestId("app-serves");
    expect(within(serves).getAllByText(/^Google /).map((chip) => chip.textContent)).toEqual([
      "Google Calendar",
      "Google Docs",
      "Google Drive",
    ]);
    expect(serves.textContent).toContain("Saving, replacing or removing it changes all of them.");
    cleanup();

    window.history.pushState({}, "", "/settings/org/connector-apps?set_up=github");
    render(<ConnectorAppsPage />);
    const github = await screen.findByRole("region", { name: "GitHub app" });
    expect(within(github).queryByTestId("app-serves")).toBeNull();
    window.history.pushState({}, "", "/");
  });

  it("opens the setup of the app a link named, and the panel of one already set up", async () => {
    window.history.pushState({}, "", "/settings/org/connector-apps?set_up=google-workspace");
    serve(listOf(GITHUB, NONE_GOOGLE));
    render(<ConnectorAppsPage />);
    expect(await screen.findByRole("dialog")).toBeTruthy();
    cleanup();

    window.history.pushState({}, "", "/settings/org/connector-apps?set_up=github");
    render(<ConnectorAppsPage />);
    expect(await screen.findByRole("region", { name: "GitHub app" })).toBeTruthy();
    expect(screen.queryByRole("region", { name: "App setup" })).toBeNull();
    window.history.pushState({}, "", "/");
  });

  it("says a GitHub App short of write lets agents read only, and reads it again after a check", async () => {
    const readOnly = { ...GITHUB, read_only: true, lacks_write: ["Contents", "Pull requests"] };
    let listed = readOnly;
    const calls = serve(listOf(readOnly), {
      "GET /gateway/connector-apps": () => [200, listOf(listed)],
      "POST /gateway/connector-apps/github/check": () => {
        listed = GITHUB;
        return [
          200,
          {
            ok: true,
            checks: [
              {
                name: "permissions",
                ok: true,
                message: "The App has the repository permissions agents are granted.",
                field: null,
                note: null,
              },
            ],
          },
        ];
      },
    });
    render(<ConnectorAppsPage />);
    await screen.findByTestId("app-row-github");
    const line =
      "Agents can read only: the App lacks Contents and Pull requests write. Write grants are refused.";
    expect(card("github").getByText(line)).toBeTruthy();
    // A choice the operator made, not a fault: the card is still ready.
    expect(card("github").getByText("Ready")).toBeTruthy();

    fireEvent.click(card("github").getByRole("button", { name: "Check it works" }));
    await waitFor(() => expect(card("github").queryByText(line)).toBeNull());
    expect(calls.filter((c) => c.path === "/gateway/connector-apps").length).toBe(2);
  });

  it("holds GitHub's set-up when the public URL is neither https nor loopback, saying why", async () => {
    const blocked = "GitHub needs GATEWAY_PUBLIC_URL to be an https address, or a loopback http one (localhost, 127.0.0.1 or ::1), to send people back to Switch.";
    serve({
      ...listOf(
        {
          ...GITHUB,
          source: "none",
          client_id: null,
          saved_client_id: null,
          secrets: { client_secret: { set: false, last4: null }, private_key: { set: false, fingerprint: null } },
          redirect_uri: null,
          install_url: null,
          setup_blocked: blocked,
        },
        NONE_GOOGLE,
      ),
      public_url: "http://switch.example.test",
    });
    render(<ConnectorAppsPage />);
    expect(await screen.findByText(/People are sent back to http:\/\/switch\.example\.test\./)).toBeTruthy();
    expect(card("github").getByText(blocked)).toBeTruthy();
    expect(card("github").getByText("Needs attention")).toBeTruthy();
    const github = card("github").getByRole("button", { name: "Set up GitHub" });
    expect((github as HTMLButtonElement).disabled).toBe(true);
    const google = card("google-workspace").getByRole("button", { name: "Set up Google Workspace" });
    expect((google as HTMLButtonElement).disabled).toBe(false);
  });

  it("asks for GATEWAY_PUBLIC_URL first, and holds set-up until it is there", async () => {
    serve({ ...listOf(NONE_GOOGLE), public_url: null });
    render(<ConnectorAppsPage />);
    expect(await screen.findByText(PUBLIC_URL_BANNER)).toBeTruthy();
    const setUp = card("google-workspace").getByRole("button", { name: "Set up Google Workspace" });
    expect((setUp as HTMLButtonElement).disabled).toBe(true);
  });

  it("keeps a refused set-up open on the values, saying what the vendor said", async () => {
    const calls = serve(listOf(NONE_GOOGLE), {
      "PUT /gateway/connector-apps/google-workspace": [
        422,
        {
          detail: "Google Workspace doesn't recognise this client ID and secret together.",
          field: "client_secret",
          checks: [],
        },
      ],
    });
    render(<ConnectorAppsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Set up Google Workspace" }));
    expect(screen.getByText(/Select Internal\. Google verification/)).toBeTruthy();
    fireEvent.click(screen.getByLabelText("Anyone with a Google account"));
    expect(screen.getByText(/Select External, and add/)).toBeTruthy();
    expect(screen.queryByText(/Select Internal\. Google verification/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Next" }));

    const secret = screen.getByLabelText("Client secret") as HTMLInputElement;
    expect(secret.type).toBe("password");
    expect(secret.value).toBe("");
    fireEvent.change(screen.getByLabelText("Client ID"), { target: { value: "example-client-id" } });
    fireEvent.change(secret, { target: { value: "example-wrong-secret" } });
    fireEvent.click(screen.getByRole("button", { name: "Check and save" }));

    expect(await screen.findByText(/doesn't recognise this client ID and secret/)).toBeTruthy();
    expect(screen.getByText("Step 2 of 3 · Paste its values")).toBeTruthy();
    expect(secret.getAttribute("aria-invalid")).toBe("true");
    expect(calls.find((c) => c.method === "PUT")?.body).toEqual({
      client_id: "example-client-id",
      client_secret: "example-wrong-secret",
      replace: false,
    });
  });

  it("saves Airtable only once the operator confirms it is published, which no check can see", async () => {
    const airtable = {
      ...NONE_GOOGLE,
      slug: "airtable",
      name: "Airtable",
      redirect_uri: "https://switch.example.test/gateway/service-connections/airtable/flows/callback",
      redirect_uris: ["https://switch.example.test/gateway/service-connections/airtable/flows/callback"],
      needs_public_url: true,
      scopes: ["data.records:read"],
    };
    const calls = serve(listOf(airtable), {
      "PUT /gateway/connector-apps/airtable": [
        200,
        {
          ...airtable,
          source: "saved",
          checks: [
            {
              name: "client",
              ok: true,
              message: "Airtable accepts this client ID and secret.",
              field: null,
              note: "Have someone else connect once to confirm.",
            },
          ],
        },
      ],
    });
    render(<ConnectorAppsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Set up Airtable" }));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    fireEvent.change(screen.getByLabelText("Client ID"), { target: { value: "example-client-id" } });
    fireEvent.change(screen.getByLabelText("Client secret"), { target: { value: "example-secret" } });
    const save = screen.getByRole("button", { name: "Check and save" }) as HTMLButtonElement;
    expect(save.disabled).toBe(true);
    fireEvent.click(screen.getByLabelText(/filled in its support details/));
    expect(save.disabled).toBe(false);
    fireEvent.click(save);
    await waitFor(() => expect(calls.some((c) => c.method === "PUT")).toBe(true));
    // What the check said on saving stays on the card, its note included.
    expect(await card("airtable").findByText("Airtable accepts this client ID and secret.")).toBeTruthy();
    expect(card("airtable").getByText(/Have someone else connect once to confirm\./)).toBeTruthy();
  });

  it("asks for the account an app pins, held to its form, and saves it with the app", async () => {
    const pinned = {
      ...NONE_GOOGLE,
      slug: "example",
      name: "Example",
      redirect_uri: "https://switch.example.test/gateway/service-connections/example/flows/callback",
      redirect_uris: ["https://switch.example.test/gateway/service-connections/example/flows/callback"],
      choice_fields: [
        { name: "account", label: "Account", help: "As in your account's URL.", pattern: "[a-z0-9]+(-[a-z0-9]+)+" },
      ],
      choices: {},
    };
    const calls = serve(listOf(pinned), {
      "PUT /gateway/connector-apps/example": [200, { ...pinned, source: "saved", checks: [] }],
    });
    render(<ConnectorAppsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Set up Example" }));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    fireEvent.change(screen.getByLabelText("Client ID"), { target: { value: "example-client-id" } });
    fireEvent.change(screen.getByLabelText("Client secret"), { target: { value: "example-secret" } });
    const save = screen.getByRole("button", { name: "Check and save" }) as HTMLButtonElement;
    expect(save.disabled).toBe(true);
    const account = screen.getByLabelText("Account");
    fireEvent.change(account, { target: { value: "evil.example.test" } });
    expect(screen.getByText("Account is not in the form Example uses.")).toBeTruthy();
    expect(save.disabled).toBe(true);
    fireEvent.change(account, { target: { value: "acme-xy123" } });
    expect(save.disabled).toBe(false);
    fireEvent.click(save);
    await waitFor(() => expect(calls.some((c) => c.method === "PUT")).toBe(true));
    expect(calls.find((c) => c.method === "PUT")?.body).toEqual({
      client_id: "example-client-id",
      client_secret: "example-secret",
      replace: false,
      choices: { account: "acme-xy123" },
    });
  });

  it("shows what a passing check could not see as a note", async () => {
    serve(listOf(app()), {
      "POST /gateway/connector-apps/google-workspace/check": [
        200,
        {
          ok: true,
          checks: [
            {
              name: "client",
              ok: true,
              message: "Google knows the client.",
              field: null,
              note: "Have someone else connect once.",
            },
          ],
        },
      ],
    });
    render(<ConnectorAppsPage />);
    await screen.findByTestId("app-row-google-workspace");
    fireEvent.click(card("google-workspace").getByRole("button", { name: "Check it works" }));
    expect(await card("google-workspace").findByText("Google knows the client.")).toBeTruthy();
    expect(card("google-workspace").getByText("Note:").tagName).toBe("STRONG");
    expect(card("google-workspace").getByText(/Have someone else connect once\./)).toBeTruthy();
  });

  it("reads GitHub's private key from its file and never shows it", async () => {
    const calls = serve(
      listOf({ ...GITHUB, ...NONE_GOOGLE, slug: "github", name: "GitHub", kind: "github_app" }),
      { "PUT /gateway/connector-apps/github": [200, GITHUB] },
    );
    render(<ConnectorAppsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Set up GitHub" }));
    fireEvent.click(screen.getByRole("button", { name: "Set up by hand instead" }));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    fireEvent.change(screen.getByLabelText("Client ID"), { target: { value: "example-client-id" } });
    fireEvent.change(screen.getByLabelText("Client secret"), { target: { value: "example-secret" } });
    const file = new File([PEM], "example.pem", { type: "application/x-pem-file" });
    fireEvent.change(screen.getByLabelText("Private key"), { target: { files: [file] } });
    expect(await screen.findByText(/Private key: example.pem/)).toBeTruthy();
    expect(document.body.textContent).not.toContain("example-not-a-real-key-material");
    fireEvent.click(screen.getByRole("button", { name: "Check and save" }));
    await waitFor(() =>
      expect(calls.find((c) => c.method === "PUT")?.body).toEqual({
        client_id: "example-client-id",
        client_secret: "example-secret",
        private_key: PEM,
        replace: false,
      }),
    );
    expect(document.body.textContent).not.toContain("example-not-a-real-key-material");
  });

  it("creates GitHub's App on GitHub, filled in, and saves what comes back", async () => {
    const github: ConnectorApp = { ...GITHUB, ...NONE_GOOGLE, slug: "github", name: "GitHub", kind: "github_app" };
    const calls = serve(listOf(github), {
      "POST /gateway/connector-apps/github/manifest": [
        200,
        { action: "https://github.com/settings/apps/new", manifest: { name: "Switch (example)" } },
      ],
    });
    const submit = vi.spyOn(HTMLFormElement.prototype, "submit").mockImplementation(() => {});
    window.history.replaceState(null, "", "/settings/org/connector-apps?set_up=github");
    render(<ConnectorAppsPage />);
    expect(await screen.findByText("Contents, Pull requests: read and write")).toBeTruthy();
    expect(
      (screen.getByRole("checkbox", { name: "Only my account can install it" }) as HTMLInputElement).checked,
    ).toBe(false);
    expect(screen.getByText("Any account")).toBeTruthy();
    fireEvent.click(screen.getByLabelText("An organization"));
    fireEvent.change(screen.getByLabelText("Organization"), { target: { value: "example-org" } });
    expect(
      (screen.getByRole("checkbox", { name: "Only example-org can install it" }) as HTMLInputElement).checked,
    ).toBe(true);
    expect(screen.getByText("Only example-org")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Create on GitHub" }));
    await waitFor(() => expect(submit).toHaveBeenCalled());
    expect(calls.find((c) => c.method === "POST")?.body).toEqual({
      redirect_url: `${window.location.origin}/settings/org/connector-apps`,
      organization: "example-org",
      only_owner: true,
      name_tag: expect.stringMatching(/^[0-9a-f]{6}$/),
    });
    const form = submit.mock.contexts[0] as HTMLFormElement;
    const state = new URL(form.action).searchParams.get("state");
    expect(form.action.startsWith("https://github.com/settings/apps/new?state=")).toBe(true);
    expect(JSON.parse((form.elements.namedItem("manifest") as HTMLInputElement).value)).toEqual({
      name: "Switch (example)",
    });
    expect(JSON.parse(window.sessionStorage.getItem("switch.github-app-manifest")!).state).toBe(state);
    submit.mockRestore();
    window.sessionStorage.clear();
    window.history.replaceState(null, "", "/");
  });

  it("saves the App GitHub made when GitHub sends the person back with this browser's state", async () => {
    const github: ConnectorApp = { ...GITHUB, ...NONE_GOOGLE, slug: "github", name: "GitHub", kind: "github_app" };
    window.sessionStorage.setItem(
      "switch.github-app-manifest",
      JSON.stringify({ state: "example-state", scope: "server", service: "github", organization: "acme", startedAt: Date.now() }),
    );
    window.history.replaceState(null, "", "/settings/org/connector-apps?code=example-code&state=example-state");
    const calls = serve(listOf(github), {
      "POST /gateway/connector-apps/github/manifest/conversion": [
        200,
        {
          ...github,
          checks: [],
          created: {
            name: "Switch (example)",
            owner: "example-org",
            html_url: "https://github.com/apps/example",
          },
        },
      ],
    });
    render(<ConnectorAppsPage />);
    const panel = within(await screen.findByRole("region", { name: "GitHub app" }));
    expect(await panel.findByText("GitHub is set up")).toBeTruthy();
    expect(panel.getByRole("link", { name: /View on GitHub/ })).toBeTruthy();
    expect(panel.getByText(/Switch \(example\) was created on example-org and saved/)).toBeTruthy();
    expect(panel.getByText(/You asked for acme, but GitHub created the App on example-org/)).toBeTruthy();
    expect(calls.find((c) => c.method === "POST")?.body).toEqual({
      code: "example-code",
      replace: false,
    });
    expect(window.location.search).toBe("");
    expect(window.sessionStorage.getItem("switch.github-app-manifest")).toBeNull();
  });

  it("refuses a code that comes back with another state", async () => {
    window.sessionStorage.setItem(
      "switch.github-app-manifest",
      JSON.stringify({ state: "example-state", scope: "server", service: "github", organization: null, startedAt: Date.now() }),
    );
    window.history.replaceState(null, "", "/settings/org/connector-apps?code=example-code&state=other");
    const calls = serve(listOf(app(), { ...GITHUB, ...NONE_GOOGLE, slug: "github", name: "GitHub", kind: "github_app" }), {});
    render(<ConnectorAppsPage />);
    const setup = within(await screen.findByRole("region", { name: "App setup" }));
    expect(setup.getByText("GitHub isn't set up")).toBeTruthy();
    expect(setup.getByText(/different setup from the one started here/)).toBeTruthy();
    expect(calls.some((c) => c.method === "POST")).toBe(false);
  });

  it("says so when GitHub sends back a setup this tab didn't start in the last hour", async () => {
    window.sessionStorage.setItem(
      "switch.github-app-manifest",
      JSON.stringify({ state: "example-state", scope: "server", service: "github", organization: null, startedAt: 0 }),
    );
    window.history.replaceState(null, "", "/settings/org/connector-apps?code=example-code&state=example-state");
    const calls = serve(listOf(app(), { ...GITHUB, ...NONE_GOOGLE, slug: "github", name: "GitHub", kind: "github_app" }), {});
    render(<ConnectorAppsPage />);
    const setup = within(await screen.findByRole("region", { name: "App setup" }));
    expect(setup.getByText(/over an hour ago/)).toBeTruthy();
    expect(calls.some((c) => c.method === "POST")).toBe(false);
    expect(window.location.search).toBe("");
  });

  it("updates a secret without disconnecting anyone", async () => {
    const calls = serve(listOf(app()), {
      "PUT /gateway/connector-apps/google-workspace": [200, app()],
    });
    render(<ConnectorAppsPage />);
    await screen.findByTestId("app-row-google-workspace");
    fireEvent.click(card("google-workspace").getByRole("button", { name: "More for Google Workspace" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Update secret" }));
    expect(screen.getByText("Nobody is disconnected.")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Client secret"), { target: { value: "example-new-secret" } });
    fireEvent.click(screen.getByRole("button", { name: "Check and save" }));
    await waitFor(() =>
      expect(calls.find((c) => c.method === "PUT")?.body).toEqual({
        client_id: "example-client-id",
        client_secret: "example-new-secret",
        replace: false,
      }),
    );
  });

  it("warns before switching apps, shows who reconnects, then switches on purpose", async () => {
    const calls = serve(listOf(app()), {
      "GET /gateway/connector-apps/google-workspace/impact": [200, { connected_members: 12, workspaces: 3 }],
      "PUT /gateway/connector-apps/google-workspace": [200, app({ client_id: "another-client-id" })],
    });
    render(<ConnectorAppsPage />);
    await screen.findByTestId("app-row-google-workspace");
    fireEvent.click(card("google-workspace").getByRole("button", { name: "More for Google Workspace" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Use a different app" }));
    expect(screen.getByText(/Everyone connected through the current app \(12 people in 3 workspaces\)/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    fireEvent.change(screen.getByLabelText("Client ID"), { target: { value: "another-client-id" } });
    fireEvent.change(screen.getByLabelText("Client secret"), { target: { value: "example-secret" } });
    fireEvent.click(screen.getByRole("button", { name: "Check who reconnects" }));
    expect(await screen.findByText("12 people in 3 workspaces will need to reconnect.")).toBeTruthy();
    expect(calls.some((c) => c.method === "PUT")).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Switch app" }));
    await waitFor(() =>
      expect(calls.find((c) => c.method === "PUT")?.body).toEqual({
        client_id: "another-client-id",
        client_secret: "example-secret",
        replace: true,
      }),
    );
  });

  it("goes back a step, keeping what was entered, and never before the first", async () => {
    serve(listOf(NONE_GOOGLE));
    render(<ConnectorAppsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Set up Google Workspace" }));
    expect(screen.queryByRole("button", { name: "Back" })).toBeNull();
    expect(screen.getByRole("link", { name: "Open Clients" }).getAttribute("href")).toBe(
      "https://console.cloud.google.com/auth/clients",
    );
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    fireEvent.change(screen.getByLabelText("Client ID"), { target: { value: "example-client-id" } });
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(screen.getByText(/Step 1 of 3/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Back" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    expect((screen.getByLabelText("Client ID") as HTMLInputElement).value).toBe("example-client-id");
  });

  it("goes back from creating the app to the warning when switching", async () => {
    serve(listOf(app()));
    render(<ConnectorAppsPage />);
    await screen.findByTestId("app-row-google-workspace");
    fireEvent.click(card("google-workspace").getByRole("button", { name: "More for Google Workspace" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Use a different app" }));
    expect(screen.queryByRole("button", { name: "Back" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(screen.getByText(/Step 1 of 3/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(screen.getByText(/Everyone connected through the current app/)).toBeTruthy();
  });

  it("walks moving off configuration, ticking copying in once it is done", async () => {
    const configured = app({ source: "configuration", saved_client_id: null });
    let imported = false;
    const calls = serve(listOf(configured), {
      "GET /gateway/connector-apps": () => [
        200,
        listOf(imported ? app({ source: "configuration", saved_ignored: true }) : configured),
      ],
      "POST /gateway/connector-apps/google-workspace/import": () => {
        imported = true;
        return [200, app({ source: "configuration", saved_ignored: true })];
      },
    });
    render(<ConnectorAppsPage />);
    await screen.findByTestId("app-row-google-workspace");
    const chip = card("google-workspace").getByText("Set in configuration").closest(".MuiChip-root")!;
    expect(chip.className).toContain("MuiChip-colorSuccess");
    expect(chip.className).toContain("MuiChip-filled");
    expect(
      screen.getByText(
        "From GOOGLE_WORKSPACE_CLIENT_CONFIG_PATH. Change it there, or remove it to manage it here.",
      ),
    ).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Move into Switch" }));
    expect(screen.getAllByLabelText("To do")).toHaveLength(3);
    fireEvent.click(screen.getByRole("button", { name: "Copy into Switch" }));
    await waitFor(() => expect(screen.getAllByLabelText("Done")).toHaveLength(1));
    expect(screen.getAllByLabelText("To do")).toHaveLength(2);
    expect(calls.filter((c) => c.method === "POST")).toHaveLength(1);
    expect(
      await screen.findByText(/A copy is saved here, same client\. Remove the variable and restart Switch to use the copy\./),
    ).toBeTruthy();
    expect(screen.queryByText(/waiting for restart/)).toBeNull();
  });

  it("offers Zoom's local manifest download, JSON preview, and collapsible manual setup", async () => {
    const zoomCallback = "https://switch.example.test/gateway/service-connections/zoom/flows/callback";
    const zoom = {
      ...NONE_GOOGLE,
      slug: "zoom",
      name: "Zoom",
      redirect_uri: zoomCallback,
      redirect_uris: [zoomCallback],
      scopes: ["user:read:user", "meeting:read:search", "meeting:write:meeting"],
    };
    const createObjectURL = vi.fn(() => "blob:zoom-manifest");
    const revokeObjectURL = vi.fn();
    vi.stubGlobal("URL", Object.assign(URL, { createObjectURL, revokeObjectURL }));

    serve(listOf(zoom));
    render(<ConnectorAppsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Set up Zoom" }));

    const downloadBtn = screen.getByRole("button", { name: "Download switch-zoom-manifest.json" });
    expect(screen.getByText(/Generated locally in your browser/)).toBeTruthy();
    fireEvent.click(downloadBtn);
    expect(createObjectURL).toHaveBeenCalledTimes(1);
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:zoom-manifest");

    expect(screen.queryByRole("button", { name: "Copy full manifest JSON" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Preview / Copy JSON" }));
    expect(screen.getByRole("button", { name: "Copy full manifest JSON" })).toBeTruthy();
    expect(screen.getByText(/"display_information"/)).toBeTruthy();

    expect(screen.queryByText("user:read:user")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Prefer to configure manually instead\?/ }));
    expect(screen.getByText(zoomCallback)).toBeTruthy();
    expect(screen.getByText("user:read:user")).toBeTruthy();
    expect(screen.getByText("meeting:write:meeting")).toBeTruthy();

    fireEvent.change(screen.getByLabelText("Filter scopes"), { target: { value: "meeting:write" } });
    expect(screen.queryByText("user:read:user")).toBeNull();
    expect(screen.getByText("meeting:write:meeting")).toBeTruthy();
  });
});
