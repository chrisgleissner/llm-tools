export interface WorkerInfo {
  name: string;
  id: string;
  host_name: string | null;
  remote_address: string | null;
  state: "online" | "offline";
  last_seen: number | null;
  generation: number;
  event_cursor: number;
  versions: { software?: string; protocol?: unknown };
  platform: Record<string, unknown> | null;
  capabilities: Array<{ operation: string; mutating?: boolean }> | null;
}

/** What the operator has to do next, from the mission status projection (`bridge_format.needs_attention`). */
export interface NeedsYou {
  kind: string;
  message: string;
  command?: string;
  /** Task numbers involved (the tasks awaiting approval, the failed task). */
  tasks?: number[];
}

export interface MissionInfo {
  id: string;
  name: string;
  status: string;
  folder: string;
  updated_at: string | null;
  needs_you?: NeedsYou | null;
  /** Why the operator is needed (`protocol.md`, "Attention in mission summaries"); `null`: nothing; absent: the worker predates it. */
  attention?: NeedsYou | null;
  /** Replicated with each mission summary (protocol.md, "Mission summaries"); absent when the worker predates it. */
  task_counts?: Record<string, number>;
  current_task?: { ordinal?: number; title?: string } | null;
  station?: string | null;
  model?: string | null;
  needs_kind?: string | null;
  needs_tasks?: number;
}

export interface MissionEntry {
  worker: string;
  stale: boolean;
  mission: MissionInfo;
}

export interface BridgeEvent {
  id: number;
  mission_id: string;
  task_id: number | null;
  kind: string;
  data: Record<string, unknown>;
  created_at: string;
}

export interface CommandRow {
  request_id: string;
  target: string;
  operation: string;
  state: "pending" | "sent" | "acked" | "done";
  result: { outcome?: string; result?: Record<string, unknown> | null; error?: { code: string; message: string } | null } | null;
}

export interface ApiTokenInfo {
  name: string;
  scopes: string[];
  created_at: string;
  last_used: string | null;
  last_address: string | null;
  expires_at: string | null;
  allowed_cidrs: string[];
  allowed_workers: string[];
}

export interface ApiTokenCreated {
  token: ApiTokenInfo;
  secret: string;
}

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
    /** Seconds from a `Retry-After` header, when the server sent one. */
    readonly retryAfter: number | null = null,
  ) {
    super(message);
  }
}

let csrfToken = "";
let unauthorizedHandler: () => void = () => {};
let passwordChangeHandler: () => void = () => {};
let endingSession = false;
/** Fires the registered 401 handler (also used when the live stream notices the session is gone), unless this page is ending the session itself. */
export const onUnauthorizedNow = (): void => {
  if (!endingSession) unauthorizedHandler();
};
/**
 * Runs a request that ends this session. The coordinator closes the live stream before it answers, so the stream can notice the end
 * first; the notice of the request ("Password changed") must win over "Your session expired". After success the caller loads the page anew.
 */
async function endSession<T>(run: () => Promise<T>): Promise<T> {
  endingSession = true;
  try {
    return await run();
  } catch (e) {
    endingSession = false;
    if (e instanceof ApiError && e.status === 401) onUnauthorizedNow();
    throw e;
  }
}

export function setCsrf(token: string): void {
  csrfToken = token;
}
export function onUnauthorized(fn: () => void): void {
  unauthorizedHandler = fn;
}
/** Registers what happens when any call is answered with 403 `password-change-required`. */
export function onPasswordChangeRequired(fn: () => void): void {
  passwordChangeHandler = fn;
}

