import { ownRequests } from "./api";
import { h, hooks } from "./dom";
import { eventClass } from "./event-class";
import { icon, type IconName } from "./icons";

// These two are only imported so that they land in this module's chunk: a chunk of its own is compressed on its own and adds its imports and exports.
import "./menu";
import "./store";

let liveRegion: HTMLElement | null = null;
let toastBox: HTMLElement | null = null;

/** What happened to a requested change. These words match the worker's outcome vocabulary. */
export type Outcome = "accepted" | "applied" | "rejected" | "failed" | "uncertain";
/** `attention` is a new needs-you item (needs approval, needs input, failed): the only toast a stream event may cause. */
export type ToastKind = "info" | "error" | "attention" | Outcome;

// The icon carries the kind; the text says what happened in plain words (no "Applied." or "Rejected." prefix).
const TOAST: Record<ToastKind, IconName> = { info: "info", error: "alert", attention: "diamondCheck", accepted: "clock", applied: "checkCircle", rejected: "ban", failed: "alert", uncertain: "help" };

/**
 * Report what happened to the operator's own request as one toast, in words: "Mission paused." on success, "Could not pause the mission. The worker
 * refused the change." on a refusal. `did` is the past tense ("Mission paused"), `action` the verb phrase ("pause the mission"). Returns whether it went through.
 */
export function reportOutcome(r: { outcome: string; message: string }, did: string, action: string, undo?: ToastAction): boolean {
  const ok = r.outcome === "applied" || r.outcome === "accepted";
  const text = r.outcome === "applied" ? `${did}.` : r.outcome === "accepted" ? `Asked the worker to ${action}.`
    : r.outcome === "uncertain" ? `The worker did not confirm: ${action}. Refresh and check before trying again.`
    : `Could not ${action}. ${r.message || (r.outcome === "rejected" ? "The worker refused the change." : "Nothing was changed.")}`;
  announce(text, r.outcome as ToastKind, "", ok && undo ? { action: undo, ms: UNDO_MS } : {});
  return ok;
}

// A chunk that cannot be fetched rejects its import(). Every import without a handler of its own ends up here. A page that is going away
// (a session ends by loading it anew) aborts the chunks it was still fetching: that is not a load failure.
let leaving = false;
export const leavingPage = (): void => void (leaving = true);
globalThis.addEventListener?.("unhandledrejection", (e) => {
  // Chromium and Firefox name the "dynamically imported module", WebKit says "Importing a module script failed".
  if (!/imported module|module script/.test(String(e.reason))) return;
  e.preventDefault();
  if (!leaving) announce("Part of the page did not load. Reload the page.", "error");
});

// One observer for the life of the document: observing the same element again replaces the options and adds nothing.
let watcher: MutationObserver | undefined; // made on first use: specs import this module under Node

export function mountFeedback(root: HTMLElement): void {
  // The same elements on every page, so a toast that stays until dismissed does so over a change of page.
  liveRegion ??= h("div", { id: "live-status", class: "sr-only", role: "status", "aria-live": "polite", "aria-atomic": "true" });
  toastBox ??= h("div", { id: "toasts", class: "toasts", role: "status", "aria-label": "Notifications", "aria-atomic": "false" });
  root.append(liveRegion, toastBox);
  // A toast that stayed over a change of page moves above the new page's bars once they are drawn.
  (watcher ??= new MutationObserver(lift)).observe(root, { childList: true, subtree: true });
}

/** Speak a message to screen readers without showing anything (copy confirmations, routine changes). */
export function say(message: string): void {
  if (!liveRegion) return;
  liveRegion.textContent = "";
  setTimeout(() => liveRegion && (liveRegion.textContent = message), 30);
}

// Copy confirmations are inline on the button; they never toast.
hooks.toast = say;
hooks.say = say;

// ---- the interrupt ladder (spec 6.4): level 2 is a toast. At most two are visible (one on a phone), the rest queue as "+n".

interface ToastSpec {
  message: string;
  kind: ToastKind;
  detail: string;
  action: ToastAction | undefined;
  ms: number | undefined;
}

export interface ToastAction {
  label: string;
  run: () => void;
}

export interface ToastOptions {
  /** Button inside the toast, for example "Open" on a needs-you toast. A toast with an action stays until dismissed. */
  action?: ToastAction;
  /** Makes a toast with an action expire after this many milliseconds instead of staying until dismissed (the Undo toast, spec 6.4). */
  ms?: number;
}

const queue: ToastSpec[] = [];
const SUCCESS_MS = 4000;
const UNDO_MS = 8000;
const isPhone = () => matchMedia("(max-width: 47.99rem)").matches;
const maxVisible = () => (isPhone() ? 1 : 2);
const sticky = (spec: ToastSpec) => spec.kind === "error" || spec.kind === "failed" || spec.kind === "uncertain" || spec.kind === "rejected" || (spec.action !== undefined && spec.ms === undefined);

