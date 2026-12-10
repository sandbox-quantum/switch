import { customCardView, customSignInLabel } from "@switch-console/chat-ui/contracts/connectors";
import { describe, expect, it } from "vitest";
import { serviceConnection } from "../../test/serviceConnection";
import { cardViewer, connectWay, connectorCardView } from "./connectorProfile";
import { iconFileProblem, linkValid, linksPayload, nameFromHost, serverHost } from "./customConnectors";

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

describe("serverHost", () => {
  it("takes an https address only", () => {
    expect(serverHost(" https://mcp.acme.com/mcp ")).toBe("mcp.acme.com");
    expect(serverHost("http://mcp.acme.com/mcp")).toBeNull();
    expect(serverHost("mcp.acme.com")).toBeNull();
    expect(serverHost("https://localhost/mcp")).toBeNull();
  });
});

describe("nameFromHost", () => {
  it("names the server after its domain", () => {
    expect(nameFromHost("mcp.acme.com")).toBe("Acme");
    expect(nameFromHost("linear.app")).toBe("Linear");
  });
});

describe("links", () => {
  it("takes an https address or nothing", () => {
    expect(linkValid("")).toBe(true);
    expect(linkValid("https://docs.example.com")).toBe(true);
    expect(linkValid("http://docs.example.com")).toBe(false);
    expect(linkValid("docs.example.com")).toBe(false);
  });

  it("sends only the links that are set, or none", () => {
    expect(linksPayload({ documentation: " https://docs.example.com ", support: "", privacy: "" })).toEqual({
      documentation: "https://docs.example.com",
    });
    expect(linksPayload({ documentation: "", support: " ", privacy: "" })).toBeNull();
  });
});

describe("iconFileProblem", () => {
  it("takes a small raster image only", () => {
    expect(iconFileProblem({ type: "image/png", size: 64 * 1024 })).toBeNull();
    expect(iconFileProblem({ type: "image/svg+xml", size: 100 })).toMatch(/PNG, JPEG, WebP, ICO or GIF/);
    expect(iconFileProblem({ type: "image/png", size: 64 * 1024 + 1 })).toBe(
      "That image is 65 KB. Use one of 64 KB or less.",
    );
  });
});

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
