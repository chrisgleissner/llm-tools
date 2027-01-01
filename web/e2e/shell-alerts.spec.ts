// The alerts over the life of a console: hidden tabs, navigation, sign-out, two tabs and a chunk that did not load (PRD-018).
// Headless browsers report every tab as visible, so a hidden tab is a stub of both `document.hidden` and `document.visibilityState`.
import type { Page } from "@playwright/test";
import { expect, test } from "./fixtures";
import { changeWorker, listsShown, mockApp, NOW } from "./mock";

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
async function live(page: Page, shown = listsShown): Promise<void> {
  await expect(page.locator("#conn")).toContainText("Live");
  await page.clock.runFor(2500);
  await expect(page.locator(".notify-offer")).toBeAttached();
  await shown(page);
}
const toMissions = async (page: Page) => {
  await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Missions", exact: true }).click();
  await expect(page).toHaveURL(/missions$/);
  // The new page, not the one that is about to go: the clock must not be stepped while neither has its alerts.
  await expect(page.getByRole("heading", { level: 1, name: "Missions" })).toBeVisible();
};
const dropAlpha = (page: Page, app: Awaited<ReturnType<typeof mockApp>>) => changeWorker(page, app, "alpha", { state: "offline" });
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
  await dropAlpha(page, app);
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

const signOut = async (page: Page) => {
  await page.locator("#account-button").click();
  await page.locator("#logout").click();
  await expect(page.getByRole("heading", { level: 1 })).toContainText("Sign in");
};
const signIn = async (page: Page, app: Awaited<ReturnType<typeof mockApp>>) => {
  app.setAuth("in");
  await page.evaluate(() => (history.pushState(null, "", "/"), dispatchEvent(new PopStateEvent("popstate"))));
};

test("signing out forgets what the previous sign-in saw", async ({ page }) => {
  const app = await mockApp(page, { ...IN, fakeClock: true });
  await page.goto("/");
  await live(page);
  await signOut(page);
  await expect(page.locator("body")).toContainText("You signed out");
  app.setWorker("alpha", { state: "offline" }); // already offline when the next sign-in opens the console, so not news
  await signIn(page, app);
  await live(page);
  await page.clock.runFor(15 * 60_000);
  await expect(page.locator("#toasts")).not.toContainText("Worker alpha has been offline");
});

test("nothing of one user's session reaches the next one: toasts, alert claims and the usage answer", async ({ page }) => {
  const app = await mockApp(page, { ...IN, fakeClock: true });
  await page.goto("/");
  await live(page);
  await expect(page.locator("#capacity")).toContainText("Claude");
  await dropAlpha(page, app);
  await page.clock.runFor(7 * 60_000);
  await expect(page.locator("#toasts")).toContainText("Worker alpha has been offline");
  app.setWorker("alpha", { state: "online" });
  await signOut(page);

  // The second user: the first usage read is slow.
  app.setProviderReady("claude", true);
  let usage = () => {};
  const slow = new Promise<void>((r) => (usage = r));
  await page.route("**/api/v1/workers/*/usage?*", async (route) => {
    await slow;
    return route.fallback();
  });
  await signIn(page, app);
  // No usage answer yet: the Inbox shows that the lists are there.
  await live(page, (p) => expect(p.locator("#main")).toContainText("Refactor the parser"));
  await expect(page.locator("#toasts")).not.toContainText("Worker alpha");
  usage();
  await expect(page.locator("#capacity")).toContainText("Claude");
  await page.waitForTimeout(500); // real time: a toast would be there by now
  await expect(page.locator("#toasts")).not.toContainText("capacity again");
  await dropAlpha(page, app);
  await page.clock.runFor(7 * 60_000);
  await expect(page.locator("#toasts"), "the first user's claim does not silence the second").toContainText("Worker alpha has been offline");
});

test("a list read still running at sign-out does not reach the next session", async ({ page }) => {
  const app = await mockApp(page, { ...IN, fakeClock: true });
  await page.goto("/");
  await live(page);
  let answer = () => {};
  const gate = new Promise<void>((r) => (answer = r));
  let held = 0;
  await page.route("**/api/v1/missions", async (route) => {
    if (held++) return route.fallback();
    await gate;
    return route.fallback().catch(() => {});
  });
  app.emitStream({ type: "worker", worker: "alpha", state: "online" });
  await page.clock.runFor(1000);
  await expect.poll(() => held).toBeGreaterThan(0);
  await signOut(page);
  answer();
  await page.waitForTimeout(800); // real time: the answer arrives while signed out
  app.setWorker("alpha", { state: "offline" }); // already offline when the next session opens, so not news
  await signIn(page, app);
  await live(page);
  await page.clock.runFor(15 * 60_000);
  await expect(page.locator("#toasts")).not.toContainText("Worker alpha has been offline");
});

test("an alert toast stays over a change of page until it is dismissed", async ({ page }) => {
  const app = await mockApp(page, { ...IN, fakeClock: true });
  await page.goto("/");
  await live(page);
  await dropAlpha(page, app);
  await page.clock.runFor(7 * 60_000);
  const toast = page.locator("#toasts").getByText("Worker alpha has been offline");
  await expect(toast).toBeVisible();
  await toMissions(page);
  await live(page);
  await expect(toast).toHaveCount(1);
  await expect(toast).toBeVisible();
  await page.getByRole("button", { name: "Dismiss notification" }).click();
  await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Inbox", exact: true }).click();
  await live(page);
  await expect(toast).toHaveCount(0);
});

