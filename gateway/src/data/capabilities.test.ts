import { describe, expect, it } from "vitest";
import type {
  CurrentTenant,
  Session,
  TenantMembership,
} from "@switch-console/switch-client/contracts/workspace";
import {
  agentManagement,
  allOf,
  buddySetup,
  buddySetupOffered,
  capabilitiesOf,
  connectorAppManagers,
  everyone,
  organizationAdmins,
  workspaceAdmins,
} from "./capabilities";
import { ALL_OFF, featureFlagsFrom } from "./featureFlags";
import { accessTo } from "../routes/routeTable";

const membership: TenantMembership = {
  id: "t1",
  slug: "acme",
  name: "Acme",
  role: "member",
  organization_role: "member",
  organization_id: "o1",
  archived_at: null,
};

function session(
  tenant: Partial<TenantMembership> = {},
  isOperator = false,
  canManageConnectorApps = isOperator,
): Session {
  const current = { ...membership, ...tenant };
  return {
    user: { id: "u1", name: "Ada", email: "ada@example.com", is_operator: isOperator },
    tenant: current,
    tenants: [current],
    state: "ready",
    can_create_workspace: false,
    can_add_workspace: false,
    invite_email_enabled: false,
    can_manage_connector_apps: canManageConnectorApps,
  };
}

function tenant(administers: boolean): CurrentTenant {
  return { id: "t1", slug: "acme", name: "Acme", role: "member", administers, can_delete: false, can_manage_data_protection: false, members_from_directory: false };
}

describe("featureFlagsFrom", () => {
  it("keeps the flags the dashboard knows, and treats any it was not sent as off", () => {
    const flags = featureFlagsFrom([
      { key: "agent_management", enabled: true },
      { key: "hosted_agents", enabled: false },
      { key: "something_newer", enabled: true },
    ]);
    expect(flags).toEqual({
      agent_management: true,
      hosted_agents: false,
      switch_cloud: false,
      additional_agent_providers: false,
      custom_connectors: false,
      skills: false,
      agent_secrets: false,
      plugins: false,
      private_cluster: false,
    });
  });
});

describe("capabilitiesOf", () => {
  it("takes workspace admin from the server's answer, not the role name", () => {
    expect(capabilitiesOf(session({ role: "admin" }), tenant(false), ALL_OFF).administersWorkspace).toBe(
      false,
    );
    expect(capabilitiesOf(session({ role: "member" }), tenant(true), ALL_OFF).administersWorkspace).toBe(
      true,
    );
  });

  it("says whether connector apps are set up in the dashboard only where the server does", () => {
    for (const inDashboard of [true, false]) {
      const told = { ...session(), connector_apps_in_dashboard: inDashboard };
      expect(capabilitiesOf(told, tenant(false), ALL_OFF).connectorAppsInDashboard).toBe(inDashboard);
    }
    expect(capabilitiesOf(session(), tenant(false), ALL_OFF).connectorAppsInDashboard).toBeNull();
    expect(capabilitiesOf(null, null, ALL_OFF).connectorAppsInDashboard).toBeNull();
  });

  it("is no admin of anything with no workspace", () => {
    const caps = capabilitiesOf(null, null, ALL_OFF);
    expect(caps.administersWorkspace).toBe(false);
    expect(caps.administersOrganization).toBe(false);
    expect(caps.isOperator).toBe(false);
    expect(caps.canManageConnectorApps).toBe(false);
  });

  it("takes managing connector apps from the session's answer, not the role", () => {
    const onlyOrganization = session({ organization_role: "org_admin" }, false, true);
    expect(capabilitiesOf(onlyOrganization, tenant(true), ALL_OFF).canManageConnectorApps).toBe(true);
    const oneOfSeveral = session({ organization_role: "org_admin" }, false, false);
    expect(capabilitiesOf(oneOfSeveral, tenant(true), ALL_OFF).canManageConnectorApps).toBe(false);
  });

  it("takes organization admin from the organization role, not the operator bit", () => {
    expect(
      capabilitiesOf(session({ organization_role: "org_admin" }), tenant(true), ALL_OFF)
        .administersOrganization,
    ).toBe(true);
    expect(capabilitiesOf(session({}, true), tenant(true), ALL_OFF).administersOrganization).toBe(false);
  });
});

