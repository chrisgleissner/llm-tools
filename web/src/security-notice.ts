// Security notifications for the administrator (new sign-in address or device, API token created, blocked sign-in failures, passkeys reset).
// A separate chunk: the shell loads it after the first paint. The notices are read from the coordinator, never from a worker. They are shown
// behind a header button with their count, not as a banner, so a late notice cannot move anything that is already on screen.
import * as api from "./api";
import { h, hc } from "./dom";
import { icon } from "./icons";
import { announce, openPanel } from "./ui";

interface Notice { id: string; category: string; created_at: number }

const LABELS: Record<string, string> = {
  new_sign_in_address: "A sign-in came from a new address.",
  new_sign_in_device: "A sign-in came from a new device.",
  api_token_created: "An API token was created.",
  repeated_sign_in_failures: "Repeated sign-in failures were blocked.",
  totp_enabled: "The authenticator app was turned on.",
  totp_disabled: "The authenticator app was turned off.",
  passkey_added: "A passkey was added.",
  passkey_removed: "A passkey was removed.",
  recovery_code_used: "A recovery code was used.",
  passkey_origin_reenrolled: "Passkeys were reset for a new trusted address.",
};

/** Keep `button` (hidden while there are no notices) current: after a token or passkey change and every minute. Returns the cleanup. */
export function mountSecurityNotice(button: HTMLElement): () => void {
  let items: Notice[] = [];
  let panel: HTMLDialogElement | null = null;
  const list = h("section", { "aria-label": "Security notifications" });
  const paint = (): void => {
    button.hidden = items.length === 0;
    button.setAttribute("aria-label", `Security notifications, ${items.length}`);
    button.replaceChildren(icon("alert", 18), hc("span", "num", items.length));
    list.replaceChildren(...items.map((item) => {
      const dismiss = (): void => {
        void api.del(`/api/v1/security/notifications/${encodeURIComponent(item.id)}`).then(() => {
          items = items.filter((x) => x.id !== item.id);
          paint();
          if (items.length === 0) panel?.close();
        }).catch(() => announce("Could not dismiss security notification", "error"));
      };
      return hc("div", "actions", h("span", {}, LABELS[item.category] ?? "A security event occurred."), h("button", { class: "btn small ghost", type: "button", "aria-label": "Dismiss security notification", onclick: dismiss }, "Dismiss"));
    }));
  };
  const refresh = (): void => {
    void api.get<{ notifications: Notice[] }>("/api/v1/security/notifications").then(({ notifications }) => {
      items = notifications;
      paint();
    }).catch(() => {});
  };
  const open = (): void => {
    panel = openPanel({ title: "Security notifications", id: "security-panel", body: hc("div", "dialog-body", list) });
    panel.addEventListener("close", () => (panel = null));
  };
  button.addEventListener("click", open);
  addEventListener("bridge-security-notification", refresh);
  const timer = setInterval(refresh, 60_000);
  refresh();
  return () => {
    button.removeEventListener("click", open);
    removeEventListener("bridge-security-notification", refresh);
    clearInterval(timer);
  };
}
