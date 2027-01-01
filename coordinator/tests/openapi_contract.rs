//! API-012: validate actual HTTP responses against the generated OpenAPI document.
mod common;

use bridge_coordinator::openapi::openapi_value;
use common::{boot, Api, Fw};
use reqwest::Method;
use serde_json::{json, Value};

fn date_time_shape(s: &str) -> bool {
    let b = s.as_bytes();
    if b.len() < 20
        || !b[..19].iter().enumerate().all(|(i, c)| match i {
            4 | 7 => *c == b'-',
            10 => *c == b'T',
            13 | 16 => *c == b':',
            _ => c.is_ascii_digit(),
        })
    {
        return false;
    }
    let mut suffix = &b[19..];
    if suffix.first() == Some(&b'.') {
        let digits = suffix[1..].iter().take_while(|c| c.is_ascii_digit()).count();
        if digits == 0 {
            return false;
        }
        suffix = &suffix[digits + 1..];
    }
    suffix == b"Z" || (suffix.len() == 6 && matches!(suffix[0], b'+' | b'-') && suffix[3] == b':' && [1, 2, 4, 5].iter().all(|&i| suffix[i].is_ascii_digit()))
}

/// The response-schema subset used here; unsupported keywords are deliberately ignored.
fn validate(doc: &Value, schema: &Value, value: &Value, path: &str, errors: &mut Vec<String>) {
    if let Some(reference) = schema["$ref"].as_str() {
        match reference
            .strip_prefix('#')
            .filter(|p| p.starts_with("/components/schemas/"))
            .and_then(|p| doc.pointer(p))
        {
            Some(target) => validate(doc, target, value, path, errors),
            None => errors.push(format!("{path}: unresolved $ref {reference}")),
        }
    }
    for keyword in ["oneOf", "anyOf", "allOf"] {
        if let Some(branches) = schema[keyword].as_array() {
            let mut matches = 0;
            for branch in branches {
                let mut branch_errors = Vec::new();
                validate(doc, branch, value, path, &mut branch_errors);
                matches += usize::from(branch_errors.is_empty());
                if keyword == "allOf" {
                    errors.extend(branch_errors);
                }
            }
            if (keyword == "oneOf" && matches != 1) || (keyword == "anyOf" && matches == 0) {
                errors.push(format!("{path}: {keyword} matched {matches} branches"));
            }
        }
    }
    let matches_type = |t: &Value| match t.as_str() {
        Some("string") => value.is_string(),
        Some("integer") => value.is_i64() || value.is_u64() || value.as_f64().is_some_and(|n| n.fract() == 0.0),
        Some("number") => value.is_number(),
        Some("boolean") => value.is_boolean(),
        Some("object") => value.is_object(),
        Some("array") => value.is_array(),
        Some("null") => value.is_null(),
        _ => true,
    };
    if let Some(t) = schema.get("type") {
        if !t.as_array().map_or_else(|| matches_type(t), |types| types.iter().any(matches_type)) {
            errors.push(format!("{path}: expected type {t}"));
        }
    }
    if schema.get("const").is_some_and(|c| c != value) {
        errors.push(format!("{path}: const mismatch"));
    }
    if schema["enum"].as_array().is_some_and(|choices| !choices.contains(value)) {
        errors.push(format!("{path}: enum mismatch"));
    }
    if let Some(object) = value.as_object() {
        if let Some(required) = schema["required"].as_array() {
            for key in required.iter().filter_map(Value::as_str) {
                if !object.contains_key(key) {
                    errors.push(format!("{path}.{key}: required property missing"));
                }
            }
        }
        for (key, child) in object {
            if let Some(property) = schema["properties"].get(key) {
                validate(doc, property, child, &format!("{path}.{key}"), errors);
            } else if schema["additionalProperties"] == false {
                errors.push(format!("{path}.{key}: additional property forbidden"));
            } else if schema["additionalProperties"].is_object() {
                validate(doc, &schema["additionalProperties"], child, &format!("{path}.{key}"), errors);
            }
        }
    }
    if let (Some(items), Some(array)) = (schema.get("items"), value.as_array()) {
        for (index, item) in array.iter().enumerate() {
            validate(doc, items, item, &format!("{path}[{index}]"), errors);
        }
    }
    if let Some(s) = value.as_str() {
        let len = s.chars().count() as u64;
        for (key, invalid) in [
            ("minLength", schema["minLength"].as_u64().is_some_and(|n| len < n)),
            ("maxLength", schema["maxLength"].as_u64().is_some_and(|n| len > n)),
        ] {
            if invalid {
                errors.push(format!("{path}: {key} violated"));
            }
        }
        if schema["format"] == "date-time" && !date_time_shape(s) {
            errors.push(format!("{path}: invalid date-time shape"));
        }
    }
    if let Some(n) = value.as_f64() {
        for (key, invalid) in [
            ("minimum", schema["minimum"].as_f64().is_some_and(|min| n < min)),
            ("maximum", schema["maximum"].as_f64().is_some_and(|max| n > max)),
        ] {
            if invalid {
                errors.push(format!("{path}: {key} violated"));
            }
        }
    }
}

