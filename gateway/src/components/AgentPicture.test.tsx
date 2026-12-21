// @vitest-environment jsdom
import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import AgentPicture from "./AgentPicture";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("AgentPicture", () => {
  it("shows an already-complete cached image immediately without waiting for onLoad", () => {
    vi.spyOn(HTMLImageElement.prototype, "complete", "get").mockReturnValue(true);
    vi.spyOn(HTMLImageElement.prototype, "naturalWidth", "get").mockReturnValue(32);

    const { container } = render(
      <AgentPicture
        name="Ada Lovelace"
        iconUrl="https://avatars.example/cached.png"
        size={32}
        thirdParty={true}
      />,
    );

    const img = container.querySelector("img");
    expect(img).not.toBeNull();
    expect(img?.className).not.toContain("opacity-0");
    expect(container.textContent).toBe("");
  });
});
