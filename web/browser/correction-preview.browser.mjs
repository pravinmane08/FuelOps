// Real Chromium smoke against the loopback-only synthetic PostgreSQL host.
// Install the pinned runner with:
// npm install --prefix web/browser --no-save --no-package-lock playwright@1.49.1
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { createInterface } from "node:readline";
import test from "node:test";
import { chromium } from "playwright";

async function startFixture() {
  const child = spawn(process.env.PYTHON || "python", ["-m", "postgres.browser_preview_fixture"], {
    cwd: new URL("../../backend", import.meta.url),
    stdio: ["ignore", "pipe", "pipe"],
  });
  let stderr = "";
  child.stderr.on("data", (chunk) => { stderr += chunk.toString(); });
  const lines = createInterface({ input: child.stdout });
  let timer;
  try {
    const ready = await Promise.race([
      once(lines, "line").then(([line]) => JSON.parse(line)),
      once(child, "exit").then(([code]) => {
        throw new Error("fixture exited before readiness (" + code + "): " + stderr);
      }),
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error("fixture readiness timeout: " + stderr)), 20000);
      }),
    ]);
    assert.match(ready.origin, /^http:\/\/127\.0\.0\.1:[0-9]+$/);
    return { child, origin: ready.origin, stderr: () => stderr, lines };
  } catch (error) {
    child.kill("SIGTERM");
    lines.close();
    throw error;
  } finally {
    clearTimeout(timer);
  }
}

