// How much attention an event deserves. Kept apart from the phrase table (event-humanizer.ts) because the toast policy in ui.ts needs only this part,
// and the phrases are needed only by the mission page.

// The kinds llm_tools/bridge_events.py marks as plumbing; tests/test_bridge_events.py compares the two lists.
const PLUMBING = new Set([
  "controller-heartbeat", "capacity-refresh", "controller-heartbeat-error", "capacity-refresh-error",
  "capacity-wake-plan", "operation-process", "repository-checkpoint", "prompt-assembled", "controller-mode",
  "controller-config", "operation-progress", "provider-result-diagnosed",
  "task-status-transition", "events-pruned", "operation-prepared", "suspend-decision", "suspend-provider-started",
  "operation-log-pruned", "managed-process-prepared", "controller-ownership",
  "station-observation", "station-stopped", "native-session-restoration", "task-provider-continuation",
  "after-verification-result",
  "command-applied", "command-queued", "provider-selection", "provider-spend", "spend-baseline", "pull-request-updated", "pull-request-checked",
  "verifier-due", "verifier-done", "setup-finished", "unknown-limit-time",
  "group-place-wait", "group-place-wait-ended",
]);

export function isPlumbing(kind: string): boolean {
  return PLUMBING.has(kind) || /^steering-(.*-)?(applied|drained|consumed)$/.test(kind);
}

/**
 * How much attention an event deserves. Milestones are what the operator reads by default (task transitions, verification,
 * approvals, mission lifecycle, handoffs, failures, provider waits). Details (commands, operations, terminal and worker
 * connection) appear under "All activity". Plumbing (heartbeats, capacity refreshes, provider selection, bookkeeping) is
 * counted, hidden by default, never toasted and never counted in totals.
 */
export type EventClass = "milestone" | "detail" | "plumbing";

const MILESTONES = new Set([
  "mission-created", "mission-status", "mission-reopened", "mission-waiting-for-operator",
  "task-added", "task-status", "task-verified", "task-rejected", "task-awaiting-answer", "task-proposed",
  "task-proposal-accepted", "task-proposal-rejected", "task-evidence-recorded",
  "provider-wait", "provider-retry-wait", "provider-usage-unknown", "provider-usage-limit", "provider-switched", "provider-handoff", "provider-handoff-exhausted", "provider-handoff-selected",
  "operation-uncertain", "operation-aborted-before-launch", "controller-exited-unexpectedly", "controller-failed",
  "review-hold", "review-hold-released", "suspend-outcome", "group-merged", "group-merge-failed", "group-merge-held", "pull-request-failed", "pull-request-foreign-head",
]);

export function eventClass(kind: string): EventClass {
  if (isPlumbing(kind)) return "plumbing";
  if (MILESTONES.has(kind) || kind.startsWith("verification-")) return "milestone";
  return "detail";
}

