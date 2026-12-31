//! Documented 200 response schemas of the mission, task, proposal, settings and rotation routes (/api/v1/missions...).
//!
//! `response` returns `Some(schema)` for a route this module owns and `None` otherwise, so that
//! `openapi::response_schema` falls through to the next module.

use serde_json::{json, Value};

pub fn response(path: &str, method: &str) -> Option<Value> {
    let outcome = json!({"$ref":"#/components/schemas/CommandOutcome"});
    match (path, method) {
        // create_mission_resource adds placement only when no worker was specified.
        ("/api/v1/missions", "POST") => Some(json!({
            "allOf": [outcome, {
                "type": "object",
                "properties": {
                    "placement": {
                        "type": "object",
                        "required": ["worker", "reason"],
                        "properties": {
                            "worker": {"type": "string"},
                            "reason": {"type": "string"}
                        },
                        "additionalProperties": false
                    }
                }
            }]
        })),
        // mission_read and resource_command both submit durable commands. task.show
        // preserves that JSON body and only adds an ETag header to a completed result.
        ("/api/v1/missions/{id}", "GET" | "DELETE")
        | ("/api/v1/missions/{id}/events", "GET")
        | ("/api/v1/missions/{id}/operations", "GET")
        | ("/api/v1/missions/{id}/station", "GET")
        | ("/api/v1/missions/{id}/agents", "GET")
        | ("/api/v1/missions/{id}/settings", "GET" | "PATCH")
        | ("/api/v1/missions/{id}/rotation", "GET" | "PUT")
        | ("/api/v1/missions/{id}/proposals", "GET" | "POST")
        | ("/api/v1/missions/{id}/proposals/{n}/{action}", "POST")
        | ("/api/v1/missions/{id}/suspend-until-credits", "POST")
        | ("/api/v1/missions/{id}/steer", "POST")
        | ("/api/v1/missions/{id}/finish", "POST")
        | ("/api/v1/missions/{id}/{action}", "POST")
        | ("/api/v1/missions/{id}/tasks", "GET" | "POST")
        | ("/api/v1/missions/{id}/tasks/{n}", "GET" | "PATCH")
        | ("/api/v1/missions/{id}/tasks/{n}/verify", "POST")
        | ("/api/v1/missions/{id}/tasks/{n}/{action}", "POST")
        | ("/api/v1/commands", "POST")
        | ("/api/v1/commands/{id}", "GET") => Some(outcome),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_owned_route_has_a_response_schema() {
        let bare_object = json!({"type":"object", "additionalProperties":true});
        let mut checked = 0;
        for &(path, methods, _, _) in crate::http::ROUTES {
            if !(path == "/api/v1/missions" || path.starts_with("/api/v1/missions/") || path.starts_with("/api/v1/commands")) {
                continue;
            }
            for &method in methods {
                if (path, method) == ("/api/v1/missions", "GET") {
                    assert!(response(path, method).is_none());
                    continue;
                }
                let schema = response(path, method).unwrap_or_else(|| panic!("missing schema for {method} {path}"));
                assert_ne!(schema, bare_object, "permissive schema for {method} {path}");
                checked += 1;
            }
        }
        assert_eq!(checked, 26);
    }

    #[test]
    fn creation_extends_the_command_envelope_with_optional_placement() {
        let schema = response("/api/v1/missions", "POST").unwrap();
        assert_eq!(schema["allOf"][0], json!({"$ref":"#/components/schemas/CommandOutcome"}));
        let extension = &schema["allOf"][1];
        assert!(extension.get("required").is_none());
        assert_eq!(extension["properties"]["placement"]["required"], json!(["worker", "reason"]));
    }

    #[test]
    fn unrelated_routes_and_unsupported_methods_fall_through() {
        for (path, method) in [
            ("/api/v1/tokens", "GET"),
            ("/api/v1/tokens", "POST"),
            ("/api/v1/tokens/{id}", "DELETE"),
            ("/api/v1/workers/{name}/missions", "GET"),
            ("/api/v1/commands", "GET"),
            ("/api/v1/missions/{id}", "PATCH"),
            ("/api/v1/missions/{id}/unknown", "GET"),
            ("/ws", "GET"),
        ] {
            assert!(response(path, method).is_none(), "unexpected schema for {method} {path}");
        }
    }
}
