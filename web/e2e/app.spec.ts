import { expect, expectAccessible, expectNoHorizontalScroll, loginViaUi, navTo, PASSWORD, setupViaUi, signOutViaUi, test } from "./fixtures";

test("first-run setup signs in and shows the Inbox; unauthenticated visits go to login", async ({ page, coord }) => {
  await setupViaUi(page, coord);
  await expect(page).toHaveURL(/\/$/);
  await expect(page.locator("#conn")).toContainText("Live");
  await expect(page.getByRole("heading", { name: "No workers yet" })).toBeVisible();
  await expect(page.locator("[data-q=need-me]")).toHaveText("Nothing needs you");
  // The setup token is consumed.
  await signOutViaUi(page);
  await expect(page).toHaveURL(/\/login$/);
  await expect(page.locator("#login-notice")).toContainText("You signed out");
  // A deep link while signed out lands on login, not on data.
  await page.goto("/missions");
  await expect(page).toHaveURL(/\/login$/);
  await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();
});

test("wrong password shows an error; correct password signs in; logout ends the session", async ({ page, coord }) => {
  await setupViaUi(page, coord);
  await signOutViaUi(page);
  await page.getByLabel("Username", { exact: true }).fill("admin");
  await page.getByLabel("Password", { exact: true }).fill("wrong password!!");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.locator("#form-error")).toContainText("Username or password is incorrect. Check both and try again.");
  await loginViaUi(page);
  await signOutViaUi(page);
  await expect(page).toHaveURL(/\/login$/);
  await page.goto("/workers");
  await expect(page).toHaveURL(/\/login$/);
});

test("setup rejects a wrong token and mismatched passwords", async ({ page, coord }) => {
  await page.goto("/");
  await page.getByLabel("Setup token").fill("not-the-token");
  await page.getByLabel("Administrator username").fill("admin");
  await page.getByLabel("New password", { exact: true }).fill(PASSWORD);
  await page.getByLabel("Repeat password").fill("different password");
  await page.getByRole("button", { name: "Create administrator" }).click();
  await expect(page.locator("#password-confirm-error")).toContainText("do not match");
  await page.getByLabel("Repeat password").fill(PASSWORD);
  await page.getByRole("button", { name: "Create administrator" }).click();
  await expect(page.locator("#setup-token-error")).toContainText("not the setup token");
  expect(coord.setupToken()).not.toBe("");
});

test("workers added with the CLI are listed as offline", async ({ page, coord }) => {
  coord.cli("worker", "add", "alpha");
  coord.cli("worker", "add", "beta");
  await setupViaUi(page, coord);
  await navTo(page, "Workers");
  await expect(page.getByRole("heading", { name: "Workers" })).toBeVisible();
  const rows = page.locator('[data-entity^="worker:"]');
  await expect(rows).toHaveCount(2);
  for (const name of ["alpha", "beta"]) {
    const row = page.locator(`[data-entity="worker:${name}"]`);
    await expect(row.locator(".pill")).toContainText(/offline/i);
    await expect(row).toContainText("never");
  }
  await expectNoHorizontalScroll(page);
});

test("missions index is empty without workers and the SPA serves deep links", async ({ page, coord }) => {
  await setupViaUi(page, coord);
  await page.goto("/missions");
  await expect(page.getByRole("heading", { name: "Missions", exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "No missions yet" })).toBeVisible();
  await page.goto("/missions/nobody/none");
  await expect(page.getByRole("heading", { name: "Mission not found" })).toBeVisible();
  await expect(page.getByText("The coordinator has no mission none on worker nobody.")).toBeVisible();
  await expect(page.getByRole("tab")).toHaveCount(0);
  await page.goto("/does/not/exist");
  await expect(page.getByRole("heading", { name: "Not found" })).toBeVisible();
});