fn schema_for<'a>(doc: &'a Value, method: &str, path: &str, status: u16) -> &'a Value {
    doc["paths"][path][method.to_ascii_lowercase()]["responses"][status.to_string()]["content"]["application/json"]
        .get("schema")
        .unwrap_or_else(|| panic!("missing JSON response schema: {method} {path} {status}"))
}

#[test]
fn validator_accepts_and_rejects_supported_keywords() {
    let doc = json!({"components":{"schemas":{"Name":{"type":"string","minLength":2,"maxLength":3}}}});
    let cases = vec![
        (json!({"$ref":"#/components/schemas/Name"}), json!("éé"), json!("x")),
        (json!({"$ref":"#/components/schemas/Name"}), json!("abc"), json!("abcd")),
        (json!({"type":"integer","minimum":1,"maximum":3}), json!(2), json!(1.5)),
        (json!({"type":"number","minimum":1,"maximum":3}), json!(1.5), json!(0)),
        (json!({"type":"number","maximum":3}), json!(3), json!(4)),
        (json!({"type":"boolean"}), json!(false), json!("false")),
        (json!({"type":"null"}), Value::Null, json!(0)),
        (json!({"type":["string","null"],"format":"date-time"}), Value::Null, json!(true)),
        (
            json!({"type":"object","required":["x"],"properties":{"x":{"const":1}},"additionalProperties":false}),
            json!({"x":1}),
            json!({"x":1,"y":2}),
        ),
        (json!({"type":"object","required":["x"]}), json!({"x":null}), json!({})),
        (json!({"type":"object"}), json!({}), json!([])),
        (json!({"type":"array","items":{"enum":[1,2]}}), json!([1, 2]), json!([3])),
        (json!({"type":"array"}), json!([]), json!({})),
        (json!({"const":false}), json!(false), json!(true)),
        (json!({"oneOf":[{"type":"number"},{"type":"integer"}]}), json!(1.5), json!(1)),
        (json!({"oneOf":[{"type":"string"},{"type":"null"}]}), json!("x"), json!(false)),
        (json!({"anyOf":[{"type":"string"},{"type":"boolean"}]}), json!(true), json!(0)),
        (json!({"allOf":[{"type":"integer"},{"minimum":2}]}), json!(2), json!(1)),
        (json!({"additionalProperties":{"type":"integer"}}), json!({"x":1}), json!({"x":false})),
    ];
    for (schema, good, bad) in cases {
        let mut errors = Vec::new();
        validate(&doc, &schema, &good, "$", &mut errors);
        assert!(errors.is_empty(), "{schema}: {errors:?}");
        validate(&doc, &schema, &bad, "$", &mut errors);
        assert!(!errors.is_empty(), "validator accepted invalid value for {schema}");
    }
    let mut errors = Vec::new();
    validate(&doc, &json!({"unknownKeyword":false}), &json!(42), "$", &mut errors);
    assert!(errors.is_empty());
    validate(&doc, &json!({"$ref":"#/components/schemas/Missing"}), &Value::Null, "$", &mut errors);
    assert!(!errors.is_empty());
}

