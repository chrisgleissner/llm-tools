//! Documented response schemas of the worker routes (/api/v1/workers...).
//!
//! `response` returns `Some(schema)` for a route this module owns and `None` otherwise, so that
//! `openapi::response_schema` falls through to the next module.

use serde_json::{json, Value};

/// The public projection produced by `http::worker_json`, including unenrolled/never-seen data.
fn worker_schema() -> Value {
    json!({
        "type":"object",
        "required":["name","id","state","host_name","remote_address","last_seen","generation",
                    "event_cursor","versions","mutual_tls","platform","capabilities","policy"],
        "additionalProperties":false,
        "properties":{
            "name":{"type":"string"},
            "id":{"type":["string","null"]},
            "state":{"type":"string","enum":["online","offline"]},
            "host_name":{"type":["string","null"]},
            "remote_address":{"type":["string","null"]},
            "last_seen":{"type":["string","null"],"format":"date-time"},
            "generation":{"type":"integer","minimum":0},
            "event_cursor":{"type":"integer","minimum":0},
            "versions":{
                "type":"object","required":["software","protocol"],"additionalProperties":false,
                "properties":{
                    "software":{"type":["string","null"]},
                    "protocol":{"type":["array","null"],"items":{"type":"integer"}}
                }
            },
            "mutual_tls":{"type":"boolean"},
            "platform":{"type":["object","null"],"additionalProperties":true},
            "capabilities":{"type":["array","null"],"items":{"type":"object","additionalProperties":true}},
            "policy":{
                "type":["object","null"],"additionalProperties":false,
                "required":["allow_control","allow_terminal_view","allow_create","allow_root_count","allow_power","allow_restore"],
                "properties":{
                    "allow_control":{"type":"boolean"},
                    "allow_terminal_view":{"type":"boolean"},
                    "allow_create":{"type":"boolean"},
                    "allow_root_count":{"type":"integer","minimum":0},
                    "allow_power":{"type":"boolean"},
                    "allow_restore":{"type":"boolean"}
                }
            }
        }
    })
}

pub fn response(path: &str, method: &str) -> Option<Value> {
    match (path, method) {
        ("/api/v1/workers", "GET") => Some(json!({
            "type":"object","required":["workers"],"additionalProperties":false,
            "properties":{"workers":{"type":"array","items":worker_schema()}}
        })),
        ("/api/v1/workers", "POST") => Some(json!({
            "type":"object","required":["name","token","mutual_tls"],"additionalProperties":false,
            "properties":{
                "name":{"type":"string"},"token":{"type":"string"},"mutual_tls":{"type":"boolean"},
                "client_certificate":{"type":"string"},"client_private_key":{"type":"string"}
            }
        })),
        ("/api/v1/workers/{name}", "GET") => Some(worker_schema()),
        ("/api/v1/workers/{name}", "DELETE") => Some(json!({
            "type":"object","required":["ok"],"additionalProperties":false,
            "properties":{"ok":{"type":"boolean"}}
        })),
        // These handlers all delegate to resource_command / submit_command. The worker's
        // payload is nested in CommandOutcome.result rather than returned as the root object.
        ("/api/v1/workers/{name}/restore" | "/api/v1/workers/{name}/gc", "POST")
        | (
            "/api/v1/workers/{name}/doctor"
            | "/api/v1/workers/{name}/agents"
            | "/api/v1/workers/{name}/audit"
            | "/api/v1/workers/{name}/sessions"
            | "/api/v1/workers/{name}/usage"
            | "/api/v1/workers/{name}/missions",
            "GET",
        ) => Some(json!({"$ref":"#/components/schemas/CommandOutcome"})),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_worker_route_has_a_response_schema() {
        let bare = json!({"type":"object","additionalProperties":true});
        let mut checked = 0;
        for &(path, methods, _, _) in crate::http::ROUTES {
            if path != "/api/v1/workers" && !path.starts_with("/api/v1/workers/") {
                continue;
            }
            for &method in methods {
                let schema = response(path, method).unwrap_or_else(|| panic!("missing schema for {method} {path}"));
                assert_ne!(schema, bare, "permissive schema for {method} {path}");
                assert!(schema.get("$ref").is_some() || (schema["properties"].is_object() && schema["required"].is_array()));
                checked += 1;
            }
        }
        assert_eq!(checked, 12);
    }

    #[test]
    fn unrelated_routes_and_methods_fall_through() {
        for (path, method) in [
            ("/api/v1/missions", "GET"),
            ("/api/v1/workers", "DELETE"),
            ("/api/v1/workers/{name}/usage", "POST"),
            ("/api/v1/workers/{name}/stream", "GET"),
        ] {
            assert_eq!(response(path, method), None);
        }
    }

    #[test]
    fn worker_projection_and_enrollment_match_handler_fields() {
        let worker = response("/api/v1/workers/{name}", "GET").unwrap();
        assert_eq!(worker["properties"]["last_seen"], json!({"type":["string","null"],"format":"date-time"}));
        assert_eq!(worker["required"].as_array().unwrap().len(), worker["properties"].as_object().unwrap().len());
        let list = response("/api/v1/workers", "GET").unwrap();
        assert_eq!(list["properties"]["workers"]["items"], worker);
        let enrollment = response("/api/v1/workers", "POST").unwrap();
        assert_eq!(enrollment["required"], json!(["name", "token", "mutual_tls"]));
        assert_eq!(enrollment["properties"]["client_certificate"]["type"], "string");
        assert_eq!(enrollment["properties"]["client_private_key"]["type"], "string");
    }
}
