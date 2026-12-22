import { describe, expect, it } from "vitest";
import { HEALTHY, NEEDS_ATTENTION, NOT_REPORTED_YET } from "./clusterFixture";
import { readClusterReport } from "./clusterReport";
import {
  EMPTY_STATE,
  accountLine,
  cards,
  costCard,
  devicesCard,
  healthCard,
  noReportYet,
  pill,
  problems,
  problemsCard,
  selfcheckCard,
  versionCard,
} from "./clusterView";

// Test names carry QA's row ids (gateway-eks-deploy-acceptance-tests-qa).

const NOW = new Date("2026-12-22T08:30:00Z");

function texts(card: { lines: { text: string }[] }): string[] {
  return card.lines.map((l) => l.text);
}

function read(body: unknown) {
  return readClusterReport(body);
}

describe("C7-1 Health card", () => {
  it("shows the four lines and the alert email as set", () => {
    const r = read(HEALTHY);
    const card = healthCard(r.health, r.deployment, r.generatedAt, NOW);
    expect(card.tone).toBe("ok");
    expect(texts(card)).toEqual([
      "Switch: Switch is answering.",
      "Devices: Devices are running.",
      "Spare devices: Spare devices are ready.",
      "Web proxy: The web proxy is working.",
      "Alert email set",
    ]);
    expect(card.footer).toMatch(/^Checked /);
  });

  it("turns each reason code into words, and the card takes the worst line", () => {
    const r = read(NEEDS_ATTENTION);
    const card = healthCard(r.health, r.deployment, r.generatedAt, NOW);
    expect(card.tone).toBe("critical");
    expect(texts(card)).toContain("Devices: A device someone is using isn't running.");
    expect(texts(card)).toContain("Spare devices: No spare devices are ready, so first starts are slow.");
    expect(texts(card)).toContain("Web proxy: The self-check found a problem with the web proxy.");
  });

  it("W-1 says the alert email is not set, never an address", () => {
    const r = read(NOT_REPORTED_YET);
    const card = healthCard(r.health, r.deployment, r.generatedAt, NOW);
    expect(texts(card)).toContain("Alert email not set. See How to update.");
    expect(JSON.stringify(card)).not.toMatch(/@/);
  });

  it("an unknown reason code reads as the state, not the code", () => {
    const r = read({ ...HEALTHY, health: { state: "warning", lines: { server: { state: "warning", reason: "new_code" } } } });
    const card = healthCard(r.health, r.deployment, r.generatedAt, NOW);
    expect(texts(card)[0]).toBe("Switch: Needs a look.");
    expect(texts(card)[1]).toBe("Devices: Not reported yet.");
  });
});

describe("W-2 the pill", () => {
  it("is Healthy, Needs attention, or not reported", () => {
    expect(pill(read(HEALTHY), NOW)).toEqual({ tone: "ok", label: "Healthy" });
    expect(pill(read(NEEDS_ATTENTION), NOW)).toEqual({ tone: "critical", label: "Needs attention" });
    expect(pill(read({ ...HEALTHY, health: { ...HEALTHY.health, state: "warning" } }), NOW)).toEqual({
      tone: "warning",
      label: "Check",
    });
    // Only a warning on the Problems card: amber, not Healthy.
    expect(pill(read({ ...HEALTHY, deployment: { ...HEALTHY.deployment, alert_target_set: false } }), NOW).label).toBe("Check");
    expect(
      pill(read({ ...NOT_REPORTED_YET, deployment: { ...NOT_REPORTED_YET.deployment, alert_target_set: true } }), NOW).label,
    ).toBe("Not reported yet");
    expect(pill(read({}), NOW).label).toBe("Not reported yet");
  });

  it("C11-1 / W-2 a failed check the health lines don't cover still makes it Needs attention", () => {
    const r = read({
      ...HEALTHY,
      selfcheck: {
        state: "fail",
        ran_at: "2026-12-22T08:12:00Z",
        failed: [{ check: "boxes: sandbox runtime", reason: "" }],
        results: [
          { check: "boxes: box operator", state: "pass", reason: "1/1 ready" },
          { check: "boxes: sandbox runtime", state: "fail", reason: "" },
        ],
      },
    });
    expect(problems(r, NOW).map((p) => p.text)).toEqual(["Self-check: boxes: sandbox runtime failed."]);
    expect(pill(r, NOW)).toEqual({ tone: "critical", label: "Needs attention" });
  });

  it("the empty state shows until the cluster reports", () => {
    expect(noReportYet(read(NOT_REPORTED_YET))).toBe(true);
    expect(noReportYet(read({}))).toBe(true);
    expect(noReportYet(read(HEALTHY))).toBe(false);
    expect(EMPTY_STATE).toBe("Your cluster hasn't reported yet. It appears here a few minutes after install.");
  });
});

