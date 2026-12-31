// Command palette (spec 7.1): a modal combobox over missions, provider sessions and actions. Loaded by dynamic import on first use.
// Ctrl/Cmd+K opens it, typing filters, the first result is preselected and Enter runs it.
import * as api from "./api";
import { h, hc } from "./dom";
import { missionState, store } from "./store";
import { compactAge } from "./state";
import { announce, openPanel } from "./ui";

export interface PaletteAction {
  title: string;
  /** Muted text after the title (a key hint or the page it opens). */
  hint?: string;
  run: () => void;
}

export interface PaletteContext {
  go(path: string): void;
  signOut(): void;
  nav: ReadonlyArray<{ path: string; label: string; key: string }>;
  theme(): void;
  density(): void;
  help(): void;
  /** Set only while the browser can still be asked for notification permission. */
  ask: (() => void) | undefined;
}

function appActions(ctx: PaletteContext): PaletteAction[] {
  const to = (path: string) => () => ctx.go(path);
  const out: PaletteAction[] = ctx.nav.map((n) => ({ title: `Go to ${n.label}`, hint: `g ${n.key}`, run: to(n.path) }));
  out.push(
    { title: "Go to Diagnostics", run: to("/diagnostics") },
    { title: "Go to Account", run: to("/account") },
    { title: "Toggle theme", hint: "t", run: ctx.theme },
    { title: "Toggle density", run: ctx.density },
    { title: "Change the worker offline alert time", run: () => void import("./alerts").then((m) => m.cycleOfflineAlert()) },
    { title: "Keyboard shortcuts", hint: "?", run: ctx.help },
  );
  if (ctx.ask) out.push({ title: "Turn on browser notifications", run: ctx.ask });
  out.push({ title: "Sign out", run: ctx.signOut });
  return out;
}

interface Entry {
  kind: "Action" | "Mission" | "Worker" | "Session";
  title: string;
  detail: string;
  /** Extra searchable text (id, folder, provider). */
  more: string;
  run: () => void;
}

/** Lower is better; -1 when a word of the query is missing. A match at the start of the title beats one inside a word. */
export function score(query: string, title: string, more: string): number {
  const t = title.toLowerCase();
  const hay = `${t} ${more.toLowerCase()}`;
  let total = 0;
  for (const word of query.toLowerCase().split(/\s+/).filter(Boolean)) {
    const at = t.indexOf(word);
    if (at < 0 && !hay.includes(word)) return -1;
    total += at === 0 ? 0 : at > 0 ? (t[at - 1] === " " ? 1 : 3) : 6;
  }
  return total;
}

// The palette is the only user of these rules, so they load with its chunk and stay out of the first-load stylesheet (budget.json).
const STYLE = `dialog.palette{padding:var(--sp-3);inline-size:min(calc(100vw - 2*var(--sp-4)),40rem);margin-block-start:12vh}#palette-list{margin-block-start:var(--sp-2);max-block-size:50vh;overflow-y:auto}.palette-option{display:flex;align-items:baseline;gap:var(--sp-3);min-block-size:var(--control-h);padding:var(--sp-1) var(--sp-3);border-radius:var(--r-2);cursor:pointer}.palette-option[aria-selected="true"]{background:var(--accent-tint);color:var(--accent-strong)}.palette-option .kind{flex:none;inline-size:3.5rem;color:var(--text-muted);font-size:var(--fs-xs)}.palette-option .title{flex:1;min-inline-size:0}.palette-option .detail{flex:0 1 7rem;min-inline-size:0;text-align:end;font-size:var(--fs-xs)}.palette-empty{padding:var(--sp-3)}`;

const path = (worker: string, id: string): string => `/missions/${encodeURIComponent(worker)}/${encodeURIComponent(id)}`;

/**
 * The actions of the open page, each with a key as well. Only when the page has exactly one such button: on a list the palette cannot know which
 * row is meant (select a row and press the key). An entry keeps the action name, not the button: the page may be redrawn between the moment the
 * palette lists the entry and the moment it runs, so `run` looks the button up again and clicks it only when exactly one enabled, attached button
 * is still there. It is the button's own click, so the confirmation that the button asks for (Approve, Reject) is shown as it is for a mouse click.
 */
