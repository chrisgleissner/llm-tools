// The alerts over the life of a console: hidden tabs, navigation, sign-out, two tabs and a chunk that did not load (PRD-018).
// Headless browsers report every tab as visible, so a hidden tab is a stub of both `document.hidden` and `document.visibilityState`.
import type { Page } from "@playwright/test";
import { expect, test } from "./fixtures";
import { mockApp, NOW } from "./mock";

const IN = { auth: "in" } as const;
type Stubbed = Window & { __notes: string[]; __asked: number; __hidden: boolean };

async function stub(page: Page, permission: string, hidden = false): Promise<void> {
  await page.addInitScript(([permission, hidden]) => {
    const w = window as unknown as Stubbed;
    w.__notes = [];
    w.__asked = 0;
    w.__hidden = hidden as boolean;
    const N = function (this: { close: () => void }, title: string) {
      w.__notes.push(title);
      this.close = () => {};
    } as unknown as { permission: string; requestPermission: () => Promise<string> };
    N.permission = permission as string;
    N.requestPermission = () => (w.__asked++, Promise.resolve(permission as string));
    (window as unknown as { Notification: unknown }).Notification = N;
    Object.defineProperty(document, "hidden", { configurable: true, get: () => w.__hidden });
    Object.defineProperty(document, "visibilityState", { configurable: true, get: () => (w.__hidden ? "hidden" : "visible") });
  }, [permission, hidden] as const);
}
const notes = (page: Page) => page.evaluate(() => (window as unknown as Stubbed).__notes);
const hide = (page: Page) => page.evaluate(() => ((window as unknown as Stubbed).__hidden = true, document.dispatchEvent(new Event("visibilitychange"))));
/** With a fake clock: run until the alerts chunk, loaded 1 s after the shell, is there. */
async function live(page: Page): Promise<void> {
  await expect(page.locator("#conn")).toContainText("Live");
  await page.clock.runFor(2500);
  await expect(page.locator(".notify-offer")).toBeAttached();
}
const toMissions = async (page: Page) => {
  await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Missions", exact: true }).click();
  await expect(page).toHaveURL(/missions$/);
};
const dropAlpha = (app: Awaited<ReturnType<typeof mockApp>>) => {
  app.setWorker("alpha", { state: "offline" });
  app.emitStream({ type: "worker", worker: "alpha", state: "offline" });
};
const usageReads = (page: Page) => {
  const seen: string[] = [];
  page.on("request", (r) => void (/\/workers\/[^/]+\/usage/.test(r.url()) && seen.push(r.url())));
  return seen;
};

test("a hidden tab with notifications on reads slowly and notifies a lifted rate limit", async ({ page }) => {
  await stub(page, "granted");
  const app = await mockApp(page, { ...IN, fakeClock: true });
  await page.goto("/");
  await live(page);
  await expect(page.locator("#capacity")).toContainText("Claude");
  await hide(page);
  const reads = usageReads(page);
  app.setProviderReady("claude", true);
  await page.clock.runFor(11 * 60_000);
  await expect.poll(() => notes(page)).toContain("Claude has capacity again. The rate limit has lifted.");
  expect(reads.length, "once every 5 minutes, not once a minute").toBeLessThanOrEqual(3);
});

test("a hidden tab reads once just after a known reset time", async ({ page }) => {
  await stub(page, "granted");
  await mockApp(page, { ...IN, fakeClock: true });
  let ready = false;
  const reset = Math.floor(NOW.getTime() / 1000) + 90;
  await page.route("**/api/v1/workers/*/usage?*", (route) => {
    const providers = [{ provider: "claude", available: true, ready, scopes: [{ scope: "5h", remaining_percent: ready ? 100 : 0, reset_epoch: ready ? null : reset }] }];
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ state: "done", result: { outcome: "ok", result: { available: true, providers }, error: null } }) });
  });
  await page.goto("/");
  await live(page);
  await expect(page.locator("#capacity")).toContainText("Claude");
  await hide(page);
  ready = true;
  await page.clock.runFor(100_000);
  await expect.poll(() => notes(page)).toContain("Claude has capacity again. The rate limit has lifted.");
});

test("a hidden tab without notifications reads nothing", async ({ page }) => {
  await stub(page, "default");
  await mockApp(page, { ...IN, fakeClock: true });
  await page.goto("/");
  await live(page);
  await expect(page.locator("#capacity")).toContainText("Claude");
  await hide(page);
  const reads = usageReads(page);
  await page.clock.runFor(30 * 60_000);
  expect(reads).toEqual([]);
});

test("a worker that dropped out is announced although the operator changed page meanwhile", async ({ page }) => {
  const app = await mockApp(page, { ...IN, fakeClock: true });
  await page.goto("/");
  await live(page);
  dropAlpha(app);
  await page.clock.runFor(60_000);
  await toMissions(page);
  await live(page);
  await page.clock.runFor(15 * 60_000);
  await expect(page.locator("#toasts")).toContainText("Worker alpha has been offline");
});

test("a rate limit that lifted across a change of page is announced", async ({ page }) => {
  const app = await mockApp(page, { ...IN, fakeClock: true });
  await page.goto("/");
  await live(page);
  await expect(page.locator("#capacity")).toContainText("Claude");
  app.setProviderReady("claude", true);
  await toMissions(page);
  // The new page reads usage before its alerts chunk is mounted.
  await page.clock.runFor(450);
  await expect(page.locator("#capacity")).toContainText("Claude");
  await live(page);
  await expect(page.locator("#toasts")).toContainText("capacity again");
});

test("signing out forgets what the previous sign-in saw", async ({ page }) => {
  const app = await mockApp(page, { ...IN, fakeClock: true });
  await page.goto("/");
  await live(page);
  await page.locator("#account-button").click();
  await page.locator("#logout").click();
  await expect(page.getByRole("heading", { level: 1 })).toContainText("Sign in");
  dropAlpha(app); // already offline when the next sign-in opens the console, so not news
  app.setAuth("in");
  await page.evaluate(() => (history.pushState(null, "", "/"), dispatchEvent(new PopStateEvent("popstate"))));
  await live(page);
  await page.clock.runFor(15 * 60_000);
  await expect(page.locator("#toasts")).not.toContainText("Worker alpha has been offline");
});

test("the visible tab shows an alert that a hidden tab without permission saw first", async ({ page }) => {
  await stub(page, "default", true);
  const second = await page.context().newPage();
  await stub(second, "default");
  const a = await mockApp(page, { ...IN, fakeClock: true });
  const b = await mockApp(second, { ...IN, fakeClock: true });
  await page.goto("/");
  await second.goto("/");
  await live(page);
  await live(second);
  for (const [p, app] of [[page, a], [second, b]] as const) {
    dropAlpha(app);
    await p.clock.runFor(6 * 60_000);
  }
  await expect(second.locator("#toasts")).toContainText("Worker alpha has been offline");
});

test("the notification command says so when its chunk cannot be loaded", async ({ page }) => {
  await stub(page, "default");
  await mockApp(page, IN);
  let refused = 0;
  await page.route("**/chunk-*.js", async (route) => {
    const response = await route.fetch();
    const text = await response.text();
    if (!text.includes("bridge-alert:")) return route.fulfill({ response, body: text });
    refused++;
    return route.abort();
  });
  await page.goto("/");
  await expect(page.locator("#conn")).toContainText("Live");
  await expect.poll(() => refused).toBeGreaterThan(0);
  await page.locator("#account-button").click();
  await page.locator("#menu-notifications").click();
  await expect(page.locator("#toasts")).toContainText("Notifications did not load. Reload the page.");
});