async function request<T>(method: string, path: string, body?: unknown, quiet401 = false, extraHeaders: Record<string, string> = {}, verified = false, refreshed = false): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json", ...extraHeaders };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (method !== "GET") headers["X-CSRF-Token"] = csrfToken;
  let res: Response;
  try {
    res = await fetch(path, { method, headers, credentials: "same-origin", body: body === undefined ? undefined : JSON.stringify(body) });
  } catch {
    throw new ApiError(0, "network", "Cannot reach the coordinator.");
  }
  const text = await res.text();
  let json: unknown = null;
  try {
    json = text ? JSON.parse(text) : null;
  } catch {
    json = null;
  }
  if (res.status === 401 && !quiet401) onUnauthorizedNow();
  if (!res.ok) {
    const e = (json as { error?: { code?: string; message?: string } } | null)?.error;
    const ra = Number(res.headers.get("retry-after"));
    if (res.status === 403 && e?.code === "password-change-required") passwordChangeHandler();
    // A renewed sign-in in another tab replaced the CSRF token: read it once and repeat the request.
    if (res.status === 403 && e?.code === "bad-csrf" && !refreshed) {
      await authState();
      return request<T>(method, path, body, quiet401, extraHeaders, verified, true);
    }
    // A sensitive action after more than ten minutes: verify again, then repeat the request once.
    if (res.status === 403 && (e?.code === "step-up-required" || e?.code === "passkey-step-up-required") && !verified && (await (await import("./step-up")).stepUp(e.code !== "step-up-required"))) {
      return request<T>(method, path, body, quiet401, extraHeaders, true, refreshed);
    }
    throw new ApiError(res.status, e?.code ?? "http", e?.message ?? `Request failed (${res.status}).`, Number.isFinite(ra) && ra > 0 ? ra : null);
  }
  return json as T;
}

export const patch = <T>(path: string, body: unknown): Promise<T> => request<T>("PATCH", path, body);
export async function finishPasskeyStepUp(challenge_id: string, credential: unknown): Promise<void> {
  const r = await request<{ csrf_token: string }>("POST", "/api/v1/auth/passkeys/step-up/finish", { challenge_id, credential }, false, {}, true);
  setCsrf(r.csrf_token);
}
export const get = <T>(path: string): Promise<T> => request<T>("GET", path);
export const del = <T>(path: string): Promise<T> => request<T>("DELETE", path);
export async function post<T>(path: string, body: unknown = {}): Promise<T> {
  const result = await request<T>("POST", path, body);
  if (path === "/api/v1/tokens" || path === "/api/v1/auth/passkeys/re-enroll") {
    window.dispatchEvent(new Event("bridge-security-notification"));
  }
  return result;
}

export interface PasswordPolicy {
  min_length: number;
  max_length: number;
}

export interface AuthState {
  setup_required: boolean;
  authenticated: boolean;
  passkey_sign_in_available?: boolean;
  passkey_canonical_origin?: string | null;
  totp_enabled?: boolean;
  csrf_token?: string;
  password_policy?: PasswordPolicy;
  session_policy?: { remembered: { idle_secs: number; absolute_secs: number }; default: { idle_secs: number; absolute_secs: number } };
  username?: string | null;
  /** True while a temporary password set on the host has not been replaced (signed-in sessions only). */
  password_change_required?: boolean;
  /** Set after the host reset the password, until it is changed or a week has passed (signed-in sessions only). */
  password_reset_notice?: { at: number; message: string };
  session?: { remember: boolean; expires_at: number; idle_timeout_secs: number };
}

export async function authState(): Promise<AuthState> {
  const s = await request<AuthState>("GET", "/api/v1/auth/state", undefined, true);
  if (s.csrf_token) setCsrf(s.csrf_token);
  return s;
}

/** Six digits are an authenticator code; anything else is a recovery code. */
function factor(code: string): Record<string, string> {
  const value = code.replace(/\s/g, "");
  if (!value) return {};
  return /^\d{6}$/.test(value) ? { totp_code: value } : { recovery_code: value };
}

export async function stepUpWith(password: string, code: string): Promise<void> {
  const r = await request<{ csrf_token: string }>("POST", "/api/v1/auth/step-up", { password, ...factor(code) }, false, {}, true);
  setCsrf(r.csrf_token);
}

