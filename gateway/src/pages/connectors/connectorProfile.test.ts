import { describe, expect, it } from "vitest";
import { accessLastsLabel, prefilledAccess } from "./connectorProfile";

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

describe("accessLastsLabel", () => {
  it("says a key that is handed out as it is never expires", () => {
    expect(accessLastsLabel({ auth_type: "api_key", token_lifetime: null })).toBe("The key itself, which doesn't expire");
  });

  it("gives the lifetime of a token Switch makes from a key", () => {
    expect(accessLastsLabel({ auth_type: "api_key", token_lifetime: 3600 })).toBe("1 hour");
  });
});
