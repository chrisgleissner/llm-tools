//! Second factor, renewed sign-in before sensitive actions, browser sessions and the audit log.

use super::*;

/// How long a renewed sign-in permits sensitive actions.
const FRESH_SECS: i64 = 10 * 60;

/// The signed-in session a route works on.
struct Browser {
    principal_id: String,
    token_hash: String,
    remember: bool,
}

fn browser(p: &Principal) -> Result<Browser, ApiError> {
    match p {
        Principal::Session {
            principal_id,
            token_hash,
            remember,
            ..
        } => Ok(Browser {
            principal_id: principal_id.clone(),
            token_hash: token_hash.clone(),
            remember: *remember,
        }),
        _ => Err(err(StatusCode::FORBIDDEN, "session-required", "a browser session is required")),
    }
}

/// A sensitive action: a browser session that verified its credentials within the last ten minutes.
/// An API token is never enough, whatever its scopes.
pub(super) fn require_fresh(p: &Principal) -> Result<(), ApiError> {
    browser(p)?;
    match p {
        Principal::Session { fresh_auth_until, .. } if *fresh_auth_until > crate::now() => Ok(()),
        _ => Err(err(
            StatusCode::FORBIDDEN,
            "step-up-required",
            "verify your credentials again before this sensitive action",
        )),
    }
}

/// A browser session that verified a passkey within the last ten minutes (token creation, PK-009).
pub(super) fn require_passkey(p: &Principal) -> Result<(), ApiError> {
    browser(p)?;
    match p {
        Principal::Session {
            fresh_auth_until,
            fresh_auth_method,
            ..
        } if *fresh_auth_until > crate::now() && fresh_auth_method == "passkey" => Ok(()),
        _ => Err(err(
            StatusCode::FORBIDDEN,
            "passkey-step-up-required",
            "creating an API token in the browser needs a fresh passkey; without a passkey, run `bridge-coordinator token create` on the host",
        )),
    }
}

/// Password sign-in is not enough on its own under Internet exposure.
pub(super) fn password_blocked(exposure: crate::config::Exposure, totp_enabled: bool) -> bool {
    exposure == crate::config::Exposure::Internet && !totp_enabled
}

/// A second factor presented with a password.
pub(super) struct Factor {
    pub totp: Option<String>,
    pub recovery: Option<String>,
}

impl Factor {
    pub(super) fn parse(m: &Map<String, Value>) -> Result<Factor, ApiError> {
        let field = |key: &str, max: usize| match m.get(key) {
            None | Some(Value::Null) => Ok(None),
            Some(Value::String(s)) if s.len() <= max => Ok(Some(s.clone())),
            _ => Err(err(StatusCode::BAD_REQUEST, "invalid-request", format!("{key} must be a short string"))),
        };
        let factor = Factor {
            totp: field("totp_code", 16)?,
            recovery: field("recovery_code", 64)?,
        };
        if factor.totp.is_some() && factor.recovery.is_some() {
            return Err(err(StatusCode::BAD_REQUEST, "invalid-request", "provide one of totp_code and recovery_code"));
        }
        Ok(factor)
    }
}

/// `Some(used_a_recovery_code)` when the factor satisfies the principal's authenticator settings.
/// Codes are consumed, so each works once.
pub(super) async fn check_factor(st: &St, principal: &str, factor: Factor) -> Result<Option<bool>, ApiError> {
    let Some((secret, true)) = st.db.totp_get(principal)? else {
        return Ok((factor.totp.is_none() && factor.recovery.is_none()).then_some(false));
    };
    if let Some(code) = factor.totp {
        return Ok(match crate::totp::matching_step(&secret, &code, crate::now()) {
            Some(step) if st.db.totp_step_consume(principal, step)? => Some(false),
            _ => None,
        });
    }
    let Some(code) = factor.recovery else {
        return Ok(None);
    };
    let matched = matching_recovery_code(st, principal, &code).await?;
    Ok(match matched {
        Some(hash) if st.db.recovery_code_consume(principal, &hash)? => Some(true),
        _ => None,
    })
}

/// The stored hash that `code` matches. Codes made by an earlier build of this schema are stored as
/// Argon2id: they stay valid, and cost that work, until the authenticator is set up again.
async fn matching_recovery_code(st: &St, principal: &str, code: &str) -> Result<Option<String>, ApiError> {
    let code = crate::totp::normalize_recovery_code(code);
    let digest = auth::sha256_hex(&code);
    // Check the whole bounded set, so that timing does not show which code matched.
    let mut matched = None;
    for hash in st.db.recovery_code_hashes(principal)? {
        let equal = if hash.starts_with("$argon2") {
            verify_blocking(st, code.clone(), hash.clone()).await
        } else {
            auth::ct_eq(&digest, &hash)
        };
        if equal {
            matched = Some(hash);
        }
    }
    Ok(matched)
}

