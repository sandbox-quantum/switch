import { QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Controller } from "../../data/management";
import { answer } from "../../test/signedIn";
import { DeviceLoginForm, providersQueryClient, signsInWithBrowser } from "./DeviceProviders";

function cloudBox(extra: Partial<Controller> = {}): Controller {
  return {
    id: "cloud-1",
    name: "cloud-1",
    description: null,
    kind: "ec2",
    platform: null,
    version: null,
    state: "online",
    last_seen_at: null,
    connection: null,
    status: null,
    release: null,
    assignment_revision: 1,
    created_at: "2026-11-01T10:00:00Z",
    revoked_at: null,
    can_edit: true,
    can_remove: true,
    public_key: { alg: "X25519", key: "AAAA", key_id: "k1" },
    browser_sign_in: false,
    ...extra,
  };
}

function renderForm(device: Controller, provider: string) {
  render(
    <QueryClientProvider client={providersQueryClient}>
      <DeviceLoginForm device={device} provider={provider} providerName={provider} onClose={() => {}} />
    </QueryClientProvider>,
  );
}

describe("DeviceLoginForm on Switch Cloud", () => {
  beforeEach(() => {
    vi.stubGlobal("isSecureContext", true);
  });

  afterEach(() => {
    cleanup();
    providersQueryClient.clear();
    vi.unstubAllGlobals();
  });

  it.each(["cursor", "antigravity"])(
    "starts a browser sign-in for %s on a cloud box that has not reported yet",
    async (provider) => {
      const calls = answer({
        [`POST /management/controllers/cloud-1/provider-logins/${provider}/browser`]: [
          200,
          { operation: { id: "op1" } },
        ],
        "GET /management/operations": [200, []],
      });
      renderForm(cloudBox(), provider);

      fireEvent.click(screen.getByRole("button", { name: "Start sign-in" }));

      await vi.waitFor(() =>
        expect(calls.some((call) => call.method === "POST" && call.path.endsWith(`/${provider}/browser`))).toBe(true),
      );
    },
  );

  it("says why the box can't be signed in, rather than showing nothing", () => {
    renderForm(
      cloudBox({ status: { providers: [] } as unknown as Controller["status"], browser_sign_in: false }),
      "cursor",
    );

    expect(screen.queryByRole("button", { name: "Start sign-in" })).toBeNull();
    expect(screen.getByRole("note").textContent).toBe("Update this machine to sign in with a browser.");
  });

  it("shows the server's reason when the sign-in can't start", async () => {
    answer({
      "POST /management/controllers/cloud-1/provider-logins/cursor/browser": [
        409,
        { error: { code: "validation_error", message: "This machine is still starting. Try again in a moment." } },
      ],
    });
    renderForm(cloudBox(), "cursor");

    fireEvent.click(screen.getByRole("button", { name: "Start sign-in" }));

    expect((await screen.findByRole("alert")).textContent).toContain("still starting");
  });
});

describe("signsInWithBrowser", () => {
  it("takes a cloud box that has not reported yet to sign in through a browser, as Switch's image does", () => {
    expect(signsInWithBrowser(cloudBox())).toBe(true);
  });

  it("goes by what any other device said", () => {
    const status = { providers: [] } as unknown as Controller["status"];
    expect(signsInWithBrowser(cloudBox({ status, browser_sign_in: false }))).toBe(false);
    expect(signsInWithBrowser(cloudBox({ status, browser_sign_in: true }))).toBe(true);
    expect(signsInWithBrowser(cloudBox({ kind: "daemon", browser_sign_in: false }))).toBe(false);
  });
});
