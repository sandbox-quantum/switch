import type { ChatActivityItem } from "@switch-console/switch-client/contracts/activity";
import { presentTool } from "@switch-console/switch-client/model/tool-presentation";
import { describe, expect, it } from "vitest";
import { designPath, maskPasses, stepLabel } from "./steps";

function step(title: string, status = "completed"): ChatActivityItem {
  return {
    agentId: "a",
    sessionId: "s",
    turnId: "t",
    itemId: "i",
    kind: "tool-activity",
    revision: 1,
    status,
    title,
    text: "",
    commandId: null,
    roomId: "r",
    threadId: null,
    messageId: null,
    occurredAt: "2026-12-19T10:00:00Z",
    createdAt: "2026-12-19T10:00:00Z",
    updatedAt: "2026-12-19T10:00:05Z",
  };
}

const label = (title: string, state: "running" | "done" | "failed" = "done", design = null) =>
  stepLabel(step(title, state === "done" ? "completed" : state === "failed" ? "failed" : "in-progress"), presentTool(step(title), null), design, state);

describe("step labels", () => {
  it("masks a pass, whole or cut short, wherever it is", () => {
    const leaked = 'python3 /Users/sam/switch/playground/designer/publish.py --url http://localhost:8300 --pass "v1.eyJ2Ijox…" /Users/sam/agents/designer/designs/r1/';
    expect(maskPasses(leaked)).not.toContain("eyJ");
    expect(JSON.stringify(label(leaked, "failed"))).not.toContain("eyJ");
    expect(maskPasses("Bash curl -H 'Authorization: Bearer v1.eyJhIjoxfQ.c2lnbmF0dXJlc2lnbmF0dXJl'")).not.toContain("eyJ");
  });

  it("names the publish script by what it did, however the step is titled", () => {
    const bare = "python3 /Users/sam/switch/playground/designer/publish.py --url http://localhost:8300 /Users/sam/agents/designer/designs/r1/";
    expect(label(bare, "failed").verb).toBe("Publishing failed");
    expect(label(bare, "running").verb).toBe("Publishing a new version");
    expect(label(`Bash ${bare}`).verb).toBe("Published a new version");
    const design = { revision: 3, updatedAt: "2026-12-19T10:00:20Z" } as never;
    expect(label(bare, "done", design).verb).toBe("Published version 3");
  });

  it("reads paths and commands as the design's own", () => {
    expect(designPath("/Users/sam/agents/designer/designs/r1/css/site.css")).toBe("css/site.css");
    expect(designPath("/Users/sam/agents/designer/designs/r1/0f3c9a2be41d4c7f8a6b5e2d1c0b9a87/index.html")).toBe("index.html");
    expect(label("ls -la /Users/sam/agents/designer/designs/r1/")).toEqual({ verb: "Ran", subject: "ls -la" });
    expect(label("Write /Users/sam/agents/designer/designs/r1/.publish-pass").verb).toBe("Prepared to publish");
  });
});
