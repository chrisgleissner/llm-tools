//! SQLite storage (WAL, synchronous=FULL, `user_version` migrations).

use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::{Mutex, MutexGuard};

/// Session lifetime of a device the administrator chose to remember at sign-in.
pub const SESSION_IDLE_SECS: i64 = 8 * 3600;
pub const SESSION_ABSOLUTE_SECS: i64 = 7 * 86_400;
/// Session lifetime without "remember this device": the cookie is a browser-session cookie and the
/// server expires the session sooner as well.
pub const SESSION_IDLE_SECS_SHORT: i64 = 2 * 3600;
pub const SESSION_ABSOLUTE_SECS_SHORT: i64 = 12 * 3600;

/// `(idle, absolute)` seconds for a session.
pub const fn session_policy(remember: bool) -> (i64, i64) {
    if remember {
        (SESSION_IDLE_SECS, SESSION_ABSOLUTE_SECS)
    } else {
        (SESSION_IDLE_SECS_SHORT, SESSION_ABSOLUTE_SECS_SHORT)
    }
}
/// How stale a stored session `last_seen` or API token `last_used` may get before a request
/// rewrites it. Each rewrite is a committed, fsync'd transaction; a browser polling the API
/// would otherwise cause one a minute. The shortest idle timeout is two hours, so five minutes
/// moves an idle expiry by at most 4%.
pub const TOUCH_EVERY_SECS: i64 = 300;
/// While an audit write failure is recorded, `/healthz` tries a write again at most this often.
pub const AUDIT_RECHECK_SECS: i64 = 2;
pub const COMPLETED_COMMAND_KEEP_SECS: i64 = 7 * 86_400;
/// A finished command keeps its result body for this long. Read-only commands (status, list) return
/// several KB each and nobody reads the body after the requesting client has polled it once.
pub const READ_RESULT_KEEP_SECS: i64 = 3600;
/// Result bodies of finished mutating commands are kept for a day, then reduced to the outcome.
pub const MUTATING_RESULT_KEEP_SECS: i64 = 86_400;
/// Results at or below this size stay whole until the row is deleted.
const RESULT_STUB_ABOVE_BYTES: i64 = 1024;
/// At most this many finished commands are kept, newest first, whatever their age.
pub const MAX_DONE_COMMANDS: i64 = 5_000;
/// Rows deleted or rewritten per statement in the maintenance pass. The connection mutex is
/// released between statements so a large backlog never holds off the request handlers.
const MAINTENANCE_BATCH: i64 = 50;
/// Pause between maintenance statements; request handlers take the connection mutex in this gap.
const MAINTENANCE_PAUSE: std::time::Duration = std::time::Duration::from_millis(5);
/// Free pages returned per statement (512 KiB at the 4 KiB page size).
const VACUUM_CHUNK_PAGES: i64 = 128;
/// Free pages returned to the file per maintenance pass when the database uses incremental
/// auto-vacuum (about 8 MiB at the 4 KiB page size).
pub const INCREMENTAL_VACUUM_PAGES: i64 = 2_048;
/// The write-ahead log file is cut back to this size after a checkpoint has emptied it.
const WAL_SIZE_LIMIT: i64 = 16 * 1024 * 1024;
pub const MAX_OPEN_COMMANDS_PER_WORKER: i64 = 256;
/// The journal is global durable state; count limits alone let large requests pin unbounded RAM
/// during reconnect replay and consume the worker's finite disk. Keep both individual and total
/// outstanding payloads bounded before inserting them.
pub const MAX_COMMAND_REQUEST_BYTES: usize = 64 * 1024;
pub const MAX_OPEN_COMMAND_BYTES_PER_WORKER: i64 = 512 * 1024;
pub const MAX_OPEN_COMMAND_BYTES_TOTAL: i64 = 8 * 1024 * 1024;
const AUDIT_KEEP: i64 = 100_000;

const SCHEMA: &str = "
CREATE TABLE workers(
  name TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, worker_id TEXT,
  generation INTEGER NOT NULL DEFAULT 0, event_cursor INTEGER NOT NULL DEFAULT 0, mission_cursor INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL, last_seen INTEGER, hello_at INTEGER, last_event_at INTEGER,
  software_version TEXT, protocol_versions TEXT, platform TEXT, capabilities TEXT,
  host_name TEXT, remote_address TEXT, worker_policy TEXT);
CREATE TABLE missions(
  worker TEXT NOT NULL REFERENCES workers(name) ON DELETE CASCADE, mission_id TEXT NOT NULL, info TEXT NOT NULL,
  PRIMARY KEY(worker, mission_id)) WITHOUT ROWID;
CREATE TABLE events(
  worker TEXT NOT NULL REFERENCES workers(name) ON DELETE CASCADE, id INTEGER NOT NULL, body TEXT NOT NULL,
  PRIMARY KEY(worker, id)) WITHOUT ROWID;
CREATE TABLE commands(
  request_id TEXT PRIMARY KEY, worker TEXT NOT NULL REFERENCES workers(name) ON DELETE CASCADE,
  operation TEXT NOT NULL, mutating INTEGER NOT NULL, request TEXT NOT NULL, state TEXT NOT NULL,
  result TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);
CREATE INDEX commands_open ON commands(worker, state);
CREATE TABLE admin(
  id INTEGER PRIMARY KEY CHECK(id = 1), username TEXT NOT NULL, password_hash TEXT NOT NULL, created_at INTEGER NOT NULL);
CREATE TABLE sessions(
  token_hash TEXT PRIMARY KEY, csrf TEXT NOT NULL, created_at INTEGER NOT NULL, last_seen INTEGER NOT NULL,
  expires_at INTEGER NOT NULL);
CREATE TABLE api_tokens(
  name TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, created_at INTEGER NOT NULL, last_used INTEGER,
  scopes TEXT NOT NULL DEFAULT '[\"admin\"]');
CREATE TABLE audit(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
  detail TEXT NOT NULL, remote TEXT NOT NULL);
";

/// Run `f` (a database call: SQLite work or a wait for the connection) so that it never occupies an
/// async worker thread. On a multi-thread runtime the worker hands its queue to another thread for the
/// duration (`block_in_place`), so accepting connections, TLS handshakes and requests that need no
/// database continue while a commit is slow. Outside a runtime, and on a current-thread runtime, the
/// call just runs.
pub(crate) fn blocking<T>(f: impl FnOnce() -> T) -> T {
    match tokio::runtime::Handle::try_current() {
        Ok(h) if h.runtime_flavor() == tokio::runtime::RuntimeFlavor::MultiThread => tokio::task::block_in_place(f),
        _ => f(),
    }
}

/// A database call that takes at least this long (including the wait for the connection) is reported
/// on stderr with its name, so a request stall can be traced to the call that held the connection.
const SLOW_CALL: std::time::Duration = std::time::Duration::from_millis(500);

/// Report a maintenance step that held the connection for [`SLOW_CALL`] or longer.
fn report_slow_step(step: &str, started: std::time::Instant) {
    let took = started.elapsed();
    if took >= SLOW_CALL {
        eprintln!("slow database maintenance step {step}: {} ms", took.as_millis());
    }
}

/// [`blocking`] plus the slow-call report. `maintenance` is a long pass by design and is not reported.
pub(crate) fn blocking_named<T>(name: &str, f: impl FnOnce() -> T) -> T {
    let started = std::time::Instant::now();
    let out = blocking(f);
    let took = started.elapsed();
    if took >= SLOW_CALL && name != "maintenance" {
        eprintln!("slow database call {name}: {} ms", took.as_millis());
    }
    out
}

/// Wraps the body of every `pub fn` of an `impl` block in [`blocking_named`]; other functions are copied
/// unchanged (they are only called from wrapped ones).
macro_rules! offload_impl {
    () => {};
    ($(#[$m:meta])* pub fn $name:ident ($($args:tt)*) -> $ret:ty $body:block $($rest:tt)*) => {
        $(#[$m])* pub fn $name($($args)*) -> $ret { $crate::db::blocking_named(stringify!($name), || -> $ret { $body }) }
        $crate::db::offload_impl! { $($rest)* }
    };
    ($(#[$m:meta])* pub fn $name:ident ($($args:tt)*) $body:block $($rest:tt)*) => {
        $(#[$m])* pub fn $name($($args)*) { $crate::db::blocking_named(stringify!($name), || { $body }) }
        $crate::db::offload_impl! { $($rest)* }
    };
    ($(#[$m:meta])* $vis:vis fn $name:ident ($($args:tt)*) $(-> $ret:ty)? $body:block $($rest:tt)*) => {
        $(#[$m])* $vis fn $name($($args)*) $(-> $ret)? $body
        $crate::db::offload_impl! { $($rest)* }
    };
}
pub(crate) use offload_impl;

/// How long the writer connection waits inside SQLite for a lock that another connection or process
/// holds (a backup, for example) before it returns `SQLITE_BUSY`. It is applied while a caller holds
/// the writer connection, so every caller queued behind it waits that long as well. It must stay below
/// [`lock_wait`] (the 3 s a caller waits for the connection, the budget of a worker message): a queued
/// caller then sees at most one such wait plus the commit of its predecessor before its own turn.
const WRITER_BUSY_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(2);
/// Longest a caller waits for the connection before getting a busy error. See [`WRITER_BUSY_TIMEOUT`].
static LOCK_WAIT_MS: AtomicU64 = AtomicU64::new(3_000);
/// Callers allowed to wait for the connection at once when the server has not set its own limit. Every
/// connection has at most one request or worker message in flight, and the default `max_connections`
/// is 256, so a burst can legitimately put 256 callers in the queue; the margin covers the retention
/// pass and the background tasks. Each waiter occupies a thread that the runtime handed over (the
/// blocking pool allows 512), so the number stays bounded.
pub const DEFAULT_MAX_LOCK_WAITERS: usize = 288;
/// Upper limit for [`Db::set_max_lock_waiters`], below the 512 threads of tokio's blocking pool.
pub const LOCK_WAITERS_CEILING: usize = 480;

pub fn lock_wait() -> std::time::Duration {
    std::time::Duration::from_millis(LOCK_WAIT_MS.load(Ordering::Relaxed))
}

/// Change the connection wait (process wide). Tests use it to keep a stall short.
pub fn set_lock_wait(d: std::time::Duration) {
    LOCK_WAIT_MS.store(d.as_millis() as u64, Ordering::Relaxed);
}

/// The error a caller gets when the database does not answer in time: `SQLITE_BUSY`, which the HTTP layer
/// reports as 503 `database-busy`.
pub(crate) fn busy(message: &str) -> rusqlite::Error {
    rusqlite::Error::SqliteFailure(rusqlite::ffi::Error::new(rusqlite::ffi::SQLITE_BUSY), Some(message.to_string()))
}

/// True when an insert failed because a row with the same key already exists.
/// What kind of storage error this is, for the log. SQLite's message text can name paths,
/// columns or values, so only the result code is written.
pub(crate) fn error_class(e: &rusqlite::Error) -> String {
    match e.sqlite_error_code() {
        Some(code) => format!("{code:?}"),
        None => "not a SQLite result".to_string(),
    }
}

pub(crate) fn is_duplicate_key(e: &rusqlite::Error) -> bool {
    matches!(
        e,
        rusqlite::Error::SqliteFailure(f, _) if matches!(
            f.extended_code.get(),
            rusqlite::ffi::SQLITE_CONSTRAINT_PRIMARYKEY | rusqlite::ffi::SQLITE_CONSTRAINT_UNIQUE
        )
    )
}

/// True for the busy and locked errors of SQLite and of [`busy`].
pub fn is_busy(e: &rusqlite::Error) -> bool {
    matches!(
        e,
        rusqlite::Error::SqliteFailure(f, _) if matches!(f.code, rusqlite::ErrorCode::DatabaseBusy | rusqlite::ErrorCode::DatabaseLocked)
    )
}

/// The connection while a caller holds it. It records how long it was held, so the longest hold and the
/// most callers ever waiting at once can be read back ([`Db::lock_stats`]). Dropping it hands the
/// connection to the caller that has waited longest.
pub struct ConnGuard<'a> {
    inner: Option<MutexGuard<'a, Connection>>,
    gate: &'a Gate,
    stats: &'a LockStats,
    since: std::time::Instant,
}

impl std::ops::Deref for ConnGuard<'_> {
    type Target = Connection;
    fn deref(&self) -> &Connection {
        self.inner.as_deref().expect("guard holds the connection until it is dropped")
    }
}

impl std::ops::DerefMut for ConnGuard<'_> {
    fn deref_mut(&mut self) -> &mut Connection {
        self.inner.as_deref_mut().expect("guard holds the connection until it is dropped")
    }
}

impl Drop for ConnGuard<'_> {
    fn drop(&mut self) {
        self.stats.max_hold_us.fetch_max(self.since.elapsed().as_micros() as u64, Ordering::Relaxed);
        drop(self.inner.take()); // release the connection first, then wake the next caller
        self.gate.release();
    }
}

/// First-come first-served admission to the connection. A caller that cannot get it at once joins a
/// queue and sleeps on its own condition variable; the caller that releases the connection wakes only
/// the head of the queue. (A polling `try_lock` loop is not fair: callers that arrive later take the
/// connection ahead of a sleeping poller, and on Windows a short sleep lasts about 15 ms, so a burst
/// of requests queued up faster than it drained.)
#[derive(Default)]
struct Gate {
    state: Mutex<GateState>,
    /// Signalled whenever a writer finishes, for [`Gate::barrier`].
    idle: std::sync::Condvar,
}

#[derive(Default)]
struct GateState {
    held: bool,
    /// Writers that have asked for the connection, and writers that have released it or given up.
    /// A read that has to see the effect of writes already under way waits until `finished` reaches the
    /// value `arrived` had when the read began ([`Gate::barrier`]).
    arrived: u64,
    finished: u64,
    next_ticket: u64,
    queue: std::collections::VecDeque<(u64, std::sync::Arc<std::sync::Condvar>)>,
}

impl Gate {
    fn state(&self) -> MutexGuard<'_, GateState> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }

    fn waiting(&self) -> usize {
        self.state().queue.len()
    }

    fn release(&self) {
        let mut st = self.state();
        st.held = false;
        st.finished += 1;
        if let Some((_, cv)) = st.queue.front() {
            cv.notify_one();
        }
        drop(st);
        self.idle.notify_all();
    }

    /// Wait until every writer that had asked for the connection when this was called has finished
    /// (committed, failed or given up), for at most `wait`.
    fn barrier(&self, wait: std::time::Duration) -> R<()> {
        let mut st = self.state();
        let target = st.arrived;
        let deadline = std::time::Instant::now() + wait;
        while st.finished < target {
            let now = std::time::Instant::now();
            if now >= deadline {
                return Err(busy("a write that this read follows is still in progress"));
            }
            st = self.idle.wait_timeout(st, deadline - now).unwrap_or_else(|e| e.into_inner()).0;
        }
        Ok(())
    }

    /// Wait for the connection for at most `wait`; refuse at once when `max_waiters` callers are queued.
    fn enter(&self, wait: std::time::Duration, max_waiters: usize, stats: &LockStats) -> R<()> {
        let mut st = self.state();
        if !st.held && st.queue.is_empty() {
            st.held = true;
            st.arrived += 1;
            return Ok(());
        }
        if st.queue.len() >= max_waiters {
            return Err(busy("too many requests are waiting for the database"));
        }
        st.arrived += 1;
        let ticket = st.next_ticket;
        st.next_ticket += 1;
        let cv = std::sync::Arc::new(std::sync::Condvar::new());
        st.queue.push_back((ticket, cv.clone()));
        stats.peak_waiters.fetch_max(st.queue.len(), Ordering::Relaxed);
        let deadline = std::time::Instant::now() + wait;
        loop {
            if !st.held && st.queue.front().is_some_and(|(t, _)| *t == ticket) {
                st.queue.pop_front();
                st.held = true;
                return Ok(());
            }
            let now = std::time::Instant::now();
            if now >= deadline {
                st.queue.retain(|(t, _)| *t != ticket);
                st.finished += 1;
                self.idle.notify_all();
                if !st.held {
                    if let Some((_, next)) = st.queue.front() {
                        next.notify_one(); // this caller was the head and the connection is free
                    }
                }
                return Err(busy("the database is busy (a write is taking too long)"));
            }
            st = cv.wait_timeout(st, deadline - now).unwrap_or_else(|e| e.into_inner()).0;
        }
    }
}

/// Read-only connections to the same WAL database. A read never waits for the writer connection or
/// for a commit in progress: it runs from the snapshot that was committed when its statement began.
/// The pool is filled on demand up to [`READERS`] connections and a caller waits for one only while all
/// of them are in use by other reads (each of which takes microseconds).
const READERS: usize = 4;

#[derive(Default)]
struct ReaderPool {
    state: Mutex<ReaderState>,
    returned: std::sync::Condvar,
}

#[derive(Default)]
struct ReaderState {
    idle: Vec<Connection>,
    opened: usize,
}

/// A pooled read-only connection; it goes back to the pool when dropped.
pub struct ReadGuard<'a> {
    conn: Option<Connection>,
    pool: &'a ReaderPool,
}

impl std::ops::Deref for ReadGuard<'_> {
    type Target = Connection;
    fn deref(&self) -> &Connection {
        self.conn.as_ref().expect("guard holds a connection until it is dropped")
    }
}

impl Drop for ReadGuard<'_> {
    fn drop(&mut self) {
        if let Some(conn) = self.conn.take() {
            self.pool.state.lock().unwrap_or_else(|e| e.into_inner()).idle.push(conn);
            self.pool.returned.notify_one();
        }
    }
}

fn open_reader(path: &Path) -> R<Connection> {
    let conn = Connection::open(path)?;
    conn.busy_timeout(std::time::Duration::from_secs(3))?;
    // A reader must never write, whatever a statement says.
    conn.pragma_update(None, "query_only", true)?;
    conn.pragma_update(None, "temp_store", "MEMORY")?;
    Ok(conn)
}

#[derive(Default)]
struct LockStats {
    max_hold_us: AtomicU64,
    peak_waiters: AtomicUsize,
    acquisitions: AtomicU64,
}

/// Longest time one caller held the connection, and the most callers that waited for it at once.
#[derive(Debug, Clone, Copy)]
pub struct LockSnapshot {
    pub max_hold: std::time::Duration,
    pub peak_waiters: usize,
    /// Number of times the connection was handed to a caller.
    pub acquisitions: u64,
}

