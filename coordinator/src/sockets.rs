//! Browser sockets (`/stream`, `/terminal`) end with the session or API token that opened them.
//!
//! A socket is authorised at the upgrade, so it is registered here under its credential. [`Sockets::sweep`]
//! closes the ones whose credential is gone, right after a request that ends one; each socket also asks
//! [`SocketGuard::alive`] on its ping tick, which finds the changes made by a command on the host.

use crate::db::Db;
use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use tokio::sync::watch;

/// The database key of what authorised a socket.
#[derive(Clone, PartialEq, Eq)]
pub enum Credential {
    /// `sessions.token_hash`; a step-up replaces it, and [`Sockets::rotate`] follows.
    Session(String),
    /// `api_tokens.token_hash`.
    Token(String),
}

#[derive(Default)]
pub struct Sockets {
    next: AtomicU64,
    open: Mutex<HashMap<u64, (Credential, watch::Sender<bool>)>>,
}

/// One registered socket; dropping it removes the registration.
pub struct SocketGuard {
    sockets: Arc<Sockets>,
    id: u64,
    /// Changes once, when the credential ended.
    pub ended: watch::Receiver<bool>,
}

/// A database that does not answer leaves the socket open; the next tick asks again.
fn gone(db: &Db, credential: &Credential) -> bool {
    matches!(db.credential_alive(credential), Ok(false))
}

impl Sockets {
    pub fn register(self: &Arc<Self>, credential: Credential) -> SocketGuard {
        let id = self.next.fetch_add(1, Ordering::Relaxed);
        let (tx, ended) = watch::channel(false);
        self.open.lock().expect("socket registry").insert(id, (credential, tx));
        SocketGuard {
            sockets: self.clone(),
            id,
            ended,
        }
    }

    /// Tell every socket whose credential is gone to close.
    pub fn sweep(&self, db: &Db) {
        for (credential, tx) in self.open.lock().expect("socket registry").values() {
            if gone(db, credential) {
                let _ = tx.send(true);
            }
        }
    }

    /// Run `replace`, which gives a session a new token hash, and move its sockets to it. The lock is held
    /// across both, so no tick sees the old hash gone and the sockets not yet moved.
    pub fn rotate<E>(&self, old: &str, new: &str, replace: impl FnOnce() -> Result<bool, E>) -> Result<bool, E> {
        let mut open = self.open.lock().expect("socket registry");
        let replaced = replace()?;
        if replaced {
            for (credential, _) in open.values_mut() {
                if matches!(credential, Credential::Session(hash) if hash == old) {
                    *credential = Credential::Session(new.to_string());
                }
            }
        }
        Ok(replaced)
    }
}

impl SocketGuard {
    /// False once the session or token is gone or expired.
    pub fn alive(&self, db: &Db) -> bool {
        let open = self.sockets.open.lock().expect("socket registry");
        !*self.ended.borrow() && open.get(&self.id).is_some_and(|(credential, _)| !gone(db, credential))
    }
}

impl Drop for SocketGuard {
    fn drop(&mut self) {
        self.sockets.open.lock().expect("socket registry").remove(&self.id);
    }
}
