// End-to-end with a real fake provider, worker, coordinator and Bridge mission database.
import { execFileSync, spawn, type ChildProcess } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { expect, navTo, setupViaUi, test, type Coordinator } from "./fixtures";
import { removeTree } from "./cleanup";

const repo = resolve(import.meta.dirname, "../..");
const python = join(repo, ".venv", "bin", "python");

// Nothing from the host's own set-up may decide the result: no provider login, configuration or capacity figures.
// Capacity is injected, as in scripts/dist_harness.py; without it a machine with no `codex` login waits for capacity.
function cleanEnv(state: string): NodeJS.ProcessEnv {
  const env: NodeJS.ProcessEnv = {};
  for (const [k, v] of Object.entries(process.env)) if (!k.startsWith("LLM_") && !k.startsWith("XDG_") && k !== "TMUX" && k !== "TMUX_PANE") env[k] = v;
  for (const dir of ["home", "runtime", "config", "cache", "data"]) mkdirSync(join(state, dir), { mode: 0o700 });
  const resets = Math.floor(Date.now() / 1000) + 5 * 3600;
  const window = { remaining: 80, resets_at: resets };
  return Object.assign(env, {
    HOME: join(state, "home"),
    XDG_RUNTIME_DIR: join(state, "runtime"),
    XDG_CONFIG_HOME: join(state, "config"),
    XDG_CACHE_HOME: join(state, "cache"),
    XDG_STATE_HOME: join(state, "data"),
    LLM_BRIDGE_STATE_DIR: state,
    LLM_SCHEDULER_USAGE_JSON: JSON.stringify({ codex: { available: true, five_hour: window, week: window } }),
    LLM_SCHEDULER_NO_ACTUAL_SUSPEND: "1",
    LLM_TOOLS_NO_INHIBIT: "1",
    LLM_USAGE_NO_SERVICE: "1",
    LLM_BRIDGE_NO_SIGNIN_CHECK: "1",
    LLM_BRIDGE_NO_OSC: "1",
    SOAK_PROVIDER_MIX: "1,0,0,0",
    SOAK_PROVIDER_SPEED: "0.25",
    SOAK_PROVIDER_LINES: "30",
  });
}

interface Fake {
  missionId: string;
  stopWorker: () => Promise<void>;
  cleanup: () => void;
}

async function startFakeWorker(coord: Coordinator): Promise<Fake> {
  const state = mkdtempSync(join(tmpdir(), "bridge-e2e-first-success-"));
  const env = cleanEnv(state);
  const bridge = (args: string[], input?: string) => execFileSync(python, [join(repo, "llm-bridge"), ...args], { env, encoding: "utf8", input, cwd: repo });
  let started: ChildProcess | undefined;
  let missionId = "";
  const stopMission = () => {
    try {
      // Forced: a plain stop returns while the provider still runs and writes into the directory that is removed next.
      if (missionId) bridge(["stop", "--force", "--mission", missionId]);
    } catch {
      // the mission already ended
    }
  };
  try {
    const provider = join(repo, "scripts", "bridge_soak_provider.py");
    const created = JSON.parse(bridge([
      "mission", "create", "--prompt", "First success walkthrough", "--cwd", state,
      "--mode", "background", "--new", "--providers", "codex", "--verifier", "true",
      "--command-template", `${python} ${provider}`, "--json",
    ])) as { mission: { id: string } };
    missionId = created.mission.id;
    const token = coord.cli("worker", "add", "e2e-first-success-worker");
    bridge(["worker", "enroll", "--name", "e2e-first-success-worker", "--coordinator", coord.url.replace("https://", "wss://"), "--token-file", "-", "--ca-file", join(coord.dir, "ca.pem"), "--allow-control"], token);
    const child = spawn(python, [join(repo, "llm-bridge"), "worker", "run"], { env, cwd: repo, stdio: "ignore" });
    started = child;
    bridge(["start", "--mission", missionId]);
    return {
      missionId,
      stopWorker: async () => {
        const exited = new Promise<void>((r) => child.once("exit", () => r()));
        child.kill("SIGTERM");
        await Promise.race([exited, new Promise((r) => setTimeout(r, 8000))]);
        child.kill("SIGKILL");
      },
      cleanup: () => {
        stopMission();
        child.kill("SIGKILL");
        removeTree(state);
      },
    };
  } catch (error) {
    stopMission();
    started?.kill("SIGKILL");
    removeTree(state);
    throw error;
  }
}

test.describe("first success", () => {
  test.skip(!existsSync(python), "repo .venv python is missing");

  test("first success: an enrolled worker runs a mission and the console shows the provider output live", async ({ page, coord }) => {
    const fake = await startFakeWorker(coord);
    try {
      await setupViaUi(page, coord);
      await navTo(page, "Missions");
      const row = page.locator('[data-entity^="mission:"]').first();
      await expect(row).toBeVisible({ timeout: 30_000 });
      await row.locator("a.row-title").click();
      // The mission page streams the provider terminal through the coordinator (background mode gives the mission a tmux station); the fake provider prints "step N/30" lines.
      await expect(page.locator("main")).toContainText(/step \d+\/30/, { timeout: 60_000 });
    } finally {
      await fake.stopWorker();
      fake.cleanup();
    }
  });
});