pub struct Db {
    conn: Mutex<Connection>,
    gate: Gate,
    readers: ReaderPool,
    max_waiters: AtomicUsize,
    stats: LockStats,
    path: PathBuf,
    /// Stored event rows per worker, kept so that retention does not have to count them on every batch.
    /// It is an upper-bound estimate: a revoke from another process or a replaced row leaves it high,
    /// which only makes the next retention pass run early and correct the figure.
    event_counts: Mutex<HashMap<String, u64>>,
    /// Last value handed out by [`Db::touch_n`]: a strictly increasing, coordinator-side ordering of mission rows.
    last_touch: std::sync::atomic::AtomicI64,
    /// FIND-004: the last audit write failed and none has succeeded since. Reported by `/healthz`.
    audit_failed: std::sync::atomic::AtomicBool,
    audit_failures: AtomicU64,
    audit_last_attempt: std::sync::atomic::AtomicI64,
    audit_last_error: Mutex<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WebauthnChallengeRow {
    pub principal_id: String,
    pub binding: String,
    pub kind: String,
    pub state: String,
    pub expires_at: i64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PasskeyCredentialRow {
    pub credential_id: String,
    pub principal_id: String,
    pub credential: String,
    pub user_name: String,
    pub created_at: i64,
    pub last_used: Option<i64>,
    pub aaguid: Option<String>,
    pub transports: String,
    pub backup_eligible: bool,
    pub backed_up: bool,
    pub sign_count: u32,
}

#[derive(Debug, Clone)]
pub struct WorkerRow {
    pub name: String,
    pub worker_id: Option<String>,
    pub generation: u64,
    pub event_cursor: u64,
    pub mission_cursor: u64,
    pub last_seen: Option<i64>,
    pub hello_at: Option<i64>,
    pub last_event_at: Option<i64>,
    pub software_version: Option<String>,
    pub protocol_versions: Option<Value>,
    pub platform: Option<Value>,
    pub capabilities: Option<Value>,
    pub host_name: Option<String>,
    pub remote_address: Option<String>,
    pub worker_policy: Option<Value>,
    pub client_cert_fingerprint: Option<String>,
}

impl WorkerRow {
    /// `Some(mutating)` when the last hello advertised `operation`.
    pub fn capability(&self, operation: &str) -> Option<bool> {
        self.capabilities
            .as_ref()?
            .as_array()?
            .iter()
            .find_map(|c| (c.get("operation").and_then(Value::as_str) == Some(operation)).then(|| c.get("mutating").and_then(Value::as_bool).unwrap_or(true)))
    }
}

#[derive(Debug, Clone)]
pub struct CommandRow {
    pub request_id: String,
    pub worker: String,
    pub operation: String,
    pub mutating: bool,
    pub request: Value,
    pub state: String,
    pub result: Option<Value>,
    pub created_at: i64,
    pub updated_at: i64,
    /// The principal that submitted the command. NULL for rows from before schema 19: only the admin scope reads
    /// those, and only as the projection (`command_view`).
    pub creator: Option<String>,
}

impl CommandRow {
    pub fn to_json(&self) -> Value {
        json!({"request_id": self.request_id, "target": self.worker, "operation": self.operation, "mutating": self.mutating,
               "request": self.request, "state": self.state, "result": self.result,
               "created_at": self.created_at, "updated_at": self.updated_at})
    }
}

impl CommandRow {
    /// The change notice published on the browser stream: identity and state without the request
    /// parameters or the result body (a status result alone is several KB, a task list far more).
    /// A client that needs them reads `GET /api/v1/commands/{request_id}`.
    pub fn to_notice(&self) -> Value {
        let outcome = self.result.as_ref().and_then(|r| r.get("outcome")).cloned().unwrap_or(Value::Null);
        json!({"request_id": self.request_id, "target": self.worker, "operation": self.operation, "mutating": self.mutating,
               "state": self.state, "outcome": outcome, "created_at": self.created_at, "updated_at": self.updated_at,
               "creator": self.creator})
    }
}

pub enum InsertOutcome {
    New(CommandRow),
    Existing(CommandRow),
    Conflict,
    QueueFull,
    RequestTooLarge,
}

pub enum EventsOutcome {
    Accepted { cursor: u64, stored: usize, mission_notice: Option<u64> },
    Nack { expected: u64 },
}

pub struct EventBatch<'a> {
    pub worker: &'a str,
    pub after: u64,
    pub through: u64,
    pub events: &'a [Value],
    pub mission_cursor: Option<u64>,
    pub missions: Option<&'a [Value]>,
    /// The `missions` are old summaries replayed after a hello: they rank older than every stored row of the worker.
    pub replay: bool,
    pub max: u64,
}

/// Number of refused ids of `worker` kept in the set.
fn refused_set_count(tx: &rusqlite::Transaction<'_>, worker: &str) -> R<u64> {
    Ok(
        tx.query_row("SELECT COUNT(*) FROM worker_refused_missions WHERE worker=?", params![worker], |r| {
            r.get::<_, i64>(0)
        })? as u64,
    )
}

/// Refusals beyond `MAX_REFUSED_TRACKED` that the set could not hold. Each one is counted when it happens, so a resend of
/// such an id counts again: the total is an upper bound of the distinct ids and never below the true number.
fn refused_overflow(tx: &rusqlite::Transaction<'_>, worker: &str) -> R<u64> {
    Ok(tx.query_row(
        "SELECT COALESCE(SUM(extra), 0) FROM worker_refused_overflow WHERE worker=?",
        params![worker],
        |r| r.get::<_, i64>(0),
    )? as u64)
}

/// Number of mission ids of `worker` that the cap refused and that are still absent (the set plus the overflow).
fn refused_count(tx: &rusqlite::Transaction<'_>, worker: &str) -> R<u64> {
    Ok(refused_set_count(tx, worker)? + refused_overflow(tx, worker)?)
}

/// Keep at most `cap` mission summaries of `worker`. The finished summaries that the coordinator touched longest
/// ago (`touched_at`, not the worker's `updated_at`) go first. When every remaining summary is active, the rows that
/// `inserted` names (least important last) are refused until the count fits. A refused id is remembered once, however
/// often the worker sends it again, and forgotten when it is stored later or its mission is deleted. `before` is the
/// refused count before this change. Returns the new count when it differs (to tell the worker).
fn enforce_mission_cap(tx: &rusqlite::Transaction<'_>, worker: &str, inserted: &[String], cap: u64, before: u64) -> R<Option<u64>> {
    let count = |tx: &rusqlite::Transaction<'_>| -> R<u64> {
        Ok(tx.query_row("SELECT COUNT(*) FROM missions WHERE worker=?", params![worker], |r| r.get::<_, i64>(0))? as u64)
    };
    let total = count(tx)?;
    if total > cap {
        tx.execute(
            &format!("DELETE FROM missions WHERE worker=?1 AND mission_id IN ({EVICT_SELECT})"),
            params![worker, (total - cap) as i64],
        )?;
        let mut remaining = count(tx)?;
        for id in inserted.iter().rev() {
            if remaining <= cap {
                break;
            }
            remaining -= tx.execute("DELETE FROM missions WHERE worker=? AND mission_id=?", params![worker, id])? as u64;
            if refused_set_count(tx, worker)? < MAX_REFUSED_TRACKED as u64 {
                tx.execute(
                    "INSERT OR IGNORE INTO worker_refused_missions(worker, mission_id, refused_at) VALUES(?,?,?)",
                    params![worker, id, crate::now()],
                )?;
            } else {
                tx.execute(
                    "INSERT INTO worker_refused_overflow(worker, extra, refused_at) VALUES(?1, 1, ?2) \
                     ON CONFLICT(worker) DO UPDATE SET extra=extra+1, refused_at=excluded.refused_at",
                    params![worker, crate::now()],
                )?;
            }
        }
    }
    tx.execute(
        "DELETE FROM worker_refused_missions WHERE worker=?1 AND (mission_id IN (SELECT mission_id FROM missions WHERE worker=?1) \
         OR mission_id IN (SELECT mission_id FROM mission_tombstones WHERE worker=?1))",
        params![worker],
    )?;
    if count(tx)? < cap {
        // Room again: nothing is refused now, so the overflow count no longer describes anything.
        tx.execute("DELETE FROM worker_refused_overflow WHERE worker=?", params![worker])?;
    }
    let after = refused_count(tx, worker)?;
    Ok((after != before).then_some(after))
}

#[derive(Debug, PartialEq, Eq)]
pub enum EnrolOutcome {
    Added,
    Exists,
    Full,
}

pub enum HelloOutcome {
    /// `mission_notice` is the worker's refused-summary count when it changed (to tell the worker), else `None`.
    Ok {
        generation: u64,
        cursor: u64,
        mission_notice: Option<u64>,
    },
    WorkerIdMismatch,
    Unknown,
}

/// Most mission summaries kept per worker (capacity plan F6). Above it the oldest finished summaries are dropped
/// first; a worker whose missions are all active has its new excess rows refused, with a diagnostics warning.
pub const MAX_MISSIONS_PER_WORKER: u64 = 10_000;
/// Most enrolled workers (capacity plan F5).
pub const MAX_ENROLLED_WORKERS: u64 = 256;

pub struct Session {
    pub principal_id: String,
    pub csrf: String,
    /// Until when the session may perform sensitive actions, and how it was last verified.
    pub fresh_auth_until: i64,
    pub fresh_auth_method: String,
    pub token_hash: String,
    pub remember: bool,
    pub expires_at: i64,
    pub idle_secs: i64,
}

#[derive(Debug, Clone)]
pub struct ApiToken {
    pub name: String,
    pub principal_id: String,
    pub scopes: Vec<String>,
    pub allowed_cidrs: Vec<String>,
    pub allowed_workers: Vec<String>,
}

#[derive(Debug, Clone)]
pub struct ApiTokenInfo {
    pub name: String,
    pub principal_id: String,
    pub token_id: Option<String>,
    pub scopes: Vec<String>,
    pub created_at: i64,
    pub last_used: Option<i64>,
    pub last_address: Option<String>,
    pub expires_at: Option<i64>,
    pub allowed_cidrs: Vec<String>,
    pub allowed_workers: Vec<String>,
    pub sender_constraint_kind: Option<String>,
    pub sender_constraint_id: Option<String>,
}

pub struct ApiTokenCreate<'a> {
    pub name: &'a str,
    pub token_id: &'a str,
    pub secret_hash: &'a str,
    pub principal_id: &'a str,
    pub expires_at: Option<i64>,
    pub scopes: &'a [String],
    pub allowed_cidrs: &'a [String],
    pub allowed_workers: &'a [String],
}

fn json_col(s: Option<String>) -> Option<Value> {
    s.and_then(|s| serde_json::from_str(&s).ok())
}

const WCOLS: &str =
    "name, worker_id, generation, event_cursor, mission_cursor, last_seen, hello_at, last_event_at, software_version, protocol_versions, platform, capabilities, host_name, remote_address, worker_policy, client_cert_fingerprint";

fn worker_row(r: &rusqlite::Row) -> rusqlite::Result<WorkerRow> {
    Ok(WorkerRow {
        name: r.get(0)?,
        worker_id: r.get(1)?,
        generation: r.get::<_, i64>(2)? as u64,
        event_cursor: r.get::<_, i64>(3)? as u64,
        mission_cursor: r.get::<_, i64>(4)? as u64,
        last_seen: r.get(5)?,
        hello_at: r.get(6)?,
        last_event_at: r.get(7)?,
        software_version: r.get(8)?,
        protocol_versions: json_col(r.get(9)?),
        platform: json_col(r.get(10)?),
        capabilities: json_col(r.get(11)?),
        host_name: r.get(12)?,
        remote_address: r.get(13)?,
        worker_policy: json_col(r.get(14)?),
        client_cert_fingerprint: r.get(15)?,
    })
}

const CCOLS: &str = "request_id, worker, operation, mutating, request, state, result, created_at, updated_at, creator";

fn command_row(r: &rusqlite::Row) -> rusqlite::Result<CommandRow> {
    Ok(CommandRow {
        request_id: r.get(0)?,
        worker: r.get(1)?,
        operation: r.get(2)?,
        mutating: r.get::<_, i64>(3)? != 0,
        request: json_col(r.get(4)?).unwrap_or(Value::Null),
        state: r.get(5)?,
        result: json_col(r.get(6)?),
        created_at: r.get(7)?,
        updated_at: r.get(8)?,
        creator: r.get(9)?,
    })
}

/// Highest `PRAGMA user_version` this binary understands. Migrations are forward-only.
pub const SCHEMA_VERSION: i64 = 20;

/// Version 2: API token expiry, per-name generation high-water mark (survives worker revoke),
/// salted hashes of addresses with a recent successful login, and a small key/value table.
const MIGRATE_V2: &str = "
ALTER TABLE api_tokens ADD COLUMN expires_at INTEGER;
CREATE TABLE worker_generations(name TEXT PRIMARY KEY, high INTEGER NOT NULL);
INSERT INTO worker_generations(name, high) SELECT name, generation FROM workers;
CREATE TABLE known_addrs(hash TEXT PRIMARY KEY, last_success INTEGER NOT NULL);
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
";

/// Version 3: sessions record whether the device was remembered at sign-in (it selects the
/// idle and absolute lifetime). Sessions that exist at migration keep the original, longer policy.
/// The statement list is built in code because a database may not have a `sessions` table yet.
const MIGRATE_V3_COLUMN: &str = "ALTER TABLE sessions ADD COLUMN remember INTEGER NOT NULL DEFAULT 1;";
const MIGRATE_V4_COLUMN: &str = "ALTER TABLE workers ADD COLUMN mission_cursor INTEGER NOT NULL DEFAULT 0;";
const MIGRATE_V5_COLUMN: &str = "ALTER TABLE api_tokens ADD COLUMN scopes TEXT NOT NULL DEFAULT '[\"admin\"]';";
const MIGRATE_V7_COLUMN: &str = "ALTER TABLE workers ADD COLUMN worker_policy TEXT;";
/// Version 8: short-lived, session-bound WebAuthn ceremony state and passkey credentials.
const MIGRATE_V8: &str = "
CREATE TABLE webauthn_challenges(
  id TEXT PRIMARY KEY, principal_id TEXT NOT NULL, binding TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('registration','authentication')),
  state TEXT NOT NULL, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
  CHECK(expires_at > created_at AND expires_at <= created_at + 300));
CREATE INDEX webauthn_challenges_expiry ON webauthn_challenges(expires_at);
CREATE TABLE passkeys(
  credential_id TEXT PRIMARY KEY, principal_id TEXT NOT NULL, credential TEXT NOT NULL,
  user_name TEXT NOT NULL, created_at INTEGER NOT NULL, last_used INTEGER,
  aaguid TEXT, transports TEXT NOT NULL DEFAULT '[]', backup_eligible INTEGER NOT NULL DEFAULT 0,
  backed_up INTEGER NOT NULL DEFAULT 0, sign_count INTEGER NOT NULL DEFAULT 0);
CREATE INDEX passkeys_principal ON passkeys(principal_id);
";
/// Version 9: canonical WebAuthn origin, fixed by the first completed registration.
const MIGRATE_V9: &str = "
CREATE TABLE auth_policy(
  principal_id TEXT PRIMARY KEY, passkey_origin TEXT);
";
/// Version 10: public token identifiers let authentication select a row before comparing
/// the secret hash in constant time; migrated legacy tokens keep a NULL identifier.
const MIGRATE_V10: &str = "
ALTER TABLE api_tokens ADD COLUMN token_id TEXT;
CREATE UNIQUE INDEX api_tokens_token_id ON api_tokens(token_id) WHERE token_id IS NOT NULL;
";
/// Version 11: expose the address of a token's most recent use to administrators.
const MIGRATE_V11: &str = "ALTER TABLE api_tokens ADD COLUMN last_address TEXT;";
/// Version 12: durable, dismissible security notifications. Payloads contain no credentials.
const MIGRATE_V12: &str = "
CREATE TABLE security_notifications(
  id TEXT PRIMARY KEY, principal_id TEXT NOT NULL, category TEXT NOT NULL,
  created_at INTEGER NOT NULL, dismissed_at INTEGER);
CREATE INDEX security_notifications_principal ON security_notifications(principal_id, dismissed_at, created_at DESC);
";
/// Version 13: optionally restrict API tokens to explicitly configured client networks.
const MIGRATE_V13: &str = "ALTER TABLE api_tokens ADD COLUMN allowed_cidrs TEXT NOT NULL DEFAULT '[]';";
/// Version 14: bind optional worker client certificates and allow a bounded overlap during token rotation.
const MIGRATE_V14: &str = "
ALTER TABLE workers ADD COLUMN client_cert_fingerprint TEXT;
ALTER TABLE workers ADD COLUMN pending_token_hash TEXT;
ALTER TABLE workers ADD COLUMN pending_token_expires_at INTEGER;
CREATE UNIQUE INDEX workers_pending_token_hash ON workers(pending_token_hash) WHERE pending_token_hash IS NOT NULL;
";
/// Version 15: optionally bind API tokens to a bounded set of coordinator workers.
const MIGRATE_V15: &str = "ALTER TABLE api_tokens ADD COLUMN allowed_workers TEXT NOT NULL DEFAULT '[]';";
/// Version 16: salted device fingerprints for new-device sign-in notices; never stores user agents.
const MIGRATE_V16: &str = "CREATE TABLE known_login_devices(principal_id TEXT NOT NULL, fingerprint_hash TEXT NOT NULL, last_success INTEGER NOT NULL, PRIMARY KEY(principal_id, fingerprint_hash)); CREATE INDEX known_login_devices_recent ON known_login_devices(principal_id, last_success DESC);";
/// Version 17: durable principal ownership for security records and reserved sender-binding
/// columns for future DPoP/mTLS constrained API tokens.
const MIGRATE_V17_BASE: &str = "CREATE TABLE principals(id TEXT PRIMARY KEY, username TEXT UNIQUE, role TEXT NOT NULL, created_at INTEGER NOT NULL); INSERT OR IGNORE INTO principals(id,username,role,created_at) VALUES('system',NULL,'system',0); INSERT OR IGNORE INTO principals(id,username,role,created_at) VALUES('admin',NULL,'admin',0);";
/// Version 19: the creator and the client-supplied idempotency key of each command. A key is unique per creator,
/// so another principal can neither collide with it nor learn that it exists.
const MIGRATE_V19_INDEX: &str =
    "CREATE UNIQUE INDEX IF NOT EXISTS commands_creator_key ON commands(creator, idempotency_key) WHERE idempotency_key IS NOT NULL;";

/// Version 18: `missions.touched_at` is the coordinator's own ordering of mission rows (set when a row is inserted
/// or its summary changes; replayed old rows get values below the worker's minimum), used to drop the oldest
/// finished summaries over the per-worker cap. Existing rows are numbered in `updated_at` order. The index serves
/// that eviction. `worker_refused_missions` holds the ids the cap refused, so the warning survives a restart and
/// counts each id once.
const MIGRATE_V18: &str = "CREATE TABLE IF NOT EXISTS worker_refused_missions(worker TEXT NOT NULL, mission_id TEXT NOT NULL, refused_at INTEGER NOT NULL, PRIMARY KEY(worker, mission_id)) WITHOUT ROWID; CREATE TABLE IF NOT EXISTS worker_refused_overflow(worker TEXT PRIMARY KEY, extra INTEGER NOT NULL, refused_at INTEGER NOT NULL) WITHOUT ROWID;";
/// Most refused ids remembered per worker.
/// Version 20 (with the audit hash chain): manageable, re-verifiable browser sessions, the
/// authenticator app, and passkey records keyed by principal id instead of user name (a ceremony
/// under way is dropped). Each part is applied when its table exists and the change is not there.
fn migrate_sign_in(tx: &rusqlite::Transaction<'_>) -> R<()> {
    let tables = |name: &str| -> R<bool> {
        tx.query_row("SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name=?1)", [name], |r| {
            r.get(0)
        })
    };
    if tables("sessions")? && !has_column(tx, "sessions", "session_id")? {
        tx.execute_batch(
            "ALTER TABLE sessions ADD COLUMN session_id TEXT;
             ALTER TABLE sessions ADD COLUMN fresh_auth_until INTEGER NOT NULL DEFAULT 0;
             ALTER TABLE sessions ADD COLUMN fresh_auth_method TEXT NOT NULL DEFAULT '';
             UPDATE sessions SET session_id=lower(hex(randomblob(16)));
             CREATE UNIQUE INDEX sessions_public_id ON sessions(session_id);",
        )?;
    }
    tx.execute_batch(
        "CREATE TABLE IF NOT EXISTS totp_auth(principal_id TEXT PRIMARY KEY, secret TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)), last_step INTEGER NOT NULL DEFAULT -1);
         CREATE TABLE IF NOT EXISTS recovery_codes(principal_id TEXT NOT NULL, code_hash TEXT NOT NULL, PRIMARY KEY(principal_id, code_hash));",
    )?;
    if tables("admin")? && tables("principals")? {
        const ID: &str = "(SELECT id FROM principals WHERE role='admin' ORDER BY created_at,id LIMIT 1)";
        const NAME: &str = "(SELECT username FROM admin WHERE id=1)";
        if tables("webauthn_challenges")? {
            tx.execute(&format!("DELETE FROM webauthn_challenges WHERE principal_id={NAME}"), [])?;
        }
        for table in ["passkeys", "auth_policy"] {
            if tables(table)? {
                tx.execute(&format!("UPDATE {table} SET principal_id={ID} WHERE principal_id={NAME}"), [])?;
            }
        }
    }
    Ok(())
}

