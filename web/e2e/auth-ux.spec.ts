// First-run registration, sign-in, sessions and the account menu (AUTH-002, AUTH-005, AUTH-006, WEB-003, WEB-009).
import type { Page } from "@playwright/test";
import { expect, expectAccessible, loginViaUi, navTo, PASSWORD, setupViaUi, signOutViaUi, test, setupWithPasskey, verifyWithPasskey, type Coordinator } from "./fixtures";
import { createHmac } from "node:crypto";

/** The RFC 6238 code of a Base32 secret, `offset` seconds from now. */
function totp(secret: string, offset: number): string {
  const bits = [...secret].map((c) => "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567".indexOf(c).toString(2).padStart(5, "0")).join("");
  const key = Buffer.from(bits.match(/.{8}/g)!.map((byte) => parseInt(byte, 2)));
  const counter = Buffer.alloc(8);
  counter.writeBigUInt64BE(BigInt(Math.floor((Date.now() / 1000 + offset) / 30)));
  const mac = createHmac("sha1", key).update(counter).digest();
  const at = mac[mac.length - 1]! & 0x0f;
  return String((mac.readUInt32BE(at) & 0x7fffffff) % 1_000_000).padStart(6, "0");
}

interface TokenRequest { name: string; scopes: string[]; allowed_cidrs: string[]; allowed_workers: string[] }

/**
 * The Account page, ready to create a token. Chromium registers a virtual passkey and the coordinator creates
 * the token. The other browsers have no virtual authenticator: there the request is answered with a token made
 * on the host, so the form, the secret dialog, the list and revoking are still exercised.
 */
async function tokenAccount(page: Page, coord: Coordinator, browserName: string): Promise<{ passkey: boolean; sent: TokenRequest[]; approve: () => Promise<void> }> {
  const sent: TokenRequest[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST" && new URL(request.url()).pathname === "/api/v1/tokens") sent.push(request.postDataJSON() as TokenRequest);
  });
  if (browserName === "chromium") {
    await setupWithPasskey(page, coord);
    return { passkey: true, sent, approve: () => verifyWithPasskey(page) };
  }
  await setupViaUi(page, coord);
  await page.route("**/api/v1/tokens", async (route) => {
    if (route.request().method() !== "POST") return route.fallback();
    const { name, scopes } = route.request().postDataJSON() as TokenRequest;
    const out = coord.cli("token", "create", name, ...scopes.flatMap((scope) => ["--scope", scope]));
    await route.fulfill({ status: 201, json: { token: { name }, secret: /[A-Za-z0-9_-]{30,}/.exec(out)?.[0] } });
  });
  await page.goto("/account");
  return { passkey: false, sent, approve: async () => {} };
}