function showToast(spec: ToastSpec): void {
  if (!toastBox) return;
  const loud = spec.kind === "error" || spec.kind === "failed" || spec.kind === "uncertain" || spec.kind === "rejected";
  const el = h("div", { class: `toast ${spec.kind}`, role: loud ? "alert" : null, "data-kind": spec.kind });
  const close = h("button", { type: "button", class: "btn icon ghost", "aria-label": "Dismiss notification" }, icon("x", 18));
  const actions = spec.action
    ? h("div", { class: "toast-actions" }, h("button", { type: "button", class: "btn small", onclick: () => { spec.action?.run(); dismiss(); } }, spec.action.label))
    : null;
  el.append(
    h("span", { class: "toast-icon" }, icon(TOAST[spec.kind], 20)),
    h("div", { class: "toast-text" }, spec.message, spec.detail ? h("div", { class: "muted small" }, spec.detail) : null, actions),
    close,
  );
  let timer: ReturnType<typeof setTimeout> | 0 = 0;
  const dismiss = () => {
    clearTimeout(timer);
    el.remove();
    pump();
  };
  close.addEventListener("click", dismiss);
  if (!sticky(spec)) {
    // Success and information toasts last 4 s (an Undo toast 8 s) and wait while the pointer or keyboard focus is on them.
    const arm = () => {
      clearTimeout(timer);
      timer = setTimeout(dismiss, spec.ms ?? SUCCESS_MS);
    };
    const hold = () => clearTimeout(timer);
    el.addEventListener("mouseenter", hold);
    el.addEventListener("mouseleave", arm);
    el.addEventListener("focusin", hold);
    el.addEventListener("focusout", arm);
    arm();
  }
  toastBox.insertBefore(el, toastBox.querySelector(".toast-more"));
}

/** On a phone the toast sits just above the lowest fixed bar (composer, action dock or navigation), so it never covers the header or those controls. */
function lift(): void {
  if (!toastBox!.firstChild || !isPhone()) return;
  const half = window.innerHeight / 2;
  const tops = [...document.querySelectorAll<HTMLElement>("[data-composer], .mission-head .head-actions, .main-nav")].filter((e) => e.offsetWidth > 0).map((e) => e.getBoundingClientRect().top).filter((t) => t > half);
  toastBox!.style.setProperty("--toast-floor", `${Math.round(window.innerHeight - Math.min(window.innerHeight, ...tops)) + 8}px`);
}

function pump(): void {
  if (!toastBox) return;
  while (queue.length > 0 && toastBox.querySelectorAll(".toast").length < maxVisible()) showToast(queue.shift() as ToastSpec);
  toastBox.querySelector(".toast-more")?.remove();
  if (queue.length > 0) toastBox.append(h("div", { class: "toast-more" }, `+${queue.length} more`));
  lift();
}

/**
 * Show a toast. Use it for the result of the operator's own action (one toast per action) and for a new needs-you item;
 * `announceStreamEvent` is the guarded entry for anything that comes from the event stream. Failures, uncertain results and
 * toasts with an action use role=alert and stay until dismissed.
 */
export function announce(message: string, kind: ToastKind = "info", detail = "", opts: ToastOptions = {}): void {
  if (!toastBox) return;
  if (kind === "attention") {
    // A needs-you toast is for an operator who can act on it now: not while the tab is hidden, and not while typing in the composer or the terminal.
    const active = document.activeElement as HTMLElement | null;
    if (!document.hasFocus() || active?.closest("[data-composer], .xterm, textarea, input")) return;
  }
  queue.push({ message, kind, detail, action: opts.action, ms: opts.ms });
  pump();
}

/**
 * The only way a stream event can reach the operator's eyes. Plumbing and detail events (heartbeats, capacity refreshes, commands,
 * routine task changes) never toast and are not announced. The echo of the operator's own request (a request id this browser sent)
 * is dropped because the action already toasted. A milestone is spoken through the live region; only a caller that knows the event
 * created a new needs-you item passes `needsYou`, which shows one attention toast. Returns whether a toast was queued.
 */
export function announceStreamEvent(event: { kind: string }, message: string, opts: { requestId?: string; needsYou?: boolean; action?: ToastAction } = {}): boolean {
  if (eventClass(event.kind) !== "milestone") return false;
  if (opts.requestId && ownRequests.has(opts.requestId)) return false;
  if (opts.needsYou) {
    const before = queue.length + (toastBox?.querySelectorAll(".toast").length ?? 0);
    announce(message, "attention", "", opts.action ? { action: opts.action } : {});
    return queue.length + (toastBox?.querySelectorAll(".toast").length ?? 0) > before;
  }
  say(message);
  return false;
}

export interface ConfirmOptions {
  title: string;
  message: string;
  confirmLabel: string;
  danger?: boolean;
  reasonLabel?: string;
  /** Extra content shown under the message, for example the details of what will change. */
  details?: Node;
}

