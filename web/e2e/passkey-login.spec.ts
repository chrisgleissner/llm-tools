import { expect, test, FIRST_RENDER, PASSWORD, setupWithPasskey } from "./fixtures";
import { mockApp } from "./mock";
import { supportsPasskeysOnHost } from "../src/passkeys";

test("passkey RP support requires a DNS host, not an IP literal", () => {
  expect(supportsPasskeysOnHost("bridge.example.test")).toBe(true);
  expect(supportsPasskeysOnHost("localhost")).toBe(true);
  expect(supportsPasskeysOnHost("192.0.2.7")).toBe(false);
  expect(supportsPasskeysOnHost("[2001:db8::7]")).toBe(false);
});

async function installPasskeySupport(page: import("@playwright/test").Page, conditional = false): Promise<void> {
  await page.addInitScript((useConditional) => {
    const constructor = window.PublicKeyCredential as typeof PublicKeyCredential & {
      isConditionalMediationAvailable?: () => Promise<boolean>;
      isUserVerifyingPlatformAuthenticatorAvailable?: () => Promise<boolean>;
      getClientCapabilities?: () => Promise<{ conditionalGet?: boolean }>;
    };
    Object.defineProperty(constructor, "isConditionalMediationAvailable", { configurable: true, value: async () => useConditional });
    Object.defineProperty(constructor, "isUserVerifyingPlatformAuthenticatorAvailable", { configurable: true, value: async () => true });
    Object.defineProperty(constructor, "getClientCapabilities", { configurable: true, value: async () => ({ conditionalGet: useConditional }) });
    Object.defineProperty(navigator.credentials, "get", {
      configurable: true,
      value: async (options: CredentialRequestOptions) => {
        Object.defineProperty(window, "__passkeyRequest", { configurable: true, value: options });
        if (useConditional && options.mediation === "conditional") {
          return new Promise<null>((_resolve, reject) => {
            options.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")), { once: true });
          });
        }
        const bytes = (values: number[]) => new Uint8Array(values).buffer;
        return {
          id: "AQID",
          rawId: bytes([1, 2, 3]),
          type: "public-key",
          response: {
            clientDataJSON: bytes([4, 5]),
            authenticatorData: bytes([6]),
            signature: bytes([7, 8]),
            userHandle: null,
          },
          getClientExtensionResults: () => ({}),
        } as unknown as Credential;
      },
    });
  }, conditional);
}