test.describe("first-run registration", () => {
  test("explains the setup token, states the policy, shows strength live and validates inline", async ({ page, coord }) => {
    await page.goto("/");
    await expect(page.getByRole("heading", { name: "First-run setup" })).toBeVisible();
    // Where to find the setup token, and what the server enforces, are visible before anything is typed.
    await expect(page.locator("#token-help")).toContainText("bridge-coordinator setup-token");
    await expect(page.locator("#token-help")).toContainText("setup-token");
    await expect(page.locator("#policy-list li")).toHaveCount(2);
    await expect(page.locator('#policy-list li[data-rule="min"]')).toContainText("At least 15 characters");
    await expect(page.locator('#policy-list li[data-rule="min"]')).not.toHaveClass(/met/);

    const pass = page.getByLabel("New password", { exact: true });
    const strengthText = page.locator("#strength-text");
    await pass.fill("short");
    await expect(strengthText).toContainText("Too short");
    await expect(strengthText).toContainText("5 of 15");
    await expect(page.locator(".meter")).toHaveAttribute("data-level", "0");
    await pass.fill("aaaaaaaaaaaaaaaa");
    await expect(strengthText).toContainText("Weak");
    await expect(page.locator('#policy-list li[data-rule="min"]')).toHaveClass(/met/);
    await pass.fill("correct horse battery staple");
    await expect(strengthText).toContainText("Strong");
    await expect(page.locator(".meter")).toHaveAttribute("data-level", "4");
    await expect(page.locator("#strength-tip")).toContainText("not enforced");

    // Show / hide.
    await expect(pass).toHaveAttribute("type", "password");
    await page.getByRole("button", { name: "Show password" }).click();
    await expect(pass).toHaveAttribute("type", "text");
    await page.getByRole("button", { name: "Hide password" }).click();
    await expect(pass).toHaveAttribute("type", "password");

    // Inline, accessible validation: fields are marked invalid, the message is linked and announced, focus goes to the first problem.
    await pass.fill("short");
    await page.getByRole("button", { name: "Create administrator" }).click();
    const token = page.getByLabel("Setup token");
    await expect(token).toHaveAttribute("aria-invalid", "true");
    await expect(token).toBeFocused();
    await expect(page.locator("#setup-token-error")).toHaveAttribute("role", "alert");
    await expect(token).toHaveAttribute("aria-describedby", /setup-token-error/);
    await expect(page.locator("#username-error")).toContainText("Choose a username");
    await expect(page.locator("#password-error")).toContainText("at least 15 characters");
    await expect(page.locator("#form-error")).toContainText("Fix the highlighted fields");
    await expectAccessible(page, "setup with validation errors");

    // Errors clear as the user fixes them.
    await token.fill(coord.setupToken());
    await token.blur();
    await expect(token).not.toHaveAttribute("aria-invalid", "true");
    await page.getByLabel("Administrator username").fill("bad name!");
    await page.getByLabel("Administrator username").blur();
    await expect(page.locator("#username-error")).toContainText("letters, digits");
    await page.getByLabel("Administrator username").fill("root");
    await page.getByLabel("Administrator username").blur();
    await expect(page.locator("#username-error")).toBeEmpty();
  });

  test("a wrong setup token is reported on the token field and the form stays usable", async ({ page }) => {
    await page.goto("/");
    await page.getByLabel("Setup token").fill("definitely-wrong");
    await page.getByLabel("Administrator username").fill("admin");
    await page.getByLabel("New password", { exact: true }).fill(PASSWORD);
    await page.getByLabel("Repeat password").fill(PASSWORD);
    await page.getByRole("button", { name: "Create administrator" }).click();
    await expect(page.locator("#setup-token-error")).toContainText("not the setup token");
    await expect(page.getByLabel("Setup token")).toBeFocused();
    await expect(page.getByRole("button", { name: "Create administrator" })).toBeEnabled();
  });

  test("success is shown and leads straight into the signed-in app", async ({ page, coord, browserName, isMobile }) => {
    const started = Date.now();
    await page.goto("/");
    await page.getByLabel("Setup token").fill(coord.setupToken());
    await page.getByLabel("Administrator username").fill("operator");
    await page.getByLabel("New password", { exact: true }).fill(PASSWORD);
    await page.getByLabel("Repeat password").fill(PASSWORD);
    await page.getByRole("button", { name: "Create administrator" }).click();
    await expect(page.getByRole("heading", { name: "Inbox" })).toBeVisible();
    const elapsedMs = Date.now() - started;
    if (browserName === "chromium") console.log(`UX task first sign-in: ${isMobile ? "Pixel 4" : "1440x900"}, one click, ${elapsedMs} ms`);
    await expect(page.locator(".toast.applied")).toContainText("Setup complete. You are signed in as operator");
    await expect(page.locator("#account-button")).toContainText("operator");
    // The first-run state is gone for good.
    await signOutViaUi(page);
    await expect(page.getByLabel("Setup token")).toHaveCount(0);
  });
});