/// The work of checking a recovery code, without using one up: a wrong password takes as long as a
/// right one with a wrong code.
pub(super) async fn waste_factor(st: &St, principal: &str, factor: &Factor) -> Result<(), ApiError> {
    if let Some(code) = &factor.recovery {
        if st.db.totp_enabled(principal)? {
            matching_recovery_code(st, principal, code).await?;
        }
    }
    Ok(())
}

fn admin(st: &St, principal_id: &str) -> Result<(String, String), ApiError> {
    if st.db.admin_principal_id()?.as_deref() != Some(principal_id) {
        return Err(unauthorized());
    }
    st.db.admin_get()?.ok_or_else(unauthorized)
}

/// One attempt at a secret by a signed-in session, limited per principal.
fn attempt<'a>(st: &'a St, principal_id: &str) -> Result<crate::auth::Attempt<'a>, ApiError> {
    st.limiter.acquire(&[format!("verify:{principal_id}")], true).map_err(limited)
}

fn refused() -> ApiError {
    // Not 401: the session is still good, and the console treats 401 as signed out.
    err(StatusCode::FORBIDDEN, "invalid-credentials", "credentials could not be verified")
}

async fn check_password(st: &St, password: &str, phc: String) -> bool {
    password.len() <= auth::MAX_PASSWORD_LEN && verify_blocking(st, password.to_string(), phc).await
}

/// A sign-in that presented every required factor counts as a renewed sign-in for [`FRESH_SECS`].
pub(super) fn signed_in(st: &St, principal_id: &str, token_hash: &str, csrf: &str, remember: bool, method: &str) -> Result<(), ApiError> {
    st.db.session_create_for(principal_id, token_hash, csrf, remember)?;
    st.db
        .session_step_up_rotate(principal_id, token_hash, token_hash, csrf, crate::now() + FRESH_SECS, method)?;
    Ok(())
}

/// New cookie, CSRF token and session id, fresh for [`FRESH_SECS`].
fn rotate(st: &St, session: &Browser, method: &str) -> ApiResult {
    let (token, csrf) = (auth::random_token(), auth::random_token());
    let until = crate::now() + FRESH_SECS;
    let hash = auth::sha256_hex(&token);
    if !st.hub.sockets.rotate(&session.token_hash, &hash, || {
        st.db
            .session_step_up_rotate(&session.principal_id, &session.token_hash, &hash, &csrf, until, method)
    })? {
        return Err(unauthorized());
    }
    let mut response = json_ok(StatusCode::OK, json!({"csrf_token": csrf, "fresh_auth_until": until}));
    let max_age = session.remember.then_some(crate::db::SESSION_ABSOLUTE_SECS as u64);
    response
        .headers_mut()
        .insert(header::SET_COOKIE, session_cookie(&token, max_age).parse().expect("session cookie"));
    Ok(response)
}

pub(super) async fn step_up(State(st): State<St>, Authed(p, ip): Authed, body: Buffered) -> ApiResult {
    let session = browser(&p)?;
    let m = parse_body(&body.bytes)?;
    no_extra(&m, &["password", "totp_code", "recovery_code"])?;
    let password = str_field(&m, "password")?;
    let factor = Factor::parse(&m)?;
    let (username, phc) = admin(&st, &session.principal_id)?;
    let attempt = attempt(&st, &session.principal_id)?;
    if !check_password(&st, password, phc).await {
        waste_factor(&st, &session.principal_id, &factor).await?;
        attempt.fail();
        st.db.audit(&username, "session.step-up.failure", "password verification failed", &ip);
        return Err(refused());
    }
    if password_blocked(st.cfg.exposure, st.db.totp_enabled(&session.principal_id)?) {
        attempt.release();
        return Err(err(
            StatusCode::FORBIDDEN,
            "step-up-unavailable",
            "Internet exposure needs a second factor: turn on an authenticator app or use a passkey",
        ));
    }
    let Some(used_recovery) = check_factor(&st, &session.principal_id, factor).await? else {
        attempt.fail();
        st.db.audit(&username, "session.step-up.failure", "second factor verification failed", &ip);
        return Err(refused());
    };
    attempt.succeed();
    let response = rotate(&st, &session, "password")?;
    st.db
        .audit(&username, "session.step-up", if used_recovery { "recovery code" } else { "password" }, &ip);
    if used_recovery {
        security_notification(&st, &username, "recovery_code_used");
    }
    Ok(response)
}

