// Regressions of the header, the mission rows and the command palette loader.
import type { Page, Route } from "@playwright/test";
import { expect, test } from "./fixtures";
import { mockApp } from "./mock";

const IN = { auth: "in" as const };
const operationOf = (route: Route): string => (route.request().postDataJSON() as { request?: { operation?: string } } | null)?.request?.operation ?? "";

/** Answers one worker operation with `reply`; every other command goes to the mock. */
async function override(page: Page, operation: string, reply: (route: Route) => Promise<boolean>): Promise<void> {
  await page.route("**/api/v1/commands", async (route) => {
    if (operationOf(route) === operation && (await reply(route))) return;
    await route.fallback();
  });
}

test("the capacity chips go away when usage becomes unavailable", async ({ page }) => {
  await mockApp(page, { ...IN, fakeClock: true });
  let unavailable = false;
  await page.route("**/api/v1/workers/*/usage?*", async (route) => {
    if (!unavailable) return route.fallback();
    await route.fulfill({ json: { request_id: "x", target: "alpha", operation: "usage.snapshot", state: "done", result: { outcome: "ok", result: { available: false, observed_at: null, source: "none", providers: [] }, error: null } } });
  });
  await page.goto("/");
  await page.clock.runFor(2000);
  await expect(page.locator("#capacity .cap-chip").first()).toBeVisible();
  unavailable = true;
  await page.clock.runFor(61_000);
  await expect(page.locator("#capacity .cap-chip")).toHaveCount(0);
});

test("a failed row asks for its activity line once while the mission is unchanged, also when the read fails", async ({ page }) => {
  await mockApp(page, IN);
  const asked: string[] = [];
  await override(page, "mission.activity_line", async (route) => {
    asked.push((route.request().postDataJSON() as { request: { mission_id: string } }).request.mission_id);
    await route.fulfill({ status: 500, json: { error: { code: "internal", message: "test" } } });
    return true;
  });
  await page.goto("/missions");
  const failed = page.locator('.mrow[data-state="failed"]').first();
  await expect(failed).toBeVisible();
  await expect.poll(() => asked.length).toBeGreaterThan(0);
  // Each search that hides the row and shows it again builds it anew.
  const search = page.locator("[data-search]");
  for (let i = 0; i < 3; i++) {
    await search.fill("no such mission");
    await expect(failed).toBeHidden();
    await search.fill("");
    await expect(failed).toBeVisible();
  }
  expect(new Set(asked).size).toBe(asked.length);
});

test("signing out while the palette chunk loads throws nothing", async ({ page }) => {
  await mockApp(page, IN);
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await page.goto("/");
  await expect(page.getByRole("heading", { level: 1, name: "Inbox" })).toBeVisible();
  let release = (): void => {};
  const gate = new Promise<void>((r) => (release = r));
  let held = false;
  await page.route(/\/chunk-[A-Z0-9]+\.js$/, async (route) => {
    if (held) return route.continue(); // only the palette chunk waits: the sign-in page needs its own
    held = true;
    await gate;
    await route.continue();
  });
  await page.keyboard.press("Control+k");
  await expect.poll(() => held).toBe(true);
  await page.locator("#account-button").click();
  await page.locator("#logout").click();
  await expect(page.locator("#account-button")).toHaveCount(0);
  release();
  await page.waitForLoadState("networkidle");
  expect(errors).toEqual([]);
});

test("a chunk that cannot be loaded says so and throws nothing", async ({ page }) => {
  await mockApp(page, IN);
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await page.goto("/");
  await expect(page.getByRole("heading", { level: 1, name: "Inbox" })).toBeVisible();
  await page.waitForLoadState("networkidle");
  await page.route(/\/chunk-[A-Z0-9]+\.js$/, (route) => route.abort());
  await page.keyboard.press("Control+k");
  await expect(page.locator("#toasts")).toContainText("Part of the page did not load. Reload the page.");
  expect(errors).toEqual([]);
});
