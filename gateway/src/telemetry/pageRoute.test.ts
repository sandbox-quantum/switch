import { describe, expect, it } from "vitest";
import { ROUTES } from "../routes/routeTable";
import { pageRoute } from "./pageRoute";

describe("pageRoute", () => {
  it.each([
    ["/overview", "/overview"],
    ["/chats/agents/a1b2c3", "/chats/agents/:id"],
    ["/chats/rooms/r-123", "/chats/rooms/:id"],
    ["/chats/r-123", "/chats/:id"],
    ["/rooms/r1/documents/d9", "/rooms/:id/documents/:id"],
    ["/settings/devices/dev-7", "/settings/devices/:id"],
    ["/settings/org/billing", "/settings/org/billing"],
    ["/login", "/login"],
    ["/", "/"],
    ["/auth/handoff", "/auth/handoff"],
  ])("names %s by its route, %s", (pathname, route) => {
    expect(pageRoute(pathname)).toBe(route);
  });

  it("names a page no route matches other", () => {
    expect(pageRoute("/no/such/page")).toBe("other");
  });

  it("never sends an id from the address", () => {
    expect(pageRoute("/chats/agents/secret-agent-id")).not.toContain("secret");
  });

  it("names every route in the table without its parameters", () => {
    for (const route of ROUTES) {
      const named = pageRoute(route.path.replace(/:[A-Za-z_]+/g, "x1"));
      expect(named).toBe(route.path.replace(/:[A-Za-z_]+/g, ":id"));
    }
  });
});
