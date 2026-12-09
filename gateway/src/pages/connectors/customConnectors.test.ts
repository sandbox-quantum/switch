import { describe, expect, it } from "vitest";
import { nameFromHost, serverHost } from "./customConnectors";
import { faviconHosts, faviconUrl } from "./favicon";

describe("faviconHosts", () => {
  it("asks for the server's own host, then its domain", () => {
    expect(faviconHosts("mcp.acme.com")).toEqual(["mcp.acme.com", "acme.com"]);
    expect(faviconHosts("a.b.Linear.app")).toEqual(["a.b.linear.app", "linear.app"]);
  });

  it("asks once for a host that is its own domain", () => {
    expect(faviconHosts("acme.com")).toEqual(["acme.com"]);
  });

  it("builds the service's address for a host", () => {
    expect(faviconUrl("acme.com")).toBe("https://www.google.com/s2/favicons?domain=acme.com&sz=64");
  });
});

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
