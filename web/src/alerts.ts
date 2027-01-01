// Two notifications besides "needs you" (PRD-018): a worker that has been offline for the configured time, and a rate limit that has lifted.
// Each shows a toast that stays until dismissed (with a button to the place to act) and, while the tab is hidden and permission is granted, a browser notification.
// A separate chunk, loaded once the shell is up, so the first load does not carry it (budget.json).
import * as api from "./api";
import { store, subscribe } from "./store";
import { announce, say } from "./ui";
import { h, hc } from "./dom";

export const OFFLINE_MINUTES_CHOICES = [1, 5, 15, 30, 60];
const OFFLINE_KEY = "bridge-notify-offline-min";
const NOTIFY_GAP_MS = 5 * 60_000;
/** How often a hidden tab that may notify reads usage, and how long after a known reset time it reads once more. */
const HIDDEN_READ_MS = 5 * 60_000;
const AFTER_RESET_MS = 5_000;

/** How long a worker may be offline before the console says so: a per-viewer setting kept like the theme, 5 minutes by default. */
export function offlineAlertMinutes(): number {
  let n = NaN;
  try {
    n = Number(localStorage.getItem(OFFLINE_KEY));
  } catch {
    /* storage unavailable: the default */
  }
  return Number.isInteger(n) && n >= 1 && n <= 1440 ? n : 5;
}
export function cycleOfflineAlert(): number {
  const next = OFFLINE_MINUTES_CHOICES[(OFFLINE_MINUTES_CHOICES.indexOf(offlineAlertMinutes()) + 1) % OFFLINE_MINUTES_CHOICES.length] ?? 5;
  try {
    if (next === 5) localStorage.removeItem(OFFLINE_KEY);
    else localStorage.setItem(OFFLINE_KEY, String(next));
  } catch {
    /* the choice lasts for this page only */
  }
  say(`Worker offline alert after ${next} minutes`);
  return next;
}

/** Workers that have been offline for at least `minutes`, by last contact. A worker that never connected (no `last_seen`) is not listed: nothing says how long it has been gone. */
export function offlineLongerThan(workers: api.WorkerInfo[], minutes: number, now = Date.now()): Array<{ worker: api.WorkerInfo; minutes: number }> {
  const out: Array<{ worker: api.WorkerInfo; minutes: number }> = [];
  for (const w of workers) {
    if (w.state !== "offline" || !w.last_seen) continue;
    const gone = Math.floor((now - w.last_seen * 1000) / 60_000);
    if (gone >= minutes) out.push({ worker: w, minutes: gone });
  }
  return out;
}

/** Providers that waited for capacity at the previous read (`prev`, provider to waiting) and are ready now: their rate limit has lifted. Updates `prev`. */
export function liftedLimits(prev: Map<string, boolean>, providers: Array<{ provider: string; ready?: boolean; available?: boolean }>, target: string): string[] {
  const lifted: string[] = [];
  for (const p of providers) {
    if (p.available === false) continue;
    const waiting = p.ready === false;
    const key = `${target}/${p.provider}`;
    if (prev.get(key) === true && !waiting) lifted.push(p.provider);
    prev.set(key, waiting);
  }
  return lifted;
}

const COOLDOWN_MS = 30 * 60_000;
const CLAIM_PREFIX = "bridge-alert:";
const memoryClaims = new Map<string, number>();

/**
 * True when this tab may announce `key` now: nothing was announced for it in the last 30 minutes, in this tab or in another tab of this browser.
 * The claim is a `localStorage` entry (`time:token`) that is read back after it is written, so when two tabs claim at the same moment only the
 * one whose token stayed announces. Without storage the claim is kept in memory, which still gives the cooldown for this tab.
 */
export function claim(key: string, now = Date.now()): boolean {
  const mine = `${now}:${Math.random().toString(36).slice(2)}`;
  try {
    const seen = Number((localStorage.getItem(CLAIM_PREFIX + key) ?? "").split(":")[0]);
    if (Number.isFinite(seen) && seen > 0 && now - seen < COOLDOWN_MS) return false;
    localStorage.setItem(CLAIM_PREFIX + key, mine);
    return localStorage.getItem(CLAIM_PREFIX + key) === mine;
  } catch {
    const seen = memoryClaims.get(key) ?? 0;
    if (seen > 0 && now - seen < COOLDOWN_MS) return false;
    memoryClaims.set(key, now);
    return true;
  }
}

const notified = new Map<string, number>();
const granted = (): boolean => "Notification" in window && Notification.permission === "granted";

/** A browser notification for `key` while the tab is hidden and permission is granted, at most one per key in 5 minutes. The shell's "needs you" uses it too. */
function notify(key: string, text: string, path: string, go: (path: string) => void): void {
  if (!granted() || !document.hidden || Date.now() - (notified.get(key) ?? 0) < NOTIFY_GAP_MS) return;
  notified.set(key, Date.now());
  try {
    const note = new Notification(text, { tag: key });
    note.onclick = () => (window.focus(), go(path), note.close());
  } catch {
    /* the browser refused: the toast, or the tab title and favicon, still show it */
  }
}

// The opt-in panel under the header: a button the operator presses, never a prompt on load. It follows the first "needs you" entry that arrives while
// the console is open; the user menu always has the same choice.
const DISMISSED_KEY = "bridge-notify-dismissed";
let offer: HTMLElement | undefined;

