import { test as base, expect, type Page } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";
import { execFileSync, spawn, type ChildProcess } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { request as httpsRequest } from "node:https";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";

const repo = resolve(import.meta.dirname, "../..");
const targetDir = process.env.CARGO_TARGET_DIR ?? join(repo, "coordinator", "target");
export const BIN = process.env.BRIDGE_COORDINATOR_BIN ?? join(targetDir, "release", "bridge-coordinator");
export const PASSWORD = "correct horse battery";
/**
 * Bound for the first element of a freshly opened page. A new browser context fetches and parses the bundle
 * and waits for the auth-state answer before anything renders; on the hosted Windows runners that took more
 * than the 10 s default of `expect` right after the coordinator started (auth-ux and passkey-login in CI).
 * Later assertions on the same page keep the default.
 */
export const FIRST_RENDER = { timeout: 30_000 } as const;

/** One GET against the coordinator, trusting only its own CA. Resolves with the status and body. */
function get(url: string, ca: Buffer, path: string): Promise<{ status: number; body: string }> {
  return new Promise((ok, fail) => {
    const req = httpsRequest(new URL(path, url), { ca, servername: "localhost", timeout: 5_000 }, (res) => {
      let body = "";
      res.on("data", (d: Buffer) => (body += d.toString()));
      res.on("end", () => ok({ status: res.statusCode ?? 0, body }));
    });
    req.on("timeout", () => req.destroy(new Error(`GET ${path} timed out`)));
    req.on("error", fail);
    req.end();
  });
}

/**
 * The browser's first requests are the page, its script and the auth state. Make each of them once before a
 * test starts, so the server's first database read, the file cache and the TLS set-up are not part of the
 * test's first-render budget, and a coordinator that listens but cannot answer fails the fixture with a clear
 * message instead of a locator timeout.
 */
async function waitUntilServing(url: string, data: string): Promise<void> {
  const ca = readFileSync(join(data, "ca.pem"));
  const deadline = Date.now() + 30_000;
  const fetchOk = async (path: string): Promise<string> => {
    for (;;) {
      try {
        const r = await get(url, ca, path);
        if (r.status === 200) return r.body;
      } catch {
        // not answering yet
      }
      if (Date.now() > deadline) throw new Error(`coordinator listens on ${url} but did not answer GET ${path} with 200 within 30 s`);
      await new Promise((r) => setTimeout(r, 100));
    }
  };
  const page = await fetchOk("/");
  await fetchOk("/api/v1/auth/state");
  const script = /<script[^>]*\ssrc="([^"]+)"/.exec(page)?.[1];
  if (script) await fetchOk(script);
}

export interface Coordinator {
  url: string;
  dir: string;
  setupToken: () => string;
  /** Run a bridge-coordinator subcommand against this data directory; returns stdout. */
  cli: (...args: string[]) => string;
  /** `admin reset-password` on the host, the way an SSH session would run it; `input` is what is typed or piped. */
  resetPassword: (args: string[], input?: string) => string;
}

async function startCoordinator(): Promise<{ coord: Coordinator; stop: () => Promise<void> }> {
  const dir = mkdtempSync(join(tmpdir(), "bridge-e2e-"));
  const data = join(dir, "data");
  execFileSync(BIN, ["init", "--data-dir", data], { stdio: "pipe" });
  const cfg = join(data, "config.toml");
  writeFileSync(cfg, readFileSync(cfg, "utf8").replace("127.0.0.1:8443", "127.0.0.1:0"));
  const child: ChildProcess = spawn(BIN, ["serve", "--data-dir", data, "--web-dir", resolve(import.meta.dirname, "../dist")], { stdio: ["ignore", "ignore", "pipe"] });
  const url = await new Promise<string>((ok, fail) => {
    let buf = "";
    const timer = setTimeout(() => fail(new Error(`coordinator did not start: ${buf}`)), 15_000);
    child.stderr?.on("data", (d: Buffer) => {
      buf += d.toString();
      const m = /listening on (https:\/\/\S+)\n/.exec(buf);
      if (m?.[1]) {
        clearTimeout(timer);
        ok(m[1]);
      }
    });
    child.on("exit", (code) => fail(new Error(`coordinator exited with ${code}: ${buf}`)));
  });
  await waitUntilServing(url, data);
  const coord: Coordinator = {
    url,
    dir: data,
    setupToken: () => readFileSync(join(data, "setup-token"), "utf8").trim(),
    cli: (...args) => execFileSync(BIN, [...args, "--data-dir", data], { encoding: "utf8" }).trim(),
    resetPassword: (args, input = "") => execFileSync(BIN, ["admin", "reset-password", ...args, "--data-dir", data], { encoding: "utf8", input }).trim(),
  };
  return {
    coord,
    stop: async () => {
      const exited = new Promise<void>((r) => child.once("exit", () => r()));
      child.kill("SIGTERM");
      await Promise.race([exited, new Promise((r) => setTimeout(r, 12_000))]);
      rmSync(dir, { recursive: true, force: true });
    },
  };
}

export const test = base.extend<{ coord: Coordinator }>({
  // eslint-disable-next-line no-empty-pattern
  coord: async ({}, use) => {
    const { coord, stop } = await startCoordinator();
    await use(coord);
    await stop();
  },
  baseURL: async ({ coord }, use) => {
    await use(coord.url);
  },
});
export { expect };

