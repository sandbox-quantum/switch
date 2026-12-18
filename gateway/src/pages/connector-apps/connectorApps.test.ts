import { describe, expect, it } from "vitest";
import {
  actionLabel,
  attention,
  assessedData,
  audienceStep,
  readsAllOfDrive,
  cardOrder,
  cardState,
  changeBlocked,
  configuredSentence,
  githubAppName,
  githubAppNameTag,
  isGitHubLogin,
  organizationHint,
  ownerMismatch,
  ownAppsSentence,
  confirmBeforeCheck,
  manualSetupFallback,
  menuActions,
  menuLabel,
  missingPublicUrl,
  moveChecklist,
  peopleIn,
  primaryAction,
  notSetUpSentence,
  offersOneClick,
  readOnlySentence,
  removeImpact,
  salesforceSetupBase,
  setUpLine,
  secretSummary,
  sentBackTo,
  setupInstructions,
  stateLabel,
  switchWarning,
} from "./connectorApps";
import { app } from "./testFixtures";

const PUBLIC_URL = "https://switch.example.test";

const NONE = app({
  source: "none",
  client_id: null,
  saved_client_id: null,
  secrets: { client_secret: { set: false, last4: null } },
  connected_members: 0,
  workspaces: 0,
});
const CONFIGURED = app({ source: "configuration", saved_client_id: null });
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
});

describe("card state", () => {
  it("is one of four", () => {
    expect(cardState(app(), null)).toBe("ready");
    expect(cardState(NONE, null)).toBe("not_set_up");
    expect(cardState(CONFIGURED, null)).toBe("configured");
    expect(cardState(app(), "Google says no.")).toBe("attention");
    expect(["ready", "not_set_up", "configured", "attention"].map((s) => stateLabel(s as never))).toEqual([
      "Ready",
      "Not set up",
      "Set in configuration",
      "Needs attention",
    ]);
  });

  it("names one cause and one fix for each kind of attention", () => {
    expect(attention(app(), "Google doesn't recognise this client.")).toEqual({
      cause: "check_failed",
      sentence: "Google doesn't recognise this client.",
      action: "update_secret",
    });
    expect(attention(app({ source: "none", unreadable: true, load_error: "x" }), null)).toEqual({
      cause: "unreadable",
      sentence: "Switch can't read the saved secret any more.",
      action: "enter_again",
    });
    expect(attention(app({ source: "none", load_error: "Not RSA." }), null)?.cause).toBe(
      "load_error",
    );
    expect(
      attention(
        app({ source: "configuration", saved_ignored: true, saved_client_id: "other" }),
        null,
      ),
    ).toEqual({
      cause: "saved_ignored",
      sentence:
        "Saved here, but GOOGLE_WORKSPACE_CLIENT_CONFIG_PATH is still set, so Switch uses that. Remove it and restart Switch.",
      action: "manage_here",
    });
    expect(attention(app({ stale_connections: 5 }), null)).toEqual({
      cause: "stale",
      sentence: "5 people still need to reconnect.",
      action: null,
    });
    expect(attention(app({ stale_connections: 1 }), null)?.sentence).toBe(
      "1 person still needs to reconnect.",
    );
    expect(attention(app(), null)).toBeNull();
  });

  it("does not call a copied-in app waiting for its restart a problem", () => {
    const waiting = app({ source: "configuration", saved_ignored: true });
    expect(attention(waiting, null)).toBeNull();
    expect(cardState(waiting, null)).toBe("configured");
    expect(primaryAction(waiting, null)).toBeNull();
  });
});

describe("set-up blocked by the server", () => {
  const BLOCKED = "GitHub needs GATEWAY_PUBLIC_URL to be an https address, or a loopback http one (localhost, 127.0.0.1 or ::1), to send people back to Switch.";

  it("is the card's one sentence, with Set up as the fix", () => {
    const github = { ...GITHUB, source: "none" as const, client_id: null, redirect_uri: null, setup_blocked: BLOCKED };
    expect(attention(github, null)).toEqual({
      cause: "setup_blocked",
      sentence: BLOCKED,
      action: "set_up",
    });
    expect(primaryAction(github, null)).toBe("set_up");
  });

  it("leaves an app set on the server working", () => {
    const configured = { ...GITHUB, source: "configuration" as const, setup_blocked: BLOCKED };
    expect(attention(configured, null)).toBeNull();
    expect(cardState(configured, null)).toBe("configured");
  });

  it("names where people are sent back to", () => {
    expect(sentBackTo("https://switch.example.test")).toBe(
      "People are sent back to https://switch.example.test.",
    );
  });
});

describe("set on the server", () => {
  it("names the variable, and how to change it or move off it", () => {
    expect(configuredSentence(CONFIGURED)).toBe(
      "From GOOGLE_WORKSPACE_CLIENT_CONFIG_PATH. Change it there, or remove it to manage it here.",
    );
    expect(configuredSentence({ ...GITHUB, source: "configuration", saved_client_id: null })).toBe(
      "From GITHUB_APP_CONFIG_PATH and GITHUB_APP_PRIVATE_KEY_PATH. Change them there, or remove them to manage it here.",
    );
  });

  it("says a copy saved here under the same client is used once the variable goes", () => {
    const copied = app({ source: "configuration", saved_ignored: true });
    expect(configuredSentence(copied)).toBe(
      "From GOOGLE_WORKSPACE_CLIENT_CONFIG_PATH. Change it there, or remove it to manage it here. A copy is saved here, same client. Remove the variable and restart Switch to use the copy.",
    );
    expect(configuredSentence(copied)).not.toMatch(/waiting for restart/);
  });

  it("leaves a copy of another client to the attention sentence", () => {
    const other = app({ source: "configuration", saved_ignored: true, saved_client_id: "other" });
    expect(configuredSentence(other)).toBe(
      "From GOOGLE_WORKSPACE_CLIENT_CONFIG_PATH. Change it there, or remove it to manage it here.",
    );
    expect(attention(other, null)?.cause).toBe("saved_ignored");
  });
});