fn has_column(conn: &Connection, table: &str, column: &str) -> R<bool> {
    conn.query_row("SELECT EXISTS(SELECT 1 FROM pragma_table_info(?1) WHERE name=?2)", [table, column], |r| {
        r.get(0)
    })
}

/// The hash of one audit entry, over its predecessor's hash and every stored field.
pub(crate) fn audit_entry_hash(prev: &str, ts: i64, actor: &str, action: &str, detail: &str, remote: &str, principal: &str) -> String {
    let canonical = serde_json::to_string(&(prev, ts, actor, action, detail, remote, principal)).expect("audit fields serialize");
    crate::auth::sha256_hex(&canonical)
}

/// Predecessor of the first entry.
const AUDIT_GENESIS: &str = "0000000000000000000000000000000000000000000000000000000000000000";

/// Add the hash chain columns and fill them for the rows that are already there.
fn chain_audit(tx: &rusqlite::Transaction<'_>) -> R<()> {
    tx.execute_batch("ALTER TABLE audit ADD COLUMN prev_hash TEXT NOT NULL DEFAULT ''; ALTER TABLE audit ADD COLUMN entry_hash TEXT NOT NULL DEFAULT '';")?;
    let mut read = tx.prepare("SELECT id,ts,actor,action,detail,remote,principal_id FROM audit ORDER BY id")?;
    let mut write = tx.prepare("UPDATE audit SET prev_hash=?,entry_hash=? WHERE id=?")?;
    let mut rows = read.query([])?;
    let mut previous = AUDIT_GENESIS.to_string();
    while let Some(r) = rows.next()? {
        let text = |i| r.get::<_, String>(i);
        let hash = audit_entry_hash(&previous, r.get(1)?, &text(2)?, &text(3)?, &text(4)?, &text(5)?, &text(6)?);
        write.execute(params![previous, hash, r.get::<_, i64>(0)?])?;
        previous = hash;
    }
    Ok(())
}

/// Version 20, in one transaction: the audit log becomes a hash chain and [`migrate_sign_in`] runs.
fn migrate_v20(conn: &mut Connection) -> R<()> {
    let tx = conn.transaction()?;
    let has_audit: bool = tx.query_row("SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='audit')", [], |r| {
        r.get(0)
    })?;
    if has_audit && !has_column(&tx, "audit", "entry_hash")? {
        chain_audit(&tx)?;
    }
    migrate_sign_in(&tx)?;
    tx.pragma_update(None, "user_version", 20)?;
    tx.commit()
}

const MAX_REFUSED_TRACKED: i64 = 10_000;
/// The finished summaries to drop first: the least recently touched. The index `missions_worker_touched` serves it.
const EVICT_SELECT: &str = "SELECT mission_id FROM missions WHERE worker=?1 AND upper(COALESCE(json_extract(info,'$.status'),'')) NOT IN ('CREATED','RUNNING','PAUSED','STOPPING') ORDER BY touched_at ASC, mission_id ASC LIMIT ?2";

