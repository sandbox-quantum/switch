import { expect, test } from "vitest";
import { ALL_ROOMS, filterRooms, heldPlace, IN_SWITCH, roomApps } from "./roomFilter";

const rooms = [
  { name: "Design review", bridgeType: null },
  { name: "incident-42", bridgeType: "slack" },
  { name: "Design system", bridgeType: "slack" },
  { name: "raid", bridgeType: "discord" },
];

test("lists each messaging app once", () => {
  expect(roomApps(rooms)).toEqual(["slack", "discord"]);
});

test("filters by where the conversation is", () => {
  expect(filterRooms(rooms, "", ALL_ROOMS)).toHaveLength(4);
  expect(filterRooms(rooms, "", IN_SWITCH).map((room) => room.name)).toEqual(["Design review"]);
  expect(filterRooms(rooms, "", "slack").map((room) => room.name)).toEqual(["incident-42", "Design system"]);
});

test("filters by name in any case, together with the place", () => {
  expect(filterRooms(rooms, " design ", ALL_ROOMS).map((room) => room.name)).toEqual([
    "Design review",
    "Design system",
  ]);
  expect(filterRooms(rooms, "DESIGN", "slack").map((room) => room.name)).toEqual(["Design system"]);
});

test("a remembered place with no room left falls back to every room", () => {
  expect(heldPlace(rooms, "slack")).toBe("slack");
  expect(heldPlace(rooms, "teams")).toBe(ALL_ROOMS);
  expect(heldPlace([{ name: "a", bridgeType: "slack" }], IN_SWITCH)).toBe(ALL_ROOMS);
  expect(heldPlace(rooms, null)).toBe(ALL_ROOMS);
});
