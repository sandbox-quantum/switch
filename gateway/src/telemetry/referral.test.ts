import { afterEach, describe, expect, it } from "vitest";
import { oidcLoginUrl } from "../data/signIn";
import { captureReferral, referralOf, signUpReferral } from "./referral";

afterEach(() => sessionStorage.clear());

describe("where a sign-up link came from", () => {
  it("reads a link's source into a category, never the source itself", () => {
    expect(referralOf("google")).toBe("search");
    expect(referralOf("LinkedIn")).toBe("social_media");
    expect(referralOf("github")).toBe("github");
    expect(referralOf("slack-marketplace")).toBe("marketplace");
    expect(referralOf("chatgpt.com")).toBe("ai_assistant");
    expect(referralOf("devoxx-2026")).toBe("other");
    expect(referralOf("  ")).toBeNull();
  });

  it("keeps the category of the link the tab opened on for its sign-up", () => {
    captureReferral("?utm_source=newsletter&utm_campaign=launch");
    expect(signUpReferral()).toBe("newsletter_blog");
  });

  it("keeps nothing for a link without a source", () => {
    captureReferral("?ref=abc");
    expect(signUpReferral()).toBeNull();
  });

  it("goes with a sign-in started on the identity provider's page, which may make the account", () => {
    expect(oidcLoginUrl(null, "/")).not.toContain("referral");
    captureReferral("?utm_source=github");
    expect(new URL(oidcLoginUrl(null, "/"), "https://switch.example").searchParams.get("referral")).toBe(
      "github",
    );
  });

  it("refuses anything kept that is not a category", () => {
    sessionStorage.setItem("switch.signup.referral", "someone@example.com");
    expect(signUpReferral()).toBeNull();
  });
});
