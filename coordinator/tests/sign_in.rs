//! Authenticator app and recovery codes, renewed sign-in, browser sessions, the audit chain and the upgrade to them.
mod common;

use bridge_coordinator::db::{Db, PasskeyCredentialRow};
use bridge_coordinator::{db_path, now, totp};
use common::*;
use reqwest::Method;
use serde_json::{json, Value};

/// A code the server accepts: `ahead` steps from now, as each step works once.
fn code(secret: &str, ahead: i64) -> String {
    totp::code(secret, now() + 30 * ahead).unwrap()
}

/// Turn the authenticator on through the API; returns the secret and the recovery codes.
async fn enable_totp(api: &Api) -> (String, Vec<String>) {
    let (status, body) = api.post("/api/v1/auth/totp/enroll", json!({"current_password": PASSWORD})).await;
    assert_eq!(status, 200, "{body}");
    let secret = body["secret"].as_str().unwrap().to_string();
    assert!(body["otpauth_uri"].as_str().unwrap().starts_with("otpauth://totp/"));
    let (status, body) = api.post("/api/v1/auth/totp/confirm", json!({"code": code(&secret, -1)})).await;
    assert_eq!(status, 200, "{body}");
    let codes = body["recovery_codes"]
        .as_array()
        .unwrap()
        .iter()
        .map(|c| c.as_str().unwrap().to_string())
        .collect();
    (secret, codes)
}

async fn sign_in(env: &Env, extra: Value) -> (u16, Value) {
    let api = env.api();
    let mut body = json!({"username": "admin", "password": PASSWORD});
    for (key, value) in extra.as_object().unwrap() {
        body[key] = value.clone();
    }
    api.send(api.bare(Method::POST, "/api/v1/auth/login").json(&body)).await
}

#[tokio::test(flavor = "multi_thread")]
async fn with_an_authenticator_the_password_alone_is_refused_and_each_code_works_once() {
    let env = boot().await;
    let api = env.admin().await;
    let (secret, recovery) = enable_totp(&api).await;
    assert_eq!(recovery.len(), totp::RECOVERY_CODES);
    assert_eq!(api.get("/api/v1/auth/state").await.1["totp_enabled"], true);

    let wrong_password = env.api();
    let wrong = wrong_password
        .send(
            wrong_password
                .bare(Method::POST, "/api/v1/auth/login")
                .json(&json!({"username": "admin", "password": "not the password at all"})),
        )
        .await;
    let missing = sign_in(&env, json!({})).await;
    assert_eq!(
        (missing.0, &missing.1["error"]),
        (wrong.0, &wrong.1["error"]),
        "a missing code answers like a wrong password"
    );
    assert_eq!(missing.0, 401);

    let next = code(&secret, 1);
    assert_eq!(sign_in(&env, json!({"totp_code": next})).await.0, 200);
    assert_eq!(sign_in(&env, json!({"totp_code": next})).await.0, 401, "a used code is refused");
    let one = recovery[0].to_lowercase().replace('-', "");
    assert_eq!(sign_in(&env, json!({"recovery_code": one})).await.0, 200);
    assert_eq!(sign_in(&env, json!({"recovery_code": recovery[0]})).await.0, 401, "a recovery code works once");
    let (_, notices) = api.get("/api/v1/security/notifications").await;
    let categories: Vec<&str> = notices["notifications"]
        .as_array()
        .unwrap()
        .iter()
        .filter_map(|n| n["category"].as_str())
        .collect();
    assert!(
        categories.contains(&"totp_enabled") && categories.contains(&"recovery_code_used"),
        "{categories:?}"
    );
    env.stop().await;
}

