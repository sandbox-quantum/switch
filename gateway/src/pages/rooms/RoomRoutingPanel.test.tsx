import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { RoomDetail } from "../../data/api";
import { answerFetch } from "../../test/answerFetch";
import RoomRoutingPanel from "./RoomRoutingPanel";

const AGENTS = [
  { id: "a1", name: "planner" },
  { id: "a2", name: "reviewer" },
];

function room(routing: NonNullable<RoomDetail["routing"]>) {
  return {
    id: "r1",
    agent_ids: ["a1", "a2"],
    auto_route: { available: true, reason: null, fallback_agent: null, fallback_agent_name: null },
    routing,
  } as RoomDetail & { routing: NonNullable<RoomDetail["routing"]> };
}

describe("RoomRoutingPanel", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("sets One agent on the room's page by the agent's name, through the routing route", async () => {
    const calls = answerFetch({
      "GET /agents": [200, AGENTS],
      "PUT /rooms/r1/routing": [
        200,
        { mode: "one_agent", agent: { id: "a2", name: "reviewer" }, source: "own", fallback_agent: null },
      ],
    });
    const onChanged = vi.fn();
    render(
      <RoomRoutingPanel
        room={room({ mode: "follow_ups", agent: null, source: "workspace_default", fallback_agent: null })}
        canWrite
        onChanged={onChanged}
      />,
    );

    await userEvent.click(screen.getByRole("radio", { name: "One agent" }));
    await userEvent.click(screen.getByRole("combobox", { name: "Agent for One agent" }));
    await userEvent.click(await screen.findByRole("option", { name: "reviewer" }));

    expect(await screen.findByText("One agent: reviewer. This room’s own choice.")).toBeTruthy();
    expect(calls.filter((call) => call.method === "PUT")).toEqual([
      { method: "PUT", path: "/rooms/r1/routing", body: { mode: "one_agent", agent: "reviewer" } },
    ]);
    expect(onChanged).toHaveBeenCalled();
  });

  it("names the triage agent for Auto-route through the auto-route route", async () => {
    const calls = answerFetch({
      "GET /agents": [200, AGENTS],
      "PUT /rooms/r1/auto-route": [
        200,
        { on: true, available: true, reason: null, fallback_agent: "a1", fallback_agent_name: "planner" },
      ],
    });
    render(
      <RoomRoutingPanel
        room={room({ mode: "auto_route", agent: null, source: "own", fallback_agent: null })}
        canWrite
        onChanged={vi.fn()}
      />,
    );

    await waitFor(() => expect(calls.some((call) => call.path === "/agents")).toBe(true));
    await userEvent.click(screen.getByRole("combobox", { name: "Triage agent" }));
    await userEvent.click(await screen.findByRole("option", { name: "planner" }));

    await waitFor(() =>
      expect(screen.getByRole("combobox", { name: "Triage agent" }).textContent).toContain("planner"),
    );
    expect(calls.filter((call) => call.method === "PUT")).toEqual([
      { method: "PUT", path: "/rooms/r1/auto-route", body: { fallback_agent: "a1" } },
    ]);
  });

  it("holds the routing for someone who may not change it", () => {
    answerFetch({ "GET /agents": [200, AGENTS] });
    render(
      <RoomRoutingPanel
        room={room({ mode: "mentions_only", agent: null, source: "own", fallback_agent: null })}
        canWrite={false}
        onChanged={vi.fn()}
      />,
    );

    expect(screen.getByRole("radio", { name: "Mentions only" }).getAttribute("aria-checked")).toBe("true");
    expect(screen.getByRole("radio", { name: "Follow-ups" }).hasAttribute("data-disabled")).toBe(true);
    expect(
      screen.getByText("Only the room’s owner, a room admin or a workspace admin can change this."),
    ).toBeTruthy();
  });
});
