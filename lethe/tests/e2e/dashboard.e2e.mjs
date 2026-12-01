// End-to-end browser test of the dashboard against `lethe demo --serve`.
//   lethe demo --serve --port 8095 &
//   BASE_URL=http://127.0.0.1:8095 API_KEY=demo-key SHOTS=/tmp/shots node tests/e2e/dashboard.e2e.mjs
// Fails on any console error or CSP violation. Saves screenshots to $SHOTS if set.
import { mkdirSync } from "node:fs";
import { createRequire } from "node:module";

// require() honours NODE_PATH, so a globally installed playwright works too.
const { chromium } = createRequire(import.meta.url)("playwright");

const BASE = process.env.BASE_URL || "http://127.0.0.1:8095";
const KEY = process.env.API_KEY || "demo-key";
const SHOTS = process.env.SHOTS;
if (SHOTS) mkdirSync(SHOTS, { recursive: true });

const problems = [];
const check = (cond, msg) => { if (!cond) throw new Error(`FAILED: ${msg}`); console.log(`ok   ${msg}`); };

const browser = await chromium.launch();
const ctx = await browser.newContext({ viewport: { width: 1280, height: 860 }, deviceScaleFactor: 2 });
const page = await ctx.newPage();
page.on("console", (m) => { if (m.type() === "error") problems.push(`console: ${m.text()}`); });
page.on("pageerror", (e) => problems.push(`pageerror: ${e.message}`));
const shot = async (name, p = page) => {
  // Every page we capture must be free of leaked "null"/"undefined" placeholders.
  const text = await p.locator("main, #login").first().innerText().catch(() => "");
  if (/\bnull\b|\bundefined\b|NaN|\[object Object\]/.test(text)) problems.push(`placeholder text on ${name}`);
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: true });
};

try {
  await page.goto(`${BASE}/`);
  await page.getByLabel("API key").fill("wrong-key");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByText("no longer valid").waitFor();
  check(true, "wrong key is rejected");
  problems.length = 0; // the 401 above logs a console error by design

  await page.getByLabel("API key").fill(KEY);
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("heading", { name: "Overview" }).waitFor();
  check(await page.getByText("Acme AI (demo)").isVisible(), "signed in, tenant name shown");
  check(await page.locator(".tile").count() === 6, "overview shows 6 summary tiles");
  check(await page.getByText("Intact").isVisible(), "receipt chain reported intact");
  check(await page.locator("tbody tr").count() === 7, "coverage table lists all 7 stores");
  await shot("1-overview");

  await page.getByRole("link", { name: "Deletions" }).click();
  await page.getByRole("heading", { name: "Deletions" }).waitFor();
  check(await page.locator("tbody tr").count() === 3, "3 earlier deletions listed");
  await page.locator("tbody tr").filter({ hasText: "right to erasure" }).click();
  await page.getByRole("heading", { name: "Signed receipt" }).waitFor();
  check(await page.getByText(/verified gone · \d+ untracked found/).isVisible(), "detail shows the summary");
  await page.getByRole("button", { name: "Verify signature" }).click();
  await page.getByText("Signature valid").waitFor();
  check(true, "receipt signature verified from the dashboard");
  await shot("2-deletion-detail");

  await page.getByRole("link", { name: "Find a user" }).click();
  await page.getByLabel("User id").fill("priya");
  await page.getByRole("button", { name: "Find", exact: true }).click();
  await page.getByText("tracked record(s)").waitFor();
  check((await page.locator("h2").filter({ hasText: "tracked record(s)" }).innerText()).startsWith("11"),
    "priya has 11 tracked records");
  check(!(await page.url()).includes("priya"), "the user id never appears in the URL");
  await shot("3-find-user");

  await page.getByRole("button", { name: /Delete this user's data/ }).click();
  await page.getByRole("dialog").getByText("Preview of what will be deleted").waitFor();
  await shot("4-confirm-dialog");
  await page.getByLabel("Reason").fill("user request (e2e test)");
  await page.getByRole("button", { name: "Delete everywhere" }).click();
  await page.getByRole("heading", { name: "Signed receipt" }).waitFor();
  check(await page.locator("h1 .badge").innerText() === "Completed with exceptions",
    "new deletion completed; backups listed as an exception");
  await shot("5-new-deletion");

  await page.getByRole("link", { name: "Settings" }).click();
  await page.getByText("read-only").waitFor();
  check(true, "settings read-only for a config-file tenant");
  await shot("7-settings");

  await page.getByRole("link", { name: "Retention" }).click();
  await page.getByRole("button", { name: "Run retention now" }).click();
  await page.locator("tbody tr").first().waitFor();
  check(true, "retention can be run from the dashboard");
  await shot("8-retention");

  const mobile = await browser.newPage({ viewport: { width: 375, height: 812 }, deviceScaleFactor: 2 });
  mobile.on("pageerror", (e) => problems.push(`mobile pageerror: ${e.message}`));
  await mobile.goto(`${BASE}/dashboard/`);
  await mobile.getByLabel("API key").fill(KEY);
  await mobile.getByRole("button", { name: "Sign in" }).click();
  await mobile.getByRole("heading", { name: "Overview" }).waitFor();
  const overflow = await mobile.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  check(overflow <= 0, "no horizontal page scroll at 375px wide");
  await shot("6-mobile-overview", mobile);

  check(problems.length === 0, `no console errors or CSP violations${problems.length ? ": " + problems.join(" | ") : ""}`);
  console.log("\nall dashboard checks passed");
} catch (e) {
  console.error(e.message);
  if (problems.length) console.error(problems.join("\n"));
  await shot("failure");
  process.exitCode = 1;
} finally {
  await browser.close();
}