#[tokio::test(flavor = "multi_thread")]
async fn sensitive_actions_need_a_renewed_sign_in_that_replaces_the_session_credentials() {
    let env = boot().await;
    let _setup = env.admin().await;
    let mut api = env.api();
    assert_eq!(api.login("admin", PASSWORD).await, 200);
    let (status, body) = api.post("/api/v1/workers", json!({"name": "w"})).await;
    assert_eq!((status, body["code"].as_str()), (403, Some("step-up-required")), "{body}");
    assert_eq!(
        api.post("/api/v1/auth/step-up", json!({"password": "not the password at all"})).await.1["code"],
        "invalid-credentials"
    );

    let response = api
        .rb(Method::POST, "/api/v1/auth/step-up")
        .json(&json!({"password": PASSWORD}))
        .send()
        .await
        .unwrap();
    assert_eq!(response.status().as_u16(), 200);
    let cookie = response.headers()["set-cookie"]
        .to_str()
        .unwrap()
        .split(';')
        .next()
        .unwrap()
        .split_once('=')
        .unwrap()
        .1
        .to_string();
    let body: Value = response.json().await.unwrap();
    assert_eq!(api.get("/api/v1/workers").await.0, 401, "the earlier cookie no longer works");
    api.cookie = Some(cookie);
    api.csrf = Some(body["csrf_token"].as_str().unwrap().to_string());
    // A token takes a passkey on top (PK-009), which `mark_fresh` stands in for.
    env.mark_fresh(&api);
    assert_eq!(api.post("/api/v1/tokens", json!({"name": "t", "scopes": ["read"]})).await.0, 201);
    assert_eq!(api.post("/api/v1/workers", json!({"name": "w"})).await.0, 201);
    env.stop().await;
}

#[tokio::test(flavor = "multi_thread")]
async fn sessions_are_listed_and_revoked_and_the_audit_log_detects_edits() {
    let env = boot().await;
    let api = env.admin().await;
    let mut other = env.api();
    assert_eq!(other.login("admin", PASSWORD).await, 200);

    let (status, body) = api.get("/api/v1/auth/sessions").await;
    assert_eq!(status, 200, "{body}");
    let sessions = body["sessions"].as_array().unwrap();
    assert_eq!(sessions.len(), 2);
    let id = sessions.iter().find(|s| s["current"] == false).unwrap()["id"].as_str().unwrap();
    assert_eq!(api.send(api.rb(Method::DELETE, &format!("/api/v1/auth/sessions/{id}"))).await.0, 200);
    assert_eq!(other.get("/api/v1/auth/sessions").await.0, 401);
    assert_eq!(api.send(api.rb(Method::DELETE, &format!("/api/v1/auth/sessions/{id}"))).await.0, 404);

    let (status, page) = api.get("/api/v1/audit?limit=1").await;
    assert_eq!(status, 200, "{page}");
    assert_eq!(page["chain_valid"], true);
    let cursor = page["next_cursor"].as_str().unwrap();
    let (_, older) = api.get(&format!("/api/v1/audit?limit=1&cursor={cursor}")).await;
    assert!(older["entries"][0]["id"].as_i64() < page["entries"][0]["id"].as_i64());
    assert_eq!(api.get("/api/v1/audit?limit=0").await.0, 400);

    let raw = rusqlite::Connection::open(db_path(&env.dir)).unwrap();
    raw.execute("UPDATE audit SET detail='edited' WHERE id=(SELECT MIN(id) FROM audit)", [])
        .unwrap();
    drop(raw);
    assert_eq!(api.get("/api/v1/audit").await.1["chain_valid"], false);
    env.stop().await;
}

