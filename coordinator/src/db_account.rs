//! Second factors, browser session management and the audit log reader.

use crate::db::{session_policy, Db, PasskeyCredentialRow};

/// What [`Db::passkey_remove`] did.
pub enum Removal {
    Removed,
    NotFound,
    /// It is the only passkey and the caller asked to keep one.
    Last,
}
use rusqlite::{params, OptionalExtension, Result as R};
use serde_json::{json, Value};

impl Db {
    crate::db::offload_impl! {
    /// Whether the session or API token is still there and unexpired. Reads only.
    pub fn credential_alive(&self, credential: &crate::sockets::Credential) -> R<bool> {
        let now = crate::now();
        let c = self.r()?;
        match credential {
            crate::sockets::Credential::Session(hash) => c.query_row(
                "SELECT EXISTS(SELECT 1 FROM sessions WHERE token_hash=?1 AND expires_at>?2 \
                 AND last_seen > CASE remember WHEN 1 THEN ?3 ELSE ?4 END)",
                params![hash, now, now - session_policy(true).0, now - session_policy(false).0],
                |r| r.get(0),
            ),
            crate::sockets::Credential::Token(hash) => c.query_row(
                "SELECT EXISTS(SELECT 1 FROM api_tokens WHERE token_hash=?1 AND (expires_at IS NULL OR expires_at>?2))",
                params![hash, now],
                |r| r.get(0),
            ),
        }
    }

    /// `(secret, enabled)` of the principal's authenticator, if one was started.
    pub fn totp_get(&self, principal: &str) -> R<Option<(String, bool)>> {
        self.r()?
            .query_row("SELECT secret,enabled FROM totp_auth WHERE principal_id=?", [principal], |r| Ok((r.get(0)?, r.get(1)?)))
            .optional()
    }

    pub fn totp_enabled(&self, principal: &str) -> R<bool> {
        Ok(self.totp_get(principal)?.is_some_and(|(_, enabled)| enabled))
    }

    /// Store a secret that is not active yet. An active one is not replaced.
    pub fn totp_pending_set(&self, principal: &str, secret: &str) -> R<bool> {
        Ok(self.c()?.execute(
            "INSERT INTO totp_auth(principal_id,secret,enabled) VALUES(?1,?2,0) \
             ON CONFLICT(principal_id) DO UPDATE SET secret=excluded.secret WHERE enabled=0",
            params![principal, secret],
        )? == 1)
    }

    /// Activate the pending secret and replace the recovery codes, if the pending secret is still `secret`.
    pub fn totp_enable(&self, principal: &str, secret: &str, step: i64, hashes: &[String], keep_session: &str) -> R<bool> {
        let mut c = self.c()?;
        let tx = c.transaction()?;
        if tx.execute(
            "UPDATE totp_auth SET enabled=1,last_step=?1 WHERE principal_id=?2 AND secret=?3 AND enabled=0",
            params![step, principal, secret],
        )? != 1
        {
            return Ok(false);
        }
        tx.execute("DELETE FROM recovery_codes WHERE principal_id=?", [principal])?;
        for hash in hashes {
            tx.execute("INSERT INTO recovery_codes(principal_id,code_hash) VALUES(?,?)", params![principal, hash])?;
        }
        // Sessions and verifications made before there was a second factor do not carry over.
        tx.execute("DELETE FROM sessions WHERE principal_id=?1 AND token_hash<>?2", params![principal, keep_session])?;
        tx.execute(
            "UPDATE sessions SET fresh_auth_until=0, fresh_auth_method='' WHERE principal_id=?1 AND fresh_auth_method<>'passkey'",
            [principal],
        )?;
        tx.commit()?;
        Ok(true)
    }

    /// Use a code's time step once: false when this or a later step was used before.
    pub fn totp_step_consume(&self, principal: &str, step: i64) -> R<bool> {
        Ok(self.c()?.execute(
            "UPDATE totp_auth SET last_step=?1 WHERE principal_id=?2 AND enabled=1 AND last_step<?1",
            params![step, principal],
        )? == 1)
    }

    pub fn totp_disable(&self, principal: &str) -> R<()> {
        let mut c = self.c()?;
        let tx = c.transaction()?;
        tx.execute("DELETE FROM totp_auth WHERE principal_id=?", [principal])?;
        tx.execute("DELETE FROM recovery_codes WHERE principal_id=?", [principal])?;
        tx.commit()
    }

    pub fn recovery_code_hashes(&self, principal: &str) -> R<Vec<String>> {
        let c = self.r()?;
        let mut stmt = c.prepare("SELECT code_hash FROM recovery_codes WHERE principal_id=?")?;
        let rows = stmt.query_map([principal], |r| r.get(0))?.collect();
        rows
    }

    pub fn recovery_code_consume(&self, principal: &str, hash: &str) -> R<bool> {
        Ok(self.c()?.execute("DELETE FROM recovery_codes WHERE principal_id=? AND code_hash=?", params![principal, hash])? == 1)
    }

    /// Give the session new credentials and mark it freshly verified until `fresh_until`. The old
    /// cookie, CSRF token and public id stop working in the same statement.
    pub fn session_step_up_rotate(&self, principal: &str, old_hash: &str, new_hash: &str, csrf: &str, fresh_until: i64, method: &str) -> R<bool> {
        Ok(self.c()?.execute(
            "UPDATE sessions SET token_hash=?1,csrf=?2,session_id=?3,fresh_auth_until=?4,fresh_auth_method=?5 \
             WHERE principal_id=?6 AND token_hash=?7 AND expires_at>?8",
            params![new_hash, csrf, crate::totp::new_public_id(), fresh_until, method, principal, old_hash, crate::now()],
        )? == 1)
    }

    /// The principal's live sessions, most recently used first. No cookie or CSRF material.
    pub fn session_list(&self, principal: &str, current_hash: &str) -> R<Vec<Value>> {
        let now = crate::now();
        let c = self.r()?;
        let mut stmt = c.prepare(
            "SELECT session_id,created_at,last_seen,expires_at,remember,token_hash=?2 FROM sessions \
             WHERE principal_id=?1 AND expires_at>?3 AND last_seen > CASE remember WHEN 1 THEN ?4 ELSE ?5 END \
             ORDER BY last_seen DESC,session_id LIMIT 100",
        )?;
        let rows = stmt
            .query_map(
                params![principal, current_hash, now, now - session_policy(true).0, now - session_policy(false).0],
                |r| {
                    Ok(json!({
                        "id": r.get::<_, String>(0)?,
                        "created_at": r.get::<_, i64>(1)?,
                        "last_seen": r.get::<_, i64>(2)?,
                        "expires_at": r.get::<_, i64>(3)?,
                        "remember": r.get::<_, bool>(4)?,
                        "current": r.get::<_, bool>(5)?,
                    }))
                },
            )?
            .collect();
        rows
    }

    /// Delete one of the principal's sessions; returns its token hash.
    pub fn session_revoke(&self, principal: &str, session_id: &str) -> R<Option<String>> {
        self.c()?
            .query_row(
                "DELETE FROM sessions WHERE principal_id=?1 AND session_id=?2 RETURNING token_hash",
                params![principal, session_id],
                |r| r.get(0),
            )
            .optional()
    }

    pub fn passkey_rename(&self, principal: &str, credential_id: &str, name: &str) -> R<bool> {
        Ok(self.c()?.execute(
            "UPDATE passkeys SET user_name=?1 WHERE principal_id=?2 AND credential_id=?3",
            params![name, principal, credential_id],
        )? == 1)
    }

    pub fn passkey_remove(&self, principal: &str, credential_id: &str, keep_last: bool) -> R<Removal> {
        let mut c = self.c()?;
        let tx = c.transaction()?;
        if tx.execute("DELETE FROM passkeys WHERE principal_id=?1 AND credential_id=?2", params![principal, credential_id])? == 0 {
            return Ok(Removal::NotFound);
        }
        let left: i64 = tx.query_row("SELECT COUNT(*) FROM passkeys WHERE principal_id=?", [principal], |r| r.get(0))?;
        if keep_last && left == 0 {
            return Ok(Removal::Last); // dropping the transaction keeps the passkey
        }
        tx.commit()?;
        Ok(Removal::Removed)
    }

    /// The next passkey registered at `origin` within ten minutes replaces all others.
    pub fn passkey_replacement_allow(&self, origin: &str) -> R<()> {
        self.c()?.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES('passkey_replacement',?)",
            [format!("{} {origin}", crate::now() + 600)],
        )?;
        Ok(())
    }