export async function login(username: string, password: string, remember = false, code = ""): Promise<void> {
  const r = await request<{ csrf_token: string }>("POST", "/api/v1/auth/login", { username, password, remember, ...factor(code) }, true);
  setCsrf(r.csrf_token);
  window.dispatchEvent(new Event("bridge-security-notification"));
}

export interface PasskeyAssertionStart {
  challenge_id: string;
  options: { publicKey: unknown; mediation?: string };
}

export async function beginPasskeySignIn(): Promise<PasskeyAssertionStart> {
  return request<PasskeyAssertionStart>("POST", "/api/v1/auth/passkeys/assertion/start", {}, true);
}

export async function finishPasskeySignIn(challenge_id: string, credential: unknown): Promise<void> {
  const r = await request<{ csrf_token: string }>("POST", "/api/v1/auth/passkeys/assertion/finish", { challenge_id, credential }, true);
  setCsrf(r.csrf_token);
  window.dispatchEvent(new Event("bridge-security-notification"));
}

export const setup = (setup_token: string, username: string, password: string) =>
  request<{ username: string }>("POST", "/api/v1/auth/setup", { setup_token, username, password }, true);

export const logout = () => endSession(() => request<unknown>("POST", "/api/v1/auth/logout", {}, true));
export const changePassword = (current: string, next: string, code: string, keep_api_tokens: boolean) => endSession(() => request<unknown>("POST", "/api/v1/auth/password", { current, new: next, keep_api_tokens, ...factor(code) }));

/** Request ids this browser generated. A stream event that carries one of them is the echo of the operator's own action and must not be toasted a second time. */
export const ownRequests = new Set<string>();

function requestId(): string {
  const b = new Uint8Array(12);
  crypto.getRandomValues(b);
  const id = "web-" + Array.from(b, (x) => x.toString(16).padStart(2, "0")).join("");
  ownRequests.add(id);
  if (ownRequests.size > 200) ownRequests.delete(ownRequests.values().next().value as string);
  return id;
}

export type CommandOutcomeKind = "ok" | "accepted" | "applied" | "rejected" | "failed" | "uncertain";

function commandRequest(operation: string, missionId: string | null, params: Record<string, unknown>) {
  return { schema_version: 1, operation, params, mission_id: missionId, target: "local", request_id: requestId() };
}

/** Submit a typed command to a worker and wait for its result. Throws ApiError on a failed outcome. */
export async function command(target: string, operation: string, missionId: string | null, params: Record<string, unknown> = {}, waitMs = 10000): Promise<CommandRow> {
  const row = await request<CommandRow>("POST", "/api/v1/commands", { target, wait_ms: waitMs, request: commandRequest(operation, missionId, params) });
  return checkedReadCommand(row);
}

function checkedReadCommand(row: CommandRow): CommandRow {
  if (row.state !== "done") throw new ApiError(202, "pending", "The worker has not answered yet; the command stays queued.");
  const r = row.result;
  if (r?.error) throw new ApiError(422, r.error.code, r.error.message);
  if (r?.outcome && ["rejected", "failed", "uncertain"].includes(r.outcome)) throw new ApiError(422, r.outcome, `The worker reported: ${r.outcome}.`);
  return row;
}

/** Read worker metadata through its documented resource endpoint. */
export async function workerResource(target: string, resource: "sessions" | "usage", params: Record<string, unknown> = {}, waitMs = 10000): Promise<CommandRow> {
  const query = new URLSearchParams({ wait_ms: String(waitMs) });
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null) query.set(key, String(value));
  }
  const row = await get<CommandRow>(`/api/v1/workers/${encodeURIComponent(target)}/${resource}?${query}`);
  return checkedReadCommand(row);
}

export interface MutationResult {
  outcome: Exclude<CommandOutcomeKind, "ok">;
  message: string;
}