#[tokio::test(flavor = "multi_thread")]
async fn internet_exposure_refuses_a_password_without_an_authenticator() {
    let dir = tmp_dir();
    bridge_coordinator::init::init(&dir, &sans()).unwrap();
    {
        let db = Db::open(&db_path(&dir)).unwrap();
        let hash = bridge_coordinator::auth::hash_password(PASSWORD);
        db.admin_create("admin", &hash).unwrap();
        let principal = db.admin_principal_id().unwrap().unwrap();
        let passkey = stored_passkey(&principal, "credential");
        db.passkey_put_at_origin(&passkey, "https://bridge.example.test").unwrap();
    }
    edit_config(&dir, |t| {
        t.replace("8443", "0")
            .replace("exposure = \"loopback\"", "exposure = \"internet\"")
            .replace("min_tls = \"1.2\"", "min_tls = \"1.3\"")
            .replace("mutation_limit_per_token = 30", "mutation_limit_per_token = 10")
            .replace("mutation_limit_per_address = 120", "mutation_limit_per_address = 60")
            .replace("mutation_limit_global = 600", "mutation_limit_global = 300")
            .replace("max_connections = 256", "max_connections = 128")
            .replace("max_token_lifetime_days = 3650", "max_token_lifetime_days = 90")
            .replace("tls_terminator = false", "tls_terminator = true")
            .replace("# security_webhook_url", "security_webhook_url")
            + "public_origin = \"https://bridge.example.test\"\n"
    });
    let srv = bridge_coordinator::server::start(&dir).await.unwrap();
    let ca = std::fs::read(dir.join("ca.pem")).unwrap();
    let client = reqwest::Client::builder().use_preconfigured_tls((*client_tls(&ca)).clone()).build().unwrap();
    let url = format!("https://127.0.0.1:{}/api/v1/auth/login", srv.addr.port());
    let response = client.post(url).json(&json!({"username": "admin", "password": PASSWORD})).send().await.unwrap();
    assert_eq!(response.status().as_u16(), 401);
    assert_eq!(response.json::<Value>().await.unwrap()["error"]["code"], "invalid-credentials");
    srv.stop().await;
    let _ = std::fs::remove_dir_all(dir);
}

#[test]
fn upgrade_from_19_keeps_the_session_and_passkey_and_chains_the_audit_log() {
    let dir = tmp_dir();
    std::fs::create_dir_all(&dir).unwrap();
    let path = db_path(&dir);
    std::fs::copy(concat!(env!("CARGO_MANIFEST_DIR"), "/tests/fixtures/schema/schema-v19.sqlite3"), &path).unwrap();
    {
        let raw = rusqlite::Connection::open(&path).unwrap();
        raw.execute_batch(
            "DELETE FROM sessions; DELETE FROM passkeys; DELETE FROM audit;
             INSERT OR REPLACE INTO admin(id, username, password_hash, created_at) VALUES(1, 'operator', 'hash', 0);
             INSERT OR IGNORE INTO principals(id, role, created_at) VALUES('principal-1', 'admin', 0);
             INSERT INTO passkeys(credential_id, principal_id, credential, user_name, created_at) VALUES('c', 'operator', 'stored', 'operator', 1);
             INSERT INTO audit(ts, actor, action, detail, remote, principal_id) VALUES(1, 'operator', 'login', '', '', ''), (2, 'operator', 'logout', '', '', '');",
        )
        .unwrap();
        raw.execute(
            "INSERT INTO sessions(token_hash, csrf, created_at, last_seen, expires_at) VALUES('t', 'c', ?1, ?1, ?1 + 3600)",
            [now()],
        )
        .unwrap();
    }
    let db = Db::open(&path).unwrap();
    assert!(db.session_get("t").unwrap().is_some(), "signed-in browsers stay signed in");
    let principal = db.admin_principal_id().unwrap().unwrap();
    assert_eq!(db.passkey_count(&principal).unwrap(), 1, "the passkey now belongs to the principal id");
    assert_eq!(db.session_list(&principal, "t").unwrap().len(), 1);
    assert!(!db.totp_enabled(&principal).unwrap(), "no authenticator is imposed");
    assert!(db.audit_chain_valid().unwrap());
    db.audit("operator", "login", "", "");
    assert!(db.audit_chain_valid().unwrap(), "new entries extend the chain");
    drop(db);
    let _ = std::fs::remove_dir_all(dir);
}

#[test]
fn the_host_password_reset_turns_the_authenticator_off() {
    let dir = tmp_dir();
    std::fs::create_dir_all(&dir).unwrap();
    let db = Db::open(&db_path(&dir)).unwrap();
    db.admin_create("admin", "hash").unwrap();
    let principal = db.admin_principal_id().unwrap().unwrap();
    let secret = totp::new_secret();
    assert!(db.totp_pending_set(&principal, &secret).unwrap());
    assert!(db.totp_enable(&principal, &secret, 1, &["code-hash".into()]).unwrap());
    db.admin_reset("new-hash", false, false).unwrap();
    assert!(!db.totp_enabled(&principal).unwrap());
    assert!(db.recovery_code_hashes(&principal).unwrap().is_empty());
    assert!(db.audit_chain_valid().unwrap());
    drop(db);
    let _ = std::fs::remove_dir_all(dir);
}

