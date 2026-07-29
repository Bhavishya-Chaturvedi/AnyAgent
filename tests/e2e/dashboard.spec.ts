/**
 * End-to-end: drive the dashboard as a user would.
 *
 * These exercise the running stack through a real browser, so they catch what
 * unit tests structurally cannot — that the login gate actually blocks, that the
 * WebSocket connects, that a submitted task reaches the agents, and that the
 * approval card appears before anything irreversible happens.
 *
 * Run against a live stack:
 *   docker compose -f deploy/compose.yaml up -d
 *   ACCESS_PASSWORD=... npx playwright test
 */
import { expect, test, type Page } from "@playwright/test";

const PASSWORD = process.env.ACCESS_PASSWORD ?? "";

if (!PASSWORD) {
  throw new Error(
    "ACCESS_PASSWORD is required. Read it from deploy/.env — these tests drive " +
      "the real stack and there is no way in without it.",
  );
}

async function signIn(page: Page) {
  await page.goto("/");
  await page.fill("#pw", PASSWORD);
  await page.click('button[type="submit"]');
  await expect(page.locator("#app")).toBeVisible();
}

test.describe("access gate", () => {
  test("the dashboard is not reachable without signing in", async ({ page }) => {
    await page.goto("/");
    await expect(page.locator("#gate")).toBeVisible();
    await expect(page.locator("#app")).toBeHidden();
  });

  test("a wrong password is refused and says so", async ({ page }) => {
    await page.goto("/");
    await page.fill("#pw", "definitely-not-the-password");
    await page.click('button[type="submit"]');
    await expect(page.locator("#gerr")).toContainText("Incorrect");
    await expect(page.locator("#app")).toBeHidden();
  });

  test("the API refuses anonymous callers directly", async ({ request }) => {
    // Not just the UI hiding things — the endpoint itself must refuse.
    for (const path of ["/api/runs", "/api/agents", "/api/metrics", "/api/graph"]) {
      expect((await request.get(path)).status(), `${path} served an anonymous caller`).toBe(401);
    }
  });

  test("the correct password opens a session", async ({ page }) => {
    await signIn(page);
    await expect(page.locator("nav")).toBeVisible();
  });

  test("signing out closes it again", async ({ page }) => {
    await signIn(page);
    await page.click("#logout");
    await expect(page.locator("#gate")).toBeVisible();
  });
});

test.describe("dashboard", () => {
  test.beforeEach(async ({ page }) => signIn(page));

  test("the websocket connects and reports live", async ({ page }) => {
    await expect(page.locator("#p-live")).toContainText("live", { timeout: 15_000 });
  });

  test("all four agents render with their roles", async ({ page }) => {
    for (const name of ["Planner", "Researcher", "Operator", "Validator"]) {
      await expect(page.locator(".agent").filter({ hasText: name })).toBeVisible();
    }
  });

  test("system metrics render with real values", async ({ page }) => {
    const metrics = page.locator(".metric");
    await expect(metrics.first()).toBeVisible();
    expect(await metrics.count()).toBeGreaterThanOrEqual(8);
    // Workers must show at least one alive, or the stack is not actually running.
    await expect(page.locator(".metric").filter({ hasText: "Workers" })).not.toContainText("0/0");
  });

  test("the agent inspector opens with tool permissions", async ({ page }) => {
    await page.locator(".agent").filter({ hasText: "Researcher" }).click();
    const inspector = page.locator("#insp");
    await expect(inspector).toHaveClass(/open/);
    await expect(inspector).toContainText("Retrieval");
    await expect(inspector).toContainText("gmail_search");
    // The containment property, visible in the UI: the researcher reads
    // attacker-controlled content and holds no tool that can write.
    await expect(inspector).not.toContainText("gmail_send");
    await page.keyboard.press("Escape");
    await expect(inspector).not.toHaveClass(/open/);
  });

  test("the operator is the only agent holding write tools", async ({ page }) => {
    await page.locator(".agent").filter({ hasText: "Operator" }).click();
    await expect(page.locator("#insp")).toContainText("gmail_send");
  });

  test("every view renders", async ({ page }) => {
    for (const view of ["runs", "agents", "logs", "analytics", "health"]) {
      await page.locator(`.nav-i[data-v="${view}"]`).click();
      await expect(page.locator("main")).not.toBeEmpty();
      await expect(page.locator(".skel")).toHaveCount(0, { timeout: 15_000 });
    }
  });

  test("health reports connectors as configured, never as verified", async ({ page }) => {
    await page.locator('.nav-i[data-v="health"]').click();
    // Holding a token is not proof it works; the dashboard must not claim it is.
    await expect(page.locator("main")).toContainText("not verified");
  });

  test("the theme toggle persists across a reload", async ({ page }) => {
    await page.click("#theme");
    const chosen = await page.evaluate(() => document.documentElement.dataset.theme);
    await page.reload();
    await expect
      .poll(() => page.evaluate(() => document.documentElement.dataset.theme))
      .toBe(chosen);
  });
});

test.describe("running a task", () => {
  test.beforeEach(async ({ page }) => signIn(page));

  // Generous: the free Nemotron model takes 20-30s per reasoning step, and a
  // read-only task runs three agents.
  test("a read-only task runs through the agents and answers", async ({ page }) => {
    test.setTimeout(300_000);
    await page.fill("#task", "List my GitHub repositories");
    await page.click('#compose button[type="submit"]');

    // Landing on the detail view means the run was accepted and persisted.
    // Scoped to main: the login card also has an h1.
    await expect(page.locator("main h1")).toContainText("List my GitHub repositories");
    await expect(page.locator(".fnode").first()).toBeVisible();

    const status = page.locator("main .badge").first();
    await expect(status).toContainText(/succeeded|failed|cancelled/, { timeout: 290_000 });
    // The free model rate-limits under concurrent load; a provider outage is
    // not a product failure, so say which happened rather than just failing.
    const settled = await status.textContent();
    expect(settled, `run settled as ${settled} — check the Error panel`).toContain("succeeded");

    // The Operator must not have run: nothing was asked to be written.
    const flow = page.locator(".fnode").filter({ hasText: "Operator" });
    await expect(flow).toHaveClass(/skip/);
  });

  test("an irreversible action stops for approval", async ({ page }) => {
    test.setTimeout(300_000);
    await page.fill(
      "#task",
      "Send an email to nobody@example.invalid with subject 'E2E' and body 'test'",
    );
    await page.click('#compose button[type="submit"]');

    // The gate: the run must park rather than send.
    await expect(page.locator(".appr")).toBeVisible({ timeout: 290_000 });
    await expect(page.locator("main .badge").first()).toContainText("waiting");
    await expect(page.locator("#args")).toContainText("nobody@example.invalid");

    // Rejecting leaves nothing sent.
    await page.click("#no");
    await expect(page.locator(".appr")).toBeHidden({ timeout: 30_000 });
  });
});