/**
 * Submit a state-changing command and classify what happened: `applied` (the worker did it),
 * `accepted` (queued, not yet confirmed), `rejected` (the worker refused), `failed` (never carried
 * out) or `uncertain` (the connection broke after the request may have been delivered).
 */
export async function mutateMission(target: string, operation: string, missionId: string, params: Record<string, unknown> = {}, waitMs = 10000): Promise<MutationResult> {
  const action = operation.slice("mission.".length);
  const q = new URLSearchParams({ worker: target });
  const base = `/api/v1/missions/${encodeURIComponent(missionId)}`;
  return commandOutcome(() => request<CommandRow>("POST", `${base}/${action}?${q}`, { ...params, wait_ms: waitMs }, false, { "Idempotency-Key": requestId() }));
}

/** Permanently delete a finished or never-started mission (`DELETE /missions/{id}`; the body carries the confirmation). */
export function deleteMission(target: string, missionId: string, waitMs = 10000): Promise<MutationResult> {
  const q = new URLSearchParams({ worker: target });
  return commandOutcome(() => request<CommandRow>("DELETE", `/api/v1/missions/${encodeURIComponent(missionId)}?${q}`, { confirm: true, wait_ms: waitMs }, false, { "Idempotency-Key": requestId() }));
}

async function commandOutcome(send: () => Promise<CommandRow>): Promise<MutationResult> {
  try {
    const row = await send();
    if (row.state !== "done") return { outcome: "accepted", message: "Queued for the worker." };
    const result = row.result;
    if (result?.outcome === "uncertain") return { outcome: "uncertain", message: result.error?.message ?? "The worker could not confirm the command outcome." };
    if (result?.outcome === "rejected" || result?.outcome === "failed" || result?.error)
      return { outcome: "rejected", message: result.error?.message ?? `The worker reported: ${result.outcome ?? "failure"}.` };
    return { outcome: "applied", message: result?.error?.message ?? "" };
  } catch (e) {
    if (e instanceof ApiError && e.status === 0) return { outcome: "uncertain", message: "The connection broke while sending the request; it may have reached the coordinator." };
    if (e instanceof ApiError && e.status >= 500) return { outcome: "uncertain", message: e.message };
    return { outcome: e instanceof ApiError && e.status === 422 ? "rejected" : "failed", message: e instanceof ApiError ? e.message : "Unexpected error." };
  }
}

function resourceResult(row: CommandRow): Record<string, unknown> {
  if (row.state !== "done") throw new ApiError(202, "pending", "The worker has not answered yet; the command stays queued.");
  const result = row.result;
  if (result?.error) throw new ApiError(422, result.error.code, result.error.message);
  if (result?.outcome && ["rejected", "failed", "uncertain"].includes(result.outcome))
    throw new ApiError(422, result.outcome, `The worker reported: ${result.outcome}.`);
  return result?.result ?? {};
}

export async function missionTasks(target: string, missionId: string, limit = 500, offset = 0): Promise<{ tasks: Array<Record<string, unknown>>; total: number; offset: number }> {
  // The console lists tasks by title and never shows a prompt, so none travels over the worker link.
  const q = new URLSearchParams({ worker: target, limit: String(limit), offset: String(offset), prompt_chars: "0", wait_ms: "10000" });
  const row = await request<CommandRow>("GET", `/api/v1/missions/${encodeURIComponent(missionId)}/tasks?${q}`);
  return resourceResult(row) as { tasks: Array<Record<string, unknown>>; total: number; offset: number };
}

export async function missionStatus(target: string, missionId: string): Promise<Record<string, unknown>> {
  const q = new URLSearchParams({ worker: target, wait_ms: "10000" });
  const row = await request<CommandRow>("GET", `/api/v1/missions/${encodeURIComponent(missionId)}?${q}`);
  return resourceResult(row);
}