describe("order", () => {
  it("puts what needs attention first, then not set up, then working", () => {
    const stale = app({ slug: "a", name: "A", stale_connections: 2 });
    const failing = app({ slug: "b", name: "B" });
    const ordered = cardOrder([app({ slug: "z", name: "Z" }), NONE, CONFIGURED, stale, failing], {
      b: "No.",
    });
    expect(ordered.map((a) => a.name)).toEqual([
      "A",
      "B",
      "Google Workspace",
      "Google Workspace",
      "Z",
    ]);
    expect(ordered[2]!.source).toBe("none");
    expect(ordered[3]!.source).toBe("configuration");
  });
});

describe("actions", () => {
  it("offers one obvious button per state", () => {
    expect(primaryAction(NONE, null)).toBe("set_up");
    expect(actionLabel(NONE, "set_up")).toBe("Set up Google Workspace");
    expect(actionLabel(GITHUB, "set_up")).toBe("Set up GitHub");
    expect(primaryAction(CONFIGURED, null)).toBe("manage_here");
    expect(primaryAction(app(), null)).toBe("check");
    expect(primaryAction(app(), "No.")).toBe("update_secret");
    expect(primaryAction(app({ source: "none", unreadable: true }), null)).toBe("enter_again");
    expect(primaryAction(app({ stale_connections: 3 }), null)).toBe("check");
    expect(primaryAction(app({ source: "configuration", deprecated: true }), null)).toBeNull();
  });

  it("splits changes by what they do to the people connected", () => {
    expect(menuActions(app())).toEqual(["update_secret", "switch_app", "remove"]);
    expect(menuActions(NONE)).toEqual([]);
    expect(menuActions(CONFIGURED)).toEqual([]);
    expect(menuActions(app({ source: "none", unreadable: true }))).toEqual(["remove"]);
    expect(menuLabel(app(), "update_secret")).toBe("Update secret");
    expect(menuLabel(GITHUB, "update_secret")).toBe("Update secret or private key");
    expect(menuLabel(app(), "switch_app")).toBe("Use a different app");
  });
});