test("passkey button signs in without a username and keeps password fallback", async ({ page, browserName }) => {
  test.skip(browserName === "webkit", "Playwright's WebKit on Linux has no navigator.credentials, so the console offers no passkey");
  await installPasskeySupport(page);
  const mock = await mockApp(page, { auth: "login", passkeySignInAvailable: true });
  await page.goto("/login");

  await expect(page.getByRole("button", { name: "Sign in with a passkey" })).toBeVisible();
  await expect(page.getByLabel("Username", { exact: true })).toBeVisible();
  await expect(page.getByLabel("Password", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Sign in", exact: true })).toBeVisible();

  await page.getByRole("button", { name: "Sign in with a passkey" }).click();
  await expect(page.getByRole("heading", { name: "Inbox", exact: true })).toBeVisible();
  expect(mock.passkeyAssertionStartCount()).toBe(1);
  const finish = mock.passkeyAssertionFinish();
  expect(finish?.challenge_id).toBe("mock-challenge-1");
  expect(finish?.credential).toMatchObject({
    id: "AQID",
    rawId: "AQID",
    type: "public-key",
    response: {
      clientDataJSON: "BAU",
      authenticatorData: "Bg",
      signature: "Bwg",
      userHandle: null,
    },
  });
});

test("conditional mediation uses username WebAuthn autocomplete without disabling password sign-in", async ({ page, browserName }) => {
  test.skip(browserName === "webkit", "Playwright's WebKit on Linux has no navigator.credentials, so the console offers no passkey");
  await installPasskeySupport(page, true);
  await mockApp(page, { auth: "login", passkeySignInAvailable: true, passkeyDiscoverable: true });
  await page.goto("/login");

  const username = page.getByLabel("Username", { exact: true });
  await expect(username).toHaveAttribute("autocomplete", "username webauthn");
  await expect(page.getByRole("button", { name: "Sign in", exact: true })).toBeEnabled();
  await expect(page.getByRole("button", { name: "Sign in with a passkey" })).toBeEnabled();
  await expect.poll(() => page.evaluate(() => (window as Window & { __passkeyRequest?: CredentialRequestOptions }).__passkeyRequest?.mediation)).toBe("conditional");
});

test("no passkey control appears when browser WebAuthn support is unavailable", async ({ page }) => {
  await page.addInitScript(() => Object.defineProperty(window, "PublicKeyCredential", { configurable: true, value: undefined }));
  await mockApp(page, { auth: "login", passkeySignInAvailable: true });
  await page.goto("/login");

  // Wait for the form first: a button that is absent because nothing has rendered yet is also "hidden".
  await expect(page.getByLabel("Username", { exact: true })).toBeVisible(FIRST_RENDER);
  await expect(page.getByRole("button", { name: "Sign in with a passkey" })).toBeHidden();
  await expect(page.getByLabel("Password", { exact: true })).toBeVisible();
});

test("another hostname keeps password sign-in and links to the canonical passkey address", async ({ page }) => {
  await installPasskeySupport(page);
  await mockApp(page, { auth: "login", passkeySignInAvailable: false, passkeyCanonicalOrigin: "https://bridge.example.test:8443" });
  await page.goto("/login");

  await expect(page.getByLabel("Username", { exact: true })).toBeVisible(FIRST_RENDER);
  await expect(page.getByRole("button", { name: "Sign in with a passkey" })).toBeHidden();
  await expect(page.getByLabel("Password", { exact: true })).toBeVisible();
  await expect(page.locator("#passkey-canonical-link")).toContainText("Passkeys are available at");
  await expect(page.locator("#passkey-canonical-link a")).toHaveAttribute("href", "https://bridge.example.test:8443");
});

test("Chromium virtual authenticator completes registration and passwordless sign-in", async ({ page, coord, browserName }) => {
  test.skip(browserName !== "chromium", "Chromium DevTools Protocol provides the virtual authenticator");

  const localUrl = await setupWithPasskey(page, coord);

  await page.evaluate(async () => {
    const state = await fetch("/api/v1/auth/state").then((response) => response.json()) as { csrf_token: string };
    const response = await fetch("/api/v1/auth/logout", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": state.csrf_token },
      body: "{}",
    });
    if (!response.ok) throw new Error(`sign-out failed: ${response.status}`);
  });
  // Signing out closes the page's stream, so the console shows the sign-in page by itself.
  await expect(page.getByRole("button", { name: "Sign in with a passkey" })).toBeVisible();
  await page.goto(`${localUrl}/login`);
  await expect(page.getByRole("button", { name: "Sign in with a passkey" })).toBeVisible();
  await page.getByRole("button", { name: "Sign in with a passkey" }).click();
  await expect(page.getByRole("heading", { name: "Inbox", exact: true })).toBeVisible();
  const categories = await page.evaluate(async () => (await fetch("/api/v1/security/notifications").then((r) => r.json()) as { notifications: Array<{ category: string }> }).notifications.map((item) => item.category));
  expect(categories).toContain("new_sign_in_device");
  expect(categories).toContain("passkey_added");
  // The notices are behind the header button that carries their count.
  await page.getByRole("button", { name: /^Security notifications, \d+$/ }).click();
  await expect(page.getByText("A sign-in came from a new device.")).toBeVisible();

  // Signing in with the passkey covers creating a token and managing the passkeys for ten minutes.
  await page.goto(`${localUrl}/account`);
  await page.getByRole("button", { name: "Create token" }).click();
  const form = page.getByRole("dialog", { name: "Create an API token" });
  await form.getByLabel("Token name").fill("passkey-token");
  await form.getByRole("button", { name: "Create token" }).click();
  await page.getByRole("dialog", { name: "Token created" }).getByRole("button", { name: "Done" }).click();
  await page.getByRole("button", { name: "Actions for passkey Test passkey" }).click();
  await page.getByRole("menuitem", { name: "Rename passkey" }).click();
  const rename = page.getByRole("dialog", { name: "Rename passkey" });
  await rename.getByLabel("Passkey name").fill("Primary device");
  await rename.getByRole("button", { name: "Rename" }).click();
  const list = page.getByRole("list", { name: "Registered passkeys" });
  await expect(list).toContainText("Primary device");
  await page.getByRole("button", { name: "Actions for passkey Primary device" }).click();
  await page.getByRole("menuitem", { name: "Remove passkey" }).click();
  await expect(list).toContainText("No passkeys registered.");
});

test("a passkey the coordinator refuses at verification leaves the form open", async ({ page, coord, browserName }) => {
  test.skip(browserName !== "chromium", "Chromium DevTools Protocol provides the virtual authenticator");
  await setupWithPasskey(page, coord);
  // The coordinator verifies the signature; one that does not match is refused there, not in the browser.
  await page.route("**/api/v1/auth/passkeys/step-up/finish", (route) => {
    const body = route.request().postDataJSON() as { credential: { response: { signature: string } } };
    body.credential.response.signature = "AAAA";
    return route.continue({ postData: JSON.stringify(body) });
  });
  await page.getByRole("button", { name: "Create token" }).click();
  const form = page.getByRole("dialog", { name: "Create an API token" });
  await form.getByLabel("Token name").fill("refused");
  await form.getByRole("button", { name: "Create token" }).click();
  const verify = page.getByRole("dialog", { name: "Verify it is you" });
  await verify.getByRole("button", { name: "Use a passkey" }).click();
  await expect(verify.getByRole("alert")).toContainText("could not be verified");
  await verify.getByRole("button", { name: "Cancel" }).click();
  await expect(form.getByLabel("Token name")).toHaveValue("refused");
});