export async function missionEvents(target: string, missionId: string, after: number, limit: number): Promise<{ events: Array<Record<string, unknown>> }> {
  const q = new URLSearchParams({ worker: target, after: String(after), limit: String(limit), wait_ms: "10000" });
  const row = await request<CommandRow>("GET", `/api/v1/missions/${encodeURIComponent(missionId)}/events?${q}`);
  return resourceResult(row) as { events: Array<Record<string, unknown>> };
}

/** Send task changes through the resource routes while preserving durable command outcomes. */
export async function mutateTask(
  target: string,
  missionId: string,
  taskNumber: number,
  operation: string,
  params: Record<string, unknown>,
  waitMs = 10000,
): Promise<MutationResult> {
  const q = new URLSearchParams({ worker: target });
  const base = `/api/v1/missions/${encodeURIComponent(missionId)}/tasks/${taskNumber}`;
  let method = "POST";
  let path: string;
  const body: Record<string, unknown> = { ...params, wait_ms: waitMs };
  delete (body as Record<string, unknown>).task_id;
  if (operation === "task.verify" || operation === "task.reject") {
    path = `${base}/verify?${q}`;
    if (operation === "task.reject") body.approved = false;
  } else if (operation === "task.amend" || operation === "task.priority" || operation === "task.reorder" || operation === "task.dependency") {
    method = "PATCH";
    path = `${base}?${q}`;
  } else {
    const action = operation.slice("task.".length);
    path = `${base}/${action}?${q}`;
  }
  try {
    const row = await request<CommandRow>(method, path, body, false, { "Idempotency-Key": requestId() });
    if (row.state !== "done") return { outcome: "accepted", message: "Queued for the worker." };
    const result = row.result;
    const known = result?.outcome === "applied" || result?.outcome === "accepted" || result?.outcome === "rejected" || result?.outcome === "failed" || result?.outcome === "uncertain";
    const outcome = known ? (result?.outcome as MutationResult["outcome"]) : result?.error ? "failed" : "applied";
    return { outcome, message: result?.error?.message ?? "" };
  } catch (e) {
    if (e instanceof ApiError && e.status === 0) return { outcome: "uncertain", message: "The connection broke while sending the request; it may have reached the coordinator." };
    if (e instanceof ApiError && e.status >= 500) return { outcome: "uncertain", message: e.message };
    return { outcome: e instanceof ApiError && e.status === 422 ? "rejected" : "failed", message: e instanceof ApiError ? e.message : "Unexpected error." };
  }
}

// ---- typed wrappers for the mission workspace and the header (PRD-037 WP-0)

export type SteerKind = "replace" | "review" | "verify" | "pause-after-iteration" | "stop-after-task" | "handoff";

export interface SteerRequest {
  kind: SteerKind;
  /** Task number the steering applies to (review, verify, replace). */
  task?: number;
  /** Provider route for a handoff. */
  route?: string;
  prompt?: string;
}

/** Queue typed steering for a mission (`mission.steer`). It never types into the terminal; free text goes through the live session. */
export const steer = (target: string, missionId: string, request: SteerRequest): Promise<MutationResult> =>
  mutateMission(target, "mission.steer", missionId, { ...request });

export interface UsageScope {
  scope: string;
  model: string;
  remaining_percent: number | null;
  used_percent: number | null;
  reset_epoch: number | null;
  guidance: string | null;
}

export interface UsageProvider {
  provider: string;
  available: boolean;
  reason: string | null;
  ready: boolean;
  scopes: UsageScope[];
}

export interface UsageSnapshot {
  available?: boolean;
  reason?: string | null;
  observed_at?: string | number | null;
  source?: string | null;
  providers?: UsageProvider[];
}

/** `usage.snapshot` of one worker: provider capacity as `llm-usage` reports it. */
export async function usageSnapshot(target: string): Promise<UsageSnapshot> {
  const row = await workerResource(target, "usage");
  const snapshot = (row.result?.result ?? {}) as UsageSnapshot;
  (replayUsage = () => usageListener?.(snapshot, target))();
  return snapshot;
}
type UsageListener = (snapshot: UsageSnapshot, target: string) => void;
let usageListener: UsageListener | undefined;
let replayUsage: (() => void) | undefined;
/** Called with every usage read and the worker it came from, whoever made it (the capacity chips poll once a minute); used to notice a lifted rate limit.
 *  One subscriber (the alerts), which is loaded after the first read and so gets the last one at once. */