describe("C14a / W-1 the account line", () => {
  it("shows the alias and the last 4 digits", () => {
    expect(accountLine(read(HEALTHY).deployment)).toBe("AWS account acme-switch (…9012) · eu-west-2");
  });

  it("shows the last 4 alone without an alias", () => {
    expect(accountLine(read(NOT_REPORTED_YET).deployment)).toBe("AWS account …9012 · eu-west-2");
  });

  it("C14-2 never shows a full account id, whatever is sent", () => {
    const r = read({
      ...HEALTHY,
      deployment: { aws_account_alias: "123456789012", aws_account_last4: "123456789012", region: "eu-west-2" },
    });
    const line = accountLine(r.deployment) ?? "";
    expect(line).not.toMatch(/\d{5,}/);
    expect(line).toBe("eu-west-2");
    expect(accountLine(read({ ...HEALTHY, deployment: { aws_account_alias: "acme-123456789012" } }).deployment)).toBeNull();
  });
});

describe("C8-1 Version card", () => {
  it("shows release names and the update mode", () => {
    const card = versionCard(read(HEALTHY).version);
    expect(texts(card)).toEqual(["Switch 0.9.0", "Cloud devices 0.9.0", "Updates: pinned (you choose when)"]);
  });

  it("never shows a digest", () => {
    const card = versionCard(
      read({ ...HEALTHY, version: { core: "x@sha256:" + "a".repeat(64), box_image: "a".repeat(64), update_mode: "automatic" } }).version,
    );
    expect(texts(card)).toEqual(["Switch not reported", "Cloud devices not reported", "Updates: automatic"]);
  });

  it("C12-1 says when the devices' update is paused", () => {
    const card = versionCard(read({ ...HEALTHY, version: { ...HEALTHY.version, rollout: { target: "0.9.1", stage: "canary", blocked: ["x"] } } }).version);
    expect(texts(card)).toContain("Cloud devices updating to 0.9.1 (canary)");
    expect(texts(card)).toContain("The cloud devices' update is paused.");
    expect(card.tone).toBe("warning");
  });
});

describe("C9-1 Devices card", () => {
  it("shows use, spares and the limits, with how to change them", () => {
    const card = devicesCard(read(HEALTHY).devices);
    expect(texts(card)).toEqual([
      "9 in use · 3 asleep · 5 spare",
      "Most devices allowed: 60",
      "Devices per person: 3",
      "Device capacity: 3 of 3 ready",
    ]);
    expect(card.footer).toMatch(/re-running the install/);
    expect(JSON.stringify(card)).not.toMatch(/busiest/i);
  });

  it("C13-1 an older operator's missing field reads not reported, never 0", () => {
    const card = devicesCard(read({ ...HEALTHY, devices: { live: 2 } }).devices);
    expect(texts(card)[0]).toBe("2 in use · not reported asleep · not reported spare");
    expect(texts(card)[1]).toBe("Most devices allowed: not reported");
    expect(card.lines.map((l) => l.tone)).toEqual(["unknown", "unknown", "unknown"]);
  });
});

describe("C10-1 Cost card", () => {
  it("shows month to date and the forecast", () => {
    const card = costCard(read(HEALTHY).cost, NOW);
    expect(texts(card)).toEqual(["About $1,240 so far this month", "Estimate for the month: ~$1,900"]);
    expect(card.footer).toMatch(/^From your AWS billing · updated /);
  });

  it("a whole-account cost says so in its title and tag, the figure grey, and no forecast", () => {
    const card = costCard(
      read({ ...HEALTHY, cost: { ...HEALTHY.cost, state: "account_wide", note: "account_wide" } }).cost,
      NOW,
    );
    expect(card.title).toContain("whole AWS account");
    expect(card.tag).toBe("Not just Switch");
    expect(texts(card)).toEqual([
      "$1,240 so far this month",
      "This is everything billed to this AWS account. To see Switch's cost on its own, turn on the switch:deployment cost tag in AWS Billing. Switch's figure then appears here within 24 hours.",
    ]);
    expect(card.lines[0].style).toBe("secondary");
    expect(card.lines.some((l) => l.style === "headline")).toBe(false);
    expect(card.lines.every((l) => l.tone !== "ok")).toBe(true);
    expect(JSON.stringify(card)).not.toMatch(/Estimate|1,900/);
    expect(card.footer).toBe("From your AWS billing · updated daily");
  });

  it("only Switch's own cost gets the headline figure", () => {
    const card = costCard(read(HEALTHY).cost, NOW);
    expect(card.title).toBe("Cost");
    expect(card.lines[0].style).toBe("headline");
  });

  it("unavailable says why and never shows $0, even if 0.0 is sent", () => {
    for (const sent of [null, 0, 0.0]) {
      const card = costCard(
        read({ ...HEALTHY, cost: { state: "unavailable", month_to_date_usd: sent, forecast_usd: sent, note: "not_connected" } }).cost,
        NOW,
      );
      expect(texts(card)[0]).toBe("Cost isn't connected yet.");
      expect(texts(card)).toContain("The install hasn't given Switch permission to read your AWS cost.");
      expect(JSON.stringify(card)).not.toMatch(/\$/);
    }
  });

  it("loading, before the first reading, says so and never shows $0", () => {
    const card = costCard(
      read({ ...HEALTHY, cost: { state: "unavailable", month_to_date_usd: null, forecast_usd: null, note: "loading" } }).cost,
      NOW,
    );
    expect(texts(card)).toEqual(["Cost is loading…"]);
    expect(JSON.stringify(card)).not.toMatch(/\$|connected/);
  });

  it("an ok state with no amount is treated as unavailable", () => {
    const card = costCard(read({ ...HEALTHY, cost: { state: "ok", month_to_date_usd: null } }).cost, NOW);
    expect(JSON.stringify(card)).not.toMatch(/\$/);
  });
});

