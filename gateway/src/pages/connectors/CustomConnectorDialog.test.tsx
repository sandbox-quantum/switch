import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import CustomConnectorDialog from "./CustomConnectorDialog";

interface Call {
  method: string;
  path: string;
  body: unknown;
}

function answer(routes: Record<string, unknown>): Call[] {
  const calls: Call[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^\/gateway/, "");
      const method = init?.method ?? "GET";
      calls.push({ method, path, body: init?.body ? JSON.parse(String(init.body)) : undefined });
      const key = `${method} ${path}`;
      if (!(key in routes)) return new Response(JSON.stringify({ detail: `unmocked ${key}` }), { status: 404 });
      return new Response(JSON.stringify(routes[key]), { status: 200 });
    }),
  );
  return calls;
}

// The form itself is tested in chat-ui (custom-connector-form.test.tsx); this is its wiring to Switch.
describe("adding a custom connector", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("adds a server that takes a key only once its test passed, sending the key with it", async () => {
    const added = { slug: "custom-0a1b2c3d", name: "Acme CRM", auth_type: "api_key", status: "active" };
    const calls = answer({
      "POST /custom-connectors/icon": { icon_data_url: null },
      "POST /custom-connectors/inspect": {
        url: "https://mcp.acme.example/mcp",
        suggested_name: "Acme CRM",
        auth_type: null,
        suggested_description: "Accounts and deals.",
        icon_data_url: "data:image/png;base64,AAAA",
      },
      "POST /custom-connectors/test": {
        tools: [{ name: "update_deal", description: "", changes_data: true }],
        sign_in_ready: null,
      },
      "POST /custom-connectors": added,
    });
    const onAdded = vi.fn();
    render(<CustomConnectorDialog admin={false} workspaceName="Acme" onClose={() => {}} onAdded={onAdded} />);
    expect(screen.queryByLabelText("Name")).toBeNull();
    expect(screen.queryByRole("button", { name: "Test connector" })).toBeNull();

    fireEvent.change(screen.getByLabelText("Connector URL"), { target: { value: "https://mcp.acme.example/mcp" } });
    fireEvent.click(screen.getByRole("button", { name: "Check connector" }));
    expect(await screen.findByText(/likely takes an API key/)).toBeTruthy();
    expect((screen.getByLabelText("Name") as HTMLInputElement).value).toBe("Acme CRM");
    expect(screen.getByText("Only workspace admins can share a connector with everyone.")).toBeTruthy();

    fireEvent.change(screen.getByLabelText("API key", { selector: "input" }), { target: { value: "sk-test" } });

    expect(screen.queryByRole("button", { name: "Add connector" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Test connector" }));
    expect(await screen.findByText(/Connector works\. 1 tools\. 1 tool changes data\./)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Test connector" })).toBeNull();

    const key = screen.getByLabelText("API key", { selector: "input" });
    fireEvent.change(key, { target: { value: "sk-test2" } });
    expect(screen.getByRole("button", { name: "Test connector" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Add connector" })).toBeNull();
    fireEvent.change(key, { target: { value: "sk-test" } });
    fireEvent.click(screen.getByRole("button", { name: "Test connector" }));

    fireEvent.click(await screen.findByRole("button", { name: "Add connector" }));
    await waitFor(() => expect(onAdded).toHaveBeenCalledWith(added));
    expect(calls.find((call) => call.method === "POST" && call.path === "/custom-connectors")?.body).toEqual({
      url: "https://mcp.acme.example/mcp",
      auth_type: "api_key",
      header_name: "Authorization",
      header_prefix: "Bearer ",
      api_key: "sk-test",
      name: "Acme CRM",
      description: "Accounts and deals.",
      category: null,
      links: null,
      icon_data_url: "data:image/png;base64,AAAA",
      audience: "personal",
    });
  });

  it("shows only the error when the check fails", async () => {
    const detail = "No connector answers at this address (HTTP 404). Check the address.";
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) =>
        String(input).endsWith("/custom-connectors/inspect")
          ? new Response(JSON.stringify({ detail }), { status: 422 })
          : new Response(JSON.stringify({ icon_data_url: null }), { status: 200 }),
      ),
    );
    render(<CustomConnectorDialog admin={false} workspaceName="Acme" onClose={() => {}} onAdded={() => {}} />);

    fireEvent.change(screen.getByLabelText("Connector URL"), { target: { value: "https://example.com/nothing" } });
    fireEvent.click(screen.getByRole("button", { name: "Check connector" }));
    expect(await screen.findByText(detail)).toBeTruthy();
    expect(screen.queryByLabelText("Name")).toBeNull();
    expect(screen.queryByRole("button", { name: "Test connector" })).toBeNull();
  });
});
