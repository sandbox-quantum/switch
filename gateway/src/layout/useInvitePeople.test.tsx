import { cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { answerFetch } from "../test/answerFetch";
import { useInvitePeople } from "./useInvitePeople";

const auth = vi.hoisted(() => ({
  administersWorkspace: true,
  administersOrganization: false,
  membersFromDirectory: false,
}));

vi.mock("../data/AuthContext", () => ({
  useAuth: () => ({
    session: {
      user: { id: "u1" },
      tenant: { id: "t1", name: "Default", organization_id: "o1" },
      invite_email_enabled: true,
    },
    capabilities: { ...auth },
  }),
}));

function organization(overrides: Record<string, unknown>) {
  return {
    id: "o1",
    slug: "acme",
    name: "Acme",
    role: "org_admin",
    members_from_directory: true,
    directory_takes_changes: true,
    administers: true,
    can_manage_members: true,
    ...overrides,
  };
}

describe("useInvitePeople", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    Object.assign(auth, { administersWorkspace: true, administersOrganization: false, membersFromDirectory: false });
  });

  it("lets a workspace admin invite to the workspace", () => {
    const calls = answerFetch({});
    const { result } = renderHook(() => useInvitePeople());

    expect(result.current.canInvite).toBe(true);
    expect(result.current.target).toBe("Default");
    expect(calls).toEqual([]);
  });

  it("does not let a workspace member invite", () => {
    auth.administersWorkspace = false;
    answerFetch({});
    const { result } = renderHook(() => useInvitePeople());

    expect(result.current.canInvite).toBe(false);
  });

  it("lets an org admin of a directory-linked organization invite to the organization", async () => {
    Object.assign(auth, { administersOrganization: true, membersFromDirectory: true });
    answerFetch({ "GET /organizations/current": [200, organization({})] });
    const { result } = renderHook(() => useInvitePeople());

    await waitFor(() => expect(result.current.canInvite).toBe(true));
    expect(result.current.target).toBe("Acme");
  });

  it("does not let a workspace admin invite where the members come from a directory", () => {
    auth.membersFromDirectory = true;
    const calls = answerFetch({});
    const { result } = renderHook(() => useInvitePeople());

    expect(result.current.canInvite).toBe(false);
    expect(calls).toEqual([]);
  });

  it("offers no invite where the directory does not take changes made in Switch", async () => {
    Object.assign(auth, { administersOrganization: true, membersFromDirectory: true });
    const calls = answerFetch({
      "GET /organizations/current": [200, organization({ directory_takes_changes: false })],
    });
    const { result } = renderHook(() => useInvitePeople());

    await waitFor(() => expect(calls).toHaveLength(1));
    expect(result.current.canInvite).toBe(false);
  });
});