describe("C11-1 Self-check card", () => {
  it("passes", () => {
    const card = selfcheckCard(read(HEALTHY).selfcheck, NOW);
    expect(card.tone).toBe("ok");
    expect(texts(card)[0]).toBe("Every check passed");
  });

  it("lists each failed check with its reason", () => {
    const card = selfcheckCard(read(NEEDS_ATTENTION).selfcheck, NOW);
    expect(card.tone).toBe("critical");
    expect(texts(card)).toContain("boxes: claimed devices: 1 not running after 2 minutes");
  });

  it("never run says how to run one", () => {
    const card = selfcheckCard(read(NOT_REPORTED_YET).selfcheck, NOW);
    expect(texts(card)).toEqual(["No self-check has reported yet.", "Run one from a terminal: ./selfcheck.sh all"]);
  });

  it("with every check's result, counts the passes and keeps WARN and INFO visible", () => {
    const r = read({
      ...HEALTHY,
      selfcheck: {
        state: "pass",
        ran_at: "2026-12-22T08:12:00Z",
        failed: [],
        results: [
          { check: "boxes: box operator", state: "pass", reason: "1/1 ready" },
          { check: "boxes: spare devices", state: "warn", reason: "1 ready to hand out (at least 2 wanted)" },
          { check: "boxes: node autoscaler", state: "info", reason: "not installed" },
          { check: "boxes: web proxy (squid)", state: "pass", reason: "1/1 ready" },
        ],
      },
    });
    const card = selfcheckCard(r.selfcheck, NOW);
    expect(texts(card).slice(0, 3)).toEqual([
      "2 of 4 checks passed",
      "Warning: boxes: spare devices: 1 ready to hand out (at least 2 wanted)",
      "Note: boxes: node autoscaler: not installed",
    ]);
    expect(card.tone).toBe("warning");
    expect(card.details).toHaveLength(4);
    expect(problems(r, NOW).map((p) => p.text)).toEqual(["Self-check: boxes: spare devices warned."]);
  });

  it("a failing result is red, first, and in Problems", () => {
    const r = read({
      ...HEALTHY,
      selfcheck: {
        state: "fail",
        ran_at: "2026-12-22T08:12:00Z",
        failed: [{ check: "boxes: claimed devices", reason: "1 not running" }],
        results: [
          { check: "boxes: box operator", state: "info", reason: "" },
          { check: "boxes: claimed devices", state: "fail", reason: "1 not running" },
        ],
      },
    });
    const card = selfcheckCard(r.selfcheck, NOW);
    expect(card.tone).toBe("critical");
    expect(texts(card)[1]).toBe("Failed: boxes: claimed devices: 1 not running");
    expect(problems(r, NOW).map((p) => p.text)).toEqual(["Self-check: boxes: claimed devices failed."]);
  });

  it("a result older than 2 hours is stale", () => {
    const card = selfcheckCard(read({ ...HEALTHY, selfcheck: { state: "pass", ran_at: "2026-12-22T06:00:00Z" } }).selfcheck, NOW);
    expect(card.tone).toBe("warning");
    expect(texts(card).some((t) => t.startsWith("Stale"))).toBe(true);
  });
});