const PAGE_ACTIONS = [["approve", "Approve", "a"], ["reject", "Reject", "r"], ["pause", "Pause the open mission", "p"]] as const;
const GONE = "That action is no longer available.";
const liveButtons = (action: string): HTMLElement[] => [...(document.getElementById("main")?.querySelectorAll<HTMLElement>(`[data-action="${action}"]:not(:disabled)`) ?? [])].filter((b) => b.isConnected);
const composerField = (): HTMLElement | null => document.getElementById("main")?.querySelector<HTMLElement>("[data-composer] textarea, [data-composer] input:not(:disabled)") ?? null;
function pageActions(): PaletteAction[] {
  const out: PaletteAction[] = [];
  for (const [action, title, hint] of PAGE_ACTIONS) {
    if (liveButtons(action).length !== 1) continue;
    out.push({
      title,
      hint,
      run: () => {
        const now = liveButtons(action);
        if (now.length === 1) now[0]?.click();
        else announce(GONE, "info");
      },
    });
  }
  if (composerField()) out.push({ title: "Write to the provider", hint: "c", run: () => { const f = composerField(); if (f) f.focus(); else announce(GONE, "info"); } });
  return out;
}

export function openPalette(ctx: PaletteContext, initial = ""): void {
  document.getElementById("palette")?.remove();
  if (!document.getElementById("palette-css")) document.head.append(h("style", { id: "palette-css" }, STYLE));
  const label = "Search missions, sessions and actions";
  const input = h("input", { type: "text", class: "palette-input", role: "combobox", "aria-expanded": "true", "aria-controls": "palette-list", "aria-autocomplete": "list", "aria-label": label, placeholder: label, autocomplete: "off", spellcheck: "false", value: initial });
  const list = h("div", { id: "palette-list", role: "listbox", "aria-label": "Results" });
  const empty = h("p", { class: "muted palette-empty", hidden: true });
  const count = h("p", { class: "sr-only", role: "status" });
  const dlg = h("dialog", { class: "dialog palette", id: "palette", "aria-label": "Command palette" }, input, list, empty, count);
  const sessions: Entry[] = [];
  let shown: Entry[] = [];
  let at = 0;
  let moved = false;

  const render = (): void => {
    const q = input.value.trim();
    const actions: Entry[] = [...pageActions(), ...appActions(ctx)].map((a) => ({ kind: "Action", title: a.title, detail: a.hint ?? "", more: "", run: a.run }));
    const missions: Entry[] = store.missions.map((m) => ({
      kind: "Mission",
      title: m.mission.name,
      detail: `${m.worker} - ${missionState(m).label}`,
      more: `${m.worker} ${m.mission.id} ${m.mission.folder}`,
      run: () => ctx.go(path(m.worker, m.mission.id)),
    }));
    // A worker has no page of its own: the entry opens the Workers page, where its row is.
    const workers: Entry[] = store.workers.map((w) => ({ kind: "Worker", title: w.name, detail: `${w.state}${w.host_name ? ` - ${w.host_name}` : ""}`, more: `${w.host_name ?? ""} ${w.id ?? ""} worker`, run: () => ctx.go("/workers") }));
    shown = (q
      ? [...actions, ...missions, ...workers, ...sessions].map((e) => ({ e, s: score(q, e.title, e.more) })).filter((r) => r.s >= 0).sort((a, b) => a.s - b.s).map((r) => r.e)
      : [...actions, ...missions.slice(0, 5), ...workers.slice(0, 3)]
    ).slice(0, 12);
    if (!moved || at >= shown.length) at = 0;
    list.replaceChildren(
      ...shown.map((e, i) => {
        const o = h("div", { id: `palette-o${i}`, role: "option", class: "palette-option", "aria-selected": String(i === at) }, hc("span", "kind", e.kind), hc("span", "title", e.title), e.detail ? hc("span", "muted detail", e.detail) : null);
        o.addEventListener("click", () => run(e));
        o.addEventListener("pointermove", () => select(i, false));
        return o;
      }),
    );
    empty.hidden = shown.length > 0;
    empty.textContent = q ? `Nothing matches "${q}".` : "Nothing to show.";
    input.setAttribute("aria-activedescendant", shown.length ? `palette-o${at}` : "");
    count.textContent = `${shown.length} result${shown.length === 1 ? "" : "s"}`;
  };

  const select = (i: number, scroll = true): void => {
    if (shown.length === 0) return;
    at = (i + shown.length) % shown.length;
    moved = true;
    Array.from(list.children).forEach((o, n) => o.setAttribute("aria-selected", String(n === at)));
    input.setAttribute("aria-activedescendant", `palette-o${at}`);
    if (scroll) list.children[at]?.scrollIntoView({ block: "nearest" });
  };

  const run = (e: Entry | undefined): void => {
    if (!e) return;
    dlg.close();
    e.run();
  };

  input.addEventListener("input", () => {
    moved = false;
    render();
  });
  input.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown") (e.preventDefault(), select(at + 1));
    else if (e.key === "ArrowUp") (e.preventDefault(), select(at - 1));
    else if (e.key === "Home" && shown.length) (e.preventDefault(), select(0));
    else if (e.key === "End" && shown.length) (e.preventDefault(), select(shown.length - 1));
    else if (e.key === "Enter") (e.preventDefault(), run(shown[at]));
  });
  dlg.addEventListener("click", (e) => e.target === dlg && dlg.close());
  dlg.addEventListener("close", () => dlg.remove());
  document.body.append(dlg);
  dlg.showModal();
  input.focus();
  input.setSelectionRange(input.value.length, input.value.length);
  render();

  // Provider sessions come from the online workers; they join the results when they arrive.
  for (const w of store.workers.filter((x) => x.state === "online").slice(0, 4)) {
    void api
      .command(w.name, "session.list", null, {})
      .then((row) => {
        const rows = (row.result?.result?.["sessions"] as Array<Record<string, string | number | null>> | undefined) ?? [];
        for (const s of rows) {
          const id = `${s["mission_id"] ?? ""}`;
          // A mission lives on one worker: the same operation reported by two workers is one session (as on the Sessions page).
          if (sessions.some((x) => x.more.includes(`${s["operation_id"]}`))) continue;
          // A session reads differently from its mission: the task, the provider, its state and how long ago it was active.
          const prov = `${s["route_id"] ?? s["provider"] ?? ""}`;
          sessions.push({ kind: "Session", title: `${s["mission_name"] || id}${s["task_ordinal"] ? ` · task ${s["task_ordinal"]}` : ""}`, detail: `${prov.replace(/^./, (c) => c.toUpperCase())} ${`${s["state"] ?? ""}`.toLowerCase()}, ${compactAge((Date.now() - (Date.parse(`${s["last_activity_at"]}`) || Date.now())) / 1000)}`, more: `${w.name} ${s["operation_id"]} ${s["provider"] ?? ""} ${s["model"] ?? ""} ${s["native_session_id"] ?? ""}`, run: () => ctx.go(path(w.name, id)) });
        }
        if (dlg.isConnected) render();
      })
      .catch(() => {});
  }
}

