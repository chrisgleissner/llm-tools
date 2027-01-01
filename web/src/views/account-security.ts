// Account page: the authenticator app, signed-in sessions and the audit log.
import * as api from "../api";
import { absTime, button, field, h, hc } from "../dom";
import { apiMsg, btn } from "../kit-b";
import { openPanel } from "../ui";
import { onceDialog } from "./remote";

interface Session { id: string; created_at: number; last_seen: number; expires_at: number; remember: boolean; current: boolean }
interface AuditEntry { id: number; ts: number; actor: string; action: string; detail: string; remote: string }
interface AuditPage { entries: AuditEntry[]; chain_valid: boolean; next_cursor: string | null }

const block = (id: string, title: string, ...children: Array<Node | string>): HTMLElement =>
  h("section", { class: "panel account-block", "aria-labelledby": id }, h("h2", { id }, title), ...children);
const time = (secs: number): string => absTime(new Date(secs * 1000));

function authenticator(enabled: boolean): HTMLElement {
  const status = h("p", { role: "status", "aria-live": "polite" });
  const body = h("div", {});
  const password = field("totp-password", "Password for the authenticator app", "password", { autocomplete: "current-password", required: true });
  const code = field("totp-code", "Authenticator code", "text", { autocomplete: "one-time-code", inputmode: "numeric", maxlength: 16 });
  const form = (label: string, children: Node[], run: () => Promise<void>): HTMLFormElement => {
    const submit = h("button", { type: "submit", class: "btn" }, label);
    const el = h("form", { novalidate: true }, ...children, submit);
    el.addEventListener("submit", async (event) => {
      event.preventDefault();
      status.textContent = "";
      submit.disabled = true;
      try {
        await run();
      } catch (err) {
        status.textContent = apiMsg(err, "Could not change the authenticator app.");
      } finally {
        submit.disabled = false;
      }
    });
    return el;
  };
  const showCodes = (codes: string[]): void => {
    const body = h("div", { class: "token-secret" }, h("p", {}, "Save these recovery codes. Each works once when the authenticator is not available. They are not shown again."), hc("div", "secret", h("code", {}, codes.join(" "))), hc("div", "actions end", btn("Done", () => dlg.close(), "btn primary")));
    const dlg = onceDialog({ id: "recovery-codes", title: "Recovery codes", body, warning: "The recovery codes are shown once." });
  };
  const confirm = (secret: string, uri: string): void => {
    body.replaceChildren(
      hc("p", "muted", "Add this key to the authenticator app, then enter the code the app shows."),
      hc("div", "secret", h("code", { id: "totp-secret" }, secret)),
      h("a", { href: uri }, "Open in an authenticator app"),
      form("Turn on", [code.wrap], async () => {
        const result = await api.post<{ recovery_codes: string[] }>("/api/v1/auth/totp/confirm", { code: code.input.value.trim() });
        showCodes(result.recovery_codes);
        paint(true);
        window.dispatchEvent(new Event("bridge-security-notification"));
      }),
    );
  };
  const paint = (on: boolean): void => {
    password.input.value = code.input.value = "";
    body.replaceChildren(
      hc("p", "muted", on ? "On. Signing in with the password also needs a code from the app." : "Off. An authenticator app adds a code to password sign-in."),
      on
        ? form("Turn off", [password.wrap, code.wrap], async () => {
            await api.post("/api/v1/auth/totp/disable", { current_password: password.input.value, code: code.input.value.trim() });
            paint(false);
            window.dispatchEvent(new Event("bridge-security-notification"));
          })
        : form("Set up", [password.wrap], async () => {
            const result = await api.post<{ secret: string; otpauth_uri: string }>("/api/v1/auth/totp/enroll", { current_password: password.input.value });
            confirm(result.secret, result.otpauth_uri);
          }),
    );
  };
  paint(enabled);
  return block("totp-title", "Authenticator app", body, status);
}

function sessions(signOut: () => void): HTMLElement {
  const status = h("p", { role: "status", "aria-live": "polite" });
  const rows = h("ul", { class: "token-list", "aria-label": "Signed-in sessions" });
  const refresh = async (): Promise<void> => {
    try {
      const result = await api.get<{ sessions: Session[] }>("/api/v1/auth/sessions");
      rows.replaceChildren(...result.sessions.map((session) => {
        const revoke = async (): Promise<void> => {
          try {
            await api.del(`/api/v1/auth/sessions/${encodeURIComponent(session.id)}`);
            if (session.current) return signOut();
            status.textContent = "Session signed out.";
            await refresh();
          } catch (err) {
            status.textContent = apiMsg(err, "Could not sign out the session.");
          }
        };
        return h(
          "li",
          { "data-session": session.id },
          hc("strong", "nowrap", session.current ? "This session" : "Other session"),
          hc("span", "muted small", `Signed in ${time(session.created_at)}, last used ${time(session.last_seen)}, ${session.remember ? "remembered device" : "not remembered"}`),
          button(session.current ? "End this session" : "End session", () => void revoke(), { kind: "ghost" }),
        );
      }));
    } catch (err) {
      status.textContent = apiMsg(err, "Could not load sessions.");
    }
  };
  void refresh();
  return block("sessions-title", "Sessions", rows, status);
}

function audit(): HTMLElement {
  const show = (): void => {
    const status = h("p", { role: "status", "aria-live": "polite" }, "Loading…");
    const rows = h("ul", { class: "token-list", "aria-label": "Audit entries" });
    const more = h("button", { type: "button", class: "btn", hidden: true }, "Older entries");
    let cursor: string | null = null;
    const load = async (): Promise<void> => {
      more.disabled = true;
      try {
        const page: AuditPage = await api.get<AuditPage>(`/api/v1/audit?limit=50${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`);
        status.textContent = page.chain_valid ? "The hash chain is intact." : "The hash chain does not verify: entries were changed outside the coordinator.";
        rows.append(...page.entries.map((entry) => h("li", {}, h("strong", {}, entry.action), hc("span", "muted small", `${time(entry.ts)}, ${entry.actor}${entry.remote ? ` from ${entry.remote}` : ""}${entry.detail ? `: ${entry.detail}` : ""}`))));
        cursor = page.next_cursor;
        more.hidden = !cursor;
      } catch (err) {
        status.textContent = apiMsg(err, "Could not load the audit log.");
      } finally {
        more.disabled = false;
      }
    };
    more.addEventListener("click", () => void load());
    openPanel({ title: "Audit log", id: "audit-panel", body: hc("div", "dialog-body", status, rows, more), sheet: true });
    void load();
  };
  return block("audit-title", "Audit log", hc("p", "muted", "Sign-ins, credential changes and refused requests."), button("Show audit log", show, {}));
}

export function securityPanels(me: api.AuthState | null, signOut: () => void): HTMLElement[] {
  return [authenticator(me?.totp_enabled === true), sessions(signOut), audit()];
}
