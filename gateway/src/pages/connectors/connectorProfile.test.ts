import { describe, expect, it } from "vitest";
import { serviceConnection } from "../../test/serviceConnection";
import {
  brokenLine,
  type CardViewer,
  connectedAsLine,
  connectorCardView,
  prefilledAccess,
  replacedAppWarning,
  signInLabel,
} from "./connectorProfile";

describe("prefilledAccess", () => {
  it("names each permission the form asks for, then how long it lasts", () => {
    expect(
      prefilledAccess(
        "https://github.com/settings/personal-access-tokens/new?name=Switch&description=x&expires_in=30&contents=write&pull_requests=write&issues=read",
      ),
    ).toEqual(["Code: read and write", "Pull requests: read and write", "Issues: read", "Expires in 30 days"]);
  });

  it("says nothing of an expiry the form leaves open", () => {
    expect(prefilledAccess("https://github.com/settings/personal-access-tokens/new?expires_in=none&some_thing=admin")).toEqual([
      "some thing: admin",
    ]);
  });
});

describe("signInLabel", () => {
  const github = (overrides: Parameters<typeof serviceConnection>[0]) =>
    serviceConnection({ slug: "github", name: "GitHub", auth_type: "oauth", pass_through: false, status: "active", ...overrides });

  it("says whose App GitHub signs in through, as other connectors do", () => {
    expect(signInLabel(github({ app_source: "organization", github_app_slug: "acme-switch" }))).toBe(
      "Sign in with GitHub, through your organization's app",
    );
    expect(signInLabel(github({ app_source: "server" }))).toBe("Sign in with GitHub, through Switch's app");
  });

  it("says a pasted token when GitHub is on one", () => {
    expect(signInLabel(github({ method: "token", app_source: "organization", github_app_slug: "acme-switch" }))).toBe(
      "A token you pasted",
    );
  });
});

describe("a GitHub sign-in through a replaced App", () => {
  it("says so in a short title, and how many agents reconnecting restores", () => {
    const replaced = serviceConnection({
      slug: "github",
      name: "GitHub",
      status: "needs_reauthorization",
      web_sign_in: true,
      method: "oauth",
      reconnect_code: "client_replaced",
      app_source: "organization",
    });
    expect(brokenLine(replaced)).toBe("Your organization changed its GitHub App. Reconnect to keep using it.");
    expect(replacedAppWarning(replaced, 2)).toEqual({
      title: "Your organization changed its GitHub App",
      description: "Reconnect to restore access for 2 agents. Their repositories stay as they were.",
    });
    expect(replacedAppWarning(replaced, 0)?.description).toBe("Reconnect to keep using GitHub.");
    expect(replacedAppWarning({ ...replaced, reconnect_code: "scopes_changed" }, 2)).toBeNull();
  });

  it("names whose app a sign-in through a registered app goes through", () => {
    const google = (overrides: Parameters<typeof serviceConnection>[0]) =>
      serviceConnection({ slug: "google-workspace", name: "Google Workspace", publisher: "Google", ...overrides });
    expect(signInLabel(google({ sign_in_app: "server" }))).toBe("Sign in at Google, through Switch's app");
    expect(signInLabel(google({ sign_in_app: "organization" }))).toBe(
      "Sign in at Google, through your organization's app",
    );
    expect(signInLabel(google({ sign_in_app: null }))).toBe("Sign in at Google");
  });
});

describe("connectedAsLine", () => {
  it("names no account for a connector that takes no sign-in", () => {
    const line = connectedAsLine(
      serviceConnection({ auth_type: "none", status: "active", consent: "write", external_identity: "Deepwiki" }),
    );
    expect(line).toBe("Connected · Read and write");
  });
});

describe("a connector others replace", () => {
  const viewer: CardViewer = {
    administers: false,
    setsUpApps: false,
    organizationApps: false,
    setsUpOrganizationApps: false,
  };
  it("says the person's connection keeps working only while they have one", () => {
    const replaced = serviceConnection({ replaced_by: ["drive"] });
    const detail = (status: "active" | "needs_reauthorization" | "not_connected") =>
      connectorCardView({ ...replaced, status }, viewer, "", false).detail;
    expect(detail("active")).toBe("Now separate connectors. Yours keeps working.");
    expect(detail("needs_reauthorization")).toBe("Now separate connectors. Yours stopped working; connect them instead.");
    expect(detail("not_connected")).toBe("Now separate connectors.");
  });
});
