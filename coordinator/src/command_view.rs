//! Pure projection of stored command records for API readers.
//!
//! Every permitted reader gets an allow-listed projection. Only the creator holding the
//! operation scope gets the full record, with private fields removed.

use crate::db::CommandRow;
use serde_json::{json, Value};

pub struct Viewer<'a> {
    pub principal_id: &'a str,
    pub admin: bool,
    pub holds_operation_scope: bool,
}

/// Keys removed (case-insensitively, at any depth) from a full record.
const REDACTED_KEYS: &[&str] = &[
    "environment",
    "env",
    "terminal",
    "terminal_content",
    "terminal_screen",
    "terminal_output",
    "screen",
    "transcript",
    "output",
    "raw_output",
    "stdout",
    "stderr",
    "secret",
    "api_key",
    "provider_api_key",
    "provider_key",
    "provider_credentials",
    "token",
    "access_token",
    "refresh_token",
    "token_hash",
    "password",
    "credential",
    "credentials",
    "authorization",
    "cookie",
    "cwd",
    "repo_identity",
    "objective",
    "config",
];

pub fn redact_full_record(value: &mut Value) {
    match value {
        Value::Object(map) => {
            map.retain(|k, _| !REDACTED_KEYS.iter().any(|r| k.eq_ignore_ascii_case(r)));
            for v in map.values_mut() {
                redact_full_record(v);
            }
        }
        Value::Array(items) => items.iter_mut().for_each(redact_full_record),
        _ => {}
    }
}

fn projection(row: &CommandRow) -> Value {
    let text = |v: Option<&Value>| v.and_then(Value::as_str).map(str::to_string);
    let result = row.result.as_ref();
    json!({
        "request_id": row.request_id,
        "operation": row.operation,
        "target": row.worker,
        "mission_id": text(row.request.get("mission_id")),
        "state": row.state,
        "outcome": text(result.and_then(|r| r.get("outcome"))),
        "error_code": text(result.and_then(|r| r.get("error")).and_then(|e| e.get("code"))),
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    })
}

pub fn command_record(row: &CommandRow, creator: Option<&str>, viewer: &Viewer) -> Value {
    if creator == Some(viewer.principal_id) && viewer.holds_operation_scope {
        let mut full = row.to_json();
        redact_full_record(&mut full);
        full
    } else {
        projection(row)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn row() -> CommandRow {
        CommandRow {
            request_id: "r1".into(),
            worker: "w1".into(),
            operation: "steer".into(),
            mutating: true,
            request: json!({"mission_id": "m1", "prompt": "do the thing", "steer": "STEERTEXT",
                            "cwd": "/home/x/secretdir", "objective": "OBJ", "nested": [{"Token": "t"}]}),
            state: "done".into(),
            result: Some(json!({"outcome": "failed", "stdout": "STDOUTDATA",
                                "error": {"code": "worker_error", "message": "m"}})),
            created_at: 10,
            updated_at: 20,
            creator: None,
        }
    }

    fn viewer(id: &str, admin: bool, scope: bool) -> Viewer<'_> {
        Viewer {
            principal_id: id,
            admin,
            holds_operation_scope: scope,
        }
    }

    fn assert_projection(v: &Value) {
        let mut keys: Vec<&str> = v.as_object().unwrap().keys().map(String::as_str).collect();
        keys.sort();
        let mut want = vec![
            "request_id",
            "operation",
            "target",
            "mission_id",
            "state",
            "outcome",
            "error_code",
            "created_at",
            "updated_at",
        ];
        want.sort();
        assert_eq!(keys, want);
        let s = v.to_string();
        for bad in ["do the thing", "STEERTEXT", "secretdir", "OBJ", "STDOUTDATA"] {
            assert!(!s.contains(bad), "{bad} leaked");
        }
        assert_eq!(v["error_code"], "worker_error");
        assert_eq!(v["mission_id"], "m1");
        assert_eq!(v["outcome"], "failed");
        assert_eq!(v["created_at"], 10);
    }

    #[test]
    fn admin_non_creator_gets_projection() {
        assert_projection(&command_record(&row(), Some("alice"), &viewer("bob", true, true)));
    }

    #[test]
    fn creator_without_scope_gets_projection() {
        assert_projection(&command_record(&row(), Some("alice"), &viewer("alice", false, false)));
    }

    #[test]
    fn unknown_creator_gets_projection() {
        assert_projection(&command_record(&row(), None, &viewer("alice", true, true)));
    }

    #[test]
    fn creator_with_scope_gets_redacted_full_record() {
        let v = command_record(&row(), Some("alice"), &viewer("alice", false, true));
        let s = v.to_string();
        assert!(s.contains("do the thing"));
        for bad in ["secretdir", "OBJ", "STDOUTDATA", "\"Token\""] {
            assert!(!s.contains(bad), "{bad} kept");
        }
        assert_eq!(v["request"]["steer"], "STEERTEXT");
        assert_eq!(v["result"]["error"]["code"], "worker_error");
    }
}
