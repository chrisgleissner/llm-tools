import * as api from "../api";
import { button, copyButton, copyText, emptyState, field, h, hooks, idChip, patch, statePill } from "../dom";
import { btn } from "../kit-b";
import { menu } from "../menu";
import { refresh, store, subscribe, workerDerived } from "../store";
import { announce, confirmDialog, openPanel } from "../ui";
import { ago, answerLine, apiMessage, calm, el, facts, fleetRow, onceDialog, plural } from "./remote";

const NAME_RE = /^[a-z0-9][a-z0-9-]{0,62}$/;
const reload = (): void => void refresh().catch(() => {});

function enrolDialog(name: string, token: string): void {
  const cmd = `llm-bridge worker enroll --name ${name} --coordinator wss://${location.host} --token-file - --ca-file ca.pem`;
  const done = btn("Done", () => dlg.close(), "btn primary", { id: "enrol-done" });
  const body = h(
    "div",
    {},
    h("p", {}, `Worker "${name}" is registered. Copy its token now: it is shown only once.`),
    el("div", "secret", h("code", { id: "worker-token" }, token), copyButton(token, "token")),
    h("h3", {}, "Enrol it on the worker machine"),
    el("ol", "steps", h("li", {}, "Copy ", h("code", {}, "ca.pem"), " from the coordinator data directory to the worker machine."), h("li", {}, "Run the command below. Paste the token, press Enter, then Ctrl-D. Then run ", h("code", {}, "llm-bridge worker run"), "."), h("li", {}, "Add ", h("code", {}, "--allow-control"), " to let this web interface change missions, and ", h("code", {}, "--allow-terminal-view"), " to allow read-only terminals.")),
    el("pre", "cmd", cmd),
    el("div", "actions end", button("Copy command", () => void copyText(cmd).then((ok) => hooks.say(ok ? "Copied." : "Could not copy.")), { icon: "copy" }), done),
  );
  const dlg = onceDialog({ id: "enrol-result", title: "Worker added", body, warning: "This token is shown once. If you close this window before copying it, remove the worker and add it again to get a new token." });
}

function addDialog(): void {
  const name = field("worker-name", "Worker name", "text", { autocapitalize: "none", spellcheck: "false", autocomplete: "off", required: true }, "Lowercase letters, digits and - (up to 63 characters), for example build-1.");
  const error = h("p", { class: "form-error box", role: "alert" });
  const submit = h("button", { type: "submit", class: "btn primary" }, "Add worker");
  const onsubmit = async (e: Event): Promise<void> => {
    e.preventDefault();
    error.textContent = "";
    const v = name.input.value.trim();
    if (!NAME_RE.test(v)) {
      name.setError("Use lowercase letters, digits and - only, starting with a letter or digit.");
      name.input.focus();
      return;
    }
    name.setError("");
    submit.disabled = true;
    try {
      const r = await api.post<{ name: string; token: string }>("/api/v1/workers", { name: v });
      dlg.close();
      announce(`Worker ${r.name} added.`, "applied");
      reload();
      enrolDialog(r.name, r.token);
    } catch (err) {
      submit.disabled = false;
      if (err instanceof api.ApiError && err.code === "worker-exists") {
        name.setError("A worker with this name already exists. Choose another name.");
        name.input.focus();
      } else error.textContent = apiMessage(err, "Unexpected error. Try again.");
    }
  };
  const form = h("form", { novalidate: true, onsubmit }, el("div", "dialog-body", name.wrap, error), el("div", "actions end", btn("Cancel", () => dlg.close()), submit));
  const dlg = openPanel({ title: "Add a worker", id: "add-worker", body: form });
  name.input.focus();
}

async function revoke(name: string): Promise<void> {
  const ok = await confirmDialog({ title: `Remove worker ${name}?`, message: `Its connection is closed and its token stops working. Its missions disappear from this list. To use the machine again, add and enrol a worker again.`, confirmLabel: "Remove worker", danger: true });
  if (ok === null) return;
  try {
    await api.del(`/api/v1/workers/${encodeURIComponent(name)}`);
    announce(`Worker ${name} removed.`, "applied");
  } catch (e) {
    announce(`Worker ${name} was not removed: ${apiMessage(e)}`, "failed");
  }
  reload();
}