/** Complete first-run setup through the UI (the page then signs in automatically). */
export async function setupViaUi(page: Page, coord: Coordinator, username = "admin", origin = ""): Promise<void> {
  await page.goto(`${origin}/`);
  await expect(page.getByRole("heading", { name: "First-run setup" })).toBeVisible(FIRST_RENDER);
  await page.getByLabel("Setup token").fill(coord.setupToken());
  await page.getByLabel("Administrator username").fill(username);
  await page.getByLabel("New password", { exact: true }).fill(PASSWORD);
  await page.getByLabel("Repeat password").fill(PASSWORD);
  const setupResponse = page.waitForResponse(
    (response) => new URL(response.url()).pathname.endsWith("/auth/setup") && response.request().method() === "POST",
    { timeout: 30_000 },
  );
  await page.getByRole("button", { name: "Create administrator" }).click();
  const response = await setupResponse;
  expect(response.ok(), `first-run setup returned HTTP ${response.status()}`).toBe(true);
  await expect(page.getByRole("heading", { name: "Inbox", exact: true })).toBeVisible({ timeout: 30_000 });
}

/** Open the account menu and sign out. */
export async function signOutViaUi(page: Page): Promise<void> {
  await page.locator("#account-button").click();
  await page.getByRole("menuitem", { name: "Sign out" }).click();
  await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();
}

/** Go to a page through the navigation the current viewport shows (rail, bottom bar or header links); Account and Diagnostics are in the user menu. */
export async function navTo(page: Page, name: "Overview" | "Inbox" | "Workers" | "Missions" | "Sessions" | "Usage" | "Diagnostics" | "Account"): Promise<void> {
  if (name === "Account" || name === "Diagnostics") {
    await page.locator("#account-button").click();
    await page.getByRole("menuitem", { name }).click();
    return;
  }
  // The navigation is one element that the stylesheet lays out as rail, bottom bar or header links, so the link is always the same one;
  // click() waits until the shell has been built after the page's auth-state request returned.
  await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: name === "Overview" ? "Inbox" : name, exact: true }).click();
}

/**
 * Set up at the DNS name `localhost` (passkeys need one) and register a passkey with Chromium's virtual
 * authenticator. Ends on the Account page; returns the origin to navigate on.
 */
export async function setupWithPasskey(page: Page, coord: Coordinator): Promise<string> {
  const cdp = await page.context().newCDPSession(page);
  await cdp.send("WebAuthn.enable");
  await cdp.send("WebAuthn.addVirtualAuthenticator", {
    options: { protocol: "ctap2", transport: "internal", hasResidentKey: true, hasUserVerification: true, isUserVerified: true, automaticPresenceSimulation: true },
  });
  // Conditional mediation is covered separately; a pending request would race the explicit passkey button.
  await page.addInitScript(() => {
    const pk = window.PublicKeyCredential as typeof PublicKeyCredential & {
      isConditionalMediationAvailable?: () => Promise<boolean>;
      getClientCapabilities?: () => Promise<{ conditionalGet?: boolean }>;
    };
    Object.defineProperty(pk, "isConditionalMediationAvailable", { configurable: true, value: async () => false });
    Object.defineProperty(pk, "getClientCapabilities", { configurable: true, value: async () => ({ conditionalGet: false }) });
  });
  const origin = coord.url.replace("127.0.0.1", "localhost");
  await setupViaUi(page, coord, "admin", origin);
  await page.goto(`${origin}/account`);
  await page.getByRole("button", { name: "Add passkey" }).click();
  const dialog = page.getByRole("dialog", { name: "Add a passkey" });
  await dialog.getByLabel("Passkey name").fill("Test passkey");
  await dialog.getByRole("button", { name: "Continue" }).click();
  await verifyIdentity(page);
  await expect(page.getByRole("list", { name: "Registered passkeys" })).toContainText("Test passkey");
  return origin;
}

/** Answer the dialog that creating a token opens: only a passkey will do. */
export async function verifyWithPasskey(page: Page): Promise<void> {
  const dialog = page.getByRole("dialog", { name: "Verify it is you" });
  await dialog.getByRole("button", { name: "Use a passkey" }).click();
  await expect(dialog).toHaveCount(0);
}

/** Answer the "Verify it is you" dialog that the first sensitive action after signing in opens. */
export async function verifyIdentity(page: Page, password = PASSWORD): Promise<void> {
  const dialog = page.getByRole("dialog", { name: "Verify it is you" });
  await dialog.getByLabel("Password", { exact: true }).fill(password);
  await dialog.getByRole("button", { name: "Verify" }).click();
  await expect(dialog).toHaveCount(0);
}

export async function loginViaUi(page: Page, username = "admin", password = PASSWORD): Promise<void> {
  await page.goto("/login");
  await page.getByLabel("Username", { exact: true }).fill(username);
  await page.getByLabel("Password", { exact: true }).fill(password);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("heading", { name: "Inbox", exact: true })).toBeVisible();
}

/** WCAG 2.x A/AA axe scan in both colour schemes; fails on any violation and prints the details. */
export async function expectAccessible(page: Page, label: string): Promise<void> {
  // Buttons and chips fade their colours over 0.12 s. Switching the colour scheme starts that
  // transition, and axe measuring contrast mid-fade reports colours no steady state has (seen in
  // CI on #login-submit and the danger buttons). Settle styles before every scan.
  await page.addStyleTag({ content: "*, *::before, *::after { transition: none !important; animation: none !important; }" });
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
    const r = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"]).analyze();
    const summary = r.violations.map((v) => `${v.impact} ${v.id}: ${v.help}\n  ${v.nodes.map((n) => n.target.join(" ")).join("\n  ")}`);
    expect(summary, `axe violations on ${label} (${scheme})`).toEqual([]);
  }
}

export async function expectNoHorizontalScroll(page: Page): Promise<void> {
  const overflow = await page.evaluate(() => Math.max(document.documentElement.scrollWidth, document.body.scrollWidth) - window.innerWidth);
  expect(overflow, "page must not scroll horizontally").toBeLessThanOrEqual(0);
}