/// Passkey step-up uses the sign-in ceremony, bound to this session instead of a sign-in ticket.
fn step_up_binding(token_hash: &str) -> String {
    format!("step-up:{token_hash}")
}

pub(super) async fn passkey_step_up_start(State(st): State<St>, Authed(p, _): Authed, headers: HeaderMap, body: Buffered) -> ApiResult {
    let session = browser(&p)?;
    let origin = webauthn_origin(&st, &headers)?;
    no_extra(&parse_body(&body.bytes)?, &[])?;
    let credentials = st
        .db
        .passkeys_for_principal(&session.principal_id)?
        .iter()
        .map(|row| serde_json::from_str(&row.credential).map_err(|_| err(StatusCode::INTERNAL_SERVER_ERROR, "internal", "stored passkey is invalid")))
        .collect::<Result<Vec<webauthn_rs::prelude::Passkey>, _>>()?;
    if credentials.is_empty() {
        return Err(err(StatusCode::NOT_FOUND, "unknown-credential", "no passkeys are registered"));
    }
    let wa = crate::passkeys::verifier(&origin)
        .map_err(|_| err(StatusCode::NOT_IMPLEMENTED, "passkeys-unavailable", "passkeys require a trusted HTTPS DNS name"))?;
    let (options, state) = crate::passkeys::begin_authentication(&wa, &credentials)
        .map_err(|_| err(StatusCode::BAD_REQUEST, "webauthn-error", "could not start passkey verification"))?;
    let challenge =
        crate::passkeys::new_challenge(crate::now()).map_err(|_| err(StatusCode::INTERNAL_SERVER_ERROR, "internal", "could not generate challenge"))?;
    let stored = crate::passkeys::StoredCeremony {
        origin,
        credential_name: None,
        state,
    };
    let row = crate::db::WebauthnChallengeRow {
        principal_id: session.principal_id,
        binding: step_up_binding(&session.token_hash),
        kind: "authentication".into(),
        state: serde_json::to_string(&stored).map_err(|_| err(StatusCode::INTERNAL_SERVER_ERROR, "internal", "could not store ceremony"))?,
        expires_at: challenge.expires_at,
    };
    st.db.webauthn_challenge_put(&challenge.id, &row)?;
    Ok(json_ok(StatusCode::OK, json!({"challenge_id": challenge.id, "options": options})))
}

pub(super) async fn passkey_step_up_finish(State(st): State<St>, Authed(p, ip): Authed, headers: HeaderMap, body: Buffered) -> ApiResult {
    let session = browser(&p)?;
    let origin = webauthn_origin(&st, &headers)?;
    let body: AssertFinishBody = serde_json::from_value(Value::Object(parse_body(&body.bytes)?))
        .map_err(|_| err(StatusCode::BAD_REQUEST, "invalid-request", "challenge_id and credential are required"))?;
    let (username, _) = admin(&st, &session.principal_id)?;
    let Some(row) = st.db.webauthn_challenge_take(
        &body.challenge_id,
        &session.principal_id,
        &step_up_binding(&session.token_hash),
        "authentication",
    )?
    else {
        return Err(err(
            StatusCode::GONE,
            "challenge-expired",
            "challenge is expired, consumed or bound to another session",
        ));
    };
    if let Err(error) = verify_passkey_assertion(&st, &session.principal_id, &origin, &row.state, &body.credential) {
        st.db
            .audit(&username, "session.step-up.failure", "passkey assertion could not be verified", &ip);
        // Not 401: the session is still good, and the console treats 401 as signed out.
        return Err(match error.status {
            StatusCode::UNAUTHORIZED => ApiError {
                status: StatusCode::FORBIDDEN,
                ..error
            },
            _ => error,
        });
    }
    let response = rotate(&st, &session, "passkey")?;
    st.db.audit(&username, "session.step-up", "passkey", &ip);
    Ok(response)
}

/// A credential handle as registration stores it: unpadded base64url.
fn passkey_id(id: &str) -> Result<&str, ApiError> {
    let valid = !id.is_empty() && id.len() <= 1024 && id.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_');
    valid
        .then_some(id)
        .ok_or_else(|| err(StatusCode::BAD_REQUEST, "invalid-request", "passkey id is invalid"))
}

