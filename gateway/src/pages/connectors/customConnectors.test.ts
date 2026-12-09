import { describe, expect, it } from "vitest";
import { customBadge, linkValid, nameFromHost, serverHost, signInLine } from "./customConnectors";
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

describe("linkValid", () => {
  it("takes an https address or nothing", () => {
    expect(linkValid("")).toBe(true);
    expect(linkValid("https://docs.example.com")).toBe(true);
    expect(linkValid("http://docs.example.com")).toBe(false);
    expect(linkValid("docs.example.com")).toBe(false);
  });
});

describe("signInLine and customBadge", () => {
  it("say how it signs in and whose it is", () => {
    const url = "https://mcp.acme.com/mcp";
    expect(signInLine({ signIn: "oauth", header: null, url })).toBe("Sign in at mcp.acme.com");
    expect(signInLine({ signIn: "api_key", header: { name: "X-Api-Key", prefix: "" }, url })).toBe(
      "API key in the X-Api-Key header",
    );
    expect(signInLine({ signIn: "none", header: null, url })).toBe("None");
    expect(customBadge({ audience: "me" }).label).toBe("Custom");
    expect(customBadge({ audience: "workspace" }).label).toBe("Your workspace");
  });
});