describe("wording", () => {
  it("counts people and workspaces", () => {
    expect(peopleIn({ connected_members: 12, workspaces: 3, agent_grants: 0 })).toBe("12 people in 3 workspaces");
    expect(peopleIn({ connected_members: 1, workspaces: 1, agent_grants: 0 })).toBe("1 person in 1 workspace");
  });

  it("warns before switching apps, GitHub's repositories included", () => {
    expect(switchWarning(app(), { connected_members: 12, workspaces: 3, agent_grants: 0 })).toEqual([
      "Everyone connected through the current app (12 people in 3 workspaces) will need to reconnect, and their agents lose Google Workspace until they do.",
      "If the old app's secret leaked, also delete it at Google: tokens already handed to agents stay valid until they expire.",
    ]);
    expect(switchWarning(GITHUB, { connected_members: 2, workspaces: 1, agent_grants: 0 })).toContain(
      "Their agents keep their grants, which move to the new App as each person reconnects, for the repositories it is installed on.",
    );
    expect(
      switchWarning(GITHUB, {
        connected_members: 2,
        workspaces: 1,
        agent_grants: 3,
        grant_accounts: [
          { account: "acme", repositories: 12, grants: 2 },
          { account: "ada", repositories: 1, grants: 1 },
        ],
      }),
    ).toContain(
      "Agents' grants name repositories on acme (12 repositories in 2 grants), ada (1 repository in 1 grant). Install the new App on each of these, with those repositories, before people reconnect, and no agent loses one.",
    );
  });

  it("counts what a removed app touches, and revokes nothing", () => {
    expect(removeImpact(app(), "server")).toEqual({
      lead: "Nobody can connect Google Workspace until an app is set up again.",
      lines: [
        "3 workspaces lose Google Workspace.",
        "12 connected accounts stop working. They can still be disconnected.",
        "5 agent grants stop working until their owners reconnect. The grants themselves are kept.",
      ],
      onGitHub: null,
    });
    expect(removeImpact(NONE, "server").lines).toEqual([
      "Nobody is connected through it, so nobody has to reconnect.",
    ]);
  });

  it("says a removed GitHub App stays on GitHub, and where to delete it", () => {
    const github = app({ ...GITHUB, fields: { slug: "switch-for-acme" }, agent_grants: 2 });
    const impact = removeImpact(github, "organization");
    expect(impact.onGitHub).toBe("https://github.com/apps/switch-for-acme");
    expect(impact.lines).toContain(
      "2 agent grants stop working until their owners reconnect. On reconnecting, a grant moves to the new App where that App reaches the same repositories. Any other is kept, with no access until the App reaches them or its owner grants it again.",
    );
  });

  it("says when an app was set up, and who changed it since", () => {
    const format = (iso: string) => iso.slice(0, 10);
    expect(setUpLine(app(), format)).toBe("Set up 2026-10-01 · changed by Ada, 2026-10-15");
    expect(setUpLine(app({ updated_at: "2026-10-01T18:00:00Z" }), format)).toBe(
      "Set up by Ada, 2026-10-01",
    );
    expect(setUpLine(app({ created_at: null }), format)).toBeNull();
  });

  it("shows how to recognise a secret, never the secret", () => {
    expect(secretSummary(app())).toBe("Ends in ab12");
    expect(secretSummary(GITHUB)).toBe("Ends in cd34 · Key SHA256:example");
    expect(secretSummary(NONE)).toBeNull();
  });

  it("changes the project and audience steps with who can connect", () => {
    const internal = setupInstructions(NONE, "internal", PUBLIC_URL);
    const external = setupInstructions(NONE, "external", PUBLIC_URL);
    expect(internal[0]!.text).toBe("Create or select a project under your organization.");
    expect(external[0]!.text).toBe("Create or select a project.");
    expect(internal[2]).toEqual(audienceStep("internal", assessedData(NONE)));
    expect(external[2]).toEqual(audienceStep("external", assessedData(NONE)));
    const rest = (steps: typeof internal) => steps.filter((_, i) => i !== 0 && i !== 2);
    expect(rest(internal)).toEqual(rest(external));
  });

  it("says Internal needs no review, and is only for a project in a Google organization", () => {
    const step = audienceStep("internal", null);
    expect(step.title).toBe("Set the audience");
    expect(step.text).toBe("Select Internal. Google verification is not required for internal apps.");
    expect(step.after).toBe("Internal is only available for projects within a Google organization. Greyed out? Use a project in your organization, or choose Anyone with a Google account above.");
  });

  it("says External needs test users, and a security assessment only where Switch reads all of Drive", () => {
    const driveFile = { scopes: ["https://www.googleapis.com/auth/drive.file"] };
    const allOfDrive = { scopes: ["https://www.googleapis.com/auth/drive.readonly"] };
    expect(readsAllOfDrive(driveFile)).toBe(false);
    expect(readsAllOfDrive(allOfDrive)).toBe(true);
    expect(audienceStep("external", "all of Drive").text).toMatch(/add the people who will try it as test users/);
    expect(audienceStep("external", "all of Drive").after).toMatch(/reconnect every 7 days/);
    expect(audienceStep("external", "all of Drive").after).toMatch(/security assessment renewed every year/);
    expect(audienceStep("external", null).after).not.toMatch(/security assessment/);
    expect(audienceStep("external", null).after).toMatch(/submit it for Google.s verification/);
  });

  it("walks Google's set-up page by page, each with its link", () => {
    const steps = setupInstructions(NONE, "internal", PUBLIC_URL);
    expect(steps.map((s) => s.link?.href ?? null)).toEqual([
      "https://console.cloud.google.com/home/dashboard",
      "https://console.cloud.google.com/auth/branding",
      "https://console.cloud.google.com/auth/audience",
      "https://console.cloud.google.com/auth/clients",
      null,
      "https://console.cloud.google.com/apis/library",
      "https://console.cloud.google.com/auth/scopes",
    ]);
    expect(steps[1]!.text).toMatch(/app name .* support email/);
    expect(steps[4]!.copy).toEqual([NONE.redirect_uri]);
    expect(steps[5]!.text).toBe(
      "Enable the Google Drive, Docs, Sheets, Slides and Calendar APIs for the project.",
    );
    const scopes = ["openid", "https://www.googleapis.com/auth/documents"];
    expect(setupInstructions({ ...NONE, scopes }, "internal", PUBLIC_URL)[6]!.copy).toEqual(scopes);
  });


  it("sets Gmail up as a Google app of its own, with a security assessment unless it is Internal", () => {
    const gmail = {
      ...NONE,
      slug: "gmail",
      name: "Gmail",
      scopes: ["openid", "https://www.googleapis.com/auth/gmail.readonly"],
    };
    expect(assessedData(gmail)).toBe("Gmail");
    const internal = setupInstructions(gmail, "internal", PUBLIC_URL);
    expect(internal[2]).toEqual(audienceStep("internal", "Gmail"));
    expect(internal[5]!.text).toBe("Enable the Gmail API for the project.");
    expect(internal[6]!.copy).toEqual(gmail.scopes);
    expect(setupInstructions(gmail, "external", PUBLIC_URL)[2]!.after).toMatch(
      /Because Switch reads Gmail, Google.s review includes a security assessment/
    );
  });
  it("walks GitHub's form from top to bottom, with what to paste", () => {
    const steps = setupInstructions(GITHUB, "internal", PUBLIC_URL);
    expect(steps[0]!.link).toEqual({ label: "Open GitHub", href: "https://github.com/settings/apps/new" });
    expect(steps.slice(1).every((s) => s.link === null)).toBe(true);
    expect(steps).toHaveLength(3);
    expect(steps[1]!.fields).toEqual([
      { label: "Homepage URL", values: [PUBLIC_URL], copy: true },
      { label: "Callback URL", values: [GITHUB.redirect_uri], copy: true },
      { label: "Expire user authorization tokens", values: ["Leave on"], copy: false },
      { label: "Webhook", values: ["Untick Active"], copy: false },
      {
        label: "Repository permissions",
        values: ["Contents: Read and write", "Pull requests: Read and write"],
        copy: false,
      },
      { label: "Where can it be installed", values: ["Any account"], copy: false },
    ]);
    expect(steps[2]!.text).toMatch(/generate a client secret and a private key/);
  });

  it("links only to the vendors' public pages", () => {
    const links = [
      ...setupInstructions(NONE, "external", PUBLIC_URL),
      ...setupInstructions(GITHUB, "internal", PUBLIC_URL),
    ].flatMap((s) => (s.link ? [s.link.href] : []));
    expect(links.every((href) => /^https:\/\/(console\.cloud\.google\.com|github\.com)\//.test(href))).toBe(true);
    const airtable = setupInstructions(AIRTABLE, "internal", null).flatMap((s) => (s.link ? [s.link.href] : []));
    expect(airtable.every((href) => href.startsWith("https://airtable.com/"))).toBe(true);
  });
});

const LOOPBACK_REDIRECTS = [39231, 39232, 39233, 39234, 39235].map(
  (port) => `http://127.0.0.1:${port}/switch-services/callback`,
);

const AIRTABLE_CALLBACK = `${PUBLIC_URL}/gateway/service-connections/airtable/flows/callback`;

const AIRTABLE = app({
  slug: "airtable",
  name: "Airtable",
  source: "none",
  client_id: null,
  saved_client_id: null,
  configuration_variables: ["AIRTABLE_CLIENT_CONFIG_PATH"],
  secrets: { client_secret: { set: false, last4: null } },
  redirect_uri: AIRTABLE_CALLBACK,
  redirect_uris: [AIRTABLE_CALLBACK],
  needs_public_url: true,
  scopes: ["data.records:read", "data.records:write"],
  connected_members: 0,
  workspaces: 0,
});

/** An app whose sign-ins return to Switch Console, on one of several ports. */
const LOOPBACK = app({
  ...AIRTABLE,
  slug: "example",
  name: "Example",
  redirect_uri: LOOPBACK_REDIRECTS[0]!,
  redirect_uris: LOOPBACK_REDIRECTS,
  needs_public_url: false,
});

describe("Airtable, and an app that sends people back to Switch Console", () => {
  it("walks Airtable's Builder Hub, with its redirect to paste and the scopes to tick", () => {
    const steps = setupInstructions(AIRTABLE, "internal", null);
    expect(steps[0]!.link).toEqual({ label: "Open Builder Hub", href: "https://airtable.com/create/oauth" });
    expect(steps[0]!.text).toMatch(/account your organization owns/);
    expect(steps.flatMap((s) => s.copy)).toEqual([AIRTABLE_CALLBACK]);
    expect(new Set(steps.map((s) => s.text)).size).toBe(steps.length);
    const texts = steps.map((s) => s.text);
    expect(steps.find((s) => s.text === "Under Scopes, tick exactly these:")?.items).toEqual(["data.records:read, data.records:write"]);
    expect(steps.filter((s) => s.copy.length > 0)).toHaveLength(1);
    expect(texts.at(-1)).toMatch(/support email, privacy policy URL and terms of service URL/);
  });

  it("asks the operator to confirm what no check can see: that the integration is published", () => {
    expect(confirmBeforeCheck(AIRTABLE)?.label).toBe("I've filled in its support details in Builder Hub.");
    expect(confirmBeforeCheck(AIRTABLE)?.why).toMatch(
      /privacy policy URL and terms of service URL\. Until all three are set, only the integration's owner can connect/
    );
    expect(confirmBeforeCheck(NONE)).toBeNull();
  });

  it("an app that sends people back to Switch Console needs no public URL, and raises no banner", () => {
    expect(changeBlocked(LOOPBACK, null)).toBe(false);
    expect(changeBlocked(NONE, null)).toBe(true);
    expect(missingPublicUrl([LOOPBACK], null)).toBe(false);
    expect(missingPublicUrl([LOOPBACK, NONE], null)).toBe(true);
    expect(missingPublicUrl([LOOPBACK, NONE], PUBLIC_URL)).toBe(false);
    expect(changeBlocked(AIRTABLE, null)).toBe(true);
  });

  it("names Airtable's Helm value when moving off configuration", () => {
    const steps = moveChecklist(app({ ...AIRTABLE, source: "configuration" }));
    expect(steps[1]!.text).toBe(
      "Remove AIRTABLE_CLIENT_CONFIG_PATH from Switch's configuration. For Helm, that is switchCore.airtableClientSecret.",
    );
  });

  it("names GitLab's Helm value when moving off configuration", () => {
    const gitlab = app({
      ...AIRTABLE,
      slug: "gitlab",
      name: "GitLab",
      source: "configuration",
      configuration_variables: ["GITLAB_CLIENT_CONFIG_PATH"],
    });
    expect(moveChecklist(gitlab)[1]!.text).toBe(
      "Remove GITLAB_CLIENT_CONFIG_PATH from Switch's configuration. For Helm, that is switchCore.gitlabClientSecret.",
    );
  });

  it("lists every redirect for another vendor that has several", () => {
    const steps = setupInstructions(LOOPBACK, "internal", null);
    expect(steps[0]!.text).toBe("Register an OAuth client for Switch at Example, with these redirect URIs:");
    expect(steps.flatMap((s) => s.copy)).toEqual(LOOPBACK_REDIRECTS);
  });

  it("lists the scopes to give another vendor's app, and none when it asks for none", () => {
    const scopes = ["mcp", "read_api", "read_user", "api"];
    const scoped = app({ ...AIRTABLE, slug: "example", name: "Example", scopes });
    const steps = setupInstructions(scoped, "internal", PUBLIC_URL);
    expect(steps.map((s) => s.text)).toEqual([
      "Register an OAuth client for Switch at Example, with this redirect URI:",
      "Give it exactly these scopes:",
    ]);
    expect(steps[1]!.items).toEqual(scopes);
    expect(setupInstructions(app({ ...scoped, scopes: [] }), "internal", PUBLIC_URL)).toHaveLength(1);
  });
});

describe("moving off configuration", () => {
  it("ticks copying in once the saved app matches, and names the Helm value", () => {
    const before = moveChecklist(CONFIGURED);
    expect(before.map((item) => item.done)).toEqual([false, false, false]);
    expect(before[1]!.text).toBe(
      "Remove GOOGLE_WORKSPACE_CLIENT_CONFIG_PATH from Switch's configuration. For Helm, that is switchCore.googleWorkspaceClientSecret.",
    );
    const after = moveChecklist(app({ source: "configuration", saved_ignored: true }));
    expect(after.map((item) => item.done)).toEqual([true, false, false]);
  });
});

describe("an organization's apps", () => {
  const none = { source: "none" as const, client_id: null, saved_client_id: null };

  it("says whether its workspaces fall back to the server's app", () => {
    expect(notSetUpSentence(app({ ...none, server_app: true }))).toBe(
      "Your workspaces use Switch's Google client. Add your organization's own to use that instead.",
    );
    expect(notSetUpSentence(app({ ...none, server_app: false }))).toBe(
      "People in your organization can't connect Google Workspace until you add your organization's Google client.",
    );
  });

  it("warns that removing one sends its workspaces back to the server's", () => {
    expect(
      removeImpact(
        app({ server_app: true, connected_members: 1, workspaces: 1, agent_grants: 1 }),
        "organization",
      ),
    ).toEqual({
      lead: "Your workspaces go back to Switch's Google Workspace app.",
      lines: [
        "1 workspace moves to Switch's app.",
        "1 connected account must reconnect before it works again.",
        "1 agent grant stops working until its owner reconnects. The grants themselves are kept.",
      ],
      onGitHub: null,
    });
    expect(removeImpact(app({ server_app: false, connected_members: 0 }), "organization").lead).toBe(
      "Nobody in your organization can connect Google Workspace until your organization sets up an app again.",
    );
  });
});

describe("a GitHub App that lets agents read only", () => {
  it("names what it lacks to write, and that write grants are refused", () => {
    expect(
      readOnlySentence({ ...GITHUB, read_only: true, lacks_write: ["Contents", "Pull requests"] }),
    ).toBe(
      "Agents can read only: the App lacks Contents and Pull requests write. Write grants are refused.",
    );
    expect(readOnlySentence({ ...GITHUB, read_only: true, lacks_write: ["Contents"] })).toBe(
      "Agents can read only: the App lacks Contents write. Write grants are refused.",
    );
    expect(readOnlySentence(GITHUB)).toBeNull();
  });
});

const BIGQUERY_CALLBACK = `${PUBLIC_URL}/gateway/service-connections/bigquery/flows/callback`;

/** BigQuery's Web client lists Switch Console's listener and Core's callback. */
const BIGQUERY = app({
  ...AIRTABLE,
  slug: "bigquery",
  name: "BigQuery",
  configuration_variables: ["BIGQUERY_CLIENT_CONFIG_PATH"],
  redirect_uri: LOOPBACK_REDIRECTS[0]!,
  redirect_uris: [...LOOPBACK_REDIRECTS, BIGQUERY_CALLBACK],
  needs_public_url: true,
  scopes: ["openid", "https://www.googleapis.com/auth/userinfo.email", "https://www.googleapis.com/auth/bigquery"],
});

describe("BigQuery", () => {
  it("walks Google Cloud and Google Auth Platform, with every redirect URI", () => {
    const steps = setupInstructions(BIGQUERY, "internal", PUBLIC_URL);
    expect(steps.map((s) => s.title)).toEqual([
      "Select a Google Cloud project",
      "Configure branding",
      "Set the audience",
      "Create an OAuth client",
      "Add the redirect URIs",
      "Give people BigQuery roles",
    ]);
    expect(steps.map((s) => s.link?.href ?? null)).toEqual([
      "https://console.cloud.google.com/home/dashboard",
      "https://console.cloud.google.com/auth/branding",
      "https://console.cloud.google.com/auth/audience",
      "https://console.cloud.google.com/auth/clients",
      null,
      null,
    ]);
    expect(steps.flatMap((s) => s.copy)).toEqual([...LOOPBACK_REDIRECTS, BIGQUERY_CALLBACK]);
    expect(steps[3]!.text).toMatch(/Web application/);
    expect(steps[2]!.after).toMatch(/Greyed out\?/);
    expect(setupInstructions(BIGQUERY, "external", PUBLIC_URL)[2]!.after).toMatch(/reconnect every 7 days/);
    expect(steps.at(-1)!.text).toMatch(/BigQuery MCP Tool User, BigQuery Job User and BigQuery Data Viewer/);
  });

  it("names its Helm value when moving off configuration", () => {
    expect(moveChecklist(app({ ...BIGQUERY, source: "configuration" }))[1]!.text).toBe(
      "Remove BIGQUERY_CLIENT_CONFIG_PATH from Switch's configuration. For Helm, that is switchCore.bigqueryClientSecret.",
    );
  });
});

const SALESFORCE_CALLBACK = `${PUBLIC_URL}/gateway/service-connections/salesforce/flows/callback`;

const SALESFORCE = app({
  ...AIRTABLE,
  slug: "salesforce",
  name: "Salesforce",
  configuration_variables: ["SALESFORCE_CLIENT_CONFIG_PATH"],
  redirect_uri: SALESFORCE_CALLBACK,
  redirect_uris: [SALESFORCE_CALLBACK],
  needs_public_url: true,
  scopes: ["mcp_api", "refresh_token", "openid"],
});

describe("Salesforce", () => {
  it("walks Setup: the MCP server, the External Client App, its callback, scopes and security", () => {
    const steps = setupInstructions(SALESFORCE, "internal", null);
    expect(steps[0]!.text).toMatch(/activate SObject Mutations\. Leave SObject All and SObject Deletes off/);
    expect(steps.flatMap((s) => s.copy)).toEqual([SALESFORCE_CALLBACK]);
    expect(steps.find((s) => s.text === "Under OAuth Scopes, add exactly these:")?.items).toEqual([
      "mcp_api",
      "refresh_token",
      "openid",
    ]);
    expect(steps.some((s) => /JWT\)-based access tokens/.test(s.text))).toBe(true);
    expect(steps.some((s) => /Set app-specific token timeout and pick 2 Hours/.test(s.text))).toBe(true);
    expect(new Set(steps.map((s) => s.text)).size).toBe(steps.length);
  });

  it("links its Setup steps to the org whose address is pasted", () => {
    const base = "https://acme.lightning.force.com/lightning/setup";
    const links = setupInstructions(SALESFORCE, "internal", null, "https://acme.my.salesforce.com/home")
      .map((s) => s.link?.href)
      .filter(Boolean);
    expect(links).toEqual([
      `${base}/McpServer/home`,
      `${base}/ManageExternalClientApplication/create`,
      `${base}/ManageExternalClientApplication/home`,
    ]);
    expect(setupInstructions(SALESFORCE, "internal", null).every((s) => s.link === null)).toBe(true);
  });

  it("reads the org from any of its addresses, and from nothing else", () => {
    for (const address of [
      "acme",
      "acme.my.salesforce.com",
      "https://acme.lightning.force.com/lightning/page/home",
      "ACME.my.salesforce-setup.com/lightning/setup/SetupOneHome/home",
    ])
      expect(salesforceSetupBase(address)).toBe("https://acme.lightning.force.com");
    expect(salesforceSetupBase("acme-dev-ed.develop.my.salesforce.com")).toBe(
      "https://acme-dev-ed.develop.lightning.force.com"
    );
    expect(salesforceSetupBase("acme--uat.sandbox.lightning.force.com")).toBe(
      "https://acme--uat.sandbox.lightning.force.com"
    );
    for (const address of ["", "  ", "https://evil.example.com", "acme.my.salesforce.com.evil.example", "a b", "javascript:alert(1)"])
      expect(salesforceSetupBase(address)).toBeNull();
  });

  it("needs the public URL: sign-ins come back to the server", () => {
    expect(changeBlocked(SALESFORCE, null)).toBe(true);
    expect(changeBlocked(SALESFORCE, PUBLIC_URL)).toBe(false);
  });

  it("names its Helm value when moving off configuration", () => {
    expect(moveChecklist(app({ ...SALESFORCE, source: "configuration" }))[1]!.text).toBe(
      "Remove SALESFORCE_CLIENT_CONFIG_PATH from Switch's configuration. For Helm, that is switchCore.salesforceClientSecret."
    );
  });
});

const ASANA_REDIRECTS = [
  ...[39231, 39232, 39233].map((port) => `http://127.0.0.1:${port}/switch-services/callback`),
  `${PUBLIC_URL}/gateway/service-connections/asana/flows/callback`,
];

const ASANA = app({
  ...AIRTABLE,
  slug: "asana",
  name: "Asana",
  configuration_variables: ["ASANA_CLIENT_CONFIG_PATH"],
  redirect_uri: ASANA_REDIRECTS[0]!,
  redirect_uris: ASANA_REDIRECTS,
  scopes: [],
});

describe("Asana", () => {
  it("walks Asana's developer console: an MCP app, every redirect, its distribution", () => {
    const steps = setupInstructions(ASANA, "internal", PUBLIC_URL);
    expect(steps[0]!.link).toEqual({ label: "Open the developer console", href: "https://app.asana.com/0/my-apps" });
    expect(steps[0]!.text).toMatch(/choose MCP app as its type/);
    expect(steps.flatMap((s) => s.copy)).toEqual(ASANA_REDIRECTS);
    expect(steps.map((s) => s.text).join(" ")).toMatch(/Manage distribution/);
    expect(steps.every((s) => s.items.length === 0)).toBe(true);
  });

  it("asks the operator to confirm the app type and distribution, which no check can see", () => {
    expect(confirmBeforeCheck(ASANA)?.label).toBe(
      "I chose MCP app as its type, and its distribution includes our workspaces.",
    );
  });

  it("names Asana's Helm value when moving off configuration", () => {
    expect(moveChecklist(app({ ...ASANA, source: "configuration" }))[1]!.text).toBe(
      "Remove ASANA_CLIENT_CONFIG_PATH from Switch's configuration. For Helm, that is switchCore.asanaClientSecret.",
    );
  });
});

describe("Snowflake's app", () => {
  const SNOWFLAKE = app({
    slug: "snowflake",
    name: "Snowflake",
    redirect_uri: "https://switch.example.test/gateway/service-connections/snowflake/flows/callback",
  });

  it("is a security integration with Switch's callback, and then its client's values", () => {
    const steps = setupInstructions(SNOWFLAKE, "internal", "https://switch.example.test");
    expect(steps).toHaveLength(4);
    expect(steps[1]!.copy[0]).toContain(
      "OAUTH_REDIRECT_URI = 'https://switch.example.test/gateway/service-connections/snowflake/flows/callback'",
    );
    expect(steps[1]!.copy[0]).toContain("OAUTH_USE_SECONDARY_ROLES = NONE");
    expect(steps[2]!.copy).toEqual(["SELECT SYSTEM$SHOW_OAUTH_CLIENT_SECRETS('SWITCH');"]);
    expect(steps[1]!.copy[0]).not.toContain("OAUTH_ALLOW_NON_TLS_REDIRECT_URI");
  });

  it("allows an http callback, which Snowflake refuses otherwise", () => {
    const local = app({
      slug: "snowflake",
      name: "Snowflake",
      redirect_uri: "http://localhost:8000/gateway/service-connections/snowflake/flows/callback",
    });
    const steps = setupInstructions(local, "internal", "http://localhost:8000");
    expect(steps[1]!.copy[0]).toContain("OAUTH_ALLOW_NON_TLS_REDIRECT_URI = TRUE");
  });
});

describe("one-click GitHub setup", () => {
  it("names the App after the server it belongs to, within GitHub's limit", () => {
    expect(githubAppName("https://switch.example.com", null, "a1b2c3")).toBe("Switch (switch.example.com)");
    expect(githubAppName("http://localhost:8000/", null, "a1b2c3")).toBe("Switch (localhost:8000)");
    const long = githubAppName("https://a-very-long-switch-host.example.com", null, "a1b2c3");
    expect(long).toHaveLength(34);
    expect(long.endsWith("…")).toBe(true);
  });

  it("names an organization's App for the organization and its tag, as the server does", () => {
    const acme = { name: "Acme" };
    expect(githubAppName("http://localhost:8000/", acme, "1a2b3c")).toBe("Switch for Acme (1a2b3c)");
    expect(githubAppNameTag()).toMatch(/^[0-9a-f]{6}$/);
    expect(githubAppNameTag()).not.toBe(githubAppNameTag());
    const long = githubAppName("http://localhost:8000/", { name: "A very long organization name indeed" }, "1a2b3c");
    expect(long).toHaveLength(34);
    expect(long).toBe("Switch for A very long o… (1a2b3c)");
  });

  it("takes only an organization name GitHub could have", () => {
    expect(isGitHubLogin("example-org")).toBe(true);
    expect(isGitHubLogin("-org")).toBe(false);
    expect(isGitHubLogin("org/evil")).toBe(false);
  });

  it("says what's wrong with an organization name, and what an unknown one does", () => {
    expect(organizationHint("acme")).toMatch(/must be an owner.*your own account/);
    expect(organizationHint("acme!")).toMatch(/letters, numbers and hyphens only/);
  });

  it("says how many organizations use their own App instead", () => {
    expect(ownAppsSentence({})).toBeNull();
    expect(ownAppsSentence({ organizations_with_own_app: 0 })).toBeNull();
    expect(ownAppsSentence({ organizations_with_own_app: 1 })).toBe(
      "1 organization uses its own App, so this one doesn't apply there.",
    );
    expect(ownAppsSentence({ organizations_with_own_app: 3 })).toBe(
      "3 organizations use their own App, so this one doesn't apply there.",
    );
  });

  it("warns when GitHub put the App somewhere other than the organization asked for", () => {
    expect(ownerMismatch(null, "ada")).toBeNull();
    expect(ownerMismatch("Acme", "acme")).toBeNull();
    expect(ownerMismatch("acme", "ada")).toBe(
      "You asked for acme, but GitHub created the App on ada. To move it, transfer it in the App's settings on GitHub.",
    );
  });

  it("is offered for setting up a GitHub App, and not for switching one", () => {
    const github = app({ kind: "github_app", slug: "github" });
    expect(offersOneClick(github, "set_up")).toBe(true);
    expect(offersOneClick(github, "switch")).toBe(false);
    expect(offersOneClick({ ...github, server_app: true }, "set_up")).toBe(true);
    expect(offersOneClick(app(), "set_up")).toBe(false);
  });

  it("provides direct developer portal links and steps for HubSpot and PagerDuty", () => {
    const hubspot = setupInstructions(
      app({
        slug: "hubspot",
        name: "HubSpot",
        redirect_uri: `${PUBLIC_URL}/gateway/service-connections/hubspot/flows/callback`,
        redirect_uris: [`${PUBLIC_URL}/gateway/service-connections/hubspot/flows/callback`],
        scopes: [],
      }),
      "external",
      PUBLIC_URL,
    );
    expect(hubspot[0]?.link?.href).toBe("https://developers.hubspot.com/mcp");
    expect(hubspot[0]?.text).toContain("MCP Connectors");
    expect(hubspot[1]?.copy).toEqual([`${PUBLIC_URL}/gateway/service-connections/hubspot/flows/callback`]);

    const pagerduty = setupInstructions(
      app({
        slug: "pagerduty",
        name: "PagerDuty",
        redirect_uri: `${PUBLIC_URL}/gateway/service-connections/pagerduty/flows/callback`,
        redirect_uris: [`${PUBLIC_URL}/gateway/service-connections/pagerduty/flows/callback`],
        scopes: ["openid", "incidents.read", "incidents.write"],
      }),
      "external",
      PUBLIC_URL,
    );
    expect(pagerduty[0]?.link?.href).toBe("https://developer.pagerduty.com/docs/register-an-app");
    expect(pagerduty[0]?.text).toContain("Scoped OAuth");
    expect(pagerduty[1]?.copy).toEqual([`${PUBLIC_URL}/gateway/service-connections/pagerduty/flows/callback`]);
    expect(pagerduty[2]?.items).toEqual(["openid", "incidents.read", "incidents.write"]);

    const box = setupInstructions(
      app({
        slug: "box",
        name: "Box",
        configuration_variables: ["BOX_CLIENT_CONFIG_PATH"],
        redirect_uri: `${PUBLIC_URL}/gateway/service-connections/box/flows/callback`,
        redirect_uris: [`${PUBLIC_URL}/gateway/service-connections/box/flows/callback`],
        scopes: ["root_readonly", "root_readwrite"],
      }),
      "external",
      PUBLIC_URL,
    );
    expect(box[0]?.link).toEqual({
      label: "Open Box Developer Console",
      href: "https://app.box.com/developers/console",
    });
    expect(box[0]?.text).toContain("Create a New App");
    expect(box[0]?.text).toContain("App Type: User");
    expect(box[0]?.text).toContain("Admin Console → Integrations → MCP");
    expect(box[1]?.copy).toEqual([`${PUBLIC_URL}/gateway/service-connections/box/flows/callback`]);
    expect(box[2]?.text).toContain("Minimal scopes required — adding extra scopes is optional and up to you.");
    expect(box[2]?.items).toEqual(["root_readonly", "root_readwrite"]);
    expect(box[2]?.after).toContain("Save Changes");
    expect(
      moveChecklist(
        app({
          slug: "box",
          name: "Box",
          source: "configuration",
          configuration_variables: ["BOX_CLIENT_CONFIG_PATH"],
        }),
      )[1]?.text,
    ).toBe(
      "Remove BOX_CLIENT_CONFIG_PATH from Switch's configuration. For Helm, that is switchCore.boxClientSecret.",
    );
  });

  it("walks Zoom's manifest download setup and provides a collapsible manual fallback", () => {
    const zoomCallback = `${PUBLIC_URL}/gateway/service-connections/zoom/flows/callback`;
    const zoomScopes = [
      "user:read:user",
      "meeting:read:search",
      "meeting:read:assets",
      "meeting:write:meeting",
      "docs:write:collaborator",
    ];
    const zoom = app({
      slug: "zoom",
      name: "Zoom",
      configuration_variables: ["ZOOM_CLIENT_CONFIG_PATH"],
      redirect_uri: zoomCallback,
      redirect_uris: [zoomCallback],
      scopes: zoomScopes,
    });
    const steps = setupInstructions(zoom, "external", PUBLIC_URL);
    expect(steps).toHaveLength(2);
    expect(steps[0]?.download?.filename).toBe("switch-zoom-manifest.json");
    expect(steps[0]?.download?.label).toBe("Download manifest");
    expect(steps[0]?.download?.note).toBe("Generated locally — no secrets included.");
    const parsedManifest = JSON.parse(steps[0]!.download!.content);
    expect(parsedManifest.display_information.display_name).toBe("Switch");
    expect(parsedManifest.oauth_information.usage).toBe("USER_OPERATION");
    expect(parsedManifest.oauth_information.development_redirect_uri).toBe(zoomCallback);
    expect(parsedManifest.oauth_information.production_redirect_uri).toBe(zoomCallback);
    expect(parsedManifest.oauth_information.oauth_allow_list).toEqual([zoomCallback]);
    expect(parsedManifest.oauth_information.strict_mode).toBe(true);
    expect(parsedManifest.oauth_information.scopes).toEqual(
      zoomScopes.map((scope) => ({ scope, optional: false })),
    );
    expect(steps[1]?.link).toEqual({
      label: "Open Zoom App Marketplace",
      href: "https://marketplace.zoom.us/develop/create",
    });
    expect(steps[1]?.text).toContain("Build from an app manifest");
    expect(steps[1]?.after).toContain("Development");
    expect(steps[1]?.after).toContain("Client ID and Client Secret");

    const fallback = manualSetupFallback(zoom);
    expect(fallback).not.toBeNull();
    expect(fallback?.title).toBe("Set up manually instead");
    expect(fallback?.redirectUris).toEqual([zoomCallback]);
    expect(fallback?.scopesText).toBe(
      "Minimal scopes required — adding extra scopes is optional and up to you.",
    );
    expect(fallback?.scopes).toEqual(zoomScopes);
    expect(manualSetupFallback(NONE)).toBeNull();

    expect(moveChecklist(app({ ...zoom, source: "configuration" }))[1]!.text).toBe(
      "Remove ZOOM_CLIENT_CONFIG_PATH from Switch's configuration. For Helm, that is switchCore.zoomClientSecret.",
    );
  });
});
