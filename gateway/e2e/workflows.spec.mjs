/**
 * Playwright E2E suite for Switch Workflows (Spotlight Canvas).
 *
 * Verifies the complete end-to-end flow against a live local Switch Core +
 * Gateway Web stack with video + trace + screenshot proof artifacts:
 *   1. Sign in -> navigate to /workflows via the left rail
 *   2. Spotlight Entry View with 2 official flagship starters + Blank board
 *   3. Create 2-room PagerDuty & Incident Response draft
 *   4. Verify Read-only account ceiling lock on Datadog ConnectorLogoOrb
 *   5. Inspect Agent, Skill, and Document popovers + live Compiled Template v2 YAML
 *   6. Run SEV-1 sample event in Sandbox Room, verify cross-room handoff, and Sweep clean
 *   7. Verify Go Live blocks when PagerDuty is unconnected, then promotes with
 *      Save as Team Template once connected (Private-only badge + runtime disclosure)
 *   8. Fork Sandbox from Live workflow and Apply changes back to Live
 *
 * Environment variables:
 *   GATEWAY_URL           (default: http://127.0.0.1:5174)
 *   E2E_EMAIL             (required: local test account email)
 *   E2E_PASSWORD          (required: local test account password)
 *   PLAYWRIGHT_OUT_DIR    (default: ./e2e-artifacts)
 *   PLAYWRIGHT_MODULE     (optional path to playwright index.js)
 *   SEED_PAGERDUTY_CMD    (optional shell command to mark pagerduty connected before Go Live)
 */

