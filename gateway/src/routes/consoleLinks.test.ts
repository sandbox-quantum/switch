import { describe, expect, it } from "vitest";
import {
  WORKSPACE_PARAM,
  agentPagePath,
  connectorAppsPagePath,
  roomPagePath,
  settingsPagePath,
} from "../../../console/apps/switch-console-desktop/src/shared/core/switch-servers/dashboard-pages";
import { linkedWorkspace } from "../data/workspaceLink";
import { ROUTES } from "./routeTable";

/** Whether `path` is a page or a settings area, not a redirect or nothing at
 * all: a link Switch Console opens must land where it says. */
function opens(path: string): boolean {
  const route = ROUTES.find((each) => each.path === `/${path}`);
  return route !== undefined && route.kind !== "redirect";
}

/** Whether `path` leads to a page, itself or through the redirect at it. */
function leadsToPage(path: string): boolean {
  const route = ROUTES.find((each) => each.path === `/${path}`);
  if (route === undefined) return false;
  return route.kind === "redirect" ? opens(route.to.slice(1).split("?")[0]) : true;
}

/** Whether `path` is answered at all, if only by a redirect. */
function answers(path: string): boolean {
  return ROUTES.some((route) => route.path === `/${path}`);
}

describe("the pages Switch Console opens", () => {
  it("opens workspace and organization settings, and still answers the old URLs", () => {
    for (const link of ["workspace-settings", "organization-settings"] as const) {
      expect(opens(settingsPagePath(link))).toBe(true);
    }
    for (const old of ["workspace", "organization", "connectors"]) {
      expect(answers(old)).toBe(true);
    }
  });

  // Console's `platform` page is for a server from before Organization
  // settings had Connector apps; here it only redirects.
  it("opens the deployment's connector apps in Organization settings", () => {
    expect(opens(connectorAppsPagePath("organization-settings"))).toBe(true);
    expect(answers(connectorAppsPagePath("platform"))).toBe(true);
  });

  it("opens a room's page and an agent's page", () => {
    expect(leadsToPage(roomPagePath(":roomId"))).toBe(true);
    expect(leadsToPage(agentPagePath(":agentId"))).toBe(true);
  });

  it("names the workspace the way the dashboard reads it", () => {
    expect(linkedWorkspace(`?${WORKSPACE_PARAM}=t2`)).toBe("t2");
  });
});