    pub fn passkey_replacement_pending(&self, origin: &str) -> R<bool> {
        let value: Option<String> = self
            .r()?
            .query_row("SELECT value FROM meta WHERE key='passkey_replacement'", [], |r| r.get(0))
            .optional()?;
        Ok(value.as_deref().and_then(|v| v.split_once(' ')).is_some_and(|(until, allowed)| {
            allowed == origin && until.parse::<i64>().is_ok_and(|until| until > crate::now())
        }))
    }

    /// Store `row` as the only passkey and bind `origin`, in one transaction.
    pub fn passkey_replace_all(&self, row: &PasskeyCredentialRow, origin: &str) -> R<()> {
        let mut c = self.c()?;
        let tx = c.transaction()?;
        tx.execute("DELETE FROM passkeys WHERE principal_id=?", [&row.principal_id])?;
        tx.execute(
            "INSERT INTO auth_policy(principal_id,passkey_origin) VALUES(?,?) ON CONFLICT(principal_id) DO UPDATE SET passkey_origin=excluded.passkey_origin",
            params![row.principal_id, origin],
        )?;
        tx.execute(
            "INSERT INTO passkeys(credential_id,principal_id,credential,user_name,created_at,last_used,aaguid,transports,backup_eligible,backed_up,sign_count) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            params![row.credential_id,row.principal_id,row.credential,row.user_name,row.created_at,row.last_used,row.aaguid,row.transports,row.backup_eligible as i64,row.backed_up as i64,row.sign_count],
        )?;
        tx.execute("DELETE FROM meta WHERE key='passkey_replacement'", [])?;
        tx.commit()
    }