test.describe("sign-in", () => {
  test("account lists passkey metadata without exposing credential material", async ({ page, coord }) => {
    await setupViaUi(page, coord);
    await page.route("**/api/v1/auth/state", async (route) => {
      const response = await route.fetch();
      const state = await response.json();
      state.passkey_canonical_origin = "https://example.test";
      await route.fulfill({ response, json: state });
    });
    await page.route("**/api/v1/auth/passkeys", (route) => route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ passkeys: [
        { id: "opaque-id", name: "Phone", provider_aaguid: "ea9b8d66-4d01-1d21-3ce4-b6b48cb575d4", created_at: "2026-11-07T10:00:00Z", last_used: null, synced: true, backup_eligible: true },
        { id: "unknown-id", name: "Unknown device", provider_aaguid: "00112233-4455-6677-8899-aabbccddeeff", created_at: "2026-11-07T10:00:00Z", last_used: null, synced: false, backup_eligible: false },
        { id: "zero-id", name: "Private passkey", provider_aaguid: "00000000-0000-0000-0000-000000000000", created_at: "2026-11-07T10:00:00Z", last_used: null, synced: true, backup_eligible: true },
        { id: "missing-id", name: "Legacy device", provider_aaguid: null, created_at: "2026-11-07T10:00:00Z", last_used: null, synced: false, backup_eligible: false },
      ] }),
    }));
    await page.goto("/account");
    const list = page.getByRole("list", { name: "Registered passkeys" });
    await expect(list).toContainText("Phone");
    await expect(list).toContainText("Provider Google Password Manager");
    await expect(list).toContainText("Provider Unknown provider");
    await expect(list).toContainText("Provider not identified");
    await expect(list).toContainText("Provider not reported");
    await expect(list).not.toContainText("00112233-4455-6677-8899-aabbccddeeff");
    await expect(list).toContainText("Synced passkey");
    await expect(list).not.toContainText("private-credential");
  });

  test("passkey re-enrolment requires a password and explicit reset confirmation", async ({ page, coord }) => {
    await setupViaUi(page, coord);
    await page.route("**/api/v1/auth/state", async (route) => {
      const response = await route.fetch();
      const state = await response.json();
      state.passkey_canonical_origin = "https://old.example.test";
      await route.fulfill({ response, json: state });
    });
    await page.goto("/account");
    await page.getByLabel("Current password", { exact: true }).last().fill(PASSWORD);
    const confirmation = page.getByLabel("I understand this removes every registered passkey.");
    await confirmation.check();
    await page.route("**/api/v1/auth/passkeys/re-enroll", async (route) => {
      const body = route.request().postDataJSON();
      expect(body).toEqual({ current_password: PASSWORD, new_origin: new URL(page.url()).origin, confirm: true });
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ ok: true, origin: body.new_origin, registration_required: true }) });
    });
    await page.getByRole("button", { name: "Reset passkeys for this address" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Register a new passkey" })).toContainText("takes the place of the old ones");
  });

  test("creating a token produces a dismissible security banner", async ({ page, coord, browserName }) => {
    // The notice is written by the coordinator's own token route, which only a passkey reaches.
    if (browserName !== "chromium") {
      let notices = [{ id: "n1", category: "api_token_created", created_at: 0 }];
      await page.route("**/api/v1/security/notifications", (route) => route.fulfill({ json: { notifications: notices } }));
      await page.route("**/api/v1/security/notifications/*", (route) => {
        notices = [];
        return route.fulfill({ json: { ok: true } });
      });
    }
    const account = await tokenAccount(page, coord, browserName);
    await page.getByRole("button", { name: "Create token" }).click();
    const form = page.getByRole("dialog", { name: "Create an API token" });
    await form.getByLabel("Token name").fill("banner-test");
    await form.getByLabel("Allowed client networks (optional)").fill("192.0.2.0/24");
    await form.getByRole("button", { name: "Create token" }).click();
    await account.approve();
    await page.getByRole("dialog", { name: "Token created" }).getByRole("button", { name: "Done" }).click();
    expect(account.sent.at(-1)?.allowed_cidrs).toEqual(["192.0.2.0/24"]);
    await expect(page.getByRole("list", { name: "API tokens" })).toContainText(account.passkey ? "Networks 192.0.2.0/24" : "banner-test");
    // The notices are behind a header button with their count (no banner above the page: a late notice would move the content).
    await page.getByRole("button", { name: /^Security notifications, \d+$/ }).click();
    const banner = page.getByRole("region", { name: "Security notifications" });
    await expect(banner).toContainText("An API token was created.");
    const dismiss = banner.getByRole("button", { name: "Dismiss security notification" });
    const count = await dismiss.count();
    await dismiss.first().click();
    await expect(dismiss).toHaveCount(count - 1);
  });

  test("the authenticator app is set up, asked for at sign-in, and the session and audit lists show it", async ({ page, coord }) => {
    await setupViaUi(page, coord);
    await page.goto("/account");
    await page.getByLabel("Password for the authenticator app").fill(PASSWORD);
    await page.getByRole("button", { name: "Set up" }).click();
    const secret = (await page.locator("#totp-secret").textContent()) ?? "";
    // Each code works once, so setting up uses the previous 30-second step and signing in the current one.
    await page.getByLabel("Authenticator code", { exact: true }).fill(totp(secret, -30));
    await page.getByRole("button", { name: "Turn on" }).click();
    const codes = page.getByRole("dialog", { name: "Recovery codes" });
    await expect(codes.locator("code")).toContainText("-");
    await expectAccessible(page, "recovery codes dialog");
    await codes.getByRole("button", { name: "Done" }).click();
    await expect(page.getByRole("list", { name: "Signed-in sessions" })).toContainText("This session");
    await page.getByRole("button", { name: "Show audit log" }).click();
    const audit = page.getByRole("dialog", { name: "Audit log" });
    await expect(audit).toContainText("totp.enabled");
    await expect(audit).toContainText("The hash chain is intact.");
    await expectAccessible(page, "audit log");
    await audit.getByRole("button", { name: "Close" }).click();
    await signOutViaUi(page);
    await page.getByLabel("Username", { exact: true }).fill("admin");
    await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
    await page.getByLabel("Authenticator or recovery code").fill(totp(secret, 0));
    await page.getByRole("button", { name: "Sign in" }).click();
    await expect(page.getByRole("heading", { name: "Inbox", exact: true })).toBeVisible();
  });

  test("slow password sign-in shows visible announced progress until the server responds", async ({ page, coord }) => {
    await setupViaUi(page, coord);
    await signOutViaUi(page);
    await page.route("**/api/v1/auth/login", async (route) => {
      await new Promise((resolve) => setTimeout(resolve, 1500));
      await route.continue();
    });
    await page.getByLabel("Username", { exact: true }).fill("admin");
    await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
    await page.getByRole("button", { name: "Sign in" }).click();

    const progress = page.locator("#login-progress");
    await expect(progress).toBeVisible();
    await expect(progress).toHaveText("Signing in…");
    await expect(progress).toHaveAttribute("aria-live", "polite");
    await expect(page.getByRole("button", { name: "Signing in…" })).toBeDisabled();
    await expect(page.getByRole("heading", { name: "Inbox" })).toBeVisible();
  });

  test("wrong credentials give the same message for a wrong password and an unknown user", async ({ page, coord }) => {
    await setupViaUi(page, coord);
    await signOutViaUi(page);
    const attempt = async (user: string, pass: string) => {
      await page.getByLabel("Username", { exact: true }).fill(user);
      await page.getByLabel("Password", { exact: true }).fill(pass);
      await page.getByRole("button", { name: "Sign in" }).click();
      await expect(page.locator("#form-error")).not.toBeEmpty();
      return page.locator("#form-error").innerText();
    };
    const wrongPassword = await attempt("admin", "not the password!!");
    const password = page.getByLabel("Password", { exact: true });
    await expect(page.getByRole("alert")).toHaveText("Username or password is incorrect. Check both and try again.");
    await expect(password).toBeFocused();
    const unknownUser = await attempt("nobody", "not the password!!");
    expect(unknownUser).toBe(wrongPassword);
    expect(wrongPassword).toBe("Username or password is incorrect. Check both and try again.");
    expect(wrongPassword).not.toMatch(/no such user|unknown user|does not exist/i);
  });

  test("shows a caps lock warning while the password field has focus", async ({ page, coord }) => {
    await setupViaUi(page, coord);
    await signOutViaUi(page);
    const pass = page.getByLabel("Password", { exact: true });
    await pass.focus();
    await expect(page.locator("#password-caps")).toBeHidden();
    await pass.evaluate((el) => {
      const event = new KeyboardEvent("keydown", { key: "A", bubbles: true });
      Object.defineProperty(event, "getModifierState", { value: (modifier: string) => modifier === "CapsLock" && false });
      el.dispatchEvent(event);
    });
    await expect(page.locator("#password-caps")).toBeHidden();
    await pass.evaluate((el) => el.dispatchEvent(new KeyboardEvent("keydown", { key: "A", modifierCapsLock: true, bubbles: true })));
    await expect(page.locator("#password-caps")).toBeVisible();
    await expect(page.locator("#password-caps")).toContainText("Caps Lock is on");
    await pass.evaluate((el) => el.dispatchEvent(new KeyboardEvent("keyup", { key: "CapsLock", modifierCapsLock: false, bubbles: true })));
    await expect(page.locator("#password-caps")).toBeHidden();
  });

  test("rate limiting says when to retry and treats every user name alike (no enumeration)", async ({ page, coord }) => {
    await setupViaUi(page, coord);
    await signOutViaUi(page);
    const users = ["admin", "nobody", "admin", "root", "admin"];
    for (const [i, user] of users.entries()) {
      await page.getByLabel("Username", { exact: true }).fill(user);
      await page.getByLabel("Password", { exact: true }).fill(`wrong password ${i}`);
      await page.getByRole("button", { name: "Sign in" }).click();
      await expect(page.locator("#form-error")).toContainText("incorrect");
    }
    // The sixth attempt is refused, whatever the user name.
    await page.getByLabel("Username", { exact: true }).fill("someone-else");
    await page.getByLabel("Password", { exact: true }).fill("another wrong one");
    await page.getByRole("button", { name: "Sign in" }).click();
    const box = page.locator("#form-error");
    await expect(box).toContainText("Too many failed sign-in attempts");
    await expect(box).toContainText(/try again in (\d+ min )?\d+ s \(at \d\d:\d\d:\d\d\)/);
    await expect(page.getByRole("button", { name: /Try again in/ })).toBeDisabled();
    expect(await box.innerText()).not.toMatch(/someone-else|admin|exists/i);
    await expectAccessible(page, "login rate limited");
  });

  test("a session ended while the page is open shows a session-expired notice; sign-out shows a signed-out notice", async ({ page, coord, context }) => {
    await setupViaUi(page, coord);
    await navTo(page, "Missions");
    await expect(page.getByRole("heading", { name: "No missions yet" })).toBeVisible();
    await context.clearCookies();
    await page.getByLabel("Search missions", { exact: true }).fill("x");
    await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();
    await expect(page.locator("#login-notice")).toHaveAttribute("data-kind", "expired");
    await expect(page.locator("#login-notice")).toContainText("session expired");
    await loginViaUi(page);
    await signOutViaUi(page);
    await expect(page.locator("#login-notice")).toHaveAttribute("data-kind", "signed-out");
    await expectAccessible(page, "login with notice");
  });

  test("after signing in a deep link is opened", async ({ page, coord }) => {
    await setupViaUi(page, coord);
    await signOutViaUi(page);
    await page.goto("/diagnostics");
    await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();
    await page.getByLabel("Username", { exact: true }).fill("admin");
    await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
    await page.getByRole("button", { name: "Sign in" }).click();
    await expect(page).toHaveURL(/\/diagnostics$/);
    await expect(page.getByRole("heading", { name: "Diagnostics" })).toBeVisible();
  });

  test("remember this device selects the session lifetime that the server applies", async ({ page, coord, context }) => {
    await setupViaUi(page, coord);
    await signOutViaUi(page);
    // The explanation quotes the server's policy.
    await expect(page.locator("#remember-hint")).toContainText("2 h without activity or 12 h at most");
    await expect(page.locator("#remember-hint")).toContainText("7 days");
    const cookie = async () => (await context.cookies()).find((c) => c.name === "__Host-bridge_session");
    // Not remembered: a browser-session cookie, and the account page says so.
    await page.getByLabel("Username", { exact: true }).fill("admin");
    await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
    await expect(page.getByLabel("Remember this device")).not.toBeChecked();
    await page.getByRole("button", { name: "Sign in" }).click();
    await expect(page.getByRole("heading", { name: "Inbox" })).toBeVisible();
    expect((await cookie())?.expires).toBe(-1);
    await navTo(page, "Account");
    await expect(page.locator("#acct-session").locator("..")).toContainText("Not remembered");
    await expect(page.locator("#acct-session").locator("..")).toContainText("2 h without activity");
    // Remembered: a persistent cookie of about seven days.
    await signOutViaUi(page);
    await page.getByLabel("Username", { exact: true }).fill("admin");
    await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
    await page.getByLabel("Remember this device").check();
    await page.getByRole("button", { name: "Sign in" }).click();
    await expect(page.getByRole("heading", { name: "Inbox" })).toBeVisible();
    const days = ((await cookie())?.expires ?? 0) - Date.now() / 1000;
    expect(days).toBeGreaterThan(6.9 * 86400);
    expect(days).toBeLessThan(7.1 * 86400);
    await navTo(page, "Account");
    await expect(page.locator("#acct-session").locator("..")).toContainText("Remembered");
    await expect(page.locator("#acct-session").locator("..")).toContainText("8 h without activity");
  });
});

