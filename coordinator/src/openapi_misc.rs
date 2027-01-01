//! Documented 200 response schemas of the auth, tokens, diagnostics, events, notifications and other routes.
//!
//! `response` returns `Some(schema)` for a route this module owns and `None` otherwise, so that
//! `openapi::response_schema` falls through to the next module.

use serde_json::{json, Value};

pub fn response(path: &str, method: &str) -> Option<Value> {
    let schema = match (path, method) {
        ("/api/v1/auth/login" | "/api/v1/auth/passkeys/assertion/finish", "POST") => json!({
            "type":"object","required":["csrf_token"],"additionalProperties":false,
            "properties":{"csrf_token":{"type":"string"}}
        }),
        ("/api/v1/auth/logout", "POST") | ("/api/v1/tokens/{name}" | "/api/v1/security/notifications/{id}", "DELETE") => json!({
            "type":"object","required":["ok"],"additionalProperties":false,
            "properties":{"ok":{"type":"boolean","const":true}}
        }),
        ("/api/v1/auth/setup", "POST") => json!({
            "type":"object","required":["username"],"additionalProperties":false,
            "properties":{"username":{"type":"string"}}
        }),
        ("/api/v1/auth/password", "POST") => json!({
            "type":"object","required":["ok","revoked_api_tokens"],"additionalProperties":false,
            "properties":{"ok":{"type":"boolean","const":true},"revoked_api_tokens":{"type":"integer","minimum":0}}
        }),
        ("/api/v1/auth/passkeys/re-enroll", "POST") => json!({
            "type":"object","required":["ok","origin","registration_required"],"additionalProperties":false,
            "properties":{
                "ok":{"type":"boolean","const":true},"origin":{"type":"string","format":"uri"},
                "registration_required":{"type":"boolean","const":true}
            }
        }),
        ("/api/v1/auth/passkeys/registration/finish", "POST") => json!({
            "type":"object","required":["ok","credential_id","name"],"additionalProperties":false,
            "properties":{
                "ok":{"type":"boolean","const":true},"credential_id":{"type":"string"},"name":{"type":"string"}
            }
        }),
        ("/api/v1/auth/step-up", "POST") => json!({
            "type":"object","required":["csrf_token","fresh_auth_until"],"additionalProperties":false,
            "properties":{"csrf_token":{"type":"string"},"fresh_auth_until":{"type":"integer"}}
        }),
        ("/api/v1/auth/totp/enroll", "POST") => json!({
            "type":"object","required":["secret","otpauth_uri"],"additionalProperties":false,
            "properties":{"secret":{"type":"string"},"otpauth_uri":{"type":"string"}}
        }),
        ("/api/v1/auth/totp/confirm", "POST") => json!({
            "type":"object","required":["recovery_codes"],"additionalProperties":false,
            "properties":{"recovery_codes":{"type":"array","items":{"type":"string"}}}
        }),
        ("/api/v1/auth/passkeys/step-up/finish", "POST") => json!({
            "type":"object","required":["csrf_token","fresh_auth_until"],"additionalProperties":false,
            "properties":{"csrf_token":{"type":"string"},"fresh_auth_until":{"type":"integer"}}
        }),
        ("/api/v1/auth/passkeys/{id}", "PATCH" | "DELETE") | ("/api/v1/auth/totp/disable", "POST") | ("/api/v1/auth/sessions/{id}", "DELETE") => json!({
            "type":"object","required":["ok"],"additionalProperties":false,
            "properties":{"ok":{"type":"boolean","const":true}}
        }),
        ("/api/v1/auth/sessions", "GET") => json!({
            "type":"object","required":["sessions"],"additionalProperties":false,
            "properties":{"sessions":{"type":"array","items":{
                "type":"object","required":["id","created_at","last_seen","expires_at","remember","current"],"additionalProperties":false,
                "properties":{
                    "id":{"type":"string"},"created_at":{"type":"integer"},"last_seen":{"type":"integer"},
                    "expires_at":{"type":"integer"},"remember":{"type":"boolean"},"current":{"type":"boolean"}
                }
            }}}
        }),
        ("/api/v1/audit", "GET") => json!({
            "type":"object","required":["entries","chain_valid","next_cursor"],"additionalProperties":false,
            "properties":{
                "entries":{"type":"array","items":{
                    "type":"object","additionalProperties":false,
                    "required":["id","ts","actor","action","detail","remote","principal_id","prev_hash","entry_hash"],
                    "properties":{
                        "id":{"type":"integer"},"ts":{"type":"integer"},"actor":{"type":"string"},"action":{"type":"string"},
                        "detail":{"type":"string"},"remote":{"type":"string"},"principal_id":{"type":"string"},
                        "prev_hash":{"type":"string"},"entry_hash":{"type":"string"}
                    }
                }},
                "chain_valid":{"type":"boolean"},
                "next_cursor":{"type":["string","null"]}
            }
        }),
        ("/api/v1/diagnostics", "GET") => diagnostics(),
        ("/api/v1/events", "GET") => json!({
            "type":"object","required":["events"],"additionalProperties":false,
            "properties":{"events":{"type":"array","items":{
                "type":"object","required":["worker","id","event"],"additionalProperties":false,
                "properties":{
                    "worker":{"type":"string"},"id":{"type":"integer"},
                    "event":{"type":["object","null"],"additionalProperties":true}
                }
            }}}
        }),
        ("/healthz", "GET") => json!({
            "type":"object","required":["status"],"additionalProperties":false,
            "properties":{"status":{"type":"string","const":"ok"}}
        }),
        _ => return None,
    };
    Some(schema)
}