export function onUsageSnapshot(fn: UsageListener): () => void {
  usageListener = fn;
  replayUsage?.();
  return () => (usageListener = undefined);
}

/** Result of `task.diff` and `task.output`: `available: false` carries a plain-words `message` and a short `reason`. */
export interface TaskEvidence {
  available?: boolean;
  reason?: string;
  message?: string;
  text?: string;
  truncated?: boolean;
  [key: string]: unknown;
}

/** `task.show` through its resource route; the object holds the task fields the worker reports (status, revision, verifier evidence). */
export async function taskShow(target: string, missionId: string, taskNumber: number): Promise<Record<string, unknown>> {
  const q = new URLSearchParams({ worker: target, wait_ms: "10000" });
  const row = await request<CommandRow>("GET", `/api/v1/missions/${encodeURIComponent(missionId)}/tasks/${taskNumber}?${q}`);
  return resourceResult(row);
}

export async function taskDiff(target: string, missionId: string, taskNumber: number): Promise<TaskEvidence> {
  const row = await command(target, "task.diff", missionId, { task_number: taskNumber });
  return (row.result?.result ?? {}) as TaskEvidence;
}

export async function taskOutput(target: string, missionId: string, taskNumber: number): Promise<TaskEvidence> {
  const row = await command(target, "task.output", missionId, { task_number: taskNumber });
  return (row.result?.result ?? {}) as TaskEvidence;
}

export interface NewTask {
  prompt: string;
  title?: string;
  priority?: number;
  depends_on?: number[];
}

/** `task.add` through the resource route, with an idempotency key so a retried request cannot add the task twice. */
export async function addTask(target: string, missionId: string, task: NewTask, waitMs = 10000): Promise<MutationResult> {
  const q = new URLSearchParams({ worker: target });
  try {
    const row = await request<CommandRow>("POST", `/api/v1/missions/${encodeURIComponent(missionId)}/tasks?${q}`, { ...task, wait_ms: waitMs }, false, { "Idempotency-Key": requestId() });
    if (row.state !== "done") return { outcome: "accepted", message: "Queued for the worker." };
    const result = row.result;
    if (result?.error) return { outcome: "rejected", message: result.error.message };
    const o = result?.outcome;
    if (o === "rejected" || o === "failed" || o === "uncertain" || o === "accepted") return { outcome: o, message: "" };
    return { outcome: "applied", message: "" };
  } catch (e) {
    if (e instanceof ApiError && e.status === 0) return { outcome: "uncertain", message: "The connection broke while sending the request; it may have reached the coordinator." };
    if (e instanceof ApiError && e.status >= 500) return { outcome: "uncertain", message: e.message };
    return { outcome: e instanceof ApiError && e.status === 422 ? "rejected" : "failed", message: e instanceof ApiError ? e.message : "Unexpected error." };
  }
}

/**
 * Run a mutation with an optimistic update: `apply` changes the page at once (for example the state pill), `run` sends the
 * request, and `rollback` restores the previous view when the worker rejected or could not carry the change out.
 * `accepted` (queued) and `applied` keep the optimistic view; `uncertain` also keeps it, because the request may have taken effect,
 * and the next refresh reconciles it. The caller shows the toast for a failure from the returned result.
 */
export async function optimisticMutation(apply: () => void, rollback: () => void, run: () => Promise<MutationResult>): Promise<MutationResult> {
  apply();
  let result: MutationResult;
  try {
    result = await run();
  } catch {
    result = { outcome: "failed", message: "Unexpected error." };
  }
  if (result.outcome === "rejected" || result.outcome === "failed") rollback();
  return result;
}