#[test]
fn validator_date_time_and_nested_error_paths() {
    let schema = json!({"type":["string","null"],"format":"date-time"});
    for good in ["2026-11-13T12:34:56Z", "2026-11-13T12:34:56+01:00", "2026-11-13T12:34:56.123-05:30"] {
        let mut errors = Vec::new();
        validate(&Value::Null, &schema, &json!(good), "$", &mut errors);
        assert!(errors.is_empty(), "{good}: {errors:?}");
    }
    for bad in [
        "",
        "2026-11-13",
        "2026-11-13 12:34:56Z",
        "2026-11-13T12:34:56",
        "2026-11-13T12:34:56+0100",
        "2026-11-13T12:34:56.Z",
        "2026-11-13T12:34:56Zjunk",
    ] {
        let mut errors = Vec::new();
        validate(&Value::Null, &schema, &json!(bad), "$", &mut errors);
        assert!(!errors.is_empty(), "accepted {bad}");
    }
    let mut errors = Vec::new();
    validate(
        &Value::Null,
        &json!({"properties":{"rows":{"items":{"required":["id"]}}}}),
        &json!({"rows":[{}]}),
        "$",
        &mut errors,
    );
    assert_eq!(errors, ["$.rows[0].id: required property missing"]);
}

// These endpoints carry WebSocket/stream traffic or the schema document itself.
const PERMISSIVE_ALLOWED: &[(&str, &str)] = &[
    ("get", "/api/v1/openapi.json"),
    ("get", "/api/v1/stream"),
    ("get", "/api/v1/terminal"),
    ("get", "/api/v1/worker/connect"),
    ("get", "/api/v1/worker/terminal/{session_id}"),
];

fn permissive_responses(doc: &Value) -> Vec<(&str, &str)> {
    let fallback = json!({"type":"object","additionalProperties":true});
    let mut actual = Vec::new();
    for (path, item) in doc["paths"].as_object().unwrap() {
        for (method, op) in item.as_object().unwrap() {
            if op["responses"]["200"]["content"]["application/json"]["schema"] == fallback {
                actual.push((method.as_str(), path.as_str()));
            }
        }
    }
    actual.sort_unstable();
    actual
}

#[test]
fn validator_checks_generated_response_examples() {
    let doc = openapi_value();
    let mut errors = Vec::new();
    for (path, item) in doc["paths"].as_object().unwrap() {
        for (method, operation) in item.as_object().unwrap() {
            for (status, response) in operation["responses"].as_object().unwrap() {
                let media = &response["content"]["application/json"];
                if let Some(example) = media.get("example") {
                    validate(&doc, schema_for(&doc, method, path, status.parse().unwrap()), example, path, &mut errors);
                }
            }
        }
    }
    assert!(errors.is_empty(), "documented examples: {errors:?}");
    let actual = permissive_responses(&doc);
    let unexpected: Vec<_> = actual.iter().filter(|entry| !PERMISSIVE_ALLOWED.contains(entry)).collect();
    println!("{} unexpected permissive responses: {unexpected:?}", unexpected.len());
}

#[test]
fn documented_json_responses_are_not_permissive() {
    let doc = openapi_value();
    let actual = permissive_responses(&doc);
    let unexpected: Vec<_> = actual.iter().filter(|entry| !PERMISSIVE_ALLOWED.contains(entry)).collect();
    assert_eq!(
        actual,
        PERMISSIVE_ALLOWED,
        "{} unexpected permissive responses: {unexpected:?}",
        unexpected.len()
    );
}

