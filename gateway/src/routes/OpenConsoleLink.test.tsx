import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, describe, expect, it } from "vitest";
import { GET_SWITCH_CONSOLE_URL } from "../pages/templates/OpenInConsoleDialog";
import { OpenConsoleLink, consoleLinkAt } from "./OpenConsoleLink";

afterEach(cleanup);

/** Where the router ended up, for a link that opens a page here. */
function Landed() {
  const { pathname, search } = useLocation();
  return <p>landed on {`${pathname}${search}`}</p>;
}

function openAt(address: string) {
  render(
    <MemoryRouter initialEntries={[address]}>
      <Routes>
        <Route path="/open/*" element={<OpenConsoleLink />} />
        <Route path="*" element={<Landed />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("the dashboard's page for a Switch Console link", () => {
  it("reads the link an address stands for", () => {
    expect(consoleLinkAt("/open/agent/a1", "?tab=settings")).toBe(
      "switchdash://open/agent/a1?tab=settings",
    );
  });

  it("opens the page here that does the same job", () => {
    openAt("/open/agent/a1?tab=settings");
    expect(screen.getByText("landed on /chats/agents/a1?section=settings")).toBeTruthy();
  });

  it("opens a page whose name has a slash", () => {
    openAt("/open/messaging-apps/connect");
    expect(screen.getByText("landed on /settings/messaging-apps")).toBeTruthy();
  });

  it("keeps the rule a link suggests", () => {
    openAt("/open/agent-rule/a1?allow_username=sam&in_room=r1");
    expect(
      screen.getByText("landed on /chats/agents/a1?section=settings&allow_username=sam&in_room=r1"),
    ).toBeTruthy();
  });

  it("offers Switch Console for a page only Console has", () => {
    openAt("/open/settings?tab=clis-models");
    expect(screen.getByText("That page is in Switch Console")).toBeTruthy();
    expect(screen.getByRole("link", { name: "Open in Switch Console" }).getAttribute("href")).toBe(
      "switchdash://open/settings?tab=clis-models",
    );
    expect(screen.getByRole("link", { name: "Get Switch Console" }).getAttribute("href")).toBe(
      GET_SWITCH_CONSOLE_URL,
    );
  });

  it("says why a link that names no page cannot be opened", () => {
    openAt("/open/agent-rule/a1?in_room=r1");
    expect(screen.getByText("Could not open that link")).toBeTruthy();
    expect(screen.getByText("This link suggests letting nobody talk to the agent.")).toBeTruthy();
    expect(screen.queryByText(/landed on/)).toBeNull();
  });

  it("says a bare address names no page", () => {
    openAt("/open/");
    expect(screen.getByText("Could not open that link")).toBeTruthy();
    expect(screen.getByText("It doesn't name a Switch page.")).toBeTruthy();
  });
});