/// Mission tombstones (PRD-038). A tombstone says that a worker deleted a mission, so a replication that
/// is still in flight or queued on an offline worker cannot bring the mission back. The table is created
/// with `IF NOT EXISTS` on every open instead of by a numbered migration: it adds no column to an existing
/// table, an older coordinator ignores it and the schema number stays as it was.
const MISSION_TOMBSTONES: &str = "CREATE TABLE IF NOT EXISTS mission_tombstones(
  worker TEXT NOT NULL REFERENCES workers(name) ON DELETE CASCADE, mission_id TEXT NOT NULL, deleted_at INTEGER NOT NULL,
  PRIMARY KEY(worker, mission_id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS mission_tombstones_age ON mission_tombstones(deleted_at);";
/// A tombstone is kept this long. A worker replicates it as soon as it is connected, so the window only has
/// to cover a worker that was offline between deleting the mission and reconnecting.
pub const TOMBSTONE_KEEP_SECS: i64 = 90 * 86_400;
/// Tombstones kept per worker; the oldest go first.
pub const MAX_TOMBSTONES_PER_WORKER: i64 = 10_000;

/// An address with a successful login within this many seconds is a known address.
pub const KNOWN_ADDR_SECS: i64 = 7 * 86_400;

type R<T> = rusqlite::Result<T>;
type IdentifiedTokenRow = (String, String, Option<i64>, Option<i64>, String, String, String, String);

impl Db {
    offload_impl! {
    pub fn open(path: &Path) -> R<Db> {
        let mut conn = Connection::open(path)?;
        conn.busy_timeout(WRITER_BUSY_TIMEOUT)?;
        // A transaction that reads first and writes later fails with SQLITE_BUSY at once, without waiting
        // for the busy timeout, when another process holds the write lock at the upgrade. IMMEDIATE takes
        // the lock at BEGIN, where the busy timeout applies.
        conn.set_transaction_behavior(rusqlite::TransactionBehavior::Immediate);
        // Incremental auto-vacuum has to be chosen before the first table exists; an existing
        // database keeps its mode until `bridge-coordinator compact` (or a restore of a backup,
        // which is written compacted with the mode set) rebuilds it.
        let new_database: i64 = conn.query_row("PRAGMA user_version", [], |r| r.get(0))?;
        if new_database == 0 {
            conn.pragma_update(None, "auto_vacuum", 2)?;
        }
        conn.pragma_update(None, "journal_mode", "WAL")?;
        conn.pragma_update(None, "journal_size_limit", WAL_SIZE_LIMIT)?;
        conn.pragma_update(None, "synchronous", "FULL")?;
        conn.pragma_update(None, "foreign_keys", "ON")?;
        // No temporary files outside the data directory (read-only root file systems).
        conn.pragma_update(None, "temp_store", "MEMORY")?;
        let version: i64 = conn.query_row("PRAGMA user_version", [], |r| r.get(0))?;
        if version > SCHEMA_VERSION {
            return Err(rusqlite::Error::SqliteFailure(
                rusqlite::ffi::Error::new(rusqlite::ffi::SQLITE_SCHEMA),
                Some(format!(
                    "database schema version {version} is newer than this binary supports ({SCHEMA_VERSION}); install a newer coordinator or restore a backup"
                )),
            ));
        }
        if version < 1 {
            conn.execute_batch(&format!("BEGIN; {SCHEMA} PRAGMA user_version = 1; COMMIT;"))?;
        }
        if version < 2 {
            conn.execute_batch(&format!("BEGIN; {MIGRATE_V2} PRAGMA user_version = 2; COMMIT;"))?;
        }
        if version < 3 {
            let has_column: bool = conn.query_row("SELECT COUNT(*) FROM pragma_table_info('sessions') WHERE name='remember'", [], |r| {
                r.get::<_, i64>(0)
            })? > 0;
            let has_table: bool = conn.query_row("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='sessions'", [], |r| {
                r.get::<_, i64>(0)
            })? > 0;
            let alter = if has_column || !has_table { "" } else { MIGRATE_V3_COLUMN };
            conn.execute_batch(&format!("BEGIN; {alter} PRAGMA user_version = 3; COMMIT;"))?;
        }
        if version < 4 {
            let has_table: bool = conn.query_row("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='workers'", [], |r| {
                r.get::<_, i64>(0)
            })? > 0;
            let has_column = has_table
                && conn.query_row("SELECT COUNT(*) FROM pragma_table_info('workers') WHERE name='mission_cursor'", [], |r| {
                    r.get::<_, i64>(0)
                })? > 0;
            let alter = if has_column || !has_table { "" } else { MIGRATE_V4_COLUMN };
            conn.execute_batch(&format!("BEGIN; {alter} PRAGMA user_version = 4; COMMIT;"))?;
        }
        if version < 5 {
            let has_table: bool = conn.query_row("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='api_tokens'", [], |r| {
                r.get::<_, i64>(0)
            })? > 0;
            let has_column = has_table
                && conn.query_row("SELECT COUNT(*) FROM pragma_table_info('api_tokens') WHERE name='scopes'", [], |r| {
                    r.get::<_, i64>(0)
                })? > 0;
            let alter = if has_column || !has_table { "" } else { MIGRATE_V5_COLUMN };
            conn.execute_batch(&format!("BEGIN; {alter} PRAGMA user_version = 5; COMMIT;"))?;
        }
        if version < 6 {
            let has_table: bool = conn.query_row("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='workers'", [], |r| {
                r.get::<_, i64>(0)
            })? > 0;
            let has_host = has_table
                && conn.query_row("SELECT COUNT(*) FROM pragma_table_info('workers') WHERE name='host_name'", [], |r| {
                    r.get::<_, i64>(0)
                })? > 0;
            let has_address = has_table
                && conn.query_row("SELECT COUNT(*) FROM pragma_table_info('workers') WHERE name='remote_address'", [], |r| {
                    r.get::<_, i64>(0)
                })? > 0;
            let mut alter = String::new();
            if has_table && !has_host {
                alter.push_str("ALTER TABLE workers ADD COLUMN host_name TEXT;");
            }
            if has_table && !has_address {
                alter.push_str("ALTER TABLE workers ADD COLUMN remote_address TEXT;");
            }
            conn.execute_batch(&format!("BEGIN; {alter} PRAGMA user_version = 6; COMMIT;"))?;
        }
        if version < 7 {
            let has_table: bool = conn.query_row("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='workers'", [], |r| {
                r.get::<_, i64>(0)
            })? > 0;
            let has_column = has_table
                && conn.query_row("SELECT COUNT(*) FROM pragma_table_info('workers') WHERE name='worker_policy'", [], |r| {
                    r.get::<_, i64>(0)
                })? > 0;
            let alter = if has_table && !has_column { MIGRATE_V7_COLUMN } else { "" };
            conn.execute_batch(&format!("BEGIN; {alter} PRAGMA user_version = 7; COMMIT;"))?;
        }
        if version < 8 {
            conn.execute_batch(&format!("BEGIN; {MIGRATE_V8} PRAGMA user_version = 8; COMMIT;"))?;
        }
        if version < 9 {
            conn.execute_batch(&format!("BEGIN; {MIGRATE_V9} PRAGMA user_version = 9; COMMIT;"))?;
        }
        if version < 10 {
            let has_table: bool = conn.query_row("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='api_tokens'", [], |r| {
                r.get::<_, i64>(0)
            })? > 0;
            let alter = if has_table { MIGRATE_V10 } else { "" };
            conn.execute_batch(&format!("BEGIN; {alter} PRAGMA user_version = 10; COMMIT;"))?;
        }
        if version < 11 {
            let has_table: bool = conn.query_row("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='api_tokens'", [], |r| {
                r.get::<_, i64>(0)
            })? > 0;
            let alter = if has_table { MIGRATE_V11 } else { "" };
            conn.execute_batch(&format!("BEGIN; {alter} PRAGMA user_version = 11; COMMIT;"))?;
        }
        if version < 12 {
            conn.execute_batch(&format!("BEGIN; {MIGRATE_V12} PRAGMA user_version = 12; COMMIT;"))?;
        }
        if version < 13 {
            let has_table: bool = conn.query_row("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='api_tokens'", [], |r| {
                r.get::<_, i64>(0)
            })? > 0;
            let alter = if has_table { MIGRATE_V13 } else { "" };
            conn.execute_batch(&format!("BEGIN; {alter} PRAGMA user_version = 13; COMMIT;"))?;
        }
        if version < 14 {
            let has_table: bool = conn.query_row("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='workers'", [], |r| {
                r.get::<_, i64>(0)
            })? > 0;
            let alter = if has_table { MIGRATE_V14 } else { "" };
            conn.execute_batch(&format!("BEGIN; {alter} PRAGMA user_version = 14; COMMIT;"))?;
        }
        if version < 15 {
            let has_table: bool = conn.query_row("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='api_tokens'", [], |r| {
                r.get::<_, i64>(0)
            })? > 0;
            let alter = if has_table { MIGRATE_V15 } else { "" };
            conn.execute_batch(&format!("BEGIN; {alter} PRAGMA user_version = 15; COMMIT;"))?;
        }
        if version < 16 {
            conn.execute_batch(&format!("BEGIN; {MIGRATE_V16} PRAGMA user_version = 16; COMMIT;"))?;
        }
        if version < 17 {
            let has_table = |table: &str| -> R<bool> {
                conn.query_row("SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name=?)", [table], |row| {
                    row.get(0)
                })
            };
            let has_column = |table: &str, column: &str| -> R<bool> {
                let mut stmt = conn.prepare(&format!("PRAGMA table_info({table})"))?;
                let columns = stmt.query_map([], |row| row.get::<_, String>(1))?;
                let present = columns.filter_map(Result::ok).any(|name| name == column);
                Ok(present)
            };
            let mut alter = String::new();
            for (table, column, declaration) in [
                ("sessions", "principal_id", "TEXT NOT NULL DEFAULT 'admin'"),
                ("api_tokens", "principal_id", "TEXT NOT NULL DEFAULT 'admin'"),
                ("audit", "principal_id", "TEXT NOT NULL DEFAULT 'system'"),
                ("api_tokens", "sender_constraint_kind", "TEXT"),
                ("api_tokens", "sender_constraint_id", "TEXT"),
            ] {
                if has_table(table)? && !has_column(table, column)? {
                    alter.push_str(&format!("ALTER TABLE {table} ADD COLUMN {column} {declaration};\n"));
                }
            }
            if has_table("admin")? {
                alter.push_str("INSERT INTO principals(id,username,role,created_at) SELECT 'admin',username,'admin',created_at FROM admin WHERE 1 ON CONFLICT(id) DO UPDATE SET username=excluded.username,created_at=excluded.created_at;\n");
                if has_table("audit")? {
                    alter.push_str("UPDATE audit SET principal_id='admin' WHERE actor=(SELECT username FROM admin WHERE id=1);\n");
                }
            }
            conn.execute_batch(&format!("BEGIN; {MIGRATE_V17_BASE} {alter} PRAGMA user_version = 17; COMMIT;"))?;
        }
        if version < 18 {
            let has_table: bool = conn.query_row("SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='missions')", [], |r| r.get(0))?;
            let has_column: bool = !has_table || {
                let mut stmt = conn.prepare("PRAGMA table_info(missions)")?;
                let found = stmt.query_map([], |row| row.get::<_, String>(1))?.filter_map(Result::ok).any(|name| name == "touched_at");
                found
            };
            let alter = if has_column { "" } else { "ALTER TABLE missions ADD COLUMN touched_at INTEGER NOT NULL DEFAULT 0;" };
            // Number the existing rows per worker in `updated_at` order (the oldest are evicted first) with one statement,
            // inside the transaction that sets the version, so a crash cannot leave version 18 with every value 0.
            let backfill = if has_column {
                ""
            } else {
                "UPDATE missions SET touched_at = r.rn FROM (SELECT worker AS w, mission_id AS m, \
                 ROW_NUMBER() OVER (PARTITION BY worker ORDER BY COALESCE(json_extract(info,'$.updated_at'),''), mission_id) AS rn \
                 FROM missions) AS r WHERE missions.worker = r.w AND missions.mission_id = r.m;"
            };
            conn.execute_batch(&format!("BEGIN; {alter} {MIGRATE_V18} {backfill} PRAGMA user_version = 18; COMMIT;"))?;
        }
        if version < 19 {
            let columns: Vec<String> = {
                let mut stmt = conn.prepare("PRAGMA table_info(commands)")?;
                let names = stmt.query_map([], |row| row.get::<_, String>(1))?.collect::<Result<Vec<_>, _>>()?;
                names
            };
            let mut alter = String::new();
            if !columns.is_empty() && !columns.iter().any(|name| name == "creator") {
                alter.push_str("ALTER TABLE commands ADD COLUMN creator TEXT;");
            }
            if !columns.is_empty() && !columns.iter().any(|name| name == "idempotency_key") {
                alter.push_str("ALTER TABLE commands ADD COLUMN idempotency_key TEXT;");
            }
            // A database that has no commands table (a minimal fixture, or one still being built) has nothing to alter.
            let has_commands = !columns.is_empty();
            let index = if has_commands { MIGRATE_V19_INDEX } else { "" };
            conn.execute_batch(&format!("BEGIN; {alter} {index} PRAGMA user_version = 19; COMMIT;"))?;
        }
        if version < 20 {
            migrate_v20(&mut conn)?;
        }
        let has_missions: bool = conn.query_row("SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='missions')", [], |r| r.get(0))?;
        if has_missions {
            conn.execute_batch("CREATE INDEX IF NOT EXISTS missions_worker_touched ON missions(worker, touched_at);")?;
        }
        conn.execute_batch(MISSION_TOMBSTONES)?;
        conn.execute_batch(MIGRATE_V18)?; // idempotent: a database that an earlier build of version 18 created lacks the overflow table
        // Later touches must stay above every stored one, also when this host's clock is behind the one that wrote them.
        let newest_touch: i64 = if has_missions {
            conn.query_row("SELECT COALESCE(MAX(touched_at), 0) FROM missions", [], |r| r.get(0))?
        } else {
            0
        };
        crate::restrict_permissions(path, 0o600);
        Ok(Db {
            conn: Mutex::new(conn),
            gate: Gate::default(),
            readers: ReaderPool::default(),
            max_waiters: AtomicUsize::new(DEFAULT_MAX_LOCK_WAITERS),
            stats: LockStats::default(),
            path: path.to_path_buf(),
            event_counts: Mutex::new(HashMap::new()),
            last_touch: std::sync::atomic::AtomicI64::new(newest_touch),
            audit_failed: std::sync::atomic::AtomicBool::new(false),
            audit_failures: AtomicU64::new(0),
            audit_last_attempt: std::sync::atomic::AtomicI64::new(0),
            audit_last_error: Mutex::new(String::new()),
        })
    }

    /// The connection, waiting at most [`lock_wait`] for it. A caller that waits longer, or that finds
    /// the waiter limit already queued, gets a busy error (HTTP 503) instead of queueing
    /// without bound behind a slow commit.
    pub(crate) fn c(&self) -> R<ConnGuard<'_>> {
        self.gate.enter(lock_wait(), self.max_waiters.load(Ordering::Relaxed), &self.stats)?;
        // The gate admits one caller at a time, so this lock is never contended. A mutex poisoned by a
        // handler that panicked is recovered.
        let inner = self.conn.lock().unwrap_or_else(|e| e.into_inner());
        self.stats.acquisitions.fetch_add(1, Ordering::Relaxed);
        Ok(ConnGuard { inner: Some(inner), gate: &self.gate, stats: &self.stats, since: std::time::Instant::now() })
    }

    /// A read-only connection, for statements that only read. It does not wait for the writer
    /// connection or for a commit; it waits (at most [`lock_wait`]) only when all [`READERS`] connections
    /// are in use by other reads.
    pub(crate) fn r(&self) -> R<ReadGuard<'_>> {
        let deadline = std::time::Instant::now() + lock_wait();
        let mut st = self.readers.state.lock().unwrap_or_else(|e| e.into_inner());
        loop {
            if let Some(conn) = st.idle.pop() {
                return Ok(ReadGuard { conn: Some(conn), pool: &self.readers });
            }
            if st.opened < READERS {
                st.opened += 1;
                drop(st);
                return match open_reader(&self.path) {
                    Ok(conn) => Ok(ReadGuard { conn: Some(conn), pool: &self.readers }),
                    Err(e) => {
                        self.readers.state.lock().unwrap_or_else(|e| e.into_inner()).opened -= 1;
                        self.readers.returned.notify_one();
                        Err(e)
                    }
                };
            }
            let now = std::time::Instant::now();
            if now >= deadline {
                return Err(busy("every read connection is in use"));
            }
            st = self.readers.returned.wait_timeout(st, deadline - now).unwrap_or_else(|e| e.into_inner()).0;
        }
    }

    /// A read-only connection, after every write that had already asked for the writer connection has
    /// finished. For reads whose answer has to include the effect of a write that is under way (a command
    /// that a client polls, the unanswered reads of a worker that has just disconnected). It waits at most
    /// [`lock_wait`], like a write does; ordinary reads use [`Db::r`] and never wait for a writer.
    pub(crate) fn r_after_writes(&self) -> R<ReadGuard<'_>> {
        self.gate.barrier(lock_wait())?;
        self.r()
    }

    /// Set how many callers may wait for the connection at once (the server uses `max_connections` plus a
    /// margin, because every connection has at most one call in flight).
    pub fn set_max_lock_waiters(&self, n: usize) {
        self.max_waiters.store(n.clamp(1, LOCK_WAITERS_CEILING), Ordering::Relaxed);
    }

    /// Callers waiting for the connection now.
    pub fn lock_waiting(&self) -> usize {
        self.gate.waiting()
    }

    /// Statistics of the connection lock since the process started.
    pub fn lock_stats(&self) -> LockSnapshot {
        LockSnapshot {
            max_hold: std::time::Duration::from_micros(self.stats.max_hold_us.load(Ordering::Relaxed)),
            peak_waiters: self.stats.peak_waiters.load(Ordering::Relaxed),
            acquisitions: self.stats.acquisitions.load(Ordering::Relaxed),
        }
    }

    /// Persist server-side ceremony state for at most five minutes. Binding is an opaque
    /// session/setup-token identifier, never a browser supplied value.
    pub fn webauthn_challenge_put(&self, id: &str, row: &WebauthnChallengeRow) -> R<()> {
        let now = crate::now();
        if id.is_empty()
            || row.principal_id.is_empty()
            || row.binding.is_empty()
            || !matches!(row.kind.as_str(), "registration" | "authentication")
            || row.expires_at <= now
            || row.expires_at > now + 300
        {
            return Err(rusqlite::Error::InvalidParameterName("invalid WebAuthn challenge bounds".into()));
        }
        let mut c = self.c()?;
        let tx = c.transaction()?;
        tx.execute("DELETE FROM webauthn_challenges WHERE expires_at <= ?", [now])?;
        tx.execute(
            "INSERT INTO webauthn_challenges(id,principal_id,binding,kind,state,created_at,expires_at) VALUES(?,?,?,?,?,?,?)",
            params![id, row.principal_id, row.binding, row.kind, row.state, now, row.expires_at],
        )?;
        tx.commit()?;
        Ok(())
    }

    /// Consume once, only for the matching principal and session/setup binding. Expired
    /// challenges are deleted; a mismatched caller cannot invalidate another session's challenge.
    pub fn webauthn_challenge_take(&self, id: &str, principal: &str, binding: &str, kind: &str) -> R<Option<WebauthnChallengeRow>> {
        let mut c = self.c()?;
        let tx = c.transaction()?;
        let row = tx
            .query_row(
                "SELECT principal_id,binding,kind,state,created_at,expires_at FROM webauthn_challenges WHERE id=?",
                [id],
                |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, String>(2)?,
                        r.get::<_, String>(3)?,
                        r.get::<_, i64>(4)?,
                        r.get::<_, i64>(5)?,
                    ))
                },
            )
            .optional()?;
        let result = if let Some((p, b, k, state, created, expires)) = row {
            let now = crate::now();
            if expires <= now || expires > created + 300 {
                tx.execute("DELETE FROM webauthn_challenges WHERE id=?", [id])?;
                None
            } else if p == principal && b == binding && k == kind {
                tx.execute("DELETE FROM webauthn_challenges WHERE id=?", [id])?;
                Some(WebauthnChallengeRow {
                    principal_id: p,
                    binding: b,
                    kind: k,
                    state,
                    expires_at: expires,
                })
            } else {
                None
            }
        } else {
            None
        };
        tx.commit()?;
        Ok(result)
    }

    pub fn passkey_put(&self, row: &PasskeyCredentialRow) -> R<()> {
        self.c()?.execute("INSERT INTO passkeys(credential_id,principal_id,credential,user_name,created_at,last_used,aaguid,transports,backup_eligible,backed_up,sign_count) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            params![row.credential_id,row.principal_id,row.credential,row.user_name,row.created_at,row.last_used,row.aaguid,row.transports,row.backup_eligible as i64,row.backed_up as i64,row.sign_count])?;
        Ok(())
    }

    /// Store the first credential and its canonical origin atomically. A racing first registration
    /// at a different origin loses without leaving a locked origin or a credential behind.
    pub fn passkey_put_at_origin(&self, row: &PasskeyCredentialRow, origin: &str) -> R<bool> {
        let mut c = self.c()?;
        let tx = c.transaction()?;
        let existing: Option<String> = tx
            .query_row("SELECT passkey_origin FROM auth_policy WHERE principal_id=?", [&row.principal_id], |r| r.get(0))
            .optional()?
            .flatten();
        match existing {
            Some(current) if current != origin => {
                tx.commit()?;
                return Ok(false);
            }
            Some(_) => {}
            None => {
                tx.execute(
                    "INSERT INTO auth_policy(principal_id,passkey_origin) VALUES(?,?)",
                    params![row.principal_id, origin],
                )?;
            }
        }
        tx.execute(
            "INSERT INTO passkeys(credential_id,principal_id,credential,user_name,created_at,last_used,aaguid,transports,backup_eligible,backed_up,sign_count) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            params![row.credential_id,row.principal_id,row.credential,row.user_name,row.created_at,row.last_used,row.aaguid,row.transports,row.backup_eligible as i64,row.backed_up as i64,row.sign_count],
        )?;
        tx.commit()?;
        Ok(true)
    }

    pub fn passkeys_for_principal(&self, principal: &str) -> R<Vec<PasskeyCredentialRow>> {
        let c = self.r()?;
        let mut stmt = c.prepare("SELECT credential_id,principal_id,credential,user_name,created_at,last_used,aaguid,transports,backup_eligible,backed_up,sign_count FROM passkeys WHERE principal_id=? ORDER BY created_at,credential_id")?;
        let rows = stmt
            .query_map([principal], |r| {
                Ok(PasskeyCredentialRow {
                    credential_id: r.get(0)?,
                    principal_id: r.get(1)?,
                    credential: r.get(2)?,
                    user_name: r.get(3)?,
                    created_at: r.get(4)?,
                    last_used: r.get(5)?,
                    aaguid: r.get(6)?,
                    transports: r.get(7)?,
                    backup_eligible: r.get::<_, i64>(8)? != 0,
                    backed_up: r.get::<_, i64>(9)? != 0,
                    sign_count: r.get(10)?,
                })
            })?
            .collect();
        rows
    }

    pub fn passkey_update(&self, row: &PasskeyCredentialRow) -> R<bool> {
        Ok(self.c()?.execute(
            "UPDATE passkeys SET credential=?,last_used=?,backup_eligible=?,backed_up=?,sign_count=? WHERE credential_id=? AND principal_id=?",
            params![
                row.credential,
                row.last_used,
                row.backup_eligible as i64,
                row.backed_up as i64,
                row.sign_count,
                row.credential_id,
                row.principal_id
            ],
        )? == 1)
    }

    /// Bind the first passkey to the canonical origin. A caller cannot silently move an existing
    /// principal's credentials to a different RP ID; explicit re-enrolment must clear them first.
    pub fn passkey_origin_bind(&self, principal: &str, origin: &str) -> R<bool> {
        let mut c = self.c()?;
        let tx = c.transaction()?;
        let existing: Option<String> = tx
            .query_row("SELECT passkey_origin FROM auth_policy WHERE principal_id=?", [principal], |r| r.get(0))
            .optional()?
            .flatten();
        let allowed = match existing {
            Some(current) => current == origin,
            None => {
                tx.execute("INSERT INTO auth_policy(principal_id,passkey_origin) VALUES(?,?)", params![principal, origin])?;
                true
            }
        };
        tx.commit()?;
        Ok(allowed)
    }

    /// Explicit password-confirmed re-enrolment: clear every credential and switch the RP origin
    /// in one transaction so no credential remains bound to the previous RP ID.
    pub fn passkey_rebind_origin(&self, principal: &str, origin: &str) -> R<()> {
        let mut c = self.c()?;
        let tx = c.transaction()?;
        tx.execute("DELETE FROM passkeys WHERE principal_id=?", [principal])?;
        tx.execute(
            "INSERT INTO auth_policy(principal_id,passkey_origin) VALUES(?,?) ON CONFLICT(principal_id) DO UPDATE SET passkey_origin=excluded.passkey_origin",
            params![principal, origin],
        )?;
        tx.commit()
    }

    pub fn passkey_origin(&self, principal: &str) -> R<Option<String>> {
        self.r()?
            .query_row("SELECT passkey_origin FROM auth_policy WHERE principal_id=?", [principal], |r| r.get(0))
            .optional()
            .map(Option::flatten)
    }

    pub fn passkey_count(&self, principal: &str) -> R<i64> {
        self.r()?
            .query_row("SELECT COUNT(*) FROM passkeys WHERE principal_id=?", [principal], |r| r.get(0))
    }

    // ---- admin ----
    pub fn admin_get(&self) -> R<Option<(String, String)>> {
        self.r()?
            .query_row("SELECT username, password_hash FROM admin WHERE id=1", [], |r| Ok((r.get(0)?, r.get(1)?)))
            .optional()
    }
    pub fn admin_create(&self, username: &str, hash: &str) -> R<bool> {
        let now = crate::now();
        let mut c = self.c()?;
        let tx = c.transaction()?;
        let inserted = tx.execute(
            "INSERT OR IGNORE INTO admin(id, username, password_hash, created_at) VALUES(1,?,?,?)",
            params![username, hash, now],
        )? == 1;
        if inserted {
            tx.execute(
                "INSERT INTO principals(id,username,role,created_at) VALUES('admin',?,'admin',?) ON CONFLICT(id) DO UPDATE SET username=excluded.username,created_at=excluded.created_at",
                params![username, now],
            )?;
        }
        tx.commit()?;
        Ok(inserted)
    }
    pub fn admin_principal_id(&self) -> R<Option<String>> {
        self.r()?
            .query_row("SELECT id FROM principals WHERE role='admin' ORDER BY created_at,id LIMIT 1", [], |r| r.get(0))
            .optional()
    }
    pub fn principals_list(&self) -> R<Vec<Value>> {
        let c = self.r()?;
        let mut stmt = c.prepare("SELECT id,username,role,created_at FROM principals ORDER BY id")?;
        let rows = stmt
            .query_map([], |r| {
                Ok(json!({"id":r.get::<_,String>(0)?,"username":r.get::<_,Option<String>>(1)?,"role":r.get::<_,String>(2)?,"created_at":r.get::<_,i64>(3)?}))
            })?
            .collect();
        rows
    }
    /// Set the password and delete every session in one transaction. Unless `keep_api_tokens`,
    /// every API token is revoked in the same transaction; returns how many were revoked.
    pub fn admin_set_password(&self, hash: &str, keep_api_tokens: bool) -> R<usize> {
        let mut c = self.c()?;
        let tx = c.transaction()?;
        tx.execute("UPDATE admin SET password_hash=? WHERE id=1", params![hash])?;
        tx.execute("DELETE FROM sessions", [])?;
        let revoked = if keep_api_tokens { 0 } else { tx.execute("DELETE FROM api_tokens", [])? };
        // A new password ends a host reset (admin_reset.rs): no more change-required flag or notice.
        tx.execute("DELETE FROM meta WHERE key IN ('password_change_required', 'password_reset_at')", [])?;
        tx.commit()?;
        Ok(revoked)
    }

    // ---- sessions ----
    /// A session with the longer ("remembered device") lifetime.
    pub fn session_create(&self, token_hash: &str, csrf: &str) -> R<()> {
        self.session_create_with(token_hash, csrf, true)
    }
    pub fn session_create_with(&self, token_hash: &str, csrf: &str, remember: bool) -> R<()> {
        self.session_create_for("admin", token_hash, csrf, remember)
    }
    pub fn session_create_for(&self, principal_id: &str, token_hash: &str, csrf: &str, remember: bool) -> R<()> {
        let now = crate::now();
        let (_, absolute) = session_policy(remember);
        self.c()?.execute(
            "INSERT INTO sessions(token_hash, csrf, created_at, last_seen, expires_at, remember,principal_id,session_id) VALUES(?,?,?,?,?,?,?,?)",
            params![token_hash, csrf, now, now, now + absolute, remember, principal_id, crate::totp::new_public_id()],
        )?;
        Ok(())
    }
    pub fn session_get(&self, token_hash: &str) -> R<Option<Session>> {
        let now = crate::now();
        // The lookup reads from a read-only connection; the writer connection is used only for the
        // delete of an expired session and for the occasional last-seen update.
        #[allow(clippy::type_complexity)]
        let row: Option<(String, i64, i64, bool, String, i64, String)> = self
            .r()?
            .query_row(
                "SELECT csrf, last_seen, expires_at, remember,principal_id,fresh_auth_until,fresh_auth_method FROM sessions WHERE token_hash=?",
                params![token_hash],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get::<_, i64>(3)? != 0, r.get(4)?, r.get(5)?, r.get(6)?)),
            )
            .optional()?;
        let Some((csrf, last_seen, expires_at, remember, principal_id, fresh_auth_until, fresh_auth_method)) = row else {
            return Ok(None);
        };
        let (idle_secs, _) = session_policy(remember);
        if now >= expires_at || now - last_seen >= idle_secs {
            self.c()?.execute("DELETE FROM sessions WHERE token_hash=?", params![token_hash])?;
            return Ok(None);
        }
        if now - last_seen >= TOUCH_EVERY_SECS {
            self.c()?.execute("UPDATE sessions SET last_seen=? WHERE token_hash=?", params![now, token_hash])?;
        }
        Ok(Some(Session {
            principal_id,
            csrf,
            token_hash: token_hash.to_string(),
            remember,
            expires_at,
            idle_secs,
            fresh_auth_until,
            fresh_auth_method,
        }))
    }
    pub fn session_delete(&self, token_hash: &str) -> R<()> {
        self.c()?.execute("DELETE FROM sessions WHERE token_hash=?", params![token_hash])?;
        Ok(())
    }
    /// Test hook and maintenance: age a session so idle/absolute expiry can be exercised.
    pub fn session_age(&self, token_hash: &str, last_seen: i64, expires_at: i64) -> R<()> {
        self.c()?.execute(
            "UPDATE sessions SET last_seen=?, expires_at=? WHERE token_hash=?",
            params![last_seen, expires_at, token_hash],
        )?;
        Ok(())
    }
    /// Test hook: backdate a command's last update so retention can be exercised without waiting.
    pub fn command_age(&self, id: &str, updated_at: i64) -> R<()> {
        self.c()?
            .execute("UPDATE commands SET updated_at=? WHERE request_id=?", params![updated_at, id])?;
        Ok(())
    }
    /// Test hook: backdate a worker's stored `last_seen`.
    pub fn worker_age(&self, name: &str, last_seen: i64) -> R<()> {
        self.c()?.execute("UPDATE workers SET last_seen=? WHERE name=?", params![last_seen, name])?;
        Ok(())
    }
    pub fn sessions_clear(&self) -> R<()> {
        self.c()?.execute("DELETE FROM sessions", [])?;
        Ok(())
    }
    pub fn session_count(&self) -> R<i64> {
        self.r()?.query_row("SELECT COUNT(*) FROM sessions", [], |r| r.get(0))
    }

    // ---- api tokens ----
    /// `expires_at` is a Unix time; `None` never expires.
    pub fn token_create(&self, name: &str, hash: &str, expires_at: Option<i64>) -> R<bool> {
        self.token_create_scoped(name, hash, expires_at, &["read".to_string()])
    }
    /// Create a token with the explicitly granted API scopes.
    pub fn token_create_scoped(&self, name: &str, hash: &str, expires_at: Option<i64>, scopes: &[String]) -> R<bool> {
        Ok(self.c()?.execute(
            "INSERT OR IGNORE INTO api_tokens(name, token_hash, created_at, expires_at, scopes,principal_id) VALUES(?,?,?,?,?,'admin')",
            params![
                name,
                hash,
                crate::now(),
                expires_at,
                serde_json::to_string(scopes).unwrap_or_else(|_| "[]".into())
            ],
        )? == 1)
    }
    /// Create an identifiable token, storing only its secret hash and public ID.
    pub fn token_create_identified(&self, name: &str, token_id: &str, secret_hash: &str, expires_at: Option<i64>, scopes: &[String]) -> R<bool> {
        self.token_create_identified_with_cidrs(name, token_id, secret_hash, expires_at, scopes, &[])
    }
    pub fn token_create_identified_with_cidrs(
        &self,
        name: &str,
        token_id: &str,
        secret_hash: &str,
        expires_at: Option<i64>,
        scopes: &[String],
        allowed_cidrs: &[String],
    ) -> R<bool> {
        self.token_create_identified_with_restrictions(ApiTokenCreate {
            name,
            token_id,
            secret_hash,
            principal_id: "admin",
            expires_at,
            scopes,
            allowed_cidrs,
            allowed_workers: &[],
        })
    }
    pub fn token_create_identified_with_restrictions(&self, token: ApiTokenCreate<'_>) -> R<bool> {
        Ok(self.c()?.execute(
            "INSERT OR IGNORE INTO api_tokens(name, token_hash, created_at, expires_at, scopes, token_id, allowed_cidrs, allowed_workers,principal_id) VALUES(?,?,?,?,?,?,?,?,?)",
            params![
                token.name,
                token.secret_hash,
                crate::now(),
                token.expires_at,
                serde_json::to_string(token.scopes).unwrap_or_else(|_| "[]".into()),
                token.token_id,
                serde_json::to_string(token.allowed_cidrs).unwrap_or_else(|_| "[]".into()),
                serde_json::to_string(token.allowed_workers).unwrap_or_else(|_| "[]".into()),
                token.principal_id
            ],
        )? == 1)
    }
    /// (name, expires_at) of every API token, by name.
    pub fn tokens_list(&self) -> R<Vec<(String, Option<i64>)>> {
        let c = self.r()?;
        let mut st = c.prepare("SELECT name, expires_at FROM api_tokens ORDER BY name")?;
        let rows = st.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?.collect();
        rows
    }
    pub fn api_tokens_list(&self) -> R<Vec<ApiTokenInfo>> {
        let c = self.r()?;
        let mut st = c.prepare(
            "SELECT name, principal_id, token_id, scopes, created_at, last_used, last_address, expires_at, allowed_cidrs, allowed_workers, sender_constraint_kind, sender_constraint_id FROM api_tokens ORDER BY name",
        )?;
        let rows = st.query_map([], |r| {
            Ok(ApiTokenInfo {
                name: r.get(0)?,
                principal_id: r.get(1)?,
                token_id: r.get(2)?,
                scopes: serde_json::from_str(&r.get::<_, String>(3)?).unwrap_or_default(),
                created_at: r.get(4)?,
                last_used: r.get(5)?,
                last_address: r.get(6)?,
                expires_at: r.get(7)?,
                allowed_cidrs: serde_json::from_str(&r.get::<_, String>(8)?).unwrap_or_default(),
                allowed_workers: serde_json::from_str(&r.get::<_, String>(9)?).unwrap_or_default(),
                sender_constraint_kind: r.get(10)?,
                sender_constraint_id: r.get(11)?,
            })
        })?;
        rows.collect()
    }
    /// Internet exposure requires every API token to have an explicit expiry.
    pub fn non_expiring_api_token_count(&self) -> R<i64> {
        self.r()?.query_row("SELECT COUNT(*) FROM api_tokens WHERE expires_at IS NULL", [], |r| r.get(0))
    }
    /// Record a bounded token-use projection. Repeated calls from the same address update only
    /// the timestamp at the existing low-write touch interval.
    pub fn api_token_record_use(&self, name: &str, address: &str) -> R<()> {
        let now = crate::now();
        let touch_before = now - TOUCH_EVERY_SECS;
        self.c()?.execute(
            "UPDATE api_tokens SET last_address=?, last_used=CASE WHEN last_used IS NULL OR last_used<=? THEN ? ELSE last_used END
             WHERE name=? AND (last_address IS NOT ? OR last_used IS NULL OR last_used<=?)",
            params![address, touch_before, now, name, address, touch_before],
        )?;
        Ok(())
    }
    pub fn token_revoke(&self, name: &str) -> R<bool> {
        Ok(self.c()?.execute("DELETE FROM api_tokens WHERE name=?", params![name])? == 1)
    }
    /// Look up a pre-identification API token without relying on SQLite's early-exit string
    /// equality. Every legacy digest is compared in constant time; new tokens use the indexed ID
    /// lookup below. Touch `last_used` at most every `TOUCH_EVERY_SECS`.
    pub fn token_lookup(&self, hash: &str) -> R<Option<ApiToken>> {
        let c = self.r()?;
        let now = crate::now();
        let mut stmt = c.prepare(
            "SELECT name, token_hash, last_used, expires_at, scopes, allowed_cidrs, allowed_workers,principal_id FROM api_tokens WHERE token_id IS NULL ORDER BY name",
        )?;
        let rows = stmt.query_map([], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, Option<i64>>(2)?,
                r.get::<_, Option<i64>>(3)?,
                r.get::<_, String>(4)?,
                r.get::<_, String>(5)?,
                r.get::<_, String>(6)?,
                r.get::<_, String>(7)?,
            ))
        })?;
        let mut matched = None;
        for row in rows {
            let (name, stored_hash, last, expires_at, scopes_json, cidrs_json, workers_json, principal_id) = row?;
            let matches = crate::auth::ct_eq(hash, &stored_hash);
            let unexpired = expires_at.is_none_or(|expires| now < expires);
            if matches & unexpired {
                matched = Some((name, last, scopes_json, cidrs_json, workers_json, principal_id));
            }
        }
        drop(stmt);
        drop(c);
        let Some((name, last, scopes_json, cidrs_json, workers_json, principal_id)) = matched else {
            return Ok(None);
        };
        if last.is_none_or(|l| now - l >= TOUCH_EVERY_SECS) {
            self.c()?.execute("UPDATE api_tokens SET last_used=? WHERE name=?", params![now, name])?;
        }
        let scopes = serde_json::from_str(&scopes_json).unwrap_or_default();
        Ok(Some(ApiToken {
            name,
            principal_id,
            scopes,
            allowed_cidrs: serde_json::from_str(&cidrs_json).unwrap_or_default(),
            allowed_workers: serde_json::from_str(&workers_json).unwrap_or_default(),
        }))
    }
    /// Look up an identifiable token by its public ID, then compare the supplied secret hash
    /// against the stored hash in constant time.
    pub fn token_lookup_identified(&self, token_id: &str, secret_hash: &str) -> R<Option<ApiToken>> {
        let row: Option<IdentifiedTokenRow> = self
            .r()?
            .query_row(
                "SELECT name, token_hash, last_used, expires_at, scopes, allowed_cidrs, allowed_workers,principal_id FROM api_tokens WHERE token_id=?",
                params![token_id],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?, r.get(5)?, r.get(6)?, r.get(7)?)),
            )
            .optional()?;
        let Some((name, stored_hash, last, expires_at, scopes_json, cidrs_json, workers_json, principal_id)) = row else {
            return Ok(None);
        };
        if !crate::auth::ct_eq(secret_hash, &stored_hash) || expires_at.is_some_and(|e| crate::now() >= e) {
            return Ok(None);
        }
        let now = crate::now();
        if last.is_none_or(|l| now - l >= TOUCH_EVERY_SECS) {
            self.c()?.execute("UPDATE api_tokens SET last_used=? WHERE name=?", params![now, name])?;
        }
        let scopes = serde_json::from_str(&scopes_json).unwrap_or_default();
        Ok(Some(ApiToken {
            name,
            principal_id,
            scopes,
            allowed_cidrs: serde_json::from_str(&cidrs_json).unwrap_or_default(),
            allowed_workers: serde_json::from_str(&workers_json).unwrap_or_default(),
        }))
    }

    // ---- known addresses ----
    /// Salted hash of a client address key; the salt is created on first use and stored in `meta`.
    fn addr_hash(c: &Connection, key: &str) -> R<String> {
        let salt: Option<String> = c.query_row("SELECT value FROM meta WHERE key='addr_salt'", [], |r| r.get(0)).optional()?;
        let salt = match salt {
            Some(s) => s,
            None => {
                let fresh = crate::auth::random_token();
                c.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('addr_salt', ?)", params![fresh])?;
                c.query_row("SELECT value FROM meta WHERE key='addr_salt'", [], |r| r.get(0))?
            }
        };
        Ok(crate::auth::sha256_hex(&format!("{salt}|{key}")))
    }
    /// Remember that `addr_key` had a successful login now.
    pub fn known_addr_remember(&self, addr_key: &str) -> R<()> {
        let c = self.c()?;
        let h = Self::addr_hash(&c, addr_key)?;
        c.execute(
            "INSERT INTO known_addrs(hash, last_success) VALUES(?,?) ON CONFLICT(hash) DO UPDATE SET last_success=excluded.last_success",
            params![h, crate::now()],
        )?;
        Ok(())
    }
    /// True when `addr_key` had a successful login within [`KNOWN_ADDR_SECS`].
    pub fn known_addr(&self, addr_key: &str) -> R<bool> {
        // The salt exists after the first login attempt; only the very first call has to write it.
        let salt: Option<String> = self
            .r()?
            .query_row("SELECT value FROM meta WHERE key='addr_salt'", [], |r| r.get(0))
            .optional()?;
        let h = match salt {
            Some(salt) => crate::auth::sha256_hex(&format!("{salt}|{addr_key}")),
            None => {
                let c = self.c()?;
                Self::addr_hash(&c, addr_key)?
            }
        };
        let last: Option<i64> = self
            .r()?
            .query_row("SELECT last_success FROM known_addrs WHERE hash=?", params![h], |r| r.get(0))
            .optional()?;
        Ok(last.is_some_and(|t| crate::now() - t < KNOWN_ADDR_SECS))
    }
    /// Test hook: age a known address.
    pub fn known_addr_age(&self, addr_key: &str, last_success: i64) -> R<()> {
        let c = self.c()?;
        let h = Self::addr_hash(&c, addr_key)?;
        c.execute("UPDATE known_addrs SET last_success=? WHERE hash=?", params![last_success, h])?;
        Ok(())
    }

    /// Remember a successful device fingerprint. Returns true only for a new fingerprint.
    /// The caller supplies a bounded, normalized User-Agent signature; only its salted hash is
    /// retained. Old entries and entries beyond the per-principal cap are pruned transactionally.
    pub fn known_login_device_remember(&self, principal_id: &str, fingerprint: &str) -> R<bool> {
        const RETAIN_SECS: i64 = 30 * 86_400;
        const MAX_DEVICES: i64 = 64;
        let now = crate::now();
        let mut c = self.c()?;
        let tx = c.transaction()?;
        let hash = Self::addr_hash(&tx, &format!("device:{fingerprint}"))?;
        tx.execute(
            "DELETE FROM known_login_devices WHERE principal_id=? AND last_success<?",
            params![principal_id, now - RETAIN_SECS],
        )?;
        let known: bool = tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM known_login_devices WHERE principal_id=? AND fingerprint_hash=?)",
            params![principal_id, hash],
            |r| r.get(0),
        )?;
        tx.execute(
            "INSERT INTO known_login_devices(principal_id,fingerprint_hash,last_success) VALUES(?,?,?) ON CONFLICT(principal_id,fingerprint_hash) DO UPDATE SET last_success=excluded.last_success",
            params![principal_id, hash, now],
        )?;
        tx.execute(
            "DELETE FROM known_login_devices WHERE principal_id=? AND fingerprint_hash IN (SELECT fingerprint_hash FROM known_login_devices WHERE principal_id=? ORDER BY last_success DESC,fingerprint_hash LIMIT -1 OFFSET ?)",
            params![principal_id, principal_id, MAX_DEVICES],
        )?;
        tx.commit()?;
        Ok(!known)
    }

    pub fn security_notification_add(&self, principal_id: &str, category: &str) -> R<Option<String>> {
        let now = crate::now();
        let id = crate::auth::sha256_hex(&format!("{}:{}:{}", principal_id, category, crate::auth::random_token()))[..24].to_string();
        let mut c = self.c()?;
        let tx = c.transaction()?;
        tx.execute("DELETE FROM security_notifications WHERE created_at < ?", [now - 30 * 86_400])?;
        if category == "repeated_sign_in_failures" {
            let recent: bool = tx.query_row(
                "SELECT EXISTS(SELECT 1 FROM security_notifications WHERE principal_id=? AND category=? AND created_at>? )",
                params![principal_id, category, now - 900],
                |r| r.get(0),
            )?;
            if recent {
                tx.commit()?;
                return Ok(None);
            }
        }
        tx.execute(
            "INSERT INTO security_notifications(id, principal_id, category, created_at) VALUES(?,?,?,?)",
            params![id, principal_id, category, now],
        )?;
        tx.execute(
            "DELETE FROM security_notifications WHERE id IN (SELECT id FROM security_notifications WHERE principal_id=? ORDER BY created_at DESC LIMIT -1 OFFSET 100)",
            [principal_id],
        )?;
        tx.commit()?;
        Ok(Some(id))
    }

    pub fn security_notifications_list(&self, principal_id: &str) -> R<Vec<Value>> {
        let c = self.r()?;
        let mut st = c.prepare("SELECT id, category, created_at FROM security_notifications WHERE principal_id=? AND dismissed_at IS NULL ORDER BY created_at DESC, id DESC LIMIT 20")?;
        let rows = st
            .query_map([principal_id], |r| {
                Ok(json!({"id":r.get::<_,String>(0)?,"category":r.get::<_,String>(1)?,"created_at":r.get::<_,i64>(2)?}))
            })?
            .collect();
        rows
    }

    pub fn security_notification_dismiss(&self, principal_id: &str, id: &str) -> R<bool> {
        Ok(self.c()?.execute(
            "UPDATE security_notifications SET dismissed_at=? WHERE principal_id=? AND id=? AND dismissed_at IS NULL",
            params![crate::now(), principal_id, id],
        )? == 1)
    }

    // ---- workers ----
    pub fn workers_count(&self) -> R<u64> {
        Ok(self.r()?.query_row("SELECT COUNT(*) FROM workers", [], |r| r.get::<_, i64>(0))? as u64)
    }
    /// Enrol a worker unless the name exists (`Exists`) or `cap` workers are enrolled (`Full`). The existing-name check,
    /// the count and the insert run in one transaction on the single writer connection, so concurrent enrolments
    /// cannot exceed the cap.
    pub fn worker_add_capped(&self, name: &str, hash: &str, fingerprint: Option<&str>, cap: u64) -> R<EnrolOutcome> {
        let mut c = self.c()?;
        let tx = c.transaction()?;
        if tx.query_row("SELECT COUNT(*) FROM workers WHERE name=?", params![name], |r| r.get::<_, i64>(0))? > 0 {
            return Ok(EnrolOutcome::Exists);
        }
        if tx.query_row("SELECT COUNT(*) FROM workers", [], |r| r.get::<_, i64>(0))? as u64 >= cap {
            return Ok(EnrolOutcome::Full);
        }
        tx.execute(
            "INSERT INTO workers(name, token_hash, created_at, client_cert_fingerprint) VALUES(?,?,?,?)",
            params![name, hash, crate::now(), fingerprint],
        )?;
        tx.commit()?;
        Ok(EnrolOutcome::Added)
    }

    pub fn worker_add(&self, name: &str, hash: &str) -> R<bool> {
        Ok(self.c()?.execute(
            "INSERT OR IGNORE INTO workers(name, token_hash, created_at) VALUES(?,?,?)",
            params![name, hash, crate::now()],
        )? == 1)
    }
    pub fn worker_add_with_client_certificate(&self, name: &str, hash: &str, fingerprint: &str) -> R<bool> {
        Ok(self.c()?.execute(
            "INSERT OR IGNORE INTO workers(name, token_hash, created_at, client_cert_fingerprint) VALUES(?,?,?,?)",
            params![name, hash, crate::now(), fingerprint],
        )? == 1)
    }
    pub fn worker_revoke(&self, name: &str) -> R<bool> {
        let c = self.c()?;
        c.execute("DELETE FROM worker_refused_missions WHERE worker=?", params![name])?;
        c.execute("DELETE FROM worker_refused_overflow WHERE worker=?", params![name])?;
        let revoked = c.execute("DELETE FROM workers WHERE name=?", params![name])? == 1;
        self.event_counts.lock().unwrap_or_else(|e| e.into_inner()).remove(name);
        Ok(revoked)
    }
    pub fn worker_by_token(&self, hash: &str) -> R<Option<WorkerRow>> {
        self.r()?
            .query_row(&format!("SELECT {WCOLS} FROM workers WHERE token_hash=?"), params![hash], worker_row)
            .optional()
    }
    /// Authenticate a worker channel handshake with either the active token or a staged
    /// rotation token. A pending token is not promoted until the worker sends a valid hello.
    pub fn worker_by_connection_token(&self, hash: &str, now: i64) -> R<Option<(WorkerRow, bool)>> {
        self.r()?
            .query_row(
                &format!(
                    "SELECT {WCOLS}, (pending_token_hash IS NOT NULL AND pending_token_hash=?1) FROM workers
                     WHERE token_hash=?1 OR (pending_token_hash=?1 AND pending_token_expires_at>?2)"
                ),
                params![hash, now],
                |r| Ok((worker_row(r)?, r.get::<_, i64>(16)? != 0)),
            )
            .optional()
    }
    /// Stage a new worker token while the old token remains valid for the given grace window.
    pub fn worker_stage_token_rotation(&self, name: &str, hash: &str, expires_at: i64) -> R<bool> {
        Ok(self.c()?.execute(
            "UPDATE workers SET pending_token_hash=?, pending_token_expires_at=? WHERE name=?",
            params![hash, expires_at, name],
        )? == 1)
    }
    /// Promote a staged token only after the matching token completed a valid worker hello.
    pub fn worker_promote_token_rotation(&self, name: &str, hash: &str, now: i64) -> R<bool> {
        Ok(self.c()?.execute(
            "UPDATE workers SET token_hash=pending_token_hash, pending_token_hash=NULL, pending_token_expires_at=NULL
             WHERE name=? AND pending_token_hash=? AND pending_token_expires_at>?",
            params![name, hash, now],
        )? == 1)
    }
    pub fn worker_by_client_certificate(&self, fingerprint: &str) -> R<Option<WorkerRow>> {
        self.r()?
            .query_row(
                &format!("SELECT {WCOLS} FROM workers WHERE client_cert_fingerprint=?"),
                params![fingerprint],
                worker_row,
            )
            .optional()
    }
    pub fn worker_client_certificate_matches(&self, name: &str, fingerprint: &str) -> R<bool> {
        Ok(self.r()?.query_row(
            "SELECT EXISTS(SELECT 1 FROM workers WHERE name=? AND client_cert_fingerprint=?)",
            params![name, fingerprint],
            |r| r.get::<_, i64>(0),
        )? != 0)
    }
    pub fn worker_get(&self, name: &str) -> R<Option<WorkerRow>> {
        self.r()?
            .query_row(&format!("SELECT {WCOLS} FROM workers WHERE name=?"), params![name], worker_row)
            .optional()
    }
    pub fn workers_list(&self) -> R<Vec<WorkerRow>> {
        let c = self.r()?;
        let mut st = c.prepare(&format!("SELECT {WCOLS} FROM workers ORDER BY name"))?;
        let rows = st.query_map([], worker_row)?.collect();
        rows
    }
    /// Stable database-local HMAC key used to sign opaque pagination cursors.
    pub fn cursor_key(&self) -> R<String> {
        let existing: Option<String> = self
            .r()?
            .query_row("SELECT value FROM meta WHERE key='cursor_hmac_key'", [], |row| row.get(0))
            .optional()?;
        if let Some(key) = existing {
            return Ok(key);
        }
        let c = self.c()?;
        c.execute(
            "INSERT OR IGNORE INTO meta(key,value) VALUES('cursor_hmac_key',?1)",
            params![crate::auth::random_token()],
        )?;
        c.query_row("SELECT value FROM meta WHERE key='cursor_hmac_key'", [], |row| row.get(0))
    }
    /// Record that a worker was seen now. A connected worker's heartbeat calls this every ping;
    /// `min_interval` skips the update while the stored value is younger than that many seconds,
    /// so an idle connection does not commit (and fsync) a transaction per ping. An UPDATE that
    /// matches no row writes nothing to the database files.
    pub fn worker_seen(&self, name: &str, min_interval: i64) -> R<()> {
        let now = crate::now();
        self.c()?.execute(
            "UPDATE workers SET last_seen=?1 WHERE name=?2 AND (last_seen IS NULL OR last_seen <= ?1 - ?3)",
            params![now, name, min_interval],
        )?;
        Ok(())
    }

    /// Record the final disconnect time and clear the address of the closed socket.
    pub fn worker_disconnected(&self, name: &str) -> R<()> {
        self.c()?
            .execute("UPDATE workers SET last_seen=?, remote_address=NULL WHERE name=?", params![crate::now(), name])?;
        Ok(())
    }

    /// Record a validated hello: bind the stable worker id, bump the persisted generation, replace the mission index.
    pub fn worker_hello(
        &self,
        name: &str,
        worker_id: &str,
        hello: &serde_json::Map<String, Value>,
        capabilities: &Value,
        remote_address: &str,
    ) -> R<HelloOutcome> {
        let mut c = self.c()?;
        let tx = c.transaction()?;
        let row: Option<(Option<String>, i64, i64)> = tx
            .query_row("SELECT worker_id, generation, event_cursor FROM workers WHERE name=?", params![name], |r| {
                Ok((r.get(0)?, r.get(1)?, r.get(2)?))
            })
            .optional()?;
        let Some((bound, generation, cursor)) = row else {
            return Ok(HelloOutcome::Unknown);
        };
        if bound.as_deref().is_some_and(|b| b != worker_id) {
            return Ok(HelloOutcome::WorkerIdMismatch);
        }
        let now = crate::now();
        // Above everything ever issued for this name, including before a revoke and re-add.
        let high: i64 = tx
            .query_row("SELECT high FROM worker_generations WHERE name=?", params![name], |r| r.get(0))
            .optional()?
            .unwrap_or(0);
        let generation = generation.max(high) + 1;
        tx.execute(
            "INSERT INTO worker_generations(name, high) VALUES(?,?) ON CONFLICT(name) DO UPDATE SET high=excluded.high",
            params![name, generation],
        )?;
        let text = |k: &str| hello.get(k).map(|v| v.to_string());
        tx.execute("UPDATE workers SET worker_id=?, generation=?, last_seen=?, hello_at=?, mission_cursor=?, software_version=?, protocol_versions=?, platform=?, capabilities=?, host_name=?, remote_address=?, worker_policy=? WHERE name=?",
            params![worker_id, generation, now, now, cursor, hello.get("software_version").and_then(Value::as_str), text("protocol_versions"), text("platform"), capabilities.to_string(), hello.get("host_name").and_then(Value::as_str), remote_address, text("worker_policy"), name])?;
        tx.execute("DELETE FROM missions WHERE worker=?", params![name])?;
        let refused_before = refused_count(&tx, name)?;
        // A hello is the worker's whole list: ids it refused earlier are decided again below.
        tx.execute("DELETE FROM worker_refused_missions WHERE worker=?", params![name])?;
        tx.execute("DELETE FROM worker_refused_overflow WHERE worker=?", params![name])?;
        let mut inserted = Vec::new();
        if let Some(missions) = hello.get("missions").and_then(Value::as_array) {
            // The worker lists the missions that matter most first, so the first one gets the newest touch.
            let touch = self.touch_n(missions.len() as i64) + missions.len() as i64 - 1;
            for (position, m) in missions.iter().enumerate() {
                if let Some(id) = m.get("id").and_then(Value::as_str) {
                    // The hello is the worker's own list: a mission it still has is not deleted, whatever an
                    // older tombstone says (for example after the worker restored an earlier backup).
                    tx.execute("DELETE FROM mission_tombstones WHERE worker=? AND mission_id=?", params![name, id])?;
                    tx.execute(
                        "INSERT OR REPLACE INTO missions(worker, mission_id, info, touched_at) VALUES(?,?,?,?)",
                        params![name, id, m.to_string(), touch - position as i64],
                    )?;
                    inserted.push(id.to_string());
                }
            }
        }
        let mission_notice = enforce_mission_cap(&tx, name, &inserted, MAX_MISSIONS_PER_WORKER, refused_before)?;
        tx.commit()?;
        Ok(HelloOutcome::Ok {
            generation: generation as u64,
            cursor: cursor as u64,
            mission_notice,
        })
    }

    /// The next touch value (tests check that it is above every stored `touched_at`).
    pub fn next_touch(&self) -> i64 {
        self.touch_n(1)
    }

    /// The query plan of the eviction select (tests check that it uses `missions_worker_touched`).
    pub fn eviction_plan(&self) -> R<String> {
        let c = self.r()?;
        let mut st = c.prepare(&format!("EXPLAIN QUERY PLAN {EVICT_SELECT}"))?;
        let rows = st.query_map(params!["w", 1], |r| r.get::<_, String>(3))?.collect::<R<Vec<_>>>()?;
        Ok(rows.join("; "))
    }

    /// `count` consecutive values, each above every earlier one, from the clock. Returns the first.
    fn touch_n(&self, count: i64) -> i64 {
        use std::sync::atomic::Ordering;
        let now = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map_or(0, |d| d.as_micros() as i64);
        let mut previous = self.last_touch.load(Ordering::SeqCst);
        loop {
            let start = now.max(previous + 1);
            match self.last_touch.compare_exchange(previous, start + count.max(1) - 1, Ordering::SeqCst, Ordering::SeqCst) {
                Ok(_) => return start,
                Err(actual) => previous = actual,
            }
        }
    }

    /// Every mission row as `(worker, info JSON text)`, without parsing the summaries.
    pub fn missions_list_raw(&self) -> R<Vec<(String, String)>> {
        let c = self.r()?;
        let mut st = c.prepare("SELECT worker, info FROM missions ORDER BY worker, mission_id")?;
        let rows = st.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)))?;
        rows.collect()
    }

    pub fn missions_list(&self) -> R<Vec<(String, Value)>> {
        let c = self.r()?;
        let mut st = c.prepare("SELECT worker, info FROM missions ORDER BY worker, mission_id")?;
        let rows = st.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)))?;
        rows.map(|r| r.map(|(w, i)| (w, serde_json::from_str(&i).unwrap_or(Value::Null)))).collect()
    }

    // ---- events ----
    pub fn events_store(&self, batch: EventBatch<'_>) -> R<EventsOutcome> {
        let EventBatch {
            worker,
            after,
            through,
            events,
            mission_cursor,
            missions,
            replay,
            max,
        } = batch;
        // A batch that does not follow the stored cursor is refused without the write lock. The check is
        // repeated inside the transaction, which is the one that counts.
        let stored: Option<i64> = self
            .r()?
            .query_row("SELECT event_cursor FROM workers WHERE name=?", params![worker], |r| r.get(0))
            .optional()?;
        if let Some(cursor) = stored.filter(|cursor| after != *cursor as u64) {
            return Ok(EventsOutcome::Nack { expected: cursor as u64 });
        }
        let mut c = self.c()?;
        let tx = c.transaction()?;
        let (cursor, previous_mission_cursor): (i64, i64) =
            tx.query_row("SELECT event_cursor, mission_cursor FROM workers WHERE name=?", params![worker], |r| {
                Ok((r.get(0)?, r.get(1)?))
            })?;
        if after != cursor as u64 {
            return Ok(EventsOutcome::Nack { expected: cursor as u64 });
        }
        let tombstoned: std::collections::HashSet<String> = {
            let mut st = tx.prepare_cached("SELECT mission_id FROM mission_tombstones WHERE worker=?")?;
            let rows = st.query_map(params![worker], |r| r.get::<_, String>(0))?;
            rows.collect::<R<std::collections::HashSet<String>>>()?
        };
        let is_tombstoned = |value: &Value| value.get("mission_id").and_then(Value::as_str).is_some_and(|id| tombstoned.contains(id));
        let known = self.event_counts.lock().unwrap_or_else(|e| e.into_inner()).get(worker).copied();
        let known = match known {
            Some(n) => n,
            None => tx.query_row("SELECT COUNT(*) FROM events WHERE worker=?", params![worker], |r| r.get::<_, i64>(0))? as u64,
        };
        {
            let mut insert = tx.prepare_cached("INSERT OR REPLACE INTO events(worker, id, body) VALUES(?,?,?)")?;
            for e in events {
                if is_tombstoned(e) {
                    continue; // a late replication of a deleted mission; the cursor still moves past it
                }
                let id = e.get("id").and_then(Value::as_u64).unwrap_or(0) as i64;
                insert.execute(params![worker, id, e.to_string()])?;
            }
        }
        let mut inserted_missions: Vec<String> = Vec::new();
        let refused_before = if missions.is_some() { refused_count(&tx, worker)? } else { 0 };
        if let Some(missions) = missions {
            // A mission row is written only when its summary differs from the stored one: an unchanged
            // summary would otherwise dirty (and write to the log) its page on every batch.
            // A live summary is touched now. A replayed one (old, sent after a hello) is only stored: a new row takes a
            // value below every stored one, decreasing in arrival order, and a stored row keeps its place.
            let mut upsert = tx.prepare_cached(if replay {
                "INSERT INTO missions(worker, mission_id, info, touched_at) VALUES(?1, ?2, ?3, ?4) \
                 ON CONFLICT(worker, mission_id) DO UPDATE SET info=excluded.info WHERE info IS NOT excluded.info"
            } else {
                "INSERT INTO missions(worker, mission_id, info, touched_at) VALUES(?1, ?2, ?3, ?4) \
                 ON CONFLICT(worker, mission_id) DO UPDATE SET info=excluded.info, touched_at=excluded.touched_at WHERE info IS NOT excluded.info"
            })?;
            let mut replay_floor: i64 = tx.query_row("SELECT COALESCE(MIN(touched_at), 0) FROM missions WHERE worker=?", params![worker], |r| r.get(0))?;
            let mut known = tx.prepare_cached("SELECT 1 FROM missions WHERE worker=?1 AND mission_id=?2")?;
            for mission in missions {
                if let Some(id) = mission.get("id").and_then(Value::as_str) {
                    if tombstoned.contains(id) {
                        continue;
                    }
                    // Only an id that was absent before this batch is new. An update of a stored mission is never refused.
                    let is_new = !known.exists(params![worker, id])? && !inserted_missions.iter().any(|i| i == id);
                    let touch = if replay {
                        replay_floor -= 1;
                        replay_floor
                    } else {
                        self.touch_n(1)
                    };
                    upsert.execute(params![worker, id, mission.to_string(), touch])?;
                    if is_new {
                        inserted_missions.push(id.to_string());
                    }
                }
            }
        }
        let mission_notice = if missions.is_some() { enforce_mission_cap(&tx, worker, &inserted_missions, MAX_MISSIONS_PER_WORKER, refused_before)? } else { None };
        // `stale` compares the two cursors, so it must mean that mission data is really behind. A
        // batch of heartbeats from a worker that predates `mission_cursor` cannot change a mission
        // summary: when the copy was current before the batch, it stays current.
        let mission_cursor = mission_cursor.or_else(|| (previous_mission_cursor == cursor && crate::protocol::heartbeat_only(events)).then_some(through));
        // One statement for the whole worker row update: the cursors and the time live on one page.
        tx.execute(
            "UPDATE workers SET event_cursor=?1, last_event_at=?2, mission_cursor=COALESCE(?3, mission_cursor) WHERE name=?4",
            params![through as i64, crate::now(), mission_cursor.map(|m| m as i64), worker],
        )?;
        let stored = events.iter().filter(|e| !is_tombstoned(e)).count();
        let mut count = known + stored as u64;
        if count > max {
            // Retention runs in one pass once the cap is exceeded and keeps `max - max / 10` events, so a
            // worker at its cap does not delete a few of the oldest rows (and rebalance the left edge
            // of the index) in every batch. The stored count never exceeds `max`.
            let keep = max - max / 10;
            tx.execute(
                "DELETE FROM events WHERE worker=?1 AND id <= (SELECT id FROM events WHERE worker=?1 ORDER BY id DESC LIMIT 1 OFFSET ?2)",
                params![worker, keep as i64],
            )?;
            count = tx.query_row("SELECT COUNT(*) FROM events WHERE worker=?", params![worker], |r| r.get::<_, i64>(0))? as u64;
        }
        tx.commit()?;
        self.event_counts.lock().unwrap_or_else(|e| e.into_inner()).insert(worker.to_string(), count);
        Ok(EventsOutcome::Accepted { cursor: through, stored, mission_notice })
    }

    /// Record that `worker` deleted these missions: remove the coordinator's copy (summary and stored events)
    /// and keep a tombstone. Idempotent: a repeated tombstone changes nothing and is not counted again.
    /// Returns the identifiers that were tombstoned by this call for the first time.
    pub fn missions_tombstone(&self, worker: &str, mission_ids: &[String]) -> R<Vec<String>> {
        let mut c = self.c()?;
        let tx = c.transaction()?;
        let now = crate::now();
        let mut fresh = Vec::new();
        let mut removed_events = 0usize;
        for id in mission_ids {
            let added = tx.execute(
                "INSERT OR IGNORE INTO mission_tombstones(worker, mission_id, deleted_at) VALUES(?,?,?)",
                params![worker, id, now],
            )?;
            tx.execute("DELETE FROM missions WHERE worker=? AND mission_id=?", params![worker, id])?;
            tx.execute("DELETE FROM worker_refused_missions WHERE worker=? AND mission_id=?", params![worker, id])?;
            removed_events += tx.execute(
                "DELETE FROM events WHERE worker=? AND json_extract(body, '$.mission_id')=?",
                params![worker, id],
            )?;
            if added > 0 {
                fresh.push(id.clone());
            }
        }
        tx.execute("DELETE FROM mission_tombstones WHERE deleted_at < ?", params![now - TOMBSTONE_KEEP_SECS])?;
        tx.execute(
            "DELETE FROM mission_tombstones WHERE worker=?1 AND mission_id NOT IN \
             (SELECT mission_id FROM mission_tombstones WHERE worker=?1 ORDER BY deleted_at DESC, mission_id LIMIT ?2)",
            params![worker, MAX_TOMBSTONES_PER_WORKER],
        )?;
        tx.commit()?;
        if removed_events > 0 {
            let mut counts = self.event_counts.lock().unwrap_or_else(|e| e.into_inner());
            if let Some(n) = counts.get_mut(worker) {
                *n = n.saturating_sub(removed_events as u64);
            }
        }
        Ok(fresh)
    }

    pub fn mission_tombstoned(&self, worker: &str, mission_id: &str) -> R<bool> {
        self.r()?
            .query_row(
                "SELECT 1 FROM mission_tombstones WHERE worker=? AND mission_id=?",
                params![worker, mission_id],
                |_| Ok(()),
            )
            .optional()
            .map(|row| row.is_some())
    }

    /// Whether the coordinator holds a summary for exactly this mission of this worker.
    pub fn mission_known(&self, worker: &str, mission_id: &str) -> R<bool> {
        self.r()?
            .query_row(
                "SELECT 1 FROM missions WHERE worker=? AND mission_id=?",
                params![worker, mission_id],
                |_| Ok(()),
            )
            .optional()
            .map(|row| row.is_some())
    }

    pub fn events_list(&self, worker: Option<&str>, after: u64, limit: u64) -> R<Vec<Value>> {
        let c = self.r()?;
        let mut st = c.prepare("SELECT worker, id, body FROM events WHERE (?1 IS NULL OR worker=?1) AND id > ?2 ORDER BY worker, id LIMIT ?3")?;
        let rows = st.query_map(params![worker, after as i64, limit as i64], |r| {
            Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?, r.get::<_, String>(2)?))
        })?;
        rows.map(|r| r.map(|(w, id, b)| json!({"worker": w, "id": id, "event": serde_json::from_str::<Value>(&b).unwrap_or(Value::Null)})))
            .collect()
    }

    // ---- commands ----
    pub fn command_get(&self, id: &str) -> R<Option<CommandRow>> {
        self.r_after_writes()?
            .query_row(&format!("SELECT {CCOLS} FROM commands WHERE request_id=?"), params![id], command_row)
            .optional()
    }

    /// The command, only for a principal allowed to see it: `admin` reads every row, anyone else only the rows
    /// they created. A row from before schema 19 has no creator and is readable by admin only.
    pub fn command_get_visible(&self, id: &str, principal_id: &str, admin: bool) -> R<Option<CommandRow>> {
        Ok(self
            .command_get(id)?
            .filter(|row| admin || row.creator.as_deref() == Some(principal_id)))
    }

    /// The command this creator submitted with this idempotency key, if any.
    pub fn command_get_by_key(&self, creator: &str, key: &str) -> R<Option<CommandRow>> {
        self.r_after_writes()?
            .query_row(
                &format!("SELECT {CCOLS} FROM commands WHERE creator=? AND idempotency_key=?"),
                params![creator, key],
                command_row,
            )
            .optional()
    }

    /// The most recently finished command of `operation` for `worker`, if its result body is still kept.
    pub fn latest_done_command(&self, worker: &str, operation: &str) -> R<Option<CommandRow>> {
        self.r_after_writes()?
            .query_row(
                &format!("SELECT {CCOLS} FROM commands WHERE worker=? AND operation=? AND state='done' AND result IS NOT NULL ORDER BY updated_at DESC LIMIT 1"),
                params![worker, operation],
                command_row,
            )
            .optional()
    }

    /// An unfinished command of `operation` for `worker` created at or after `since`.
    pub fn open_command(&self, worker: &str, operation: &str, since: i64) -> R<Option<CommandRow>> {
        self.r_after_writes()?
            .query_row(
                &format!("SELECT {CCOLS} FROM commands WHERE worker=? AND operation=? AND state!='done' AND created_at>=? ORDER BY created_at DESC LIMIT 1"),
                params![worker, operation, since],
                command_row,
            )
            .optional()
    }

    /// The placement answer given to a create request. The key is `<creator>:<idempotency key>`.
    pub fn placement_get(&self, request_id: &str) -> R<Option<Value>> {
        let text: Option<String> = self
            .r_after_writes()?
            .query_row("SELECT value FROM meta WHERE key=?", params![format!("placement:{request_id}")], |row| row.get(0))
            .optional()?;
        Ok(text.and_then(|text| serde_json::from_str(&text).ok()))
    }

    pub fn placement_put(&self, request_id: &str, placement: &Value) -> R<()> {
        self.c()?.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES(?1,?2)",
            params![format!("placement:{request_id}"), placement.to_string()],
        )?;
        Ok(())
    }

    pub fn command_insert(&self, worker: &str, operation: &str, mutating: bool, request: &Value) -> R<InsertOutcome> {
        self.command_insert_audited(worker, operation, mutating, request, None)
    }

    /// [`Db::command_insert`] with the audit entry of a new command written in the same transaction (FIND-004):
    /// when the audit insert fails the command is not stored and the caller gets the error.
    pub fn command_insert_audited(
        &self,
        worker: &str,
        operation: &str,
        mutating: bool,
        request: &Value,
        audit: Option<(&str, &str, &str, &str)>,
    ) -> R<InsertOutcome> {
        self.command_insert_for(worker, operation, mutating, request, audit, None, None)
    }

    /// [`Db::command_insert_audited`] that records the `creator` and an optional client `idempotency_key`. A key is
    /// unique per creator: the same creator repeating it with the same request gets the original row back, with a
    /// different request a conflict; another creator's identical key is a different command.
    #[allow(clippy::too_many_arguments)]
    pub fn command_insert_for(
        &self,
        worker: &str,
        operation: &str,
        mutating: bool,
        request: &Value,
        audit: Option<(&str, &str, &str, &str)>,
        creator: Option<&str>,
        idempotency_key: Option<&str>,
    ) -> R<InsertOutcome> {
        let id = request.get("request_id").and_then(Value::as_str).unwrap_or_default().to_string();
        let request_json = request.to_string();
        if request_json.len() > MAX_COMMAND_REQUEST_BYTES {
            return Ok(InsertOutcome::RequestTooLarge);
        }
        let mut c = self.c()?;
        let tx = c.transaction()?;
        if let (Some(creator), Some(key)) = (creator, idempotency_key) {
            let by_key: Option<CommandRow> = tx
                .query_row(
                    &format!("SELECT {CCOLS} FROM commands WHERE creator=? AND idempotency_key=?"),
                    params![creator, key],
                    command_row,
                )
                .optional()?;
            if let Some(row) = by_key {
                let strip = |value: &Value| {
                    let mut value = value.clone();
                    if let Some(object) = value.as_object_mut() {
                        object.remove("request_id");
                    }
                    value
                };
                return Ok(if row.worker == worker && row.operation == operation && strip(&row.request) == strip(request) {
                    InsertOutcome::Existing(row)
                } else {
                    InsertOutcome::Conflict
                });
            }
        }
        let existing: Option<CommandRow> = tx
            .query_row(&format!("SELECT {CCOLS} FROM commands WHERE request_id=?"), params![id], command_row)
            .optional()?;
        if let Some(row) = existing {
            return Ok(if row.worker == worker && &row.request == request {
                InsertOutcome::Existing(row)
            } else {
                InsertOutcome::Conflict
            });
        }
        let (open, worker_bytes): (i64, i64) = tx.query_row(
            "SELECT COUNT(*), COALESCE(SUM(length(CAST(request AS BLOB))),0) FROM commands WHERE worker=? AND state!='done'",
            params![worker],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )?;
        let total_bytes: i64 = tx.query_row(
            "SELECT COALESCE(SUM(length(CAST(request AS BLOB))),0) FROM commands WHERE state!='done'",
            [],
            |r| r.get(0),
        )?;
        if open >= MAX_OPEN_COMMANDS_PER_WORKER
            || worker_bytes + request_json.len() as i64 > MAX_OPEN_COMMAND_BYTES_PER_WORKER
            || total_bytes + request_json.len() as i64 > MAX_OPEN_COMMAND_BYTES_TOTAL
        {
            return Ok(InsertOutcome::QueueFull);
        }
        let now = crate::now();
        tx.execute(
            "INSERT INTO commands(request_id, worker, operation, mutating, request, state, created_at, updated_at, creator, idempotency_key) VALUES(?,?,?,?,?,'pending',?,?,?,?)",
            params![id, worker, operation, mutating as i64, request_json, now, now, creator, idempotency_key],
        )?;
        let row = tx.query_row(&format!("SELECT {CCOLS} FROM commands WHERE request_id=?"), params![id], command_row)?;
        if let Some((actor, action, detail, remote)) = audit {
            let written = Self::audit_insert(&tx, actor, action, detail, remote);
            self.audit_outcome(&written);
            written?;
        }
        tx.commit()?;
        Ok(InsertOutcome::New(row))
    }

    /// Unfinished mutating commands, oldest first, for redelivery after a reconnect.
    /// Read-only commands are not redelivered: see [`Db::commands_expire_reads`].
    pub fn commands_resend(&self, worker: &str) -> R<Vec<CommandRow>> {
        let c = self.r()?;
        let mut st = c.prepare(&format!(
            "SELECT {CCOLS} FROM commands WHERE worker=? AND mutating=1 AND state IN ('pending','sent','acked') ORDER BY rowid"
        ))?;
        let rows = st.query_map(params![worker], command_row)?.collect();
        rows
    }

    /// FIND-003: unfinished mutating commands of `worker` that have not changed state for `idle_secs`
    /// (a `command` frame or its `command.result` was lost on a live connection), at most `limit`,
    /// oldest first. Each returned row's `updated_at` is moved to now, so the same command is offered
    /// again only after another `idle_secs`. The state does not change: the worker's `command.ack` and
    /// `command.result` move it as for the first delivery, and the worker answers a repeated request id
    /// from its stored outcome without repeating the effect.
    pub fn commands_stale(&self, worker: &str, idle_secs: i64, limit: i64) -> R<Vec<CommandRow>> {
        let mut c = self.c()?;
        let tx = c.transaction()?;
        let now = crate::now();
        let rows: Vec<CommandRow> = {
            let mut st = tx.prepare(&format!(
                "SELECT {CCOLS} FROM commands WHERE worker=?1 AND mutating=1 AND state IN ('pending','sent','acked') AND updated_at<=?2 ORDER BY rowid LIMIT ?3"
            ))?;
            let rows = st.query_map(params![worker, now - idle_secs, limit], command_row)?.collect::<R<_>>()?;
            rows
        };
        for row in &rows {
            tx.execute("UPDATE commands SET updated_at=?1 WHERE request_id=?2", params![now, row.request_id])?;
        }
        tx.commit()?;
        Ok(rows)
    }

    /// Finish every unfinished read-only command of `worker` with a `worker-offline` failure and
    /// return the rows. A read is only worth answering while a client waits for it; replaying a
    /// backlog of them after a reconnect sent hundreds of large results (18.6 MB in 30 s measured).
    /// The failure is the same `command.result` shape a worker sends, so a client polling the
    /// journal entry sees a normal failed read.
    /// A worker's connection ended: record the time and finish its unanswered read-only commands, in one
    /// transaction, so that a client that sees the worker offline and then reads the command sees it finished.
    pub fn worker_gone(&self, name: &str) -> R<Vec<CommandRow>> {
        let mut c = self.c()?;
        let tx = c.transaction()?;
        tx.execute("UPDATE workers SET last_seen=?, remote_address=NULL WHERE name=?", params![crate::now(), name])?;
        let done = Self::expire_reads_in(&tx, name)?;
        tx.commit()?;
        Ok(done)
    }
    pub fn commands_expire_reads(&self, worker: &str) -> R<Vec<CommandRow>> {
        let mut c = self.c()?;
        let tx = c.transaction()?;
        let done = Self::expire_reads_in(&tx, worker)?;
        tx.commit()?;
        Ok(done)
    }
    fn expire_reads_in(tx: &rusqlite::Transaction<'_>, worker: &str) -> R<Vec<CommandRow>> {
        let rows: Vec<CommandRow> = {
            let mut st = tx.prepare(&format!(
                "SELECT {CCOLS} FROM commands WHERE worker=? AND mutating=0 AND state IN ('pending','sent','acked') ORDER BY rowid"
            ))?;
            let rows = st.query_map(params![worker], command_row)?.collect::<Result<_, _>>()?;
            rows
        };
        let now = crate::now();
        let mut done = Vec::with_capacity(rows.len());
        for mut row in rows {
            let result = json!({
                "request_id": row.request_id,
                "operation": row.operation,
                "outcome": "failed",
                "error": {"code": "worker-offline", "message": "the worker disconnected before it answered this read-only command; read-only commands are not queued for an offline worker"},
            });
            tx.execute(
                "UPDATE commands SET state='done', result=?1, updated_at=?2 WHERE request_id=?3 AND state!='done'",
                params![result.to_string(), now, row.request_id],
            )?;
            row.state = "done".into();
            row.result = Some(result);
            row.updated_at = now;
            done.push(row);
        }
        Ok(done)
    }

    fn transition(&self, sql: &str, args: &[&dyn rusqlite::ToSql], id: &str) -> R<Option<CommandRow>> {
        let c = self.c()?;
        if c.execute(sql, args)? == 1 {
            c.query_row(&format!("SELECT {CCOLS} FROM commands WHERE request_id=?"), params![id], command_row)
                .optional()
        } else {
            Ok(None)
        }
    }
    pub fn command_sent(&self, id: &str) -> R<Option<CommandRow>> {
        self.transition(
            // A replayed or re-sent row keeps its state but gets a new idle clock, so the stale check does not
            // offer it again until the idle time has passed.
            "UPDATE commands SET state=CASE WHEN state='pending' THEN 'sent' ELSE state END, updated_at=?1 WHERE request_id=?2 AND state IN ('pending','sent','acked')",
            &[&crate::now(), &id],
            id,
        )
    }
    pub fn command_acked(&self, worker: &str, id: &str) -> R<Option<CommandRow>> {
        self.transition(
            "UPDATE commands SET state='acked', updated_at=?1 WHERE request_id=?2 AND worker=?3 AND state IN ('pending','sent')",
            &[&crate::now(), &id, &worker],
            id,
        )
    }
    pub fn command_done(&self, worker: &str, id: &str, result: &Value) -> R<Option<CommandRow>> {
        self.transition(
            "UPDATE commands SET state='done', result=?1, updated_at=?2 WHERE request_id=?3 AND worker=?4 AND state!='done'",
            &[&result.to_string(), &crate::now(), &id, &worker],
            id,
        )
    }

    // ---- audit and maintenance ----
    /// Record an audit entry for an action that has already taken effect. A failed write cannot undo the
    /// action, so it is logged and reported as a health fault ([`Db::audit_fault`], `/healthz`) until a later
    /// write succeeds. Callers that can still refuse the action use [`Db::audit_checked`] or the
    /// transactional variants (`command_insert_audited`) so that the action fails with the audit.
    pub fn audit(&self, actor: &str, action: &str, detail: &str, remote: &str) {
        if let Err(e) = self.audit_checked(actor, action, detail, remote) {
            eprintln!("bridge-coordinator: audit write failed for {action}: {}", error_class(&e));
        }
    }

    /// The audit write error that is still unresolved: `Some(message)` from the first failed audit write until
    /// the next successful one, `None` otherwise. Lock-free apart from the message, so `/healthz` stays cheap.
    pub fn audit_fault(&self) -> Option<String> {
        if !self.audit_failed.load(Ordering::SeqCst) {
            return None;
        }
        let last = self.audit_last_error.lock().unwrap_or_else(|p| p.into_inner()).clone();
        Some(format!(
            "audit-write-failed: {} failed write(s), last error: {last}",
            self.audit_failures.load(Ordering::SeqCst)
        ))
    }

    /// [`Db::audit_fault`] that first tries again to write an audit entry (`audit.recovered`) when a fault is
    /// recorded and the last attempt is at least [`AUDIT_RECHECK_SECS`] old, so that health follows the disk
    /// coming back even when nothing else is audited. Without a fault it does not touch the database.
    pub fn audit_fault_rechecked(&self) -> Option<String> {
        if self.audit_failed.load(Ordering::SeqCst) {
            let now = crate::now();
            let last = self.audit_last_attempt.load(Ordering::SeqCst);
            if now - last >= AUDIT_RECHECK_SECS && self.audit_last_attempt.compare_exchange(last, now, Ordering::SeqCst, Ordering::SeqCst).is_ok() {
                let _ = self.audit_checked("system", "audit.recovered", "audit writes work again after a failure", "local");
            }
        }
        self.audit_fault()
    }

    fn audit_outcome(&self, result: &R<()>) {
        match result {
            Ok(()) => self.audit_failed.store(false, Ordering::SeqCst),
            Err(e) => {
                self.audit_last_attempt.store(crate::now(), Ordering::SeqCst);
                self.audit_failures.fetch_add(1, Ordering::SeqCst);
                *self.audit_last_error.lock().unwrap_or_else(|p| p.into_inner()) = e.to_string();
                self.audit_failed.store(true, Ordering::SeqCst);
            }
        }
    }

    /// Append one entry. The caller holds an IMMEDIATE transaction, so that no other writer (this
    /// process or a command line tool) can add an entry between reading the predecessor and writing.
    pub(crate) fn audit_insert(conn: &Connection, actor: &str, action: &str, detail: &str, remote: &str) -> R<()> {
        let principal: String = conn.query_row(
            "SELECT COALESCE((SELECT id FROM principals WHERE username=?1),CASE WHEN ?1='admin' THEN 'admin' WHEN substr(?1,1,6)='token:' THEN (SELECT principal_id FROM api_tokens WHERE name=substr(?1,7)) END,'system')",
            [actor],
            |r| r.get(0),
        )?;
        let previous: Option<String> = conn
            .query_row("SELECT entry_hash FROM audit ORDER BY id DESC LIMIT 1", [], |r| r.get(0))
            .optional()?;
        let previous = previous.unwrap_or_else(|| AUDIT_GENESIS.to_string());
        let ts = crate::now();
        let hash = audit_entry_hash(&previous, ts, actor, action, detail, remote, &principal);
        conn.execute(
            "INSERT INTO audit(ts,actor,action,detail,remote,principal_id,prev_hash,entry_hash) VALUES(?,?,?,?,?,?,?,?)",
            params![ts, actor, action, detail, remote, principal, previous, hash],
        )?;
        Ok(())
    }

    pub fn audit_checked(&self, actor: &str, action: &str, detail: &str, remote: &str) -> R<()> {
        let result = self.c().and_then(|mut c| {
            let tx = c.transaction()?;
            Self::audit_insert(&tx, actor, action, detail, remote)?;
            tx.commit()
        });
        self.audit_outcome(&result);
        result
    }
    pub fn audit_list(&self, limit: i64) -> R<Vec<Value>> {
        let c = self.r()?;
        let mut st = c.prepare("SELECT ts, actor, action, detail, remote FROM audit ORDER BY id DESC LIMIT ?")?;
        let rows = st
            .query_map(params![limit], |r| {
                Ok(
                    json!({"ts": r.get::<_, i64>(0)?, "actor": r.get::<_, String>(1)?, "action": r.get::<_, String>(2)?,
            "detail": r.get::<_, String>(3)?, "remote": r.get::<_, String>(4)?}),
                )
            })?
            .collect();
        rows
    }

    /// Run `sql` (which must take `?1` = a cut-off and `?2` = the batch size) until a pass touches fewer
    /// rows than the batch. The connection mutex is held for one statement at a time.
    fn in_batches(&self, sql: &str, cutoff: i64) -> R<usize> {
        let mut total = 0;
        loop {
            let n = self.c()?.execute(sql, params![cutoff, MAINTENANCE_BATCH])?;
            total += n;
            if (n as i64) < MAINTENANCE_BATCH {
                return Ok(total);
            }
            std::thread::sleep(MAINTENANCE_PAUSE);
        }
    }

    /// Retention and housekeeping, run hourly (and once at start). Every statement is bounded: rows
    /// are removed or rewritten a batch at a time and the connection mutex is released in between, so
    /// a large backlog (for example after a replication flood) is worked off without stalling requests.
    pub fn maintenance(&self) -> R<()> {
        let now = crate::now();
        {
            let c = self.c()?;
            c.execute(
                "DELETE FROM sessions WHERE expires_at <= ?1 OR last_seen <= ?2 - CASE remember WHEN 1 THEN ?3 ELSE ?4 END",
                params![now, now, SESSION_IDLE_SECS, SESSION_IDLE_SECS_SHORT],
            )?;
            c.execute("DELETE FROM known_addrs WHERE last_success < ?", params![now - KNOWN_ADDR_SECS])?;
            c.execute("DELETE FROM webauthn_challenges WHERE expires_at <= ?", params![now])?;
            c.execute("DELETE FROM api_tokens WHERE expires_at IS NOT NULL AND expires_at <= ?", params![now])?;
        }
        self.in_batches(
            "DELETE FROM commands WHERE rowid IN (SELECT rowid FROM commands WHERE state='done' AND updated_at < ?1 LIMIT ?2)",
            now - COMPLETED_COMMAND_KEEP_SECS,
        )?;
        self.c()?
            .execute("DELETE FROM mission_tombstones WHERE deleted_at < ?", params![now - TOMBSTONE_KEEP_SECS])?;
        // Result bodies: the request/outcome row stays, the body does not. A read-only result is dropped
        // after an hour and a mutating one after a day; short results stay until the row is deleted.
        let stub = "UPDATE commands SET result=json_object('outcome', json_extract(result,'$.outcome'), 'body_dropped', 1) \
                    WHERE rowid IN (SELECT rowid FROM commands WHERE state='done' AND mutating=?3 AND updated_at < ?1 \
                    AND length(result) > ?4 AND json_extract(result,'$.body_dropped') IS NULL LIMIT ?2)";
        for (mutating, keep) in [(0_i64, READ_RESULT_KEEP_SECS), (1, MUTATING_RESULT_KEEP_SECS)] {
            loop {
                let n = self
                    .c()?
                    .execute(stub, params![now - keep, MAINTENANCE_BATCH, mutating, RESULT_STUB_ABOVE_BYTES])?;
                if (n as i64) < MAINTENANCE_BATCH {
                    break;
                }
                std::thread::sleep(MAINTENANCE_PAUSE);
            }
        }
        // Row cap on finished commands, oldest first.
        loop {
            let c = self.c()?;
            let done: i64 = c.query_row("SELECT COUNT(*) FROM commands WHERE state='done'", [], |r| r.get(0))?;
            let excess = (done - MAX_DONE_COMMANDS).min(MAINTENANCE_BATCH);
            if excess <= 0 {
                break;
            }
            c.execute(
                "DELETE FROM commands WHERE rowid IN (SELECT rowid FROM commands WHERE state='done' ORDER BY updated_at, rowid LIMIT ?1)",
                params![excess],
            )?;
            drop(c);
            std::thread::sleep(MAINTENANCE_PAUSE);
        }
        // A stored placement answer lives as long as the create command it belongs to: the age and the
        // row cap above remove the command, and its answer goes with it.
        loop {
            let n = self.c()?.execute(
                "DELETE FROM meta WHERE key IN (SELECT key FROM meta WHERE key LIKE 'placement:%' \
                 AND substr(key, 11) NOT IN (SELECT creator || ':' || idempotency_key FROM commands \
                 WHERE creator IS NOT NULL AND idempotency_key IS NOT NULL) LIMIT ?1)",
                params![MAINTENANCE_BATCH],
            )?;
            if (n as i64) < MAINTENANCE_BATCH {
                break;
            }
            std::thread::sleep(MAINTENANCE_PAUSE);
        }
        self.c()?
            .execute("DELETE FROM audit WHERE id <= (SELECT COALESCE(MAX(id),0) FROM audit) - ?", params![AUDIT_KEEP])?;
        self.shrink()
    }

    /// Return a bounded number of free pages to the file (databases created with incremental
    /// auto-vacuum only) and fold the write-ahead log back. Nothing here runs a full VACUUM.
    fn shrink(&self) -> R<()> {
        let mode: i64 = self.c()?.query_row("PRAGMA auto_vacuum", [], |r| r.get(0))?;
        if mode == 2 {
            let mut left = INCREMENTAL_VACUUM_PAGES;
            while left > 0 {
                let c = self.c()?;
                let free: i64 = c.query_row("PRAGMA freelist_count", [], |r| r.get(0))?;
                if free == 0 {
                    break;
                }
                // Each step of this pragma frees one page, so the statement is stepped to its end. The
                // mutex is held for one small chunk at a time.
                let started = std::time::Instant::now();
                let mut st = c.prepare(&format!("PRAGMA incremental_vacuum({VACUUM_CHUNK_PAGES})"))?;
                let mut rows = st.query([])?;
                while rows.next()?.is_some() {}
                report_slow_step("incremental_vacuum", started);
                drop(rows);
                drop(st);
                drop(c);
                left -= VACUUM_CHUNK_PAGES;
                std::thread::sleep(MAINTENANCE_PAUSE);
            }
        }
        let started = std::time::Instant::now();
        self.c()?.query_row("PRAGMA wal_checkpoint(PASSIVE)", [], |_| Ok(()))?;
        report_slow_step("wal_checkpoint(PASSIVE)", started);
        Ok(())
    }

    /// Free pages that the file still holds and whether it can give them back without a rebuild.
    pub fn free_space(&self) -> R<(i64, i64, bool)> {
        let c = self.r()?;
        let size: i64 = c.query_row("PRAGMA page_size", [], |r| r.get(0))?;
        let free: i64 = c.query_row("PRAGMA freelist_count", [], |r| r.get(0))?;
        let total: i64 = c.query_row("PRAGMA page_count", [], |r| r.get(0))?;
        let mode: i64 = c.query_row("PRAGMA auto_vacuum", [], |r| r.get(0))?;
        Ok((free * size, total * size, mode == 2))
    }

    /// `PRAGMA quick_check` of a database file through a read-only connection, before [`Db::open`] has set the
    /// journal mode or migrated anything: a damaged file is not written to. A missing file has no problems.
    pub fn quick_check_file(path: &Path, limit: usize) -> R<Vec<String>> {
        if !path.exists() {
            return Ok(Vec::new());
        }
        let c = Connection::open_with_flags(path, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY | rusqlite::OpenFlags::SQLITE_OPEN_NO_MUTEX)?;
        c.busy_timeout(std::time::Duration::from_secs(5))?;
        let mut st = c.prepare(&format!("PRAGMA quick_check({})", limit.max(1)))?;
        let rows: Vec<String> = st.query_map([], |r| r.get::<_, String>(0))?.collect::<R<_>>()?;
        Ok(if rows.len() == 1 && rows[0] == "ok" { Vec::new() } else { rows })
    }

    /// `PRAGMA quick_check` on the live database: the problems found (at most `limit`), empty when the
    /// file is intact. Reads every page once, so it runs at start only.
    pub fn quick_check(&self, limit: usize) -> R<Vec<String>> {
        let c = self.r()?;
        let mut st = c.prepare(&format!("PRAGMA quick_check({})", limit.max(1)))?;
        let rows: Vec<String> = st.query_map([], |r| r.get::<_, String>(0))?.collect::<R<_>>()?;
        Ok(if rows.len() == 1 && rows[0] == "ok" { Vec::new() } else { rows })
    }

    pub fn diagnostics(&self) -> R<Value> {
        let c = self.r()?;
        let pages: i64 = c.query_row("PRAGMA page_count", [], |r| r.get(0))?;
        let size: i64 = c.query_row("PRAGMA page_size", [], |r| r.get(0))?;
        let wal = std::fs::metadata(format!("{}-wal", self.path.display())).map(|m| m.len()).unwrap_or(0);
        let mut st = c.prepare("SELECT worker, state, COUNT(*) FROM commands WHERE state!='done' GROUP BY worker, state")?;
        let mut depths = serde_json::Map::new();
        for r in st.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?, r.get::<_, i64>(2)?)))? {
            let (w, s, n) = r?;
            depths.entry(w).or_insert_with(|| json!({})).as_object_mut().map(|o| o.insert(s, json!(n)));
        }
        let count = |sql: &str| c.query_row(sql, [], |r| r.get::<_, i64>(0));
        let mut warnings = Vec::new();
        let mut refused = c.prepare("SELECT worker, SUM(n), MAX(at) FROM (SELECT worker, 1 AS n, refused_at AS at FROM worker_refused_missions UNION ALL SELECT worker, extra, refused_at FROM worker_refused_overflow) GROUP BY worker ORDER BY worker")?;
        for r in refused.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?, r.get::<_, i64>(2)?)))? {
            let (w, n, at) = r?;
            warnings.push(json!({
                "code": "missions-over-cap",
                "worker": w,
                "missions_refused": n,
                "last_refused_at": at,
                "message": format!("worker {w} has more than {MAX_MISSIONS_PER_WORKER} active missions; {n} newest summaries were not indexed"),
                "fix": "finish or delete missions on that worker (llm-bridge mission delete), then reconnect it",
            }));
        }
        Ok(json!({
            "db_bytes": pages * size + wal as i64,
            "command_queue_depths": depths,
            "enrolled_workers": count("SELECT COUNT(*) FROM workers")?,
            "missions_indexed": count("SELECT COUNT(*) FROM missions")?,
            "warnings": warnings,
        }))
    }
    }
}