const dismissed = (): boolean => {
  try {
    return localStorage.getItem(DISMISSED_KEY) === "1";
  } catch {
    return false;
  }
};

export async function askNotify(): Promise<void> {
  if (!("Notification" in window) || Notification.permission !== "default") return;
  try {
    await Notification.requestPermission();
  } catch {
    /* a browser without the promise form: nothing to do */
  }
  if (offer) offer.hidden = true; // answered or dismissed: the user menu still offers it again
}

export function fillOffer(panel: HTMLElement): void {
  offer = panel;
  const dismiss = (): void => {
    try {
      localStorage.setItem(DISMISSED_KEY, "1");
    } catch {
      /* the choice lasts until the next item */
    }
    panel.hidden = true;
  };
  panel.className = "panel notify-offer";
  panel.setAttribute("aria-label", "Browser notifications");
  panel.replaceChildren(
    h("p", {}, "Get a browser notification when something needs you and this tab is in the background."),
    hc("div", "actions", h("button", { type: "button", class: "btn primary small", onclick: () => void askNotify() }, "Turn on notifications"), h("button", { type: "button", class: "btn small", onclick: dismiss }, "Not now")),
  );
}

/** The "needs you" entries (key, title, page): those that were not there before (`seen` is null on the first read) raise the offer and a notification. */
export function attention(list: Array<[string, string, string]>, seen: Set<string> | null, go: (path: string) => void): void {
  for (const [key, title, path] of list) {
    if (!seen || seen.has(key)) continue;
    if (offer && "Notification" in window && Notification.permission === "default" && !dismissed()) offer.hidden = false;
    notify(key, title, path, go);
  }
}

// What has been seen and announced belongs to the sign-in, not to the page: every navigation mounts the alerts again, so this state is kept here.
const alerted = new Set<string>();
// Whether each worker's providers were waiting at the last read. A read from another worker (the chips read the first online one) is not a change of the first.
const waiting = new Map<string, boolean>();
// Alerts that this tab could not deliver (hidden, no permission). It shows them when it is visible again, unless another tab has by then.
const held = new Map<string, [string, string, string]>();
let baselined = false;
let session = -1;

/** `signIn` changes after a sign-out, which forgets what the previous sign-in saw. */
export function mountAlerts(go: (path: string) => void, signIn = 0): () => void {
  if (signIn !== session) {
    session = signIn;
    alerted.clear();
    waiting.clear();
    held.clear();
    baselined = false;
  }
  const notice = (key: string, text: string, label: string, path: string): void => {
    // A tab that cannot reach the operator does not claim: the claim would silence a visible tab.
    if (document.hidden && !granted()) return void held.set(key, [text, label, path]);
    held.delete(key);
    if (!claim(key)) return;
    announce(text, "info", "", { action: { label, run: () => go(path) } });
    notify(key, text, path, go);
  };
  const shown = (): void => {
    if (!document.hidden) for (const [key, args] of held) notice(key, ...args);
  };
  const check = (): void => {
    if (!store.loaded || store.conn !== "live") return;
    // Workers that are already offline when the console opens are not announced (the Workers page shows them): the alert is for one that drops out while the console is open.
    if (!baselined) {
      baselined = true;
      for (const w of store.workers) if (w.state === "offline") alerted.add(w.name);
      return;
    }
    // A worker that came back, or was removed, may be announced again the next time it stays offline.
    for (const n of [...alerted])
      if (!store.workers.some((w) => w.name === n && w.state === "offline")) {
        alerted.delete(n);
        held.delete(`worker/${n}`);
      }
    for (const { worker: w, minutes } of offlineLongerThan(store.workers, offlineAlertMinutes())) {
      if (alerted.has(w.name)) continue;
      alerted.add(w.name);
      notice(`worker/${w.name}`, `Worker ${w.name} has been offline for ${minutes} min.`, "Open workers", "/workers");
    }
  };
  // The capacity chips do not read while the tab is hidden. With notifications on, this reads slowly instead, and once just after the next known reset; without them a hidden tab stays silent.
  let resetTimer = 0;
  const read = (): void => {
    const worker = store.workers.find((w) => w.state === "online")?.name;
    if (document.hidden && granted() && store.conn === "live" && worker) void api.usageSnapshot(worker).catch(() => {});
  };
  const unUsage = api.onUsageSnapshot((snapshot, target) => {
    const providers = snapshot.providers ?? [];
    for (const p of providers) if (p.ready === false) held.delete(`limit/${p.provider}`);
    for (const p of liftedLimits(waiting, providers, target)) notice(`limit/${p}`, `${p.charAt(0).toUpperCase()}${p.slice(1)} has capacity again. The rate limit has lifted.`, "Open usage", "/usage");
    const resets = providers.flatMap((p) => (p.ready === false ? p.scopes.map((x) => (x.reset_epoch ?? 0) * 1000 - Date.now()) : [])).filter((ms) => ms > 0);
    clearTimeout(resetTimer);
    if (resets.length > 0) resetTimer = setTimeout(read, Math.min(...resets, 86_400_000) + AFTER_RESET_MS);
  });
  const unStore = subscribe(check);
  const timer = setInterval(check, 30_000);
  const slow = setInterval(read, HIDDEN_READ_MS);
  document.addEventListener("visibilitychange", shown);
  check();
  shown();
  return () => {
    unUsage();
    unStore();
    clearInterval(timer);
    clearInterval(slow);
    clearTimeout(resetTimer);
    document.removeEventListener("visibilitychange", shown);
  };
}
