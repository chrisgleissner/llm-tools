// The "verify it is you" dialog. A separate chunk: api.ts loads it when the coordinator asks for a renewed sign-in.
import * as api from "./api";
import { field, h, hc } from "./dom";
import { btn } from "./kit-b";
import { openPanel } from "./ui";

let pending: Promise<boolean> | null = null;

/** Ask for the password (and the authenticator, when it is on). Resolves true after the coordinator accepted them. */
export function stepUp(): Promise<boolean> {
  pending ??= ask().finally(() => (pending = null));
  return pending;
}

async function ask(): Promise<boolean> {
  const totp = (await api.authState()).totp_enabled === true;
  const password = field("step-up-password", "Password", "password", { autocomplete: "current-password", required: true });
  const code = field("step-up-code", "Authenticator or recovery code", "text", { autocomplete: "one-time-code", maxlength: 64 });
  const failure = h("p", { class: "form-error box", role: "alert" });
  const submit = h("button", { type: "submit", class: "btn primary" }, "Verify");
  return new Promise((resolve) => {
    let done = false;
    const form = h(
      "form",
      { id: "step-up-form", novalidate: true },
      hc("div", "dialog-body", hc("p", "muted", "This action needs a recent sign-in."), password.wrap, ...(totp ? [code.wrap] : []), failure),
      hc("div", "actions end", btn("Cancel", () => dialog.close()), submit),
    );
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
    password.input.focus();
  });
}
