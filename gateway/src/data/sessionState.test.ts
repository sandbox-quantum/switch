import { afterEach, describe, expect, it, vi } from "vitest";
import type { Session, TenantMembership } from "./api";
import {
  HAND_OFF_WINDOW_MS,
  appView,
  clearPendingInvite,
  clearSignInMarks,
  dashboardLocation,
  handedOffRecently,
  markSignedOut,
  nextAfterSignIn,
  noteHandOff,
  signedOutOnPurpose,
  deliveryNotice,
  inviteTokenFrom,
  inviteUrl,
  readPendingInvite,
  storePendingInvite,
} from "./sessionState";

const acme: TenantMembership = {
  id: "t1",
  slug: "acme",
  name: "Acme",
  role: "member",
  organization_role: "member",
  organization_id: "o1",
  archived_at: null,
};

function session(overrides: Partial<Session> = {}): Session {
  return {
    user: { id: "u1", name: "Ada", email: "ada@example.com", is_operator: false },
    tenant: acme,
    tenants: [acme],
    state: "ready",
    can_create_workspace: true,
    can_add_workspace: false,
    invite_email_enabled: false,
    can_manage_connector_apps: false,
    ...overrides,
  };
}

describe("appView", () => {
  it("is signed out without a session, pending invite or not", () => {
    expect(appView(null, null)).toBe("signed_out");
    expect(appView(null, "tok")).toBe("signed_out");
  });

  it("follows the server's state when there is no pending invite", () => {
    expect(appView(session(), null)).toBe("ready");
    expect(appView(session({ state: "needs_workspace", tenant: null, tenants: [] }), null)).toBe(
      "needs_workspace",
    );
    expect(appView(session({ state: "needs_selection", tenant: null }), null)).toBe(
      "needs_selection",
    );
  });

  it("puts a pending invite ahead of every signed-in state", () => {
    for (const state of ["ready", "needs_workspace", "needs_selection"] as const) {
      expect(appView(session({ state }), "tok")).toBe("accept_invite");
    }
  });
});

describe("invite tokens", () => {
  afterEach(() => clearPendingInvite());

  it("reads a token from a full link or a bare token", () => {
    expect(inviteTokenFrom("https://switch.example.com/invite#token=abc123")).toBe("abc123");
    expect(inviteTokenFrom("  abc123  ")).toBe("abc123");
  });

  it("finds none in empty input, a link without one, or prose", () => {
    expect(inviteTokenFrom("   ")).toBeNull();
    expect(inviteTokenFrom("https://switch.example.com/invite")).toBeNull();
    expect(inviteTokenFrom("https://switch.example.com/invite?token=abc123")).toBeNull();
    expect(inviteTokenFrom("please let me in")).toBeNull();
  });

  it("builds links that keep the token out of the query string", () => {
    const link = inviteUrl("https://switch.example.com", "a+b/c=");
    expect(new URL(link).search).toBe("");
    expect(inviteTokenFrom(link)).toBe("a+b/c=");
  });

  it("keeps an invite in memory within the page if browser storage is blocked", () => {
    const sessionAccess = vi.spyOn(window, "sessionStorage", "get").mockImplementation(() => {
      throw new DOMException("Storage is blocked", "SecurityError");
    });
    try {
      storePendingInvite("fixture");
      expect(readPendingInvite()).toBe("fixture");
      clearPendingInvite();
      expect(readPendingInvite()).toBeNull();
    } finally {
      sessionAccess.mockRestore();
    }
  });

  it("keeps a pending invite in session storage until cleared", () => {
    expect(readPendingInvite()).toBeNull();
    storePendingInvite("tok");
    expect(readPendingInvite()).toBe("tok");
    clearPendingInvite();
    expect(readPendingInvite()).toBeNull();
  });
});

describe("deliveryNotice", () => {
  it("confirms a sent e-mail", () => {
    const notice = deliveryNotice("sent", "bo@example.com");
    expect(notice.severity).toBe("success");
    expect(notice.text).toContain("e-mailed to bo@example.com");
  });

  it("says plainly when nothing was sent, and why", () => {
    const off = deliveryNotice("not_configured", "bo@example.com");
    expect(off.severity).toBe("warning");
    expect(off.text).toContain("No e-mail was sent");
    expect(off.text).toContain("bo@example.com");

    const failed = deliveryNotice("failed", "bo@example.com");
    expect(failed.severity).toBe("error");
    expect(failed.text).toContain("failed");
  });

  it("just hands over the link when no address was given", () => {
    const notice = deliveryNotice("not_requested", null);
    expect(notice.severity).toBe("success");
    expect(notice.text).not.toContain("null");
  });
});

describe("sign-in marks", () => {
  afterEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
  });

  it("counts a hand-off as recent only within the window", () => {
    expect(handedOffRecently(1_000_000)).toBe(false);
    noteHandOff(1_000_000);
    expect(handedOffRecently(1_000_000 + HAND_OFF_WINDOW_MS - 1)).toBe(true);
    expect(handedOffRecently(1_000_000 + HAND_OFF_WINDOW_MS)).toBe(false);
  });

  it("keeps a sign-out across tabs until someone signs in", () => {
    markSignedOut();
    expect(window.localStorage.getItem("switch.signedOut")).not.toBeNull();
    expect(signedOutOnPurpose()).toBe(true);
    noteHandOff(1);
    clearSignInMarks();
    expect(signedOutOnPurpose()).toBe(false);
    expect(handedOffRecently(1)).toBe(false);
  });
});

describe("where signing in lands", () => {
  it("keeps a place on this dashboard, query and all", () => {
    expect(dashboardLocation("/rooms/r1?tab=documents")).toBe("/rooms/r1?tab=documents");
    expect(nextAfterSignIn("/agents/a1", "?x=1")).toBe("/agents/a1?x=1");
    expect(nextAfterSignIn("/", "")).toBeNull();
    expect(nextAfterSignIn("/login", "?next=%2Frooms")).toBeNull();
  });

  it("drops anything a browser could read as another site", () => {
    for (const value of [
      "https://evil.example/",
      "//evil.example/x",
      "/\\evil.example",
      "rooms",
      // A browser drops tabs, newlines and other control characters from an
      // address, so each of these would arrive as //evil.example.
      "/\t/evil.example",
      "/\n/evil.example",
      "/\r/evil.example",
      "/\u0000/evil.example",
      "/\u007f/evil.example",
      "",
      null,
    ]) {
      expect(dashboardLocation(value)).toBeNull();
    }
  });
});