/// Write cost of accepting an event batch. The cost is measured as the number of frames the commit appends to the
/// write-ahead log (a frame is one page image: 4096 bytes plus a 24-byte header), read from the size of the log file.
/// Automatic checkpoints are switched off so the log only grows, and every figure is a count of pages, not time.
#[cfg(test)]
mod batch_write_cost {
    use super::*;
    use std::sync::atomic::{AtomicU64, Ordering};

    const FRAME_BYTES: u64 = 4096 + 24;
    /// Measured 9.30 frames per batch of 25 events (about 330 bytes each) below the cap, with and without the
    /// 2026-11-07 change: the mission-row skip and the retention passes do not apply to this workload.
    /// The bound fails a change that adds a page or two to every batch.
    const AVERAGE_FRAMES_BELOW_CAP: f64 = 10.5;
    /// Measured 13.40 frames per batch at the cap with retention passes; 16.62 with a delete in every batch.
    const AVERAGE_FRAMES_AT_CAP: f64 = 15.0;
    static NEXT: AtomicU64 = AtomicU64::new(0);

    struct Fixture {
        dir: PathBuf,
        db: Db,
        next_id: u64,
    }

    impl Fixture {
        fn new() -> Fixture {
            let dir = std::env::temp_dir().join(format!("bridge-batch-cost-{}-{}", std::process::id(), NEXT.fetch_add(1, Ordering::Relaxed)));
            std::fs::create_dir_all(&dir).unwrap();
            let db = Db::open(&dir.join("test.sqlite3")).unwrap();
            db.c().unwrap().pragma_update(None, "wal_autocheckpoint", 0).unwrap();
            assert!(db.worker_add("w", "hash").unwrap());
            Fixture { dir, db, next_id: 1 }
        }