/** Modal confirmation built on <dialog>: focus is trapped, Escape cancels. Resolves with the reason text ("" when none) or null. */
export function confirmDialog(opts: ConfirmOptions): Promise<string | null> {
  return new Promise((resolve) => {
    const reason = opts.reasonLabel ? h("textarea", { id: "dialog-reason", rows: 3, "aria-describedby": "dialog-reason-error" }) : null;
    const reasonError = h("p", { class: "field-error", id: "dialog-reason-error", role: "alert" });
    const dlg = h("dialog", { class: "dialog", "aria-labelledby": "dialog-title", "aria-describedby": "dialog-msg" });
    const form = h(
      "form",
      { method: "dialog", novalidate: true },
      // The body scrolls and the buttons stay below it, so with the keyboard open nothing can sit over the field (phones, see components.css).
      h(
        "div",
        { class: "dialog-body" },
        h("h2", { id: "dialog-title" }, opts.title),
        h("p", { id: "dialog-msg" }, opts.message),
        opts.details ?? null,
        reason && h("div", { class: "field" }, h("label", { for: "dialog-reason" }, opts.reasonLabel ?? ""), reason, reasonError),
      ),
      h(
        "div",
        { class: "actions end" },
        h("button", { type: "button", class: "btn", id: "dialog-cancel", onclick: () => dlg.close("cancel") }, "Go back"),
        h("button", { type: "submit", class: `btn ${opts.danger ? "danger solid" : "primary"}`, id: "dialog-confirm", value: "ok", "data-confirm": true }, opts.confirmLabel),
      ),
    );
    // The reason is validated inline (no browser bubble): an empty reason shows a message next to the field and keeps the dialog open.
    form.addEventListener("submit", (e) => {
      if (reason && !reason.value.trim()) {
        e.preventDefault();
        reasonError.textContent = "Enter a reason.";
        reason.setAttribute("aria-invalid", "true");
        reason.focus();
      }
    });
    reason?.addEventListener("input", () => {
      if (reason.value.trim()) {
        reasonError.textContent = "";
        reason.removeAttribute("aria-invalid");
      }
    });
    dlg.append(form);
    dlg.addEventListener("close", () => {
      const ok = dlg.returnValue === "ok";
      const value = reason ? reason.value.trim() : "";
      dlg.remove();
      resolve(ok ? value : null);
    });
    document.body.append(dlg);
    dlg.showModal();
    (reason ?? dlg.querySelector<HTMLElement>("#dialog-cancel"))?.focus();
  });
}

/** A modal panel with arbitrary content (the shortcut list, the mobile "More" sheet, the worker enrolment result). */
export function openPanel(opts: { title: string; id: string; body: Node; sheet?: boolean; closeLabel?: string }): HTMLDialogElement {
  document.getElementById(opts.id)?.remove();
  const dlg = h("dialog", { class: `dialog${opts.sheet ? " sheet" : ""}`, id: opts.id, "aria-labelledby": `${opts.id}-title` });
  const close = h("button", { type: "button", class: "btn icon ghost", "aria-label": "Close" }, icon("x", 20));
  close.addEventListener("click", () => dlg.close());
  dlg.append(h("div", { class: "dialog-head" }, h("h2", { id: `${opts.id}-title` }, opts.title), close), opts.body);
  // A click on the backdrop (outside the panel's box) closes it.
  dlg.addEventListener("click", (e) => {
    if (e.target === dlg) dlg.close();
  });
  dlg.addEventListener("close", () => dlg.remove());
  document.body.append(dlg);
  dlg.showModal();
  close.focus();
  return dlg;
}

export const SHORTCUTS: Array<[string, string]> = [
  ["?", "Show this list"],
  ["/", "Focus the search box"],
  ["g then o", "Go to Overview"],
  ["g then w", "Go to Workers"],
  ["g then m", "Go to Missions"],
  ["g then s", "Go to Sessions"],
  ["g then u", "Go to Usage"],
  ["g then d", "Go to Diagnostics"],
  ["g then a", "Go to Account"],
  ["t", "Change the theme"],
  ["Esc", "Close a dialog or menu"],
];

export function shortcutHelp(): void {
  const body = h(
    "div",
    {},
    h("p", { class: "muted" }, "Shortcuts work when no text field has focus."),
    h("dl", { class: "shortcuts" }, ...SHORTCUTS.flatMap(([keys, what]) => [h("dt", {}, ...keys.split(" ").map((k) => (k === "then" ? ` ${k} ` : h("kbd", {}, k)))), h("dd", {}, what)])),
    h("div", { class: "actions end" }, h("button", { type: "button", class: "btn", onclick: () => (document.getElementById("shortcut-help") as HTMLDialogElement | null)?.close() }, "Close")),
  );
  openPanel({ title: "Keyboard shortcuts", id: "shortcut-help", body });
}