interface Shortcut {
  keys: string[];
  /** Ctrl or Cmd plus the key. */
  mod?: boolean;
  label?: string;
}

/** The `?` dialog: one section per group of the shell's keyboard map. */
/** The wording of the keys that are not "g then a page", by their first key: it lives here so that the first load does not carry it. */
const LABELS: Record<string, string> = {
  j: "Next row",
  k: "Previous row",
  Enter: "Open the selected row",
  a: "Approve (selected row, or the page)",
  r: "Reject (selected row, or the page)",
  p: "Pause the open mission",
  c: "Focus the composer",
  "/": "Search this page, or the palette",
  t: "Change the theme",
  "?": "Show this list",
  Ctrl: "Command palette",
};
const group = (key = ""): string => (key === "g" ? "Go to" : ["/", "t", "?", "Ctrl"].includes(key) ? "Anywhere" : "Lists and items");

export function shortcutHelp(keymap: Shortcut[]): void {
  const groups = [...new Set(keymap.map((b) => group(b.keys[0])))];
  const kbd = (key: string): HTMLElement => h("kbd", {}, key);
  const keys = (b: Shortcut): Array<Node | string | false> => (b.mod ? [kbd("Ctrl"), " or ", kbd("Cmd"), " + ", kbd("K")] : b.keys.flatMap((k, i) => [i > 0 && " then ", kbd(k)]));
  const body = h(
    "div",
    {},
    hc("p", "muted", "Shortcuts work when no text field or terminal has focus. Escape closes a dialog or menu."),
    ...groups.flatMap((g) => [h("h3", {}, g), hc("dl", "shortcuts", ...keymap.filter((b) => group(b.keys[0]) === g).flatMap((b) => [h("dt", {}, ...keys(b)), h("dd", {}, b.label ?? LABELS[b.keys[0] ?? ""] ?? "")]))]),
  );
  openPanel({ title: "Keyboard shortcuts", id: "shortcut-help", body });
}
