import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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

    fireEvent.change(screen.getByLabelText(/Connector URL/), { target: { value: "https://mcp.acme.example/mcp" } });
    fireEvent.click(screen.getByRole("button", { name: "Check MCP server" }));
    expect(await screen.findByText(/likely takes an API key/)).toBeTruthy();
    expect((screen.getByLabelText(/^Name/) as HTMLInputElement).value).toBe("Acme CRM");
    expect(screen.getByText("Only workspace admins can share a connector with everyone.")).toBeTruthy();

    fireEvent.change(screen.getByLabelText(/^API key/), { target: { value: "sk-test" } });
    fireEvent.change(screen.getByLabelText(/^Description/), { target: { value: "Accounts and deals." } });
    fireEvent.mouseDown(screen.getByRole("combobox", { name: /Category/ }));
    fireEvent.click(within(await screen.findByRole("listbox")).getByRole("option", { name: "CRM" }));

    const add = screen.getByRole("button", { name: "Add connector" }) as HTMLButtonElement;
    expect(add.disabled).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "Test connector" }));
    expect(await screen.findByText(/Connector works\. 1 tools\. 1 tool changes data\./)).toBeTruthy();
    expect(add.disabled).toBe(false);

    fireEvent.click(add);
    await waitFor(() => expect(onAdded).toHaveBeenCalledWith(added));
    expect(calls.find((call) => call.method === "POST" && call.path === "/custom-connectors")?.body).toEqual({
      url: "https://mcp.acme.example/mcp",
      auth_type: "api_key",
      header_name: "Authorization",
      header_prefix: "Bearer ",
      api_key: "sk-test",
      name: "Acme CRM",
      description: "Accounts and deals.",
      category: "CRM",
      links: null,
      icon_data_url: "data:image/png;base64,AAAA",
      audience: "personal",
    });
  });

  it("drops a test result that comes back after the address changed", async () => {
    let release: (response: Response) => void = () => {};
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) =>
        String(input).endsWith("/custom-connectors/test")
          ? new Promise<Response>((resolve) => {
              release = resolve;
            })
          : new Response(JSON.stringify({ icon_data_url: null }), { status: 200 }),
      ),
    );
    render(<CustomConnectorDialog admin={false} workspaceName="Acme" onClose={() => {}} onAdded={() => {}} />);
    fireEvent.change(screen.getByLabelText(/Connector URL/), { target: { value: "https://mcp.acme.example/mcp" } });
    fireEvent.click(screen.getByRole("button", { name: "None" }));
    fireEvent.change(screen.getByLabelText(/^Description/), { target: { value: "Public tools." } });
    fireEvent.mouseDown(screen.getByRole("combobox", { name: /Category/ }));
    fireEvent.click(within(await screen.findByRole("listbox")).getByRole("option", { name: "CRM" }));

    fireEvent.click(screen.getByRole("button", { name: "Test connector" }));
    fireEvent.change(screen.getByLabelText(/Connector URL/), { target: { value: "https://mcp.other.example/mcp" } });
    release(new Response(JSON.stringify({ tools: [], sign_in_ready: null }), { status: 200 }));

    await waitFor(() => expect((screen.getByRole("button", { name: "Test connector" }) as HTMLButtonElement).disabled).toBe(false));
    expect(screen.queryByText(/Connector works/)).toBeNull();
    expect((screen.getByRole("button", { name: "Add connector" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("refuses an icon that is too big, before anything is sent", async () => {
    answer({});
    render(<CustomConnectorDialog admin workspaceName="Acme" onClose={() => {}} onAdded={() => {}} />);
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    const big = new File([new Uint8Array(64 * 1024 + 1)], "icon.png", { type: "image/png" });
    fireEvent.change(input, { target: { files: [big] } });
    expect((await screen.findByRole("alert")).textContent).toBe("That image is 65 KB. Use one of 64 KB or less.");
  });
});