test("keyboard: skip link, navigation and sign-in work without a mouse", async ({ page, coord, browserName }) => {
  // WebKit, like Safari, leaves links out of the Tab order; Option+Tab walks every control.
  const TAB = browserName === "webkit" ? "Alt+Tab" : "Tab";
  await setupViaUi(page, coord);
  await signOutViaUi(page);
  await page.goto("/login");
  await page.getByLabel("Username", { exact: true }).focus();
  await page.keyboard.type("admin");
  await page.keyboard.press(TAB);
  await page.keyboard.type(PASSWORD);
  await page.getByRole("button", { name: "Sign in" }).focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("heading", { name: "Inbox" })).toBeVisible();
  // main has focus after navigation; the first Tab stop is the skip link.
  // Move the sequential focus starting point to the top of the document, as a fresh page load does.
  await page.evaluate(() => {
    const marker = document.createElement("span");
    marker.tabIndex = -1;
    document.body.prepend(marker);
    marker.focus();
    marker.remove();
  });
  await page.keyboard.press(TAB);
  await expect(page.getByRole("link", { name: "Skip to content" })).toBeFocused();
  // Keyboard focus is visible: the focused element has an outline.
  expect(await page.evaluate(() => getComputedStyle(document.activeElement as Element).outlineStyle)).not.toBe("none");
  const name = () => page.evaluate(() => (document.activeElement?.getAttribute("aria-label") || document.activeElement?.textContent || "").trim().slice(0, 40));
  const reached: string[] = [];
  // Security notices add dismiss buttons ahead of navigation; keep the keyboard walk tied to
  // landmarks rather than a fragile fixed number of tab stops.
  for (let i = 0; i < 24; i++) {
    await page.keyboard.press(TAB);
    reached.push(await name());
  }
  for (const label of ["LLM Bridge", "Inbox", "Workers", "Missions", "Sessions", "Usage"]) expect(reached.some((r) => r.includes(label)), `${label} in ${reached.join(" | ")}`).toBe(true);
  expect(reached.some((r) => r.includes("Account menu"))).toBe(true);
  await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Workers" }).focus();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/\/workers$/);
  await expect(page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Workers" })).toHaveAttribute("aria-current", "page");
});

test("theme toggle cycles and persists", async ({ page, coord }) => {
  await setupViaUi(page, coord);
  const toggle = async () => {
    await page.locator("#account-button").click();
    await page.locator("#menu-theme").click();
  };
  await toggle();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  await toggle();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
});

test("password change signs out and the new password works", async ({ page, coord }) => {
  await setupViaUi(page, coord);
  await navTo(page, "Account");
  await page.getByLabel("Current password", { exact: true }).fill(PASSWORD);
  await page.getByLabel("New password", { exact: true }).fill("another long passphrase");
  await page.getByLabel("Repeat new password", { exact: true }).fill("another long passphrase");
  await page.getByRole("button", { name: "Change password" }).click();
  await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();
  await expect(page.locator("#login-notice")).toContainText("Password changed");
  await loginViaUi(page, "admin", "another long passphrase");
});

test("diagnostics shows coordinator data", async ({ page, coord }) => {
  await setupViaUi(page, coord);
  await navTo(page, "Diagnostics");
  await expect(page.getByRole("heading", { name: "Coordinator" })).toBeVisible();
  await expect(page.locator("dt", { hasText: "Protocol" })).toBeVisible();
  await expect(page.locator("dt", { hasText: "Live stream" }).locator("+ dd")).toHaveText("live");
});

test("static responses carry the security headers and the app logs no console errors", async ({ page, coord, request, browserName }) => {
  const r = await request.get(coord.url + "/");
  const h = r.headers();
  expect(h["content-security-policy"]).toContain("default-src 'self'");
  // xterm.js injects <style> elements, so only style-src allows 'unsafe-inline'; scripts stay 'self' only.
  const csp = h["content-security-policy"] ?? "";
  expect(csp).toContain("script-src 'self';");
  expect(csp.replace("style-src 'self' 'unsafe-inline'", "")).not.toContain("unsafe-inline");
  expect(h["x-content-type-options"]).toBe("nosniff");
  expect(h["referrer-policy"]).toBe("no-referrer");
  expect(h["x-frame-options"]).toBe("DENY");
  expect(h["strict-transport-security"]).toBeTruthy();
  // No console errors (including CSP violations) while using the app.
  const problems: string[] = [];
  // WebKit reports the Chromium and Firefox viewport key `interactive-widget` as an error and ignores it.
  page.on("console", (m) => m.type() === "error" && !(browserName === "webkit" && m.text().startsWith('Viewport argument key "interactive-widget"')) && problems.push(m.text()));
  page.on("pageerror", (e) => problems.push(String(e)));
  await setupViaUi(page, coord);
  await navTo(page, "Diagnostics");
  await expect(page.getByRole("heading", { name: "Coordinator" })).toBeVisible();
  expect(problems).toEqual([]);
});

test("pages have no horizontal scroll and no accessibility violations", async ({ page, coord }) => {
  coord.cli("worker", "add", "alpha");
  await page.goto("/");
  await expectNoHorizontalScroll(page);
  await expectAccessible(page, "setup");
  await setupViaUi(page, coord);
  for (const name of ["Inbox", "Workers", "Missions", "Sessions", "Usage", "Diagnostics", "Account"] as const) {
    await navTo(page, name);
    await expect(page.getByRole("heading", { name: name === "Usage" ? "Provider usage" : name, exact: true })).toBeVisible();
    if (name === "Diagnostics") await expect(page.getByRole("heading", { name: "Coordinator" })).toBeVisible();
    await expectNoHorizontalScroll(page);
    await expectAccessible(page, name);
  }
  await signOutViaUi(page);
  await expectAccessible(page, "login");
});