        fn wal_frames(&self) -> u64 {
            let len = std::fs::metadata(self.dir.join("test.sqlite3-wal")).map(|m| m.len()).unwrap_or(0);
            len.saturating_sub(32) / FRAME_BYTES
        }

        fn events(&mut self, count: u64) -> Vec<Value> {
            let events = (0..count)
                .map(|i| {
                    let id = self.next_id + i;
                    json!({"id": id, "kind": "task-output", "mission_id": "m-0123456789abcdef", "created_at": 1_780_000_000 + id,
                           "data": {"n": id, "text": "x".repeat(200)}})
                })
                .collect();
            self.next_id += count;
            events
        }

        /// Accept one batch of `count` events and return the number of log frames the commit wrote.
        fn batch(&mut self, count: u64, max: u64, missions: Option<&[Value]>) -> u64 {
            let events = self.events(count);
            let before = self.wal_frames();
            let outcome = self
                .db
                .events_store(EventBatch {
                    worker: "w",
                    after: self.next_id - 1 - count,
                    through: self.next_id - 1,
                    events: &events,
                    mission_cursor: Some(self.next_id - 1),
                    missions,
                    replay: false,
                    max,
                })
                .unwrap();
            assert!(matches!(outcome, EventsOutcome::Accepted { .. }));
            self.wal_frames() - before
        }