pub(super) async fn rename_passkey(State(st): State<St>, Authed(p, ip): Authed, Path(id): Path<String>, body: Buffered) -> ApiResult {
    require_fresh(&p)?;
    let session = browser(&p)?;
    let m = parse_body(&body.bytes)?;
    no_extra(&m, &["name"])?;
    let name = str_field(&m, "name")?;
    let name = name.trim();
    if name.is_empty() || name.len() > 64 || name.chars().any(char::is_control) {
        return Err(err(
            StatusCode::BAD_REQUEST,
            "invalid-request",
            "passkey name must be 1-64 printable characters",
        ));
    }
    let (username, _) = admin(&st, &session.principal_id)?;
    if !st.db.passkey_rename(&session.principal_id, passkey_id(&id)?, name)? {
        return Err(err(StatusCode::NOT_FOUND, "not-found", "passkey not found"));
    }
    st.db.audit(&username, "passkey.renamed", "", &ip);
    Ok(json_ok(StatusCode::OK, json!({"ok": true})))
}

pub(super) async fn remove_passkey(State(st): State<St>, Authed(p, ip): Authed, Path(id): Path<String>) -> ApiResult {
    require_fresh(&p)?;
    let session = browser(&p)?;
    let (username, _) = admin(&st, &session.principal_id)?;
    // Internet exposure does not start without a passkey, whatever other factor is set up.
    let keep_last = st.cfg.exposure == crate::config::Exposure::Internet;
    match st.db.passkey_remove(&session.principal_id, passkey_id(&id)?, keep_last)? {
        crate::db_account::Removal::NotFound => return Err(err(StatusCode::NOT_FOUND, "not-found", "passkey not found")),
        crate::db_account::Removal::Last => {
            st.db.audit(&username, "passkey.removal.denied", "last passkey under Internet exposure", &ip);
            return Err(err(
                StatusCode::CONFLICT,
                "last-sign-in-method",
                "Internet exposure needs a passkey: register another one before removing this one",
            ));
        }
        crate::db_account::Removal::Removed => {}
    }
    st.db.audit(&username, "passkey.removed", "", &ip);
    security_notification(&st, &username, "passkey_removed");
    Ok(json_ok(StatusCode::OK, json!({"ok": true})))
}

pub(super) async fn totp_enroll(State(st): State<St>, Authed(p, ip): Authed, body: Buffered) -> ApiResult {
    let session = browser(&p)?;
    let m = parse_body(&body.bytes)?;
    no_extra(&m, &["current_password"])?;
    let (username, phc) = admin(&st, &session.principal_id)?;
    let attempt = attempt(&st, &session.principal_id)?;
    if !check_password(&st, str_field(&m, "current_password")?, phc).await {
        attempt.fail();
        st.db.audit(&username, "totp.enrollment.failure", "current password did not verify", &ip);
        return Err(refused());
    }
    attempt.release();
    let secret = crate::totp::new_secret();
    if !st.db.totp_pending_set(&session.principal_id, &secret)? {
        return Err(err(
            StatusCode::CONFLICT,
            "totp-already-enabled",
            "turn the authenticator off before setting up another",
        ));
    }
    st.db.audit(&username, "totp.enrollment.started", "", &ip);
    Ok(json_ok(
        StatusCode::OK,
        json!({"secret": secret, "otpauth_uri": crate::totp::otpauth_uri(&username, &secret)}),
    ))
}

pub(super) async fn totp_confirm(State(st): State<St>, Authed(p, ip): Authed, body: Buffered) -> ApiResult {
    let session = browser(&p)?;
    let m = parse_body(&body.bytes)?;
    no_extra(&m, &["code"])?;
    let code = str_field(&m, "code")?;
    let (username, _) = admin(&st, &session.principal_id)?;
    let secret = match st.db.totp_get(&session.principal_id)? {
        Some((secret, false)) => secret,
        Some(_) => return Err(err(StatusCode::CONFLICT, "totp-already-enabled", "the authenticator is already on")),
        None => return Err(err(StatusCode::CONFLICT, "totp-enrollment-missing", "start the setup first")),
    };
    let attempt = attempt(&st, &session.principal_id)?;
    let Some(step) = crate::totp::matching_step(&secret, code, crate::now()) else {
        attempt.fail();
        st.db.audit(&username, "totp.enrollment.failure", "invalid verification code", &ip);
        return Err(err(StatusCode::FORBIDDEN, "invalid-mfa-code", "invalid verification code"));
    };
    attempt.release();
    let codes: Vec<String> = (0..crate::totp::RECOVERY_CODES).map(|_| crate::totp::new_recovery_code()).collect();
    let hashes: Vec<String> = codes.iter().map(|code| auth::sha256_hex(&crate::totp::normalize_recovery_code(code))).collect();
    if !st.db.totp_enable(&session.principal_id, &secret, step, &hashes, &session.token_hash)? {
        return Err(err(StatusCode::CONFLICT, "totp-enrollment-missing", "the setup changed; start it again"));
    }
    st.hub.sockets.sweep(&st.db);
    st.db.audit(&username, "totp.enabled", "recovery codes generated", &ip);
    security_notification(&st, &username, "totp_enabled");
    Ok(json_ok(StatusCode::OK, json!({"recovery_codes": codes})))
}

