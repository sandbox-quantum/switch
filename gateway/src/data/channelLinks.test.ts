import { afterEach, describe, expect, it, vi } from "vitest";
import { linkTargetFor, openChannelLink } from "./channelLinks";

describe("linkTargetFor", () => {
  it("opens a web page in a new tab", () => {
    expect(linkTargetFor("https://discord.com/channels/1/2")).toEqual({
      href: "https://discord.com/channels/1/2",
      target: "_blank",
      rel: "noopener noreferrer",
    });
  });

  it("keeps a desktop app's link in this tab", () => {
    // A new tab would be left behind empty once the app takes the link.
    expect(linkTargetFor("discord://-/channels/1/2")).toEqual({ href: "discord://-/channels/1/2" });
  });
});

describe("openChannelLink", () => {
  afterEach(() => vi.restoreAllMocks());

  it("hands a Discord channel to the Discord app, not the browser", () => {
    const assign = vi.fn();
    vi.spyOn(window, "location", "get").mockReturnValue({ ...window.location, assign });
    const open = vi.spyOn(window, "open").mockReturnValue(null);

    openChannelLink("https://discord.com/channels/1/2");

    expect(assign).toHaveBeenCalledWith("discord://-/channels/1/2");
    expect(open).not.toHaveBeenCalled();
  });

  it("opens a link no app has its own form of in a new tab", () => {
    const open = vi.spyOn(window, "open").mockReturnValue(null);

    openChannelLink("https://matrix.to/#/!room:example.com");

    expect(open).toHaveBeenCalledWith("https://matrix.to/#/!room:example.com", "_blank", "noopener,noreferrer");
  });
});
