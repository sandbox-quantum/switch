import { customCardView, customSignInLabel } from "@switch-console/chat-ui/contracts/connectors";
import { describe, expect, it } from "vitest";
import { serviceConnection } from "../../test/serviceConnection";
import { cardViewer, catalogueMeta, connectWay, connectorCardView } from "./connectorProfile";

const CUSTOM = {
  audience: "personal" as const,
  added_by: { id: "u2", name: "Grace" },
  added_at: "2026-12-01T10:00:00Z",
  url: "https://mcp.acme.example/mcp",
  header_name: "X-Api-Key",
  header_prefix: null,
  icon_data_url: "data:image/png;base64,AAAA",
  can_edit: true,
  can_change_audience: false,
};

describe("a custom connector", () => {
  const viewer = cardViewer({
    administersWorkspace: false,
    canManageConnectorApps: false,
    inOrganization: false,
    administersOrganization: false,
  } as Parameters<typeof cardViewer>[0]);

  it("says how it signs in", () => {
    expect(customSignInLabel("oauth", CUSTOM)).toBe("Sign in at mcp.acme.example");
    expect(customSignInLabel("api_key", CUSTOM)).toBe("API key in the X-Api-Key header");
    expect(customSignInLabel("none", CUSTOM)).toBe("None");
  });

  it("connects with nothing when its server takes no credentials", () => {
    const none = serviceConnection({ auth_type: "none", custom: CUSTOM });
    expect(connectWay(none)).toBe("none");
    expect(connectorCardView(none, viewer, "Data", false).quick).toBe("connect");
  });

  it("draws its own icon, says whose it is and who added it", () => {
    const card = connectorCardView(
      serviceConnection({ web_sign_in: true, custom: CUSTOM }),
      viewer,
      "Data",
      false,
    );
    expect(card).toMatchObject({
      iconUrl: CUSTOM.icon_data_url,
      badge: { label: "Custom", tone: "muted" },
      detail: "Added by Grace",
    });
    const shared = connectorCardView(
      serviceConnection({ custom: { ...CUSTOM, audience: "workspace" } }),
      viewer,
      "Data",
      false,
    );
    expect(shared.badge).toEqual({ label: "Your workspace", tone: "good" });
  });

  it("shows its host for a missing description, and no category beside whose it is", () => {
    const bare = serviceConnection({ description: "", category: null, custom: CUSTOM });
    expect(connectorCardView(bare, viewer, catalogueMeta(bare, null), false)).toMatchObject({
      description: "mcp.acme.example",
      meta: "",
    });
    expect(catalogueMeta(bare, 2)).toBe("2 people connected");
  });

  it("keeps a problem's badge over whose it is", () => {
    const broken = connectorCardView(
      serviceConnection({ status: "needs_reauthorization", custom: CUSTOM }),
      viewer,
      "Data",
      false,
    );
    expect(broken.badge).toEqual({ label: "Reconnect needed", tone: "problem" });
    expect(customCardView({ ...broken, detail: null }, CUSTOM).detail).toBe("Added by Grace");
  });
});