function workerRow(w: api.WorkerInfo): HTMLElement {
  const state = workerDerived(w);
  const offline = state.id === "offline";
  const missions = store.missions.filter((m) => m.worker === w.name).length;
  const plat = w.platform ? [w.platform["system"], w.platform["machine"]].filter(Boolean).join(" ") : "";
  const protocol = w.versions.protocol;
  const dim = (text: string) => el("span", "nowrap muted", text);
  const run = () => h("code", {}, "llm-bridge worker run");
  const trigger = menu({ label: `Actions for worker ${w.name}`, kind: "ghost" }, [
    { label: "Copy ID", icon: "copy", onSelect: () => void copyText(w.id).then((ok) => hooks.say(ok ? "Copied worker ID." : "Could not copy the worker ID.")) },
    { label: "Remove worker", danger: true, onSelect: () => void revoke(w.name) },
  ]);
  const why = !offline
    ? null
    : w.last_seen
      ? h("p", {}, `The coordinator last heard from ${w.name} `, ago(w.last_seen), ". It reconnects by itself once its machine is on and ", run(), " is running there.")
      : h("p", {}, `${w.name} has never connected. Enrol it on its machine, then start it with `, run(), ".");
  const info = facts([
    ["Software version", w.versions.software ?? "-"],
    ["Protocol", (Array.isArray(protocol) ? protocol.join(", ") : String(protocol ?? "")) || "-"],
    ["Platform", plat || "-"],
    ["Worker ID", w.id ? idChip(w.id, "worker ID") : "-"],
  ]);
  return fleetRow(
    { "data-worker": w.name, "data-entity": `worker:${w.name}`, "data-l0": "workers.worker-row" },
    [statePill(state), el("strong", "nowrap", w.name), el("span", "muted small row-seen", ago(w.last_seen || null, offline ? "last seen" : "seen", "never connected")), el("span", "row-end", trigger)],
    [dim(w.host_name || "unknown host"), dim(w.remote_address || "no address"), plat ? dim(plat) : null, missions > 0 ? h("a", { class: "row-link nowrap", href: `/missions?worker=${encodeURIComponent(w.name)}` }, plural(missions, "mission")) : dim("No missions")],
    offline ? "Why offline?" : "Details",
    h("div", {}, why, info),
  );
}

export function workers(root: HTMLElement): () => void {
  const body = h("div", { id: "workers-body" });
  const add = button("Add worker", addDialog, { icon: "plus", id: "add-worker-button" });
  const loading = calm("Reading workers.", "This takes a moment.");
  const answers = answerLine(loading);
  root.append(el("div", "fleet-head", h("h1", {}, "Workers"), add), answers.el, body);

  const renderNow = () => {
    // One primary button per page: the header's while there are workers, else the empty state's.
    add.classList.toggle("primary", store.workers.length > 0);
    if (store.workers.length === 0) {
      const loaded = store.loaded;
      answers.set(loaded ? { what: "No workers are enrolled.", needMe: "A worker has to be enrolled before missions can run.", next: "Add one, then run the command shown here on its machine." } : loading);
      const emptyCommand = `llm-bridge worker enroll --name NAME --coordinator wss://${location.host} --token-file - --ca-file ca.pem`;
      patch(body, [
        loaded
          ? emptyState({
              icon: "workers",
              title: "No workers enrolled",
              text: "A worker runs missions on a machine and reports them here.",
              action: h(
                "div",
                {},
                h("ol", { class: "steps" },
                  h("li", {}, "Add a worker with the button below. The console shows its token once."),
                  h("li", {}, "On the worker machine, copy ca.pem from the coordinator data directory, then run the command below. Paste the token, press Enter, then Ctrl-D. Then run llm-bridge worker run."),
                  h("li", {}, "When the worker connects, it appears in this list with an Online mark, and its missions appear under Missions."),
                ),
                el("div", "actions", button("Add worker", addDialog, { kind: "primary", icon: "plus" })),
                h("div", { class: "actions" }, h("pre", { class: "cmd", tabindex: "0", "aria-label": "Worker enrolment command" }, emptyCommand), copyButton(emptyCommand, "command")),
                h("p", {}, h("a", { href: "https://github.com/chrisgleissner/llm-tools/blob/main/docs/distributed/operations.md#worker-service", target: "_blank", rel: "noopener noreferrer" }, "Installation and operations guide")),
              ),
            })
          : h("p", { class: "muted" }, "Loading..."),
      ]);
      return;
    }
    const sorted = [...store.workers].sort((a, b) => workerDerived(a).rank - workerDerived(b).rank || a.name.localeCompare(b.name));
    const offline = sorted.filter((w) => workerDerived(w).id === "offline");
    const ok = offline.length === 0;
    answers.set({
      what: `${sorted.length - offline.length} of ${plural(sorted.length, "worker")} online.`,
      needMe: ok ? "Nothing needs you." : `${offline.map((w) => w.name).join(", ")} ${offline.length === 1 ? "is" : "are"} offline.`,
      next: ok ? "Nothing to do." : `Start llm-bridge worker run on ${offline[0]?.host_name || offline[0]?.name}.`,
    });
    patch(body, [h("ul", { class: "frows", "aria-label": "Workers", "data-section": "workers" }, ...sorted.map(workerRow))]);
  };
  const un = subscribe(renderNow);
  renderNow();
  return un;
}
