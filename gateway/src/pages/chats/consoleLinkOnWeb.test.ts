import { describe, expect, it } from "vitest";
import { webLinkTarget } from "./consoleLinkOnWeb";

describe("webLinkTarget", () => {
  it("opens a Console page's counterpart in the dashboard", () => {
    expect(webLinkTarget("switchdash://open/messaging-apps/connect")).toEqual({
      kind: "page",
      path: "/settings/messaging-apps",
    });
    expect(webLinkTarget("switchdash://open/agent/a1?tab=chats")).toEqual({
      kind: "page",
      path: "/chats/agents/a1",
    });
    expect(webLinkTarget("switchdash://open/room/r1")).toEqual({
      kind: "page",
      path: "/chats/rooms/r1",
    });
    expect(webLinkTarget("switchdash://open/connections")).toEqual({
      kind: "page",
      path: "/connectors",
    });
    expect(webLinkTarget("switchdash://open/connector/github")).toEqual({
      kind: "page",
      path: "/connectors/github",
    });
  });

  it("opens an agent's page on the section its tab names", () => {
    expect(webLinkTarget("switchdash://open/agent/a1")).toEqual({ kind: "page", path: "/chats/agents/a1" });
    expect(webLinkTarget("switchdash://open/agent/a1?tab=settings")).toEqual({
      kind: "page",
      path: "/chats/agents/a1?section=settings",
    });
    expect(webLinkTarget("switchdash://open/agent/a1?tab=connections")).toEqual({
      kind: "page",
      path: "/chats/agents/a1?section=connectors",
    });
  });

  it("opens an agent's settings with the rule a link suggests", () => {
    expect(
      webLinkTarget("switchdash://open/agent-rule/a1?allow_username=sam%20lee&allow_user=u1&allow_agent=b2&in_room=r1"),
    ).toEqual({
      kind: "page",
      path: "/chats/agents/a1?section=settings&allow_user=u1&allow_username=sam+lee&allow_agent=b2&in_room=r1",
    });
    expect(webLinkTarget("switchdash://open/agent-rule/a1?in_room=r1")).toEqual({
      kind: "unreadable",
      reason: "This link suggests letting nobody talk to the agent.",
    });
  });

  it("says a page with no counterpart here is in Console", () => {
    expect(webLinkTarget("switchdash://open/server")).toEqual({ kind: "console-only" });
    expect(webLinkTarget("switchdash://open/settings?tab=clis-models")).toEqual({
      kind: "console-only",
    });
    expect(webLinkTarget("switchdash://open/agents?server=https%3A%2F%2Fother.example")).toEqual({
      kind: "console-only",
    });
  });

  it("opens web links as they are, says why a Console link cannot be read, and ignores the rest", () => {
    expect(webLinkTarget("https://example.com/x")).toEqual({
      kind: "external",
      href: "https://example.com/x",
    });
    expect(webLinkTarget("switchdash://open/nowhere")).toEqual({
      kind: "unreadable",
      reason: 'Switch Console has no page "nowhere".',
    });
    expect(webLinkTarget("mailto:someone@example.com")).toEqual({ kind: "ignored" });
  });
});