#[tokio::test(flavor = "multi_thread")]
async fn token_creation_needs_a_passkey_verification_and_passkeys_are_managed_with_a_fresh_sign_in() {
    let env = boot().await;
    let _setup = env.admin().await;
    let mut api = env.api();
    assert_eq!(api.login("admin", PASSWORD).await, 200);
    let db = &env.srv.state.db;
    let principal = db.admin_principal_id().unwrap().unwrap();
    db.passkey_put(&stored_passkey(&principal, "abc")).unwrap();

    let rename = |api: &Api| api.rb(Method::PATCH, "/api/v1/auth/passkeys/abc").json(&json!({"name": "Laptop"}));
    assert_eq!(api.send(rename(&api)).await.1["code"], "step-up-required");
    let response = api
        .rb(Method::POST, "/api/v1/auth/step-up")
        .json(&json!({"password": PASSWORD}))
        .send()
        .await
        .unwrap();
    api.cookie = Some(
        response.headers()["set-cookie"]
            .to_str()
            .unwrap()
            .split(';')
            .next()
            .unwrap()
            .split_once('=')
            .unwrap()
            .1
            .to_string(),
    );
    api.csrf = Some(response.json::<Value>().await.unwrap()["csrf_token"].as_str().unwrap().to_string());

    let (status, body) = api.post("/api/v1/tokens", json!({"name": "t", "scopes": ["read"]})).await;
    assert_eq!(
        (status, body["code"].as_str()),
        (403, Some("passkey-step-up-required")),
        "a password is not enough: {body}"
    );

    assert_eq!(api.send(rename(&api)).await.0, 200);
    assert_eq!(api.get("/api/v1/auth/passkeys").await.1["passkeys"][0]["name"], "Laptop");
    assert_eq!(api.send(api.rb(Method::DELETE, "/api/v1/auth/passkeys/other")).await.0, 404);
    assert_eq!(api.send(api.rb(Method::DELETE, "/api/v1/auth/passkeys/abc")).await.0, 200);
    assert_eq!(db.passkey_count(&principal).unwrap(), 0);
    env.stop().await;
}

#[test]
fn the_last_passkey_can_be_kept_and_the_host_reset_removes_all_of_them() {
    use bridge_coordinator::db_account::Removal;
    let dir = tmp_dir();
    std::fs::create_dir_all(&dir).unwrap();
    let db = Db::open(&db_path(&dir)).unwrap();
    db.admin_create("admin", "hash").unwrap();
    let principal = db.admin_principal_id().unwrap().unwrap();
    db.passkey_put_at_origin(&stored_passkey(&principal, "abc"), "https://bridge.example.test")
        .unwrap();
    assert!(matches!(db.passkey_remove(&principal, "abc", true).unwrap(), Removal::Last));
    assert_eq!(db.passkey_count(&principal).unwrap(), 1);
    db.session_create("token", "csrf").unwrap();
    assert_eq!(db.admin_reset_passkeys().unwrap(), 1);
    assert_eq!(db.passkey_count(&principal).unwrap(), 0);
    assert_eq!(db.passkey_origin(&principal).unwrap(), None);
    assert_eq!(db.session_count().unwrap(), 0);
    assert!(db.audit_chain_valid().unwrap());
    drop(db);
    let _ = std::fs::remove_dir_all(dir);
}

fn stored_passkey(principal: &str, id: &str) -> PasskeyCredentialRow {
    PasskeyCredentialRow {
        credential_id: id.into(),
        principal_id: principal.into(),
        credential: "stored-passkey".into(),
        user_name: "admin".into(),
        created_at: now(),
        last_used: None,
        aaguid: None,
        transports: "[]".into(),
        backup_eligible: false,
        backed_up: false,
        sign_count: 0,
    }
}