import assert from "node:assert/strict";
import { execSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";

const GATEWAY_URL = (process.env.GATEWAY_URL || "http://127.0.0.1:5174").replace(/\/$/, "");
const E2E_EMAIL = process.env.E2E_EMAIL;
const E2E_PASSWORD = process.env.E2E_PASSWORD;
const OUT_DIR = path.resolve(process.env.PLAYWRIGHT_OUT_DIR || "./e2e-artifacts");
const SHOTS_DIR = path.join(OUT_DIR, "screenshots");
const SEED_PAGERDUTY_CMD = process.env.SEED_PAGERDUTY_CMD || "";

if (!E2E_EMAIL || !E2E_PASSWORD) {
  throw new Error("E2E_EMAIL and E2E_PASSWORD environment variables are required.");
}

fs.mkdirSync(SHOTS_DIR, { recursive: true });

const pwModulePath = process.env.PLAYWRIGHT_MODULE || "playwright";
const pwMod = await import(pwModulePath);
const chromium = pwMod.chromium || pwMod.default?.chromium;
if (!chromium) {
  throw new Error(`Could not resolve chromium export from ${pwModulePath}`);
}

async function run() {
  const browser = await chromium.launch({ headless: true });
  const context = await browser.newContext({
    viewport: { width: 1440, height: 920 },
    recordVideo: { dir: OUT_DIR, size: { width: 1440, height: 920 } },
  });
  await context.tracing.start({ screenshots: true, snapshots: true, sources: true });

  const page = await context.newPage();
  const consoleErrors = [];
  const pageErrors = [];
  page.on("console", (msg) => {
    if (msg.type() === "error") consoleErrors.push(msg.text());
  });
  page.on("pageerror", (err) => pageErrors.push(String(err)));

  try {
    // 1. Sign in via real Gateway auth cookie
    await page.goto(`${GATEWAY_URL}/login`, { waitUntil: "domcontentloaded" });
    const loginStatus = await page.evaluate(
      async ({ email, password }) => {
        const res = await fetch("/gateway/auth/login", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ email, password }),
        });
        return { status: res.status, text: await res.text() };
      },
      { email: E2E_EMAIL, password: E2E_PASSWORD },
    );
    assert.equal(
      loginStatus.status,
      200,
      `Gateway login failed (${loginStatus.status}): ${loginStatus.text}`,
    );

    // 2. Open Gateway and navigate to Workflows via the left rail
    await page.goto(`${GATEWAY_URL}/overview`, { waitUntil: "domcontentloaded" });
    const workflowsLink = page.getByRole("link", { name: "Workflows" });
    await workflowsLink.waitFor({ state: "visible", timeout: 15000 });
    await workflowsLink.click();
    await page.waitForURL("**/workflows", { timeout: 15000 });

    await page.getByText("What should your agents handle?").waitFor({ state: "visible" });
    await page.getByText("PagerDuty & Incident Response").waitFor({ state: "visible" });
    await page.getByText("2 rooms · 3 agents").waitFor({ state: "visible" });
    await page.getByText("PR Review Express").waitFor({ state: "visible" });
    await page.getByText("Start from a blank board").waitFor({ state: "visible" });
    await page.screenshot({ path: path.join(SHOTS_DIR, "01-entry-view.png"), fullPage: true });

    // 3. Click the 2-room Incident starter -> Split Canvas
    await page.getByRole("button", { name: /PagerDuty & Incident Response/i }).click();
    await page.waitForURL(/\/workflows\/[^/]+$/, { timeout: 15000 });
    const workflowUrl = page.url();

    await page.getByText("#alerts-triage").waitFor({ state: "visible" });
    await page.getByText("#incident-room").waitFor({ state: "visible" });
    await page.getByText(/when 5xx error rate > 2% or 🚨/i).waitFor({ state: "visible" });
    await page.getByText("2 agents · 1 skill").waitFor({ state: "visible" });

    // 4. Tap Datadog logo orb and verify Read-only account ceiling lock
    await page.getByRole("button", { name: /Datadog connector/i }).click();
    const ddDialog = page.getByRole("dialog", { name: /Datadog access settings/i });
    await ddDialog.waitFor({ state: "visible" });
    assert.equal(
      await ddDialog.getByRole("button", { name: "Write" }).isDisabled(),
      true,
      "Datadog Write button must be disabled under Read-only ceiling",
    );
    assert.equal(
      await ddDialog.getByRole("button", { name: "Destructive" }).isDisabled(),
      true,
      "Datadog Destructive button must be disabled under Read-only ceiling",
    );
    await ddDialog
      .getByText(/Write and Destructive are locked by your Read-only account access/i)
      .waitFor({ state: "visible" });
    await page.screenshot({
      path: path.join(SHOTS_DIR, "02-logo-orb-ceiling.png"),
      fullPage: true,
    });
    await page.keyboard.press("Escape");

    // 5. Inspect Agent, Skill, and Document popovers + live Compiled Template v2 YAML
    await page.getByRole("button", { name: /@triage-bot · Claude/i }).click();
    const agentDialog = page.getByRole("dialog", { name: /Edit agent triage-bot/i });
    await agentDialog.waitFor({ state: "visible" });
    await agentDialog.getByRole("button", { name: "Done" }).click();

    await page.getByRole("button", { name: "sev-triage" }).click();
    const skillDialog = page.getByRole("dialog", { name: /Skill sev-triage/i });
    await skillDialog.waitFor({ state: "visible" });
    await skillDialog.getByText(/error_rate_threshold_pct/i).waitFor({ state: "visible" });
    await skillDialog.getByRole("button", { name: "Close" }).click();

    // Expand #incident-room and inspect Incident Timeline doc preview
    await page.getByText("#incident-room").click();
    await page.getByRole("button", { name: /Incident Timeline/i }).click();
    const docDialog = page.getByRole("dialog", { name: /Document Incident Timeline/i });
    await docDialog.waitFor({ state: "visible" });
    await docDialog.getByText(/Recent deploys:/i).waitFor({ state: "visible" });
    await docDialog.getByRole("button", { name: "Close" }).click();

    // Toggle Live Compiled YAML
    await page.getByRole("button", { name: /^YAML$/i }).click();
    const yamlRegion = page.getByLabel("Compiled Template v2 YAML");
    await yamlRegion.waitFor({ state: "visible" });
    const yamlText = await yamlRegion.textContent();
    assert.ok(yamlText && yamlText.includes("version: 2"), "Compiled YAML must contain version: 2");
    await page.screenshot({ path: path.join(SHOTS_DIR, "03-board-and-yaml.png"), fullPage: true });
    await page.getByRole("button", { name: /Hide YAML/i }).click();

    // 6. Switch to Sandbox Room, inject SEV-1 sample event, verify handoff, and Sweep clean
    await page.getByRole("tab", { name: /Sandbox Room/i }).click();
    await page.getByText(/Sample data · Dry-run/i).waitFor({ state: "visible" });
    await page.getByRole("button", { name: /Simulate SEV-1 alert/i }).click();

    await page.getByText(/Matched trigger: pagerduty_incident/i).waitFor({ state: "visible" });
    await page.getByText(/Handoff triggered: triage->incident/i).waitFor({ state: "visible" });
    await page.screenshot({ path: path.join(SHOTS_DIR, "04-sandbox-handoff.png"), fullPage: true });

    await page.getByRole("button", { name: /Sweep clean/i }).click();
    await page.getByText(/No sandbox messages yet/i).waitFor({ state: "visible" });

    // 7. Open Clean up & Go Live -> verify blocked when PagerDuty is unconnected
    await page.getByRole("button", { name: /Clean up & Go Live/i }).click();
    const blockedSheet = page.getByRole("dialog", { name: /Clean up and Go Live/i });
    await blockedSheet.waitFor({ state: "visible" });
    await blockedSheet
      .getByText(/Not connected yet — required to go live/i)
      .waitFor({ state: "visible" });
    assert.equal(
      await blockedSheet.getByRole("button", { name: /Clean up & Go Live/i }).isDisabled(),
      true,
      "Promote button must be disabled while PagerDuty is unconnected",
    );
    await blockedSheet.getByText("Private only").waitFor({ state: "visible" });
    await page.screenshot({ path: path.join(SHOTS_DIR, "05-go-live-blocked.png"), fullPage: true });
    await blockedSheet.getByRole("button", { name: /Keep testing/i }).click();

    // Complete PagerDuty connection in local test DB and reload workflow
    if (SEED_PAGERDUTY_CMD) {
      execSync(SEED_PAGERDUTY_CMD, { stdio: "inherit" });
      await page.goto(workflowUrl, { waitUntil: "domcontentloaded" });
      await page.getByRole("button", { name: /Clean up & Go Live/i }).click();
      const readySheet = page.getByRole("dialog", { name: /Clean up and Go Live/i });
      await readySheet.waitFor({ state: "visible" });

      // Expand quiet runtime disclosure and opt into Save as Team Template
      await readySheet.getByRole("button", { name: /Runs on: Switch Cloud/i }).click();
      await readySheet.getByText(/online cloud device/i).waitFor({ state: "visible" });
      await readySheet.getByRole("checkbox", { name: /Save as Team Template/i }).check();
      await readySheet
        .getByLabel("Team template name")
        .fill(`Acme Incident Playbook ${Date.now()}`);

      const promoteBtn = readySheet.getByRole("button", { name: /Clean up & Go Live/i });
      assert.equal(await promoteBtn.isDisabled(), false, "Promote button must be enabled once ready");
      await page.screenshot({ path: path.join(SHOTS_DIR, "06-go-live-ready.png"), fullPage: true });
      await promoteBtn.click();

      // Verify workflow is now Live
      const forkBtn = page.getByRole("button", { name: /Test change in Sandbox/i });
      await forkBtn.waitFor({ state: "visible", timeout: 15000 });
      await page.screenshot({ path: path.join(SHOTS_DIR, "07-live-workflow.png"), fullPage: true });

      // 8. Fork Sandbox from Live and Apply changes back to Live
      await forkBtn.click();
      const applyBtn = page.getByRole("button", { name: /Apply changes to Live/i });
      await applyBtn.waitFor({ state: "visible", timeout: 15000 });
      await page.screenshot({ path: path.join(SHOTS_DIR, "08-sandbox-fork.png"), fullPage: true });

      await applyBtn.click();
      await page.getByRole("button", { name: /Test change in Sandbox/i }).waitFor({
        state: "visible",
        timeout: 15000,
      });
    }

    assert.equal(pageErrors.length, 0, `Unexpected page errors: ${pageErrors.join("; ")}`);
    console.log("PASS: Switch Workflows Spotlight Canvas E2E completed cleanly.");
  } finally {
    const video = page.video();
    await context.tracing.stop({ path: path.join(OUT_DIR, "trace.zip") });
    await context.close();
    if (video) {
      const rawVideoPath = await video.path();
      const finalVideoPath = path.join(OUT_DIR, "video.webm");
      if (rawVideoPath !== finalVideoPath && fs.existsSync(rawVideoPath)) {
        fs.renameSync(rawVideoPath, finalVideoPath);
      }
    }
    await browser.close();
  }
}

run().catch((err) => {
  console.error("FAIL: Workflows E2E failed:", err);
  process.exit(1);
});