    /// `admin reset-passkeys`: remove every passkey and its address binding, and sign out every browser.
    pub fn admin_reset_passkeys(&self) -> R<usize> {
        let mut c = self.c()?;
        let tx = c.transaction()?;
        let removed = tx.execute("DELETE FROM passkeys", [])?;
        tx.execute("UPDATE auth_policy SET passkey_origin=NULL", [])?;
        tx.execute("DELETE FROM webauthn_challenges", [])?;
        tx.execute("DELETE FROM meta WHERE key='passkey_replacement'", [])?;
        tx.execute("DELETE FROM sessions", [])?;
        Db::audit_insert(&tx, "cli", "passkeys.reset", &format!("{removed} passkey(s) removed; all sessions deleted"), "local")?;
        tx.commit()?;
        Ok(removed)
    }

    /// Entries older than id `before` (all when `None`), newest first.
    pub fn audit_page(&self, before: Option<i64>, limit: i64) -> R<Vec<Value>> {
        let c = self.r()?;
        let mut stmt = c.prepare(
            "SELECT id,ts,actor,action,detail,remote,principal_id,prev_hash,entry_hash FROM audit \
             WHERE id<?1 ORDER BY id DESC LIMIT ?2",
        )?;
        let rows = stmt
            .query_map(params![before.unwrap_or(i64::MAX), limit], |r| {
                Ok(json!({
                    "id": r.get::<_, i64>(0)?, "ts": r.get::<_, i64>(1)?, "actor": r.get::<_, String>(2)?,
                    "action": r.get::<_, String>(3)?, "detail": r.get::<_, String>(4)?, "remote": r.get::<_, String>(5)?,
                    "principal_id": r.get::<_, String>(6)?, "prev_hash": r.get::<_, String>(7)?, "entry_hash": r.get::<_, String>(8)?,
                }))
            })?
            .collect();
        rows
    }

    /// Every retained entry hashes to its stored value and names its predecessor's. Retention removes
    /// the oldest entries, so the first retained one is trusted for its predecessor.
    pub fn audit_chain_valid(&self) -> R<bool> {
        let c = self.r()?;
        let mut stmt = c.prepare("SELECT ts,actor,action,detail,remote,principal_id,prev_hash,entry_hash FROM audit ORDER BY id")?;
        let mut rows = stmt.query([])?;
        let mut previous: Option<String> = None;
        while let Some(r) = rows.next()? {
            let text = |i| r.get::<_, String>(i);
            let (prev, stored) = (text(6)?, text(7)?);
            let actual = crate::db::audit_entry_hash(&prev, r.get(0)?, &text(1)?, &text(2)?, &text(3)?, &text(4)?, &text(5)?);
            if actual != stored || previous.is_some_and(|p| p != prev) {
                return Ok(false);
            }
            previous = Some(stored);
        }
        Ok(true)
    }
    }
}