test.describe("account menu and password change", () => {
  test("account explains how to enable passkeys when the browser cannot use them", async ({ page, coord }) => {
    await page.addInitScript(() => {
      Object.defineProperty(window, "PublicKeyCredential", { configurable: true, value: undefined });
    });
    await setupViaUi(page, coord);
    await navTo(page, "Account");
    const guidance = page.locator("#passkey-support-guidance");
    await expect(guidance).toBeVisible();
    await expect(guidance).toContainText("Passkeys need a trusted address such as Tailscale.");
    const link = guidance.getByRole("link", { name: "Enable passkeys (optional)" });
    await expect(link).toHaveAttribute("href", /install\.md#enable-passkeys-optional$/);
  });

  test("the account menu shows who is signed in and offers password change and sign out", async ({ page, coord }) => {
    await setupViaUi(page, coord);
    const button = page.locator("#account-button");
    await expect(button).toHaveAttribute("aria-expanded", "false");
    await button.click();
    await expect(button).toHaveAttribute("aria-expanded", "true");
    const panel = page.getByRole("menu");
    await expect(button).toHaveAccessibleName(/admin/);
    await expect(panel.getByRole("menuitem", { name: "Account" })).toBeVisible();
    await expect(panel.getByRole("menuitem", { name: "Sign out" })).toBeVisible();
    await expectAccessible(page, "account menu open");
    await page.keyboard.press("Escape");
    await expect(panel).toBeHidden();
    await expect(button).toBeFocused();
    await button.click();
    await panel.getByRole("menuitem", { name: "Account" }).click();
    await expect(page).toHaveURL(/\/account$/);
    await expect(page.getByRole("heading", { name: "Account" })).toBeVisible();
  });

  test("a tab keeps working after another tab renewed the sign-in", async ({ page, coord, context }) => {
    await setupViaUi(page, coord);
    coord.cli("token", "create", "two-tabs");
    await page.goto("/account");
    await expect(page.getByRole("list", { name: "API tokens" })).toContainText("two-tabs");
    const other = await context.newPage();
    await other.goto("/account");
    await other.evaluate(async (password) => {
      const state = (await fetch("/api/v1/auth/state").then((r) => r.json())) as { csrf_token: string };
      const response = await fetch("/api/v1/auth/step-up", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": state.csrf_token },
        body: JSON.stringify({ password }),
      });
      if (!response.ok) throw new Error(`step-up failed: ${response.status}`);
    }, PASSWORD);
    await page.getByRole("button", { name: "Actions for token two-tabs" }).click();
    await page.getByRole("menuitem", { name: "Revoke token" }).click();
    await expect(page.getByRole("list", { name: "API tokens" })).not.toContainText("two-tabs");
  });

  test("password change checks the current password and the new password rules inline, then signs out", async ({ page, coord }) => {
    await setupViaUi(page, coord);
    await navTo(page, "Account");
    await page.getByLabel("Current password", { exact: true }).fill("not my password!");
    await page.getByLabel("New password", { exact: true }).fill("another long passphrase");
    await page.getByLabel("Repeat new password", { exact: true }).fill("another long passphrase");
    await page.getByRole("button", { name: "Change password" }).click();
    await expect(page.locator("#current-password-error")).toContainText("not correct");
    await page.getByLabel("Current password", { exact: true }).fill(PASSWORD);
    await page.getByLabel("Repeat new password", { exact: true }).fill("different");
    await page.getByRole("button", { name: "Change password" }).click();
    await expect(page.locator("#new-password-confirm-error")).toContainText("do not match");
    await page.getByLabel("Repeat new password", { exact: true }).fill("another long passphrase");
    await page.getByRole("button", { name: "Change password" }).click();
    await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();
    await expect(page.locator("#login-notice")).toContainText("Every session was signed out");
    await loginViaUi(page, "admin", "another long passphrase");
  });

  // The coordinator closes the live stream before it answers the request that ends the session. The answer is held back here until the page
  // has asked for its sign-in state because of the closed stream, which is the order a slow machine shows.
  for (const how of ["password", "logout", "this session"] as const) {
    test(`${how}: the notice names the operator's own action when the stream closes before the answer`, async ({ page, coord }) => {
      await setupViaUi(page, coord);
      await navTo(page, "Diagnostics");
      await expect(page.locator("dt", { hasText: "Live stream" }).locator("+ dd")).toHaveText("live");
      await navTo(page, "Account");
      await page.route(how === "password" ? "**/api/v1/auth/password" : /\/api\/v1\/auth\/(logout|sessions\/)/, async (route) => {
        const noticed = page.waitForResponse(async (r) => r.url().endsWith("/api/v1/auth/state") && !((await r.json()) as { authenticated: boolean }).authenticated);
        const response = await route.fetch();
        await noticed;
        await page.evaluate(() => new Promise((done) => setTimeout(done, 200)));
        await route.fulfill({ response });
      });
      if (how === "password") {
        await page.getByLabel("Current password", { exact: true }).fill(PASSWORD);
        await page.getByLabel("New password", { exact: true }).fill("another long passphrase");
        await page.getByLabel("Repeat new password", { exact: true }).fill("another long passphrase");
        await page.getByRole("button", { name: "Change password" }).click();
      } else if (how === "this session") {
        await page.getByRole("button", { name: "End this session" }).click();
      } else {
        await signOutViaUi(page);
      }
      await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();
      await expect(page.locator("#login-notice")).toContainText(how === "password" ? "Password changed" : "You signed out");
    });
  }

  test("API tokens can be scoped, shown once, listed and revoked from account settings", async ({ page, coord, browserName }) => {
    const account = await tokenAccount(page, coord, browserName);
    await expect(page.getByRole("heading", { name: "API tokens" })).toBeVisible();
    // Creating a token happens in a dialog that ends in the one-time secret.
    await page.getByRole("button", { name: "Create token" }).click();
    const form = page.getByRole("dialog", { name: "Create an API token" });
    await form.getByLabel("Token name").fill("automation-key");
    await form.getByLabel("read", { exact: true }).uncheck();
    await form.getByLabel("operate", { exact: true }).check();
    await form.getByRole("button", { name: "Create token" }).click();
    await account.approve();
    const shown = page.getByRole("dialog", { name: "Token created" });
    const secret = shown.locator(".token-secret code");
    await expect(secret).toContainText(/^.{30,}$/);
    await expect(shown.getByRole("button", { name: "Copy token" })).toBeFocused();
    // Escape asks before the secret is discarded.
    await page.keyboard.press("Escape");
    await page.getByRole("dialog", { name: "Close without saving it?" }).getByRole("button", { name: "Go back" }).click();
    await expect(secret).toBeVisible();
    await shown.getByRole("button", { name: "Done" }).click();
    await expect(page.getByRole("list", { name: "API tokens" })).toContainText("automation-key");
    await expect(page.getByRole("list", { name: "API tokens" })).toContainText("operate");
    await expect(page.getByRole("list", { name: "API tokens" })).toContainText("Not used yet");
    await page.getByRole("button", { name: "Actions for token automation-key" }).click();
    await page.getByRole("menuitem", { name: "Revoke token" }).click();
    await expect(page.getByRole("list", { name: "API tokens" })).not.toContainText("automation-key");
  });

  test("API tokens can be restricted to selected workers", async ({ page, coord, browserName }) => {
    const account = await tokenAccount(page, coord, browserName);
    coord.cli("worker", "add", "token-worker-a");
    coord.cli("worker", "add", "token-worker-b");
    await page.getByRole("button", { name: "Create token" }).click();
    const form = page.getByRole("dialog", { name: "Create an API token" });
    const workers = form.getByLabel("Allowed workers (optional)");
    await expect(workers.locator("option")).toHaveCount(2);
    await workers.selectOption("token-worker-a");
    await form.getByLabel("Token name").fill("worker-limited-key");
    await form.getByRole("button", { name: "Create token" }).click();
    await account.approve();
    await page.getByRole("dialog", { name: "Token created" }).getByRole("button", { name: "Done" }).click();
    expect(account.sent.at(-1)?.allowed_workers).toEqual(["token-worker-a"]);
    if (!account.passkey) return;
    await expect(page.getByRole("list", { name: "API tokens" })).toContainText("Workers token-worker-a");
    await expect(page.getByRole("list", { name: "API tokens" })).not.toContainText("Workers token-worker-b");
  });
});