describe("C12-1 Problems card", () => {
  it("is empty when all is well", () => {
    expect(problems(read(HEALTHY), NOW)).toEqual([]);
  });

  it("lists every amber or red item with what to do, worst first", () => {
    const found = problems(read(NEEDS_ATTENTION), NOW);
    expect(found.map((p) => p.text)).toEqual([
      "Devices: A device someone is using isn't running.",
      "Spare devices: No spare devices are ready, so first starts are slow.",
      "The cluster's report to Switch is late.",
      "Self-check: boxes: claimed devices failed.",
      "Web proxy: The self-check found a problem with the web proxy.",
    ]);
    expect(found.every((p) => p.action.length > 0)).toBe(true);
  });

  it("W-1 alerts read in plain words with their code apart, and point at the alert email only once one is set", () => {
    const body = (set: boolean) => ({
      ...HEALTHY,
      deployment: { ...HEALTHY.deployment, alert_target_set: set },
      health: {
        ...HEALTHY.health,
        state: "critical",
        alerts: [
          { id: "A4", severity: "critical", count: 1, since: "2026-12-22T14:54:00Z" },
          { id: "A6", severity: "critical", count: 4, since: "2026-12-22T10:38:00Z" },
          { id: "A99", severity: "warning", count: 1, since: "2026-12-22T10:38:00Z" },
        ],
      },
    });
    const unset = problems(read(body(false)), NOW).filter((p) => p.code !== undefined);
    expect(unset.map((p) => [p.text, p.code])).toEqual([
      ["One of the cluster's computers is low on memory or can't be read.", "A4"],
      ["A Switch service is running fewer copies than it should.", "A6, 4 open"],
      ["An alert is open.", "A99"],
    ]);
    expect(unset.every((p) => p.action === "Details: run ./selfcheck.sh all")).toBe(true);
    const set = problems(read(body(true)), NOW).filter((p) => p.code !== undefined);
    expect(set[0].action).toBe("Details: run ./selfcheck.sh all. Your alert email has more.");
    const card = problemsCard(read(body(false)), NOW);
    expect(card.lines.find((l) => l.code === "A4")?.text).not.toMatch(/A4/);
  });

  it("W-3 fact cards (Version, Devices, Cost) carry no icons; Health, Self-check and Problems do", () => {
    const all = cards(read(HEALTHY), NOW);
    expect(all.filter((c) => c.icons === false).map((c) => c.title)).toEqual(["Version", "Devices", "Cost"]);
  });

  it("includes an unset alert email", () => {
    expect(problems(read(NOT_REPORTED_YET), NOW).map((p) => p.text)).toContain("Alert email not set.");
  });
});

describe("C13-1 cards fail on their own", () => {
  it("each missing section says it couldn't be read, and the rest still show", () => {
    for (const section of ["health", "version", "devices", "cost", "selfcheck"] as const) {
      const body: Record<string, unknown> = { ...HEALTHY };
      body[section] = "garbage";
      const all = cards(read(body), NOW);
      expect(all).toHaveLength(6);
      expect(all.filter((c) => c.unreadable).length).toBe(1);
      expect(all.find((c) => c.unreadable)?.lines[0].text).toMatch(/^Couldn't read /);
    }
  });

  it("an empty answer gives six cards and no crash", () => {
    expect(cards(read(null), NOW)).toHaveLength(6);
  });
});

describe("C14-2 nothing personal reaches the page", () => {
  it("drops free text with an e-mail or a host the answer shouldn't carry", () => {
    const r = read({
      ...HEALTHY,
      health: { ...HEALTHY.health, lines: { server: { state: "warning", reason: "ada@example.com" } } },
    });
    expect(JSON.stringify(cards(r, NOW))).not.toMatch(/@/);
  });
});

describe("Core's own answer shape (ClusterView in cluster_dashboard.py)", () => {
  it("reads pydantic's datetimes and a missing cluster report (nodes: null)", () => {
    const body = {
      ...HEALTHY,
      generated_at: "2026-12-22T08:12:00.123456Z",
      devices: { ...HEALTHY.devices, nodes: null },
      health: { ...HEALTHY.health, alerts: [{ id: "A12", severity: "warning", count: 1, since: "2026-12-22T07:50:00+00:00" }] },
      selfcheck: { state: "pass", ran_at: "2026-12-22T08:12:00+00:00", failed: [], results: [] },
    };
    const r = read(body);
    expect(r.devices?.nodesBox).toBeNull();
    expect(texts(devicesCard(r.devices))).toHaveLength(3);
    expect(r.health?.alerts.map((a) => a.id)).toEqual(["A12"]);
    expect(healthCard(r.health, r.deployment, r.generatedAt, NOW).footer).toMatch(/^Checked /);
    // An empty results list reads as the older summary, not "0 of 0 passed".
    expect(texts(selfcheckCard(r.selfcheck, NOW))[0]).toBe("Every check passed");
  });
});
