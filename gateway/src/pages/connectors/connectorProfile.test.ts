import { describe, expect, it } from "vitest";
import { serviceConnection } from "../../test/serviceConnection";
import { prefilledAccess, signInLabel } from "./connectorProfile";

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

  it("names whose GitHub App the sign-in goes through", () => {
    expect(signInLabel(github({ app_source: "organization", github_app_slug: "acme-switch" }))).toBe(
      "Sign in with GitHub, through your organization's App (acme-switch)",
    );
    expect(signInLabel(github({ app_source: "server", github_app_slug: "switch-example" }))).toBe(
      "Sign in with GitHub, through Switch's App (switch-example)",
    );
    expect(signInLabel(github({ app_source: "server" }))).toBe("Sign in with GitHub, through Switch's App");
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