fn check_response(doc: &Value, method: &str, path: &str, expected: u16, response: (u16, Value), errors: &mut Vec<String>) {
    assert_eq!(response.0, expected, "unexpected status: {method} {path}");
    validate(
        doc,
        schema_for(doc, method, path, expected),
        &response.1,
        &format!("{method} {path} {expected}"),
        errors,
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn local_resource_responses_match_documented_schemas() {
    let env = boot().await;
    let api = env.admin().await;
    let doc = openapi_value();
    let mut errors = Vec::new();
    check_response(
        &doc,
        "post",
        "/api/v1/tokens",
        201,
        api.post("/api/v1/tokens", json!({"name":"contract","scopes":["read"]})).await,
        &mut errors,
    );
    for path in ["/api/v1/missions", "/api/v1/tokens", "/api/v1/diagnostics", "/api/v1/auth/state"] {
        check_response(&doc, "get", path, 200, api.get(path).await, &mut errors);
    }
    check_response(
        &doc,
        "delete",
        "/api/v1/tokens/{name}",
        200,
        api.send(api.rb(Method::DELETE, "/api/v1/tokens/contract")).await,
        &mut errors,
    );
    let (status, problem) = api.get("/api/v1/commands/unknown").await;
    assert_eq!(status, 404);
    let schema = &doc["paths"]["/api/v1/commands/{id}"]["get"]["responses"]["404"]["content"]["application/problem+json"]["schema"];
    assert_eq!(schema["$ref"], "#/components/schemas/ProblemDetails");
    validate(&doc, schema, &problem, "GET unknown command 404", &mut errors);
    env.stop().await;
    assert!(errors.is_empty(), "schema mismatches:\n{}", errors.join("\n"));
}

#[tokio::test(flavor = "multi_thread")]
async fn worker_resource_responses_match_documented_schemas() {
    let env = boot().await;
    let api = env.admin().await;
    let token = api.add_worker("w1").await;
    let (mut worker, _) = Fw::connect_settled(&env, &token, "contract-worker", 0).await;
    let doc = openapi_value();
    let mut errors = Vec::new();
    for (url, path) in [
        ("/api/v1/missions", "/api/v1/missions"),
        ("/api/v1/workers", "/api/v1/workers"),
        ("/api/v1/workers/w1", "/api/v1/workers/{name}"),
    ] {
        check_response(&doc, "get", path, 200, api.get(url).await, &mut errors);
    }
    for (url, path, operation, result) in [
        (
            "/api/v1/workers/w1/usage?wait_ms=5000",
            "/api/v1/workers/{name}/usage",
            "usage.snapshot",
            json!({"providers":[],"observed_at":"2026-11-13T00:00:00Z"}),
        ),
        (
            "/api/v1/workers/w1/sessions?wait_ms=5000",
            "/api/v1/workers/{name}/sessions",
            "session.list",
            json!({"sessions":[{"operation_id":"op-1"}],"total":1,"offset":0}),
        ),
        (
            "/api/v1/workers/w1/missions?wait_ms=5000",
            "/api/v1/workers/{name}/missions",
            "mission.list",
            json!({"missions":[{"id":"m1","name":"mission","status":"RUNNING"}]}),
        ),
        (
            "/api/v1/missions/m1?worker=w1&wait_ms=5000",
            "/api/v1/missions/{id}",
            "mission.status",
            json!({"mission":{"id":"m1","name":"mission","status":"RUNNING","cwd":"/srv/work","objective":"contract fixture"}}),
        ),
    ] {
        let read_api = Api {
            c: api.c.clone(),
            base: api.base.clone(),
            cookie: api.cookie.clone(),
            csrf: api.csrf.clone(),
            bearer: None,
        };
        let read = tokio::spawn(async move { read_api.get(url).await });
        let command = worker.recv().await;
        assert_eq!(command["payload"]["operation"], operation);
        let id = command["payload"]["request_id"].as_str().unwrap().to_owned();
        worker
            .send(
                "command.result",
                json!({"schema_version":1,"request_id":id,"operation":operation,"outcome":"ok","result":result,"error":null}),
            )
            .await;
        check_response(&doc, "get", path, 200, read.await.unwrap(), &mut errors);
        check_response(
            &doc,
            "get",
            "/api/v1/commands/{id}",
            200,
            api.get(&format!("/api/v1/commands/{id}")).await,
            &mut errors,
        );
    }
    env.stop().await;
    assert!(errors.is_empty(), "schema mismatches:\n{}", errors.join("\n"));
}