describe("rules", () => {
  const member = capabilitiesOf(session(), tenant(false), ALL_OFF);
  const workspaceAdmin = capabilitiesOf(session({ role: "admin" }), tenant(true), ALL_OFF);
  const orgAdmin = capabilitiesOf(session({ organization_role: "org_admin" }), tenant(true), ALL_OFF);
  const operator = capabilitiesOf(session({}, true), tenant(true), ALL_OFF);
  const outsideAnyOrganization = capabilitiesOf(
    session({ organization_role: null, organization_id: null }),
    tenant(true),
    ALL_OFF,
  );

  it("lets everyone in", () => {
    expect(everyone(member).allowed).toBe(true);
  });

  it("lets workspace admins in, whatever made them one", () => {
    expect(workspaceAdmins(member)).toMatchObject({ allowed: false, reason: "not_permitted" });
    for (const caps of [workspaceAdmin, orgAdmin, operator]) {
      expect(workspaceAdmins(caps).allowed).toBe(true);
    }
  });

  it("lets whoever the session says may set up connector apps into their page", () => {
    for (const caps of [member, workspaceAdmin, orgAdmin]) {
      expect(connectorAppManagers(caps)).toMatchObject({ allowed: false, reason: "not_permitted" });
    }
    expect(connectorAppManagers(operator).allowed).toBe(true);
    const onlyOrganizationAdmin = capabilitiesOf(
      session({ organization_role: "org_admin" }, false, true),
      tenant(true),
      ALL_OFF,
    );
    expect(connectorAppManagers(onlyOrganizationAdmin).allowed).toBe(true);
  });

  it("lets organization admins and the operator into organization settings", () => {
    expect(organizationAdmins(orgAdmin).allowed).toBe(true);
    expect(organizationAdmins(operator).allowed).toBe(true);
    expect(organizationAdmins(workspaceAdmin)).toMatchObject({
      allowed: false,
      message: "Only the organization's admins can open this page.",
    });
    expect(organizationAdmins(member).allowed).toBe(false);
    expect(organizationAdmins(outsideAnyOrganization)).toMatchObject({
      allowed: false,
      message: "This workspace belongs to no organization.",
    });
  });

  it("refuses a page whose feature is off, naming the flag", () => {
    expect(agentManagement(member)).toEqual({
      allowed: false,
      reason: "not_enabled",
      flag: "agent_management",
      message: "Agent management isn't turned on here.",
    });
    const on = capabilitiesOf(session(), tenant(false), { ...ALL_OFF, agent_management: true });
    expect(agentManagement(on).allowed).toBe(true);
  });

  it("answers with the first refusal when several rules apply", () => {
    const rule = allOf(agentManagement, workspaceAdmins);
    expect(rule(member)).toMatchObject({ reason: "not_enabled", flag: "agent_management" });
    const on = capabilitiesOf(session(), tenant(false), { ...ALL_OFF, agent_management: true });
    expect(rule(on)).toMatchObject({ reason: "not_permitted" });
  });
});

describe("buddySetupOffered", () => {
  const combinations = [
    { hosted_agents: false, agent_management: false, offered: false },
    { hosted_agents: true, agent_management: false, offered: false },
    { hosted_agents: false, agent_management: true, offered: false },
    { hosted_agents: true, agent_management: true, offered: true },
  ];

  it.each(combinations)(
    "with hosted_agents $hosted_agents and agent_management $agent_management: $offered",
    ({ hosted_agents, agent_management, offered }) => {
      const caps = capabilitiesOf(session(), tenant(false), { ...ALL_OFF, hosted_agents, agent_management });
      expect(buddySetupOffered(caps)).toBe(offered);
    },
  );

  it("does not depend on Switch Cloud's own flag", () => {
    const flags = { ...ALL_OFF, switch_cloud: true };
    expect(buddySetupOffered(capabilitiesOf(session(), tenant(false), flags))).toBe(false);
    expect(
      buddySetupOffered(
        capabilitiesOf(session(), tenant(false), { ...flags, hosted_agents: true, agent_management: true }),
      ),
    ).toBe(true);
  });

  it("names the flag that is off", () => {
    const caps = capabilitiesOf(session(), tenant(false), { ...ALL_OFF, agent_management: true });
    expect(buddySetup(caps)).toMatchObject({ allowed: false, reason: "not_enabled", flag: "hosted_agents" });
  });

  it.each(combinations)(
    "agrees with whether Get started opens (hosted_agents $hosted_agents, agent_management $agent_management)",
    ({ hosted_agents, agent_management }) => {
      for (const role of ["member", "admin"] as const) {
        const caps = capabilitiesOf(session({ role }), tenant(role === "admin"), {
          ...ALL_OFF,
          hosted_agents,
          agent_management,
        });
        expect(accessTo("/get-started", caps)?.allowed).toBe(buddySetupOffered(caps));
      }
    },
  );
});

describe("privateCluster", () => {
  it("C3-1 is no page at all without the flag, and allowed with it", async () => {
    const { privateCluster } = await import("./capabilities");
    const { featureFlagsFrom } = await import("./featureFlags");
    const caps = (on: boolean) =>
      ({ features: featureFlagsFrom(on ? [{ key: "private_cluster", enabled: true }] : []) }) as never;
    expect(privateCluster(caps(false))).toMatchObject({ allowed: false, reason: "not_found" });
    expect(privateCluster(caps(true))).toEqual({ allowed: true });
  });
});