        fn stored(&self) -> Vec<u64> {
            self.db
                .events_list(Some("w"), 0, 1_000_000)
                .unwrap()
                .iter()
                .map(|e| e["id"].as_u64().unwrap())
                .collect()
        }

        fn average_frames(&mut self, batches: u64, count: u64, max: u64) -> f64 {
            let total: u64 = (0..batches).map(|_| self.batch(count, max, None)).sum();
            total as f64 / batches as f64
        }
    }

    impl Drop for Fixture {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.dir);
        }
    }

    /// Production batches carry at most 25 events. Measured average per batch: see docs/distributed/benchmarks.md.
    #[test]
    fn a_production_sized_batch_writes_a_bounded_number_of_frames() {
        let mut f = Fixture::new();
        f.batch(25, 50_000, None); // the first batch also creates the first pages
        let average = f.average_frames(40, 25, 50_000);
        println!("FRAMES per batch of 25 events, below the cap: {average:.2}");
        assert!(average <= AVERAGE_FRAMES_BELOW_CAP, "{average} frames per batch");
    }

    #[test]
    fn a_batch_at_the_retention_cap_writes_a_bounded_number_of_frames() {
        let mut f = Fixture::new();
        for _ in 0..100 {
            f.batch(25, 2000, None);
        }
        assert!(f.stored().len() as u64 <= 2000);
        let average = f.average_frames(60, 25, 2000);
        println!("FRAMES per batch of 25 events, at the cap: {average:.2}");
        assert!(average <= AVERAGE_FRAMES_AT_CAP, "{average} frames per batch");
    }

    /// A batch without events that repeats a mission summary the coordinator already holds updates the worker row
    /// (cursor and time) and nothing else. SQLite counts a row it did not modify as no change, whereas the previous
    /// `INSERT OR REPLACE` rewrote the row, and its page, every time.
    #[test]
    fn an_unchanged_mission_summary_is_not_written_again() {
        let mut f = Fixture::new();
        let summary = json!({"id": "m1", "name": "n", "status": "RUNNING", "folder": "f", "updated_at": 1});
        f.batch(5, 50_000, Some(std::slice::from_ref(&summary)));
        let rows_changed = |f: &mut Fixture, summary: &Value| {
            let before = f.db.c().unwrap().total_changes();
            f.batch(0, 50_000, Some(std::slice::from_ref(summary)));
            f.db.c().unwrap().total_changes() - before
        };
        assert_eq!(rows_changed(&mut f, &summary), 1, "the worker row only");
        let changed = json!({"id": "m1", "name": "n", "status": "DONE", "folder": "f", "updated_at": 2});
        assert_eq!(rows_changed(&mut f, &changed), 2, "the worker row and the mission row");
        assert_eq!(f.db.missions_list().unwrap(), vec![("w".to_string(), changed)]);
    }

    /// Retention deletes in passes below the cap, never leaves more than the cap, and removes the oldest events first.
    #[test]
    fn retention_runs_in_passes_and_never_exceeds_the_cap() {
        let mut f = Fixture::new();
        let max = 100;
        let mut passes = 0;
        let mut previous = 0;
        for _ in 0..60 {
            f.batch(10, max, None);
            let ids = f.stored();
            assert!(ids.len() as u64 <= max, "{} events stored", ids.len());
            assert_eq!(*ids.last().unwrap(), f.next_id - 1, "the newest event is kept");
            assert!(
                ids.windows(2).all(|w| w[1] == w[0] + 1),
                "the oldest events go first, so the stored ids stay contiguous"
            );
            if ids.len() < previous {
                passes += 1;
            }
            previous = ids.len();
        }
        // 60 batches of 10 events against a cap of 100: a pass keeps 90, so one pass every second batch at most.
        assert!((20..=30).contains(&passes), "{passes} retention passes in 60 batches");
    }

    #[test]
    fn a_small_cap_is_exact() {
        let mut f = Fixture::new();
        f.batch(3, 4, None);
        f.batch(3, 4, None);
        assert_eq!(f.stored(), vec![3, 4, 5, 6]);
    }

    #[test]
    fn a_count_that_is_too_high_after_a_revoke_is_corrected_by_the_next_pass() {
        let mut f = Fixture::new();
        for _ in 0..9 {
            f.batch(10, 100, None);
        }
        assert!(f.db.worker_revoke("w").unwrap());
        assert!(f.db.worker_add("w", "hash2").unwrap());
        f.next_id = 1;
        f.batch(10, 100, None);
        f.batch(10, 100, None);
        assert_eq!(f.stored().len(), 20, "a new worker of the same name starts from an empty count");
    }
}