test("an outage announced in one tab is not announced again by another that held it", async ({ page }) => {
  await stub(page, "default");
  const second = await page.context().newPage();
  await stub(second, "default", true);
  const a = await mockApp(page, { ...IN, fakeClock: true });
  const b = await mockApp(second, { ...IN, fakeClock: true });
  await page.goto("/");
  await second.goto("/");
  await live(page);
  await live(second);
  await dropAlpha(page, a);
  await dropAlpha(second, b);
  await page.clock.runFor(8 * 60_000);
  await second.clock.runFor(8 * 60_000);
  await expect(page.locator("#toasts")).toContainText("Worker alpha has been offline");
  await page.clock.runFor(40 * 60_000);
  await second.clock.runFor(40 * 60_000);
  await second.evaluate(() => ((window as unknown as Stubbed).__hidden = false, document.dispatchEvent(new Event("visibilitychange"))));
  await expect(second.locator("#conn")).toContainText("Live");
  await expect(second.locator("#toasts")).not.toContainText("offline");
});

test("an alert held while the tab was hidden names the time gone by when it is shown", async ({ page }) => {
  await stub(page, "default", true);
  const app = await mockApp(page, { ...IN, fakeClock: true });
  await page.goto("/");
  await live(page);
  await dropAlpha(page, app);
  await page.clock.runFor(8 * 60_000);
  await page.clock.runFor(60 * 60_000);
  await page.evaluate(() => ((window as unknown as Stubbed).__hidden = false, document.dispatchEvent(new Event("visibilitychange"))));
  await expect(page.locator("#toasts")).toContainText(/offline for (68|69) min/);
});

test("a worker that reconnects right after a sleep is not announced", async ({ page }) => {
  const app = await mockApp(page, { ...IN, fakeClock: true });
  await page.goto("/");
  await live(page);
  const now = await page.evaluate(() => Math.floor(Date.now() / 1000));
  await changeWorker(page, app, "alpha", { state: "offline", last_seen: now });
  await page.clock.runFor(1000);
  await page.clock.fastForward(8 * 3600_000);
  await page.clock.runFor(10_000);
  await changeWorker(page, app, "alpha", { state: "online" });
  await page.clock.runFor(2 * 60_000);
  await expect(page.locator("#toasts")).not.toContainText("offline");
});

/** Every usage read answers with a waiting provider whose limit resets at `reset()` (epoch seconds). */
async function waitingUntil(page: Page, reset: () => Promise<number>): Promise<void> {
  await page.route("**/api/v1/workers/*/usage?*", async (route) => {
    const providers = [{ provider: "claude", available: true, ready: false, scopes: [{ scope: "5h", remaining_percent: 0, reset_epoch: await reset() }] }];
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ state: "done", result: { outcome: "ok", result: { available: true, providers }, error: null } }) });
  });
}

test("a reset time that keeps moving causes at most one read a minute", async ({ page }) => {
  await stub(page, "granted");
  await mockApp(page, { ...IN, fakeClock: true });
  await waitingUntil(page, async () => Math.floor((await page.evaluate(() => Date.now())) / 1000) + 5);
  await page.goto("/");
  await live(page);
  await expect(page.locator("#capacity")).toContainText("Claude");
  await hide(page);
  const reads = usageReads(page);
  for (let i = 0; i < 60; i++) {
    await page.clock.runFor(5000);
    await page.waitForTimeout(30);
  }
  expect(reads.length, "5 minutes").toBeLessThanOrEqual(6);
});

test("tabs spread their read at a reset over some seconds", async ({ page }) => {
  await stub(page, "granted");
  await page.addInitScript(() => void (Math.random = () => 0.9));
  await mockApp(page, { ...IN, fakeClock: true });
  const reset = Math.floor(NOW.getTime() / 1000) + 90;
  await waitingUntil(page, async () => reset);
  await page.goto("/");
  await live(page);
  await expect(page.locator("#capacity")).toContainText("Claude");
  await hide(page);
  const reads = usageReads(page);
  const at = await page.evaluate(() => Date.now() / 1000);
  await page.clock.runFor(Math.round((reset + 7 - at) * 1000));
  await page.waitForTimeout(500);
  expect(reads).toEqual([]);
  await page.clock.runFor(5000);
  await expect.poll(() => reads.length).toBeGreaterThan(0);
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
    await dropAlpha(p, app);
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

test("on a phone, one change of the page repositions a toast once, however many pages were visited", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.addInitScript(() => {
    const w = window as unknown as { __floors: number };
    w.__floors = 0;
    const set = CSSStyleDeclaration.prototype.setProperty;
    CSSStyleDeclaration.prototype.setProperty = function (name, ...rest) {
      if (name === "--toast-floor") w.__floors++;
      return set.call(this, name, ...rest);
    };
  });
  const app = await mockApp(page, { ...IN, fakeClock: true });
  await page.goto("/");
  await live(page);
  await dropAlpha(page, app);
  await page.clock.runFor(7 * 60_000);
  await expect(page.locator("#toasts")).toContainText("Worker alpha has been offline");
  for (let i = 0; i < 20; i++) {
    const name = i % 2 ? "Inbox" : "Missions";
    await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name, exact: true }).click();
    await expect(page.getByRole("heading", { level: 1, name })).toBeVisible();
  }
  const moves = await page.evaluate(async () => {
    const w = window as unknown as { __floors: number };
    const before = w.__floors;
    document.getElementById("main")?.append(document.createElement("span"));
    await Promise.resolve();
    return w.__floors - before;
  });
  expect(moves).toBe(1);
});