/// The handler merges Db::diagnostics, hub counters and diagnostics::build.
fn diagnostics() -> Value {
    json!({
        "type":"object","additionalProperties":false,
        "required":[
            "db_bytes","command_queue_depths","enrolled_workers","missions_indexed","warnings",
            "version","protocol_version","uptime_seconds","rss_kib","connected_workers",
            "link_bytes","resources","sqlite_version","status","checks","backup"
        ],
        "properties":{
            "db_bytes":{"type":"integer","minimum":0},
            "command_queue_depths":{"type":"object","additionalProperties":{
                "type":"object","additionalProperties":{"type":"integer","minimum":0}
            }},
            "enrolled_workers":{"type":"integer","minimum":0},
            "missions_indexed":{"type":"integer","minimum":0},
            "warnings":{"type":"array","items":{
                "type":"object","additionalProperties":false,
                "required":["code","worker","missions_refused","last_refused_at","message","fix"],
                "properties":{
                    "code":{"type":"string"},"worker":{"type":"string"},
                    "missions_refused":{"type":"integer","minimum":0},
                    "last_refused_at":{"type":"integer"},
                    "message":{"type":"string"},"fix":{"type":"string"}
                }
            }},
            "version":{"type":"string"},"protocol_version":{"type":"integer"},
            "uptime_seconds":{"type":"integer","minimum":0},"rss_kib":{"type":["integer","null"],"minimum":0},
            "connected_workers":{"type":"array","items":{"type":"string"}},
            "link_bytes":{"type":"object","additionalProperties":{
                "type":"object","additionalProperties":{
                    "type":"object","required":["messages","bytes"],"additionalProperties":false,
                    "properties":{"messages":{"type":"integer","minimum":0},"bytes":{"type":"integer","minimum":0}}
                }
            }},
            "resources":{
                "type":"object","additionalProperties":false,
                "required":["worker_connections","outbound_queue_depth_max","outbound_queue_depth_total",
                    "stream_clients","terminal_sessions","terminal_input_frames_dropped"],
                "properties":{
                    "worker_connections":{"type":"integer","minimum":0},
                    "outbound_queue_depth_max":{"type":"integer","minimum":0},
                    "outbound_queue_depth_total":{"type":"integer","minimum":0},
                    "stream_clients":{"type":"integer","minimum":0},
                    "terminal_sessions":{"type":"integer","minimum":0},
                    "terminal_input_frames_dropped":{"type":"integer","minimum":0}
                }
            },
            "sqlite_version":{"type":"string"},"status":{"type":"string","enum":["ok","warn","fail"]},
            "checks":{"type":"object","additionalProperties":{
                "type":"object","required":["value","status","fix"],"additionalProperties":false,
                "properties":{
                    "value":{},"status":{"type":"string","enum":["ok","warn","fail"]},"fix":{"type":["string","null"]}
                }
            }},
            "backup":{
                "type":"object","additionalProperties":false,
                "required":["enabled","interval_seconds","keep","dir","count","last_backup_at","last_backup_age_seconds",
                    "last_backup_bytes","last_attempt_at","last_result","last_reason","next_due_at"],
                "properties":{
                    "enabled":{"type":"boolean"},"interval_seconds":{"type":["integer","null"]},
                    "keep":{"type":"integer","minimum":0},"dir":{"type":"string"},"count":{"type":"integer","minimum":0},
                    "last_backup_at":{"type":["integer","null"]},"last_backup_age_seconds":{"type":["integer","null"]},
                    "last_backup_bytes":{"type":["integer","null"]},"last_attempt_at":{"type":["integer","null"]},
                    "last_result":{"type":["string","null"]},"last_reason":{"type":["string","null"]},
                    "next_due_at":{"type":["integer","null"]}
                }
            }
        }
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    const OWNED: &[(&str, &str)] = &[
        ("/api/v1/auth/login", "POST"),
        ("/api/v1/auth/step-up", "POST"),
        ("/api/v1/auth/totp/enroll", "POST"),
        ("/api/v1/auth/totp/confirm", "POST"),
        ("/api/v1/auth/totp/disable", "POST"),
        ("/api/v1/auth/sessions", "GET"),
        ("/api/v1/auth/passkeys/step-up/finish", "POST"),
        ("/api/v1/auth/passkeys/{id}", "PATCH"),
        ("/api/v1/auth/passkeys/{id}", "DELETE"),
        ("/api/v1/auth/sessions/{id}", "DELETE"),
        ("/api/v1/audit", "GET"),
        ("/api/v1/auth/logout", "POST"),
        ("/api/v1/auth/setup", "POST"),
        ("/api/v1/auth/password", "POST"),
        ("/api/v1/auth/passkeys/re-enroll", "POST"),
        ("/api/v1/auth/passkeys/registration/finish", "POST"),
        ("/api/v1/auth/passkeys/assertion/finish", "POST"),
        ("/api/v1/diagnostics", "GET"),
        ("/api/v1/events", "GET"),
        ("/api/v1/tokens/{name}", "DELETE"),
        ("/api/v1/security/notifications/{id}", "DELETE"),
        ("/healthz", "GET"),
    ];

    #[test]
    fn owned_routes_have_explicit_response_schemas() {
        for &(path, method) in OWNED {
            let schema = response(path, method).unwrap_or_else(|| panic!("missing schema for {method} {path}"));
            assert_ne!(schema, json!({"type":"object","additionalProperties":true}), "{method} {path}");
            let properties = schema["properties"].as_object().expect("top-level properties");
            for key in schema["required"].as_array().expect("required keys") {
                assert!(properties.contains_key(key.as_str().unwrap()), "{method} {path}: {key}");
            }
        }
    }

    #[test]
    fn other_routes_and_methods_fall_through() {
        for &(path, methods, _, _) in crate::http::ROUTES {
            for &method in methods {
                if !OWNED.contains(&(path, method)) {
                    assert!(response(path, method).is_none(), "unexpected schema for {method} {path}");
                }
            }
        }
        assert!(response("/unrelated", "GET").is_none());
        assert!(response("/api/v1/auth/login", "GET").is_none());
    }
}