pub(super) async fn totp_disable(State(st): State<St>, Authed(p, ip): Authed, body: Buffered) -> ApiResult {
    let session = browser(&p)?;
    let m = parse_body(&body.bytes)?;
    no_extra(&m, &["current_password", "code"])?;
    let code = str_field(&m, "code")?;
    let (username, phc) = admin(&st, &session.principal_id)?;
    let Some((secret, true)) = st.db.totp_get(&session.principal_id)? else {
        return Err(err(StatusCode::CONFLICT, "totp-not-enabled", "the authenticator is not on"));
    };
    let attempt = attempt(&st, &session.principal_id)?;
    let verified = check_password(&st, str_field(&m, "current_password")?, phc).await
        && match crate::totp::matching_step(&secret, code, crate::now()) {
            Some(step) => st.db.totp_step_consume(&session.principal_id, step)?,
            None => false,
        };
    if !verified {
        attempt.fail();
        st.db.audit(&username, "totp.disable.failure", "password or code did not verify", &ip);
        return Err(refused());
    }
    attempt.succeed();
    st.db.totp_disable(&session.principal_id)?;
    st.db.audit(&username, "totp.disabled", "recovery codes deleted", &ip);
    security_notification(&st, &username, "totp_disabled");
    Ok(json_ok(StatusCode::OK, json!({"ok": true})))
}

pub(super) async fn list_sessions(State(st): State<St>, Authed(p, _): Authed) -> ApiResult {
    let session = browser(&p)?;
    let sessions = st.db.session_list(&session.principal_id, &session.token_hash)?;
    Ok(json_ok(StatusCode::OK, json!({"sessions": sessions})))
}

pub(super) async fn revoke_session(State(st): State<St>, Authed(p, ip): Authed, Path(id): Path<String>) -> ApiResult {
    let session = browser(&p)?;
    let Some(revoked) = st.db.session_revoke(&session.principal_id, &id)? else {
        return Err(err(StatusCode::NOT_FOUND, "not-found", "session not found"));
    };
    st.hub.sockets.sweep(&st.db);
    st.db.audit(&p.actor(), "session.revoke", &format!("session {}", clean(&id)), &ip);
    let mut response = json_ok(StatusCode::OK, json!({"ok": true}));
    if revoked == session.token_hash {
        response
            .headers_mut()
            .insert(header::SET_COOKIE, session_cookie("", Some(0)).parse().expect("cookie"));
    }
    Ok(response)
}

pub(super) async fn audit_log(State(st): State<St>, _admin: Authed, Query(q): Query<HashMap<String, String>>) -> ApiResult {
    if q.keys().any(|key| !["limit", "cursor"].contains(&key.as_str())) {
        return Err(err(StatusCode::BAD_REQUEST, "invalid-request", "unknown query parameter"));
    }
    let limit = match q.get("limit").map_or(Ok(100), |v| v.parse::<i64>()) {
        Ok(limit @ 1..=500) => limit,
        _ => return Err(err(StatusCode::BAD_REQUEST, "invalid-request", "limit must be an integer from 1 to 500")),
    };
    let before = match q.get("cursor") {
        Some(cursor) => Some(
            crate::cursor::read(&st.cursor_key, "audit", "", cursor)
                .ok()
                .and_then(|id| i64::try_from(id).ok())
                .ok_or_else(|| err(StatusCode::BAD_REQUEST, "invalid-cursor", "cursor is invalid"))?,
        ),
        None => None,
    };
    let mut entries = st.db.audit_page(before, limit + 1)?;
    let more = entries.len() as i64 > limit;
    entries.truncate(limit as usize);
    let next_cursor = entries
        .last()
        .filter(|_| more)
        .and_then(|e| e["id"].as_u64())
        .map(|id| crate::cursor::issue(&st.cursor_key, "audit", "", id as usize));
    Ok(json_ok(
        StatusCode::OK,
        json!({"entries": entries, "chain_valid": st.db.audit_chain_valid()?, "next_cursor": next_cursor}),
    ))
}