async function stopFixture(fixture) {
  fixture.lines.close();
  if (fixture.child.exitCode !== null || fixture.child.signalCode !== null) return;
  const exited = once(fixture.child, "exit");
  fixture.child.kill("SIGTERM");
  let timer;
  let code, signal;
  try {
    [code, signal] = await Promise.race([
      exited,
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error("fixture shutdown timeout: " + fixture.stderr())), 15000);
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
  assert.equal(signal, null, "fixture must clean up its schema");
  assert.equal(code, 0, fixture.stderr());
}

test("Chromium reads only scoped synthetic correction evidence", { timeout: 90000 }, async () => {
  const fixture = await startFixture();
  let browser;
  try {
    browser = await chromium.launch({ headless: true });
    const context = await browser.newContext();
    const page = await context.newPage();
    const requests = [];
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    page.on("request", (request) => {
      const url = new URL(request.url());
      if (url.pathname.startsWith("/v1/")) {
        requests.push({ method: request.method(), url: url.href,
          key: request.headers()["idempotency-key"] });
      }
    });
    const status = async (expected) => {
      // Use Playwright's locator polling rather than page-side eval: the
      // preview CSP deliberately forbids unsafe-eval.
      await page.getByText(expected, { exact: true }).waitFor({ state: "visible" });
    };
    const field = async (id, expected) => {
      assert.equal(await page.locator("#evidence-" + id).innerText(), expected);
    };
    const station = page.locator("#preview-station");
    const shift = page.locator("#preview-shift");
    const read = page.getByRole("button", { name: "Read evidence" });
    const outcome = page.getByRole("button", { name: "Observe outcome" });
    const key = page.locator("#outcome-key");
    const intendedCash = page.locator("#outcome-corrected");
    const intendedReason = page.locator("#outcome-reason");
    const session = async (value) => {
      await context.clearCookies();
      if (value) await context.addCookies([{
        name: "fuelops_preview_session", value, url: fixture.origin,
        httpOnly: true, sameSite: "Strict",
      }]);
    };

    const response = await page.goto(fixture.origin + "/correction-preview.html");
    assert.equal(response.status(), 200);
    assert.match(response.headers()["content-security-policy"], /connect-src 'self'/);
    assert.equal(await page.title(), "FuelOps | Correction evidence preview");
    assert.equal(await page.getByRole("status").innerText(), "Select a scope to read evidence.");
    await station.fill("station-1");
    await shift.fill("shift-1");
    await read.click();
    await status("Authentication required.");
    await field("tenant", "—");

    await session("viewer-session");
    await read.click();
    await status("Correction evidence recorded (read-only).");
    await field("tenant", "tenant-a");
    await field("station", "station-1");
    await field("shift", "shift-1");
    await field("close", "Scoped shift close");
    await field("original", "₹590.00");
    await field("corrected", "₹600.00");
    await field("delta", "₹10.00");
    await field("reason", "cash_count_error");
    await field("actor", "supervisor");
    assert.match(await page.locator("#evidence-time").innerText(),
      /^[0-9]{4}-[0-9]{2}-[0-9]{2}T.*Z$/);

    // Submit the second real synthetic fact with the keyboard. The old
    // positive evidence must clear before the negative fact is rendered.
    await shift.fill("shift-2");
    await status("Select a scope to read evidence.");
    await field("delta", "—");
    await shift.press("Enter");
    await status("Correction evidence recorded (read-only).");
    await field("shift", "shift-2");
    await field("original", "₹590.00");
    await field("corrected", "₹550.00");
    await field("delta", "₹-40.00");
    await field("reason", "entry_error");
    await field("actor", "supervisor");

    // A synthetic service failure after valid evidence must fail closed. This
    // is a browser-only fault injection; the preceding reads used the real
    // loopback gateway and PostgreSQL fixture.
    const failedUrl = fixture.origin + "/v1/stations/station-1/shifts/shift-2/correction";
    const failRead = (route) => route.fulfill({
      status: 503, contentType: "application/json",
      body: JSON.stringify({ error: "transaction_retry_exhausted" }),
    });
    await page.route(failedUrl, failRead);
    await read.click();
    await status("Correction preview unavailable. No evidence is displayed.");
    await field("tenant", "—");
    await field("corrected", "—");
    await field("delta", "—");
    await page.unroute(failedUrl, failRead);

    // Editing the scope clears the old evidence before another request.
    await shift.fill("missing");
    await status("Select a scope to read evidence.");
    await field("tenant", "—");
    await read.click();
    await status("No correction recorded.");
    await field("corrected", "—");

    await shift.fill("shift-1");
    await station.fill("station-2");
    await read.click();
    await status("Scope is not authorized.");
    await field("tenant", "—");

    await station.fill("station-1");
    await session("other-session");
    await read.click();
    await status("No correction recorded.");
    await field("tenant", "—");

    // The original key is used only in the GET header. A viewer cannot
    // observe outcomes, while the verified original supervisor can.
    await session("viewer-session");
    await key.fill("fix-1");
    await intendedCash.fill("600.00");
    await intendedReason.selectOption("cash_count_error");
    await outcome.click();
    await status("Scope is not authorized.");
    await field("tenant", "—");

    await session("supervisor-session");
    // A committed fact is not accepted as the intended command merely because
    // its key and scope match. Both local comparison fields must match.
    await intendedCash.fill("601.00");
    await outcome.click();
    await status("Committed correction differs from intended command. No evidence is displayed.");
    await field("tenant", "—");
    await intendedCash.fill("600.00");
    await intendedReason.selectOption("entry_error");
    await outcome.click();
    await status("Committed correction differs from intended command. No evidence is displayed.");
    await field("corrected", "—");
    await intendedReason.selectOption("cash_count_error");
    await outcome.click();
    await status("Committed correction matches intended command (read-only).");
    await field("tenant", "tenant-a");
    await field("shift", "shift-1");
    await field("corrected", "₹600.00");
    await field("actor", "supervisor");

    await key.fill("not-observed");
    await status("Select a scope to read evidence.");
    await field("tenant", "—");
    await outcome.click();
    await status("Outcome not observed. Commit remains unknown.");
    await field("tenant", "—");

    // The same key on a different shift is a conflict, not absence.
    await key.fill("fix-1");
    await shift.fill("shift-2");
    assert.equal(await key.inputValue(), "");
    assert.equal(await intendedCash.inputValue(), "");
    assert.equal(await intendedReason.inputValue(), "");
    await key.fill("fix-1");
    await intendedCash.fill("550.00");
    await intendedReason.selectOption("entry_error");
    await outcome.click();
    await status("Outcome key conflicts with this scope or actor.");
    await field("tenant", "—");

    await shift.fill("shift-1");
    await key.fill("fix-1");
    await intendedCash.fill("600.00");
    await intendedReason.selectOption("cash_count_error");
    await session("other-supervisor-session");
    await outcome.click();
    await status("Outcome not observed. Commit remains unknown.");
    await field("tenant", "—");

    // Native form validation must prevent invalid scope from issuing a GET.
    const before = requests.length;
    await shift.fill("../invalid");
    await read.click();
    assert.equal(await page.locator("#preview-shift:invalid").count(), 1);
    assert.equal(requests.length, before);
    await shift.fill("shift-1");
    await key.fill("bad!");
    await outcome.click();
    assert.equal(await page.locator("#outcome-key:invalid").count(), 1);
    assert.equal(requests.length, before);
    await key.fill("fix-1");
    await intendedCash.fill("600");
    await outcome.click();
    assert.equal(await page.locator("#outcome-corrected:invalid").count(), 1);
    assert.equal(requests.length, before);
    assert.deepEqual(errors, []);
    assert.ok(requests.length >= 5);
    assert.ok(requests.every(({ method, url }) =>
      method === "GET" && new URL(url).origin === fixture.origin &&
      /\/correction(?:\/outcome)?$/.test(new URL(url).pathname)));
    assert.ok(requests.every(({ url }) => !url.includes("corrected_collected") &&
      !url.includes("fix-1") && !url.includes("not-observed") &&
      !url.includes("600.00") && !url.includes("cash_count_error")));
    const outcomes = requests.filter(({ url }) => new URL(url).pathname.endsWith("/outcome"));
    assert.ok(outcomes.length >= 5);
    assert.ok(outcomes.every(({ key }) => ["fix-1", "not-observed"].includes(key)));
    assert.ok(requests.filter(({ url }) => new URL(url).pathname.endsWith("/correction"))
      .every(({ key }) => key === undefined));
    await context.close();
  } finally {
    if (browser) await browser.close();
    await stopFixture(fixture);
  }
});