#[cfg(test)]
mod duplicate_key_tests {
    use super::*;

    #[test]
    fn a_second_passkey_with_the_same_id_is_a_duplicate_key() {
        let dir = std::env::temp_dir().join(format!("bridge-duplicate-key-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let db = Db::open(&dir.join("test.sqlite3")).unwrap();
        let row = PasskeyCredentialRow {
            credential_id: "c1".into(),
            principal_id: "u".into(),
            credential: "{}".into(),
            user_name: "Passkey".into(),
            created_at: 1,
            last_used: None,
            aaguid: None,
            transports: "[]".into(),
            backup_eligible: false,
            backed_up: false,
            sign_count: 0,
        };
        assert!(db.passkey_put_at_origin(&row, "https://a.example").unwrap());
        let error = db.passkey_put_at_origin(&row, "https://a.example").unwrap_err();
        assert!(is_duplicate_key(&error), "{error:?}");
        assert!(!is_duplicate_key(&busy("locked")));
        // Windows refuses to delete an open database file.
        drop(db);
        let _ = std::fs::remove_dir_all(dir);
    }
}

#[cfg(test)]
mod lock_wait_tests {
    use super::*;
    use std::sync::atomic::AtomicU64;
    use std::time::{Duration, Instant};

    static NEXT: AtomicU64 = AtomicU64::new(0);

    fn open() -> (PathBuf, Db) {
        let dir = std::env::temp_dir().join(format!("bridge-lock-wait-{}-{}", std::process::id(), NEXT.fetch_add(1, Ordering::Relaxed)));
        std::fs::create_dir_all(&dir).unwrap();
        let db = Db::open(&dir.join("test.sqlite3")).unwrap();
        (dir, db)
    }

    /// Another process (a backup run from the command line, for example) can hold the write lock of the
    /// database for a moment. A batch of events reads the worker row and then writes; it must wait for
    /// the lock as the busy timeout allows and not fail at the first write with `SQLITE_BUSY`.
    #[test]
    fn a_batch_waits_for_a_write_lock_held_by_another_connection() {
        let (dir, db) = open();
        assert!(db.worker_add("w", "hash").unwrap());
        let other = Connection::open(dir.join("test.sqlite3")).unwrap();
        other.execute_batch("BEGIN IMMEDIATE").unwrap();
        let release = std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(300));
            other.execute_batch("COMMIT").unwrap();
        });
        let events = vec![json!({"id": 1, "kind": "task-progress", "mission_id": "m1", "ts": 1})];
        let outcome = db
            .events_store(EventBatch {
                worker: "w",
                after: 0,
                through: 1,
                events: &events,
                mission_cursor: None,
                missions: None,
                replay: false,
                max: 1000,
            })
            .unwrap();
        assert!(matches!(outcome, EventsOutcome::Accepted { .. }));
        release.join().unwrap();
        let _ = std::fs::remove_dir_all(dir);
    }

    /// A lock held by another connection for longer than the busy timeout ends the wait with the typed
    /// busy error (HTTP 503 `database-busy`, which `is_busy` recognises), not with some other failure.
    #[test]
    fn a_lock_held_past_the_busy_timeout_is_a_busy_error() {
        let (dir, db) = open();
        assert!(db.worker_add("w", "hash").unwrap());
        db.c().unwrap().busy_timeout(Duration::from_millis(100)).unwrap();
        let other = Connection::open(dir.join("test.sqlite3")).unwrap();
        other.execute_batch("BEGIN IMMEDIATE").unwrap();
        let events = vec![json!({"id": 1, "kind": "task-progress", "mission_id": "m1", "ts": 1})];
        let err = db
            .events_store(EventBatch {
                worker: "w",
                after: 0,
                through: 1,
                events: &events,
                mission_cursor: None,
                missions: None,
                replay: false,
                max: 1000,
            })
            .err()
            .expect("the lock is still held");
        assert!(is_busy(&err), "{err:?}");
        other.execute_batch("ROLLBACK").unwrap();
        let _ = std::fs::remove_dir_all(dir);
    }

    /// A batch that does not follow the stored cursor is refused without the write lock.
    #[test]
    fn a_nack_does_not_need_the_write_lock() {
        let (dir, db) = open();
        assert!(db.worker_add("w", "hash").unwrap());
        let other = Connection::open(dir.join("test.sqlite3")).unwrap();
        other.execute_batch("BEGIN IMMEDIATE").unwrap();
        db.c().unwrap().busy_timeout(Duration::from_millis(50)).unwrap();
        let outcome = db
            .events_store(EventBatch {
                worker: "w",
                after: 7,
                through: 8,
                events: &[],
                mission_cursor: None,
                missions: None,
                replay: false,
                max: 1000,
            })
            .unwrap();
        assert!(matches!(outcome, EventsOutcome::Nack { expected: 0 }));
        other.execute_batch("ROLLBACK").unwrap();
        let _ = std::fs::remove_dir_all(dir);
    }

    /// One test changes the process-wide wait, so the cases run in sequence inside it.
    #[test]
    fn a_caller_waits_a_bounded_time_and_the_queue_is_bounded_and_released() {
        let (dir, db) = open();
        let db = std::sync::Arc::new(db);
        set_lock_wait(Duration::from_millis(150));
        let held = db.c().unwrap();

        // A caller behind a held connection gets a busy error after the wait, not later and not never.
        let started = Instant::now();
        let err = db.worker_disconnected("w").unwrap_err();
        let took = started.elapsed();
        assert!(is_busy(&err), "{err:?}");
        assert!(took >= Duration::from_millis(140) && took < Duration::from_secs(2), "{took:?}");

        // More waiters than the queue allows are refused at once.
        set_lock_wait(Duration::from_secs(5));
        let waiting: Vec<_> = (0..DEFAULT_MAX_LOCK_WAITERS)
            .map(|_| {
                let db = db.clone();
                std::thread::spawn(move || db.worker_disconnected("w"))
            })
            .collect();
        let deadline = Instant::now() + Duration::from_secs(5);
        while db.lock_waiting() < DEFAULT_MAX_LOCK_WAITERS {
            assert!(Instant::now() < deadline, "waiters never queued: {}", db.lock_waiting());
            std::thread::sleep(Duration::from_millis(5));
        }
        let started = Instant::now();
        let err = db.worker_disconnected("w").unwrap_err();
        assert!(
            is_busy(&err) && started.elapsed() < Duration::from_millis(500),
            "{err:?} after {:?}",
            started.elapsed()
        );

        // When the connection is released the queued callers are served and the count returns to zero.
        drop(held);
        for w in waiting {
            assert!(w.join().unwrap().is_ok());
        }
        assert_eq!(db.lock_waiting(), 0);
        assert!(db.worker_get("w").unwrap().is_none());
        db.worker_disconnected("w").unwrap();
        set_lock_wait(Duration::from_secs(3));
        a_command_read_waits_for_writes_already_under_way_but_other_reads_do_not(&db);
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn reads_proceed_while_the_writer_connection_is_held_and_see_committed_rows() {
        let (dir, db) = open();
        let held = db.c().unwrap();
        // Every read method answers at once although the writer connection is taken.
        let started = Instant::now();
        assert!(db.admin_get().unwrap().is_none());
        assert!(db.worker_get("w").unwrap().is_none());
        assert!(db.events_list(None, 0, 10).unwrap().is_empty());
        assert!(db.workers_list().unwrap().is_empty());
        assert!(db.session_get("nothing").unwrap().is_none());
        assert!(started.elapsed() < Duration::from_secs(1), "{:?}", started.elapsed());
        drop(held);
        // A write by the writer connection is visible to the next read.
        assert!(db.worker_add("w9", "hash").unwrap());
        assert!(db.worker_get("w9").unwrap().is_some());
        let _ = std::fs::remove_dir_all(dir);
    }

    /// Runs inside the test that owns the process-wide connection wait.
    fn a_command_read_waits_for_writes_already_under_way_but_other_reads_do_not(db: &std::sync::Arc<Db>) {
        let held = db.c().unwrap();
        // An ordinary read does not wait for the writer.
        assert!(db.admin_get().unwrap().is_none());
        // A command read that begins while a write is under way returns only after it has finished.
        let reader = db.clone();
        let (done_tx, done_rx) = std::sync::mpsc::channel();
        let t = std::thread::spawn(move || {
            let r = reader.command_get("nothing");
            done_tx.send(Instant::now()).unwrap();
            r
        });
        assert!(done_rx.recv_timeout(Duration::from_millis(300)).is_err(), "the command read did not wait");
        let released = Instant::now();
        drop(held);
        let returned = done_rx.recv_timeout(Duration::from_secs(5)).expect("the command read returns after the write");
        assert!(returned >= released);
        assert!(t.join().unwrap().unwrap().is_none());
        // With no write under way it does not wait at all.
        let started = Instant::now();
        assert!(db.command_get("nothing").unwrap().is_none());
        assert!(started.elapsed() < Duration::from_millis(500));
        // A write that gave up (503) does not leave the barrier waiting for it.
        set_lock_wait(Duration::from_millis(100));
        let held = db.c().unwrap();
        assert!(is_busy(&db.worker_disconnected("w").unwrap_err()));
        drop(held);
        assert!(db.command_get("nothing").unwrap().is_none());
        set_lock_wait(Duration::from_secs(3));
    }

    #[test]
    fn callers_are_served_in_the_order_they_arrived() {
        let (dir, db) = open();
        let db = std::sync::Arc::new(db);
        let held = db.c().unwrap();
        let order = std::sync::Arc::new(Mutex::new(Vec::new()));
        let mut threads = Vec::new();
        for i in 0..6 {
            let (caller, order) = (db.clone(), order.clone());
            threads.push(std::thread::spawn(move || {
                let _c = caller.c().unwrap();
                order.lock().unwrap().push(i);
            }));
            while db.lock_waiting() < i + 1 {
                std::thread::sleep(Duration::from_millis(2)); // the next caller starts after this one queued
            }
        }
        drop(held);
        for t in threads {
            t.join().unwrap();
        }
        assert_eq!(*order.lock().unwrap(), vec![0, 1, 2, 3, 4, 5]);
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn a_poisoned_connection_mutex_does_not_stop_the_database() {
        let (dir, db) = open();
        let db = std::sync::Arc::new(db);
        let poisoner = db.clone();
        let _ = std::thread::spawn(move || {
            let _guard = poisoner.c().unwrap();
            panic!("a request handler panicked while holding the connection");
        })
        .join();
        db.worker_disconnected("w").unwrap();
        assert!(db.worker_get("w").unwrap().is_none());
        let _ = std::fs::remove_dir_all(dir);
    }
}
