// The "verify it is you" dialog. A separate chunk: api.ts loads it when the coordinator asks for a renewed sign-in.
import * as api from "./api";
import { field, h, hc } from "./dom";
import { btn } from "./kit-b";
import { detectPasskeySupport, requestOptions, serializeAssertion } from "./passkeys";
import { openPanel } from "./ui";

let pending: Promise<boolean> | null = null;

/**
 * Ask for a passkey, or the password (and the authenticator, when it is on) unless `passkeyOnly`.
 * Resolves true after the coordinator accepted them.
 */
export function stepUp(passkeyOnly: boolean): Promise<boolean> {
  pending ??= ask(passkeyOnly).finally(() => (pending = null));
  return pending;
}

async function hasPasskey(): Promise<boolean> {
  try {
    const [{ passkeys }, support] = await Promise.all([api.get<{ passkeys: unknown[] }>("/api/v1/auth/passkeys"), detectPasskeySupport()]);
    return passkeys.length > 0 && support.supported;
  } catch {
    return false;
  }
}

async function ask(passkeyOnly: boolean): Promise<boolean> {
  const usePasskey = await hasPasskey();
  // Without a passkey there is nothing to ask for; the refusal says how to go on.
  if (passkeyOnly && !usePasskey) return false;
  const totp = (await api.authState()).totp_enabled === true;
  const password = field("step-up-password", "Password", "password", { autocomplete: "current-password", required: true });
  const code = field("step-up-code", "Authenticator or recovery code", "text", { autocomplete: "one-time-code", maxlength: 64 });
  const failure = h("p", { class: "form-error box", role: "alert" });
  const submit = h("button", { type: "submit", class: "btn primary" }, "Verify");
  const passkey = h("button", { type: "button", class: "btn" }, "Use a passkey");
  return new Promise((resolve) => {
    let done = false;
    const form = h(
      "form",
      { id: "step-up-form", novalidate: true },
      hc("div", "dialog-body", hc("p", "muted", "This action needs a recent sign-in."), ...(passkeyOnly ? [] : [password.wrap, ...(totp ? [code.wrap] : [])]), failure),
      hc("div", "actions end", btn("Cancel", () => dialog.close()), ...(usePasskey ? [passkey] : []), ...(passkeyOnly ? [] : [submit])),
    );
    passkey.addEventListener("click", async () => {
      failure.textContent = "";
      passkey.disabled = true;
      try {
        const start = await api.post<api.PasskeyAssertionStart>("/api/v1/auth/passkeys/step-up/start");
        const credential = await navigator.credentials.get({ publicKey: requestOptions(start.options) });
        if (!credential) throw new Error("no credential");
        await api.finishPasskeyStepUp(start.challenge_id, serializeAssertion(credential));
        done = true;
        dialog.close();
      } catch (err) {
        passkey.disabled = false;
        failure.textContent = err instanceof api.ApiError ? err.message : "The passkey was not accepted.";
      }
    });
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      failure.textContent = "";
      submit.disabled = true;
      try {
        await api.stepUpWith(password.input.value, code.input.value);
        done = true;
        dialog.close();
      } catch (err) {
        submit.disabled = false;
        failure.textContent = err instanceof api.ApiError && err.code !== "invalid-credentials" ? err.message : "The password or code is not correct.";
      }
    });
    const dialog = openPanel({ title: "Verify it is you", id: "step-up-dialog", body: form });
    dialog.addEventListener("close", () => resolve(done));
    (passkeyOnly ? passkey : password.input).focus();
  });
}
