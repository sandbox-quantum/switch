import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import {
  chatsLocation,
  chatsScope,
  forgetChatsLocation,
  rememberChatsLocation,
  rememberedChatsLocation,
  useChatsLanding,
} from "./chatsLanding";

afterEach(() => window.localStorage.clear());

const here = chatsScope("user-1", "workspace-1")!;

describe("chatsScope", () => {
  it("keeps nothing until both the person and the workspace are known", () => {
    expect(chatsScope(undefined, "workspace-1")).toBeNull();
    expect(chatsScope("user-1", undefined)).toBeNull();
  });

  it("tells workspaces and people apart", () => {
    expect(chatsScope("user-1", "workspace-2")).not.toBe(here);
    expect(chatsScope("user-2", "workspace-1")).not.toBe(here);
  });
});

describe("chatsLocation", () => {
  it("keeps what is open, as it was addressed", () => {
    expect(chatsLocation("/chats/agents/a1", "?chat=%21c1%3Ahost")).toBe("/chats/agents/a1?chat=%21c1%3Ahost");
    expect(chatsLocation("/chats/rooms/r1", "")).toBe("/chats/rooms/r1");
    expect(chatsLocation("/chats/agents/a1", "?section=settings")).toBe("/chats/agents/a1?section=settings");
  });

  it("drops the parameters acted on once", () => {
    expect(chatsLocation("/chats", "?tab=rooms&new=room")).toBe("/chats");
    expect(chatsLocation("/chats/agents/a1", "?tab=rooms&room=r1")).toBe("/chats/agents/a1?room=r1");
  });
});

describe("the remembered Chats location", () => {
  it("is Chats itself until something is open there", () => {
    expect(rememberedChatsLocation(here)).toBe("/chats");
    expect(rememberedChatsLocation(null)).toBe("/chats");
  });

  it("is the last place open in Chats, in that workspace only", () => {
    rememberChatsLocation(here, "/chats/agents/a1", "?chat=c1");
    expect(rememberedChatsLocation(here)).toBe("/chats/agents/a1?chat=c1");
    expect(rememberedChatsLocation(chatsScope("user-1", "workspace-2"))).toBe("/chats");
  });

  it("goes back to Chats itself once forgotten", () => {
    rememberChatsLocation(here, "/chats/agents/gone", "");
    forgetChatsLocation(here);
    expect(rememberedChatsLocation(here)).toBe("/chats");
  });

  it("is followed by whoever shows it", () => {
    const { result } = renderHook(() => useChatsLanding(here));
    expect(result.current).toBe("/chats");
    act(() => rememberChatsLocation(here, "/chats/rooms/r1", ""));
    expect(result.current).toBe("/chats/rooms/r1");
    act(() => forgetChatsLocation(here));
    expect(result.current).toBe("/chats");
  });
});
