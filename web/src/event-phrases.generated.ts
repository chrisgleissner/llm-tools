// Generated from llm_tools.bridge_tui._HUMANIZERS by generate_event_phrases.py. Do not edit.
// Kinds whose phrase is the kind spelled out as words (task-added: Task added) are omitted; src/event-humanizer.ts derives them.
export const TUI_EVENT_PHRASES: Readonly<Record<string, string>> = Object.fromEntries(
  `budget-exhausted	Budget exhausted · mission held
capacity-refresh	Capacity refreshed: providers
capacity-refresh-error	Capacity refresh failed
capacity-wake-plan	Shared wake plan updated
capacity-wake-resume-unverified	Capacity wake could not be verified
capacity-wake-resumed	Capacity wake observed
controller-config	Controller configured
controller-heartbeat	controller alive
controller-heartbeat-error	controller heartbeat failed
controller-mode	Controller mode: unknown
controller-ownership	Controller ownership verified
dependency-added	Task now waits for
group-completed	Every mission of the group is created
group-delete-requested	Deletion of the group requested
group-deleted	Group deleted; this mission stays
group-joined	Joined the group
group-merge-failed	Merge into the group branch failed
group-merge-held	Merge into the group branch waits for approval of changed verifier files
group-merge-started	Merge into the group branch started
group-merged	Merged into the group branch
group-place-wait	Waits for a place in its group
group-place-wait-ended	No longer waits for a place in its group
mission-budget-changed	Budget changed
mission-colour	Mission colour back to automatic
mission-commit-policy-changed	Commit policy 
mission-hold-released	Hold released
mission-setup-changed	Setup command changed
mission-status	Mission changed
mission-suspend-when-rate-limited	Capacity-wait suspend off
mission-waiting-for-operator	Waiting for you · no task can run
native-session-restoration	Session unknown
operation-aborted-before-launch	Launch aborted
operation-exited	Provider exited (?)
operation-prepared	Preparing provider
operation-process	Provider process started
operation-progress	Provider progress noted
operation-running	Started provider
operation-uncertain	Provider outcome unknown
provider-handoff	Task handed off after exit ? (failure ?/?)
provider-handoff-exhausted	Task out of handoffs (? failures, limit ?)
provider-handoff-selected	Handing off to ?
provider-orphaned	Provider process ? could not be stopped
provider-result-diagnosed	Provider result recorded
provider-retry-wait	Provider exited with status ? · next try after 0s
provider-selection	Selected
provider-spend	Spend
provider-switched	Switched provider ? → ?
provider-usage-limit	Provider usage limit reached, reset time unknown
provider-usage-unknown	Provider starts now, its usage is unknown (it could not be read)
provider-wait	Waiting for capacity
push-failed	Push failed · mission held
repository-checkpoint	Repository checkpoint saved
review-hold	Holding the next task for your review
rotation-applied	Rotation applied: default
rotation-changed	Rotation changed to default
rotation-rejected	Rotation change rejected
setup-failed	Worktree setup failed
setup-finished	Worktree setup finished
spend-baseline	Spend baseline recorded
station-handoff	Switched provider ? → ?
station-observation	Provider screen observed
station-stopped	Provider station stopped
suspend-decision	Suspend path
suspend-intent	Capacity suspend requested
suspend-outcome	Capacity suspend finished
suspend-provider-started	Provider resumed after verified sleep
suspend-refused	Capacity suspend refused
suspend-work-resumed	Capacity-wait work resumed
task-awaiting-answer	Task asked a question and is waiting for you · see the provider output
task-commit-failed	Task commit failed · mission held
task-committed	Task committed ·  on 
task-notice-deferred	Provider not told about queued task changes yet · its prompt holds unsent text
task-notice-delivered	Provider told about queued task changes
task-priority	Task priority changed
task-proposal-accepted	Proposal accepted: task
task-proposal-rejected	Proposal rejected: task
task-proposed	Agent proposed task
task-pushed	Pushed to  
task-ready	Task updated
task-rejected	Task sent back
task-status	Task updated
task-status-transition	Task  → 
unknown-limit-time	time at a usage limit that usage data cannot confirm updated
verification-failed	Task verification failed`.split("\n").map((line) => line.split("\t") as [string, string]),
);
