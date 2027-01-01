//! OpenAPI document generated from the coordinator route policy table and Rust response types.

use crate::http::{Access, MAX_JSON_ARRAY_ITEMS, MAX_JSON_DEPTH, MAX_JSON_OBJECT_FIELDS, MAX_JSON_STRING_BYTES, ROUTES};
use axum::response::IntoResponse;
use serde::Serialize;
use serde_json::{json, Map, Value};
use utoipa::OpenApi;

#[derive(Serialize, utoipa::ToSchema)]
struct ErrorDetail {
    code: String,
    message: String,
}

#[derive(Serialize, utoipa::ToSchema)]
struct ProblemDetails {
    #[serde(rename = "type")]
    #[schema(rename = "type")]
    type_uri: String,
    title: String,
    status: u16,
    detail: String,
    code: String,
    error: ErrorDetail,
}

#[derive(Serialize, utoipa::ToSchema)]
struct CommandOutcome {
    request_id: String,
    target: String,
    mutating: bool,
    #[schema(value_type = Object)]
    request: Value,
    state: String,
    operation: String,
    #[schema(value_type = Option<Object>)]
    result: Option<Value>,
    created_at: i64,
    updated_at: i64,
}

#[derive(Serialize, utoipa::ToSchema)]
struct TokenInfo {
    name: String,
    #[schema(pattern = "^[0-9a-f]{16}$")]
    id: Option<String>,
    scopes: Vec<String>,
    created_at: String,
    last_used: Option<String>,
    last_address: Option<String>,
    expires_at: Option<String>,
    #[schema(required = false)]
    allowed_cidrs: Vec<String>,
    #[schema(required = false)]
    allowed_workers: Vec<String>,
}

#[derive(Serialize, utoipa::ToSchema)]
struct TokenList {
    tokens: Vec<TokenInfo>,
}

#[derive(Serialize, utoipa::ToSchema)]
struct TokenCreate {
    name: String,
    scopes: Option<Vec<String>>,
    expires_days: Option<u32>,
    allowed_cidrs: Option<Vec<String>>,
    allowed_workers: Option<Vec<String>>,
}

#[derive(Serialize, utoipa::ToSchema)]
struct TokenCreated {
    token: TokenInfo,
    #[schema(pattern = "^lbr_pat_[0-9a-f]{16}_[0-9a-f]{64}$")]
    secret: String,
}

#[derive(OpenApi)]
#[openapi(components(schemas(ErrorDetail, ProblemDetails, CommandOutcome, TokenInfo, TokenList, TokenCreate, TokenCreated)))]
struct ApiSchemas;

fn operation_id(path: &str, method: &str) -> String {
    let tail = path.strip_prefix("/api/v1/").unwrap_or(path);
    let mut id = method.to_ascii_lowercase();
    for part in tail.split('/') {
        if part.starts_with('{') {
            id.push_str("_by_");
            id.push_str(part.trim_matches(['{', '}']));
        } else {
            id.push('_');
            id.push_str(&part.replace('.', "_"));
        }
    }
    id
}

fn token_create_schema() -> Value {
    json!({
        "type":"object",
        "additionalProperties":false,
        "required":["name"],
        "properties":{
            "name":{"type":"string","minLength":1,"maxLength":63,"pattern":"^[a-z0-9][a-z0-9-]*$"},
            "scopes":{"type":"array","minItems":1,"maxItems":5,"uniqueItems":true,"items":{"type":"string","enum":["read","operate","terminal:view","terminal:write","admin"]}},
            "expires_days":{"type":"integer","minimum":0,"maximum":3650},
            "allowed_cidrs":{"type":"array","maxItems":32,"uniqueItems":true,"items":{"type":"string","maxLength":64,"pattern":"^[0-9a-fA-F:.]+/[0-9]{1,3}$"}},
            "allowed_workers":{"type":"array","maxItems":32,"uniqueItems":true,"items":{"type":"string","minLength":1,"maxLength":63,"pattern":"^[a-z0-9][a-z0-9-]*$"},"description":"Empty or omitted means all workers; a non-empty list restricts this token to those enrolled workers."}
        }
    })
}

fn response_schema(path: &str, method: &str) -> Value {
    if let Some(schema) = crate::openapi_workers::response(path, method)
        .or_else(|| crate::openapi_missions::response(path, method))
        .or_else(|| crate::openapi_misc::response(path, method))
    {
        return schema;
    }
    if path == "/api/v1/auth/passkeys" && method == "GET" {
        return json!({
            "type":"object","required":["passkeys"],"additionalProperties":false,
            "properties":{"passkeys":{"type":"array","items":{
                "type":"object","required":["id","name","provider_aaguid","created_at","last_used","synced","backup_eligible"],"additionalProperties":false,
                "properties":{
                    "id":{"type":"string","minLength":1,"maxLength":1024},
                    "name":{"type":"string","minLength":1,"maxLength":128},
                    "provider_aaguid":{"type":["string","null"],"maxLength":36},
                    "created_at":{"type":"string","format":"date-time"},
                    "last_used":{"type":["string","null"],"format":"date-time"},
                    "synced":{"type":"boolean"},"backup_eligible":{"type":"boolean"}
                }
            }}}
        });
    }
    if path == "/api/v1/auth/state" && method == "GET" {
        return json!({
            "type":"object",
            "required":["setup_required","authenticated","passkey_sign_in_available","passkey_canonical_origin","totp_enabled"],
            "properties":{
                "setup_required":{"type":"boolean"},
                "authenticated":{"type":"boolean"},
                "passkey_sign_in_available":{"type":"boolean"},
                "passkey_canonical_origin":{"type":["string","null"],"format":"uri"},
                "totp_enabled":{"type":"boolean"},
                "session":{"type":"object","required":["remember","expires_at","idle_timeout_secs"],"properties":{
                    "remember":{"type":"boolean"},
                    "expires_at":{"type":"integer"},
                    "idle_timeout_secs":{"type":"integer","minimum":1}
                },"additionalProperties":false}
            },
            "additionalProperties":true
        });
    }
    if path == "/api/v1/workers" && method == "GET" {
        return json!({"type":"object","required":["workers"],"properties":{"workers":{"type":"array","items":{
            "type":"object","required":["name","state","last_seen"],"properties":{
                "name":{"type":"string"},"state":{"type":"string","enum":["online","offline"]},
                "last_seen":{"type":["integer","null"]}
            },"additionalProperties":true
        }}},"additionalProperties":false});
    }
    if path == "/api/v1/workers/{name}" && method == "GET" {
        return json!({"type":"object","required":["name","state","last_seen"],"properties":{
            "name":{"type":"string"},"state":{"type":"string","enum":["online","offline"]},
            "last_seen":{"type":["integer","null"]}
        },"additionalProperties":true});
    }
    if path == "/api/v1/security/notifications" && method == "GET" {
        return json!({"type":"object","required":["notifications"],"properties":{"notifications":{"type":"array","items":{
            "type":"object","required":["id","category","created_at"],"properties":{
                "id":{"type":"string"},"category":{"type":"string"},"created_at":{"type":"integer"}
            },"additionalProperties":false
        }}},"additionalProperties":false});
    }
    if path.ends_with("/registration/start") && method == "POST" {
        return json!({"type":"object","required":["challenge_id","options"],"properties":{"challenge_id":{"type":"string","minLength":64,"maxLength":64},"options":{"type":"object"}},"additionalProperties":false});
    }
    if (path.ends_with("/assertion/start") || path.ends_with("/step-up/start")) && method == "POST" {
        return json!({"type":"object","required":["challenge_id","options"],"properties":{"challenge_id":{"type":"string","minLength":64,"maxLength":64},"options":{"type":"object"}},"additionalProperties":false});
    }
    if path == "/api/v1/missions" && method == "GET" {
        return json!({"$ref":"#/components/schemas/MissionListPage"});
    }
    if path == "/api/v1/tokens" && method == "GET" {
        return json!({"$ref":"#/components/schemas/TokenList"});
    }
    if path == "/api/v1/tokens" && method == "POST" {
        return json!({"$ref":"#/components/schemas/TokenCreated"});
    }
    if path == "/api/v1/commands/{id}"
        || path == "/api/v1/commands"
        || matches!(
            path,
            "/api/v1/workers/{name}/missions" | "/api/v1/workers/{name}/sessions" | "/api/v1/workers/{name}/usage"
        )
        || path == "/api/v1/missions/{id}/station"
        || (matches!(
            path,
            "/api/v1/missions/{id}/tasks" | "/api/v1/missions/{id}/events" | "/api/v1/missions/{id}/operations"
        ) && method == "GET")
    {
        json!({"$ref":"#/components/schemas/CommandOutcome"})
    } else {
        json!({"type":"object","additionalProperties":true})
    }
}

fn operation(path: &str, method: &str, access: Access, scope: &str) -> Value {
    let mut op = json!({
        "operationId": operation_id(path, method),
        "summary": format!("{} {}", method.to_ascii_uppercase(), path),
        "responses": {
            "200": {"description":"Successful response","content":{"application/json":{"schema":response_schema(path, method)}}},
            "201": {"description":"Resource created","content":{"application/json":{"schema":{"type":"object","additionalProperties":true}}}},
            "202": {"description":"Command accepted for durable asynchronous processing","headers":{"Location":{"schema":{"type":"string","format":"uri-reference"}}},"content":{"application/json":{"schema":{"type":"object","additionalProperties":true}}}},
            "204": {"description":"Resource deleted"},
            "400": {"description":"Invalid request","content":{"application/problem+json":{"schema":{"$ref":"#/components/schemas/ProblemDetails"}}}},
            "401": {"description":"Authentication required","content":{"application/problem+json":{"schema":{"$ref":"#/components/schemas/ProblemDetails"}}}},
            "403": {"description":"Insufficient scope or forbidden request","content":{"application/problem+json":{"schema":{"$ref":"#/components/schemas/ProblemDetails"}}}},
            "404": {"description":"Resource not found","content":{"application/problem+json":{"schema":{"$ref":"#/components/schemas/ProblemDetails"}}}},
            "412": {"description":"The supplied task revision is stale","content":{"application/problem+json":{"schema":{"$ref":"#/components/schemas/ProblemDetails"}}}},
            "428": {"description":"A required If-Match precondition was not supplied","content":{"application/problem+json":{"schema":{"$ref":"#/components/schemas/ProblemDetails"}}}},
            "409": {"description":"The requested change conflicts with current state, or a worker reports an uncertain outcome; inspect the command at Location before retrying","headers":{"Location":{"schema":{"type":"string","format":"uri-reference"}}},"content":{"application/problem+json":{"schema":{"$ref":"#/components/schemas/ProblemDetails"}}}},
            "413": {"description":"The request body or command request exceeds its byte limit","content":{"application/problem+json":{"schema":{"$ref":"#/components/schemas/ProblemDetails"}}}},
            "422": {"description":"The worker does not support this operation","content":{"application/problem+json":{"schema":{"$ref":"#/components/schemas/ProblemDetails"}}}},
            "415": {"description":"Mutation body is not application/json","content":{"application/problem+json":{"schema":{"$ref":"#/components/schemas/ProblemDetails"}}}},
            "405": {"description":"Method not allowed","headers":{"Allow":{"schema":{"type":"string"}}},"content":{"application/problem+json":{"schema":{"$ref":"#/components/schemas/ProblemDetails"}}}},
            "500": {"description":"Internal server error","content":{"application/problem+json":{"schema":{"$ref":"#/components/schemas/ProblemDetails"}}}},
            "429": {"description":"Rate limited","headers":{"Retry-After":{"schema":{"type":"integer"}}},"content":{"application/problem+json":{"schema":{"$ref":"#/components/schemas/ProblemDetails"}}}}
        }
    });
    op["responses"]["400"]["content"]["application/problem+json"]["example"] = json!({
        "type":"https://llm-tools.dev/problems/invalid-request",
        "title":"Invalid request",
        "status":400,
        "detail":"The request does not match the documented fields.",
        "code":"invalid-request",
        "error":{"code":"invalid-request","message":"The request does not match the documented fields."}
    });
    if path == "/api/v1/tokens" && method == "POST" {
        op["requestBody"] = json!({
            "required":true,
            "content":{"application/json":{"schema":token_create_schema()}}
        });
        op["responses"]["201"] = json!({
            "description":"Token created; secret is returned once",
            "content":{"application/json":{"schema":{"$ref":"#/components/schemas/TokenCreated"}}}
        });
    }
    if path == "/api/v1/commands" {
        op["parameters"] = json!([{
            "name":"Idempotency-Key",
            "in":"header",
            "required":false,
            "description":"When supplied, this value is used as the durable command request_id.",
            "schema":{"type":"string","minLength":1,"maxLength":128,"pattern":"^[A-Za-z0-9._-]+$"}
        }]);
        op["responses"]["202"] = json!({
            "description":"Command is queued or has not completed",
            "headers":{"Location":{"schema":{"type":"string","format":"uri-reference"}}},
            "content":{"application/json":{"schema":{"$ref":"#/components/schemas/CommandOutcome"}}}
        });
    }
    if path == "/api/v1/missions" && method == "GET" {
        op["parameters"] = json!([
            {"name":"q","in":"query","required":false,"schema":{"type":"string","maxLength":256}},
            {"name":"worker","in":"query","required":false,"schema":{"type":"string","maxLength":63}},
            {"name":"status","in":"query","required":false,"schema":{"type":"string","maxLength":256}},
            {"name":"sort","in":"query","required":false,"schema":{"type":"string","enum":["name","status","worker","updated"]}},
            {"name":"order","in":"query","required":false,"schema":{"type":"string","enum":["asc","desc"]}},
            {"name":"limit","in":"query","required":false,"description":"Page size, default 100, maximum 500.","schema":{"type":"integer","minimum":1,"maximum":500}},
            {"name":"cursor","in":"query","required":false,"description":"Authenticated and encrypted opaque cursor returned as next_cursor; bound to this filter set.","schema":{"type":"string","maxLength":2048}},
            {"name":"offset","in":"query","required":false,"deprecated":true,"description":"Legacy pagination; use cursor.","schema":{"type":"integer","minimum":0}}
        ]);
        op["responses"]["200"]["content"]["application/json"]["example"] = json!({
            "missions":[],"total":0,"offset":0,"next_cursor":null,"statuses":{}
        });
    }
    if method == "POST" || method == "PATCH" || method == "PUT" {
        op["requestBody"] = json!({
            "required": method == "POST" || method == "PUT",
            "content":{"application/json":{"schema":{"$ref":"#/components/schemas/BoundedRequestObject"}}}
        });
    }
    if path == "/api/v1/missions/{id}/tasks" && method == "POST" {
        op["requestBody"]["content"]["application/json"]["example"] = json!({
            "title":"Review API behavior",
            "prompt":"Check the resource endpoint and report any mismatch.",
            "priority":0,
            "depends_on":[],
            "acceptance":["The documented response matches the CLI contract."]
        });
    }
    if path == "/api/docs" && method == "GET" {
        op["responses"]["200"]["content"] = json!({"text/html":{"schema":{"type":"string"}}});
    }
    if path == "/api/v1/auth/passkeys/assertion/finish" && method == "POST" {
        op["security"] = json!([{"passkeyTicket":[]}]);
        op["x-principal-type"] = json!("single-use-browser-ticket");
    }
    if path == "/api/v1/workers" && method == "POST" {
        op["requestBody"]["content"]["application/json"]["schema"] = json!({
            "type":"object","additionalProperties":false,"required":["name"],
            "properties":{"name":{"type":"string","minLength":1,"maxLength":63,"pattern":"^[a-z0-9][a-z0-9-]*$"}}
        });
        op["responses"]["201"] = json!({"description":"Worker enrolled; secrets and any client private key are returned once","content":{"application/json":{"schema":{"type":"object","required":["name","token","mutual_tls"],"properties":{"name":{"type":"string"},"token":{"type":"string"},"mutual_tls":{"type":"boolean"},"client_certificate":{"type":"string"},"client_private_key":{"type":"string","writeOnly":true}},"additionalProperties":false}}}});
    }
    // Logout revokes the authenticated session and has no request payload.
    // Describing the generic POST body here makes Schemathesis correctly flag
    // the handler for accepting the documented-invalid empty request.
    if path == "/api/v1/auth/logout" && method == "POST" {
        op.as_object_mut().expect("operation object").remove("requestBody");
    }
    if path == "/api/v1/tokens" && method == "POST" {
        op["requestBody"] = json!({
            "required":true,
            "content":{"application/json":{
                "schema":token_create_schema(),
                "example":{"name":"automation-read","scopes":["read"],"expires_days":30}
            }}
        });
    }
    if path == "/api/v1/auth/login" && method == "POST" {
        op["requestBody"] = json!({
            "required":true,
            "content":{"application/json":{"schema":{
                "type":"object",
                "additionalProperties":false,
                "required":["username","password"],
                "properties":{
                    "username":{"type":"string","minLength":1,"maxLength":64,"pattern":"^[A-Za-z0-9._@-]+$"},
                    "password":{"type":"string","minLength":12,"maxLength":256},
                    "remember":{"type":"boolean"},
                    "totp_code":{"type":"string","maxLength":16,"description":"Authenticator code; not together with recovery_code."},
                    "recovery_code":{"type":"string","maxLength":64,"description":"A one-time recovery code."}
                }
            }}}
        });
        op["requestBody"]["content"]["application/json"]["example"] = json!({
            "username":"operator","password":"replace-with-your-password","remember":false
        });
    }
    if let Some((required, properties)) = match (path, method) {
        ("/api/v1/auth/step-up", "POST") => Some((
            json!(["password"]),
            json!({"password":{"type":"string","maxLength":256},"totp_code":{"type":"string","maxLength":16},"recovery_code":{"type":"string","maxLength":64}}),
        )),
        ("/api/v1/auth/totp/enroll", "POST") => Some((json!(["current_password"]), json!({"current_password":{"type":"string","maxLength":256}}))),
        ("/api/v1/auth/totp/confirm", "POST") => Some((json!(["code"]), json!({"code":{"type":"string","maxLength":16}}))),
        ("/api/v1/auth/passkeys/step-up/start", "POST") => Some((json!([]), json!({}))),
        ("/api/v1/auth/passkeys/step-up/finish", "POST") => Some((
            json!(["challenge_id", "credential"]),
            json!({"challenge_id":{"type":"string","minLength":64,"maxLength":64},"credential":{"type":"object"}}),
        )),
        ("/api/v1/auth/passkeys/{id}", "PATCH") => Some((json!(["name"]), json!({"name":{"type":"string","minLength":1,"maxLength":64}}))),
        ("/api/v1/auth/totp/disable", "POST") => Some((
            json!(["current_password", "code"]),
            json!({"current_password":{"type":"string","maxLength":256},"code":{"type":"string","maxLength":16}}),
        )),
        _ => None,
    } {
        op["requestBody"] = json!({"required":true,"content":{"application/json":{"schema":{
            "type":"object","additionalProperties":false,"required":required,"properties":properties
        }}}});
    }
    if path == "/api/v1/audit" {
        op["parameters"] = json!([
            {"name":"limit","in":"query","required":false,"schema":{"type":"integer","minimum":1,"maximum":500,"default":100}},
            {"name":"cursor","in":"query","required":false,"schema":{"type":"string","maxLength":2048,"description":"next_cursor of the previous page."}}
        ]);
    }
    if path.ends_with("/registration/start") && method == "POST" {
        op["requestBody"] = json!({"required":true,"content":{"application/json":{"schema":{"type":"object","required":["name"],"additionalProperties":false,"properties":{"name":{"type":"string","minLength":1,"maxLength":64}}}}}});
    }
    if path.ends_with("/registration/finish") && method == "POST" {
        op["requestBody"] = json!({"required":true,"content":{"application/json":{"schema":{"type":"object","required":["challenge_id","credential"],"additionalProperties":false,"properties":{"challenge_id":{"type":"string","minLength":64,"maxLength":64},"credential":{"type":"object"}}}}}});
    }
    if path.ends_with("/assertion/start") && method == "POST" {
        op["requestBody"] = json!({"required":true,"content":{"application/json":{"schema":{"type":"object","additionalProperties":false}}}});
    }
    if path.ends_with("/assertion/finish") && method == "POST" {
        op["requestBody"] = json!({"required":true,"content":{"application/json":{"schema":{"type":"object","required":["challenge_id","credential"],"additionalProperties":false,"properties":{"challenge_id":{"type":"string","minLength":64,"maxLength":64},"credential":{"type":"object"}}}}}});
    }
    if path == "/api/v1/auth/password" && method == "POST" {
        op["requestBody"] = json!({
            "required":true,
            "content":{"application/json":{"schema":{
                "type":"object",
                "additionalProperties":false,
                "required":["current","new"],
                "properties":{
                    "current":{"type":"string","minLength":12,"maxLength":256},
                    "new":{"type":"string","minLength":15,"maxLength":256},
                    "keep_api_tokens":{"type":"boolean"}
                }
            }}}
        });
    }
    if path == "/api/v1/auth/setup" && method == "POST" {
        op["requestBody"] = json!({
            "required":true,
            "content":{"application/json":{"schema":{
                "type":"object",
                "additionalProperties":false,
                "required":["setup_token","username","password"],
                "properties":{
                    "setup_token":{"type":"string","minLength":1,"maxLength":256},
                    "username":{"type":"string","minLength":1,"maxLength":64,"pattern":"^[A-Za-z0-9._@-]+$"},
                    "password":{"type":"string","minLength":15,"maxLength":256}
                }
            }}}
        });
    }
    if path == "/api/v1/commands" && method == "POST" {
        op["requestBody"] = json!({
            "required":true,
            "content":{"application/json":{"schema":{
                "type":"object",
                "additionalProperties":false,
                "required":["target","request"],
                "properties":{
                    "target":{"type":"string","minLength":1,"maxLength":63,"pattern":"^[a-z0-9][a-z0-9-]*$"},
                    "wait_ms":{"type":"integer","minimum":0,"maximum":30000},
                    "request":{"type":"object","additionalProperties":false,"required":["schema_version","operation","request_id"],"properties":{
                        "schema_version":{"type":"integer","const":1},
                        "operation":{"type":"string","minLength":1,"maxLength":128},
                        "request_id":{"type":"string","minLength":1,"maxLength":128,"pattern":"^[A-Za-z0-9._-]+$"},
                        "mission_id":{"type":["string","null"],"maxLength":128},
                        "target":{"type":"string","minLength":1,"maxLength":63},
                        "params":{"type":"object","maxProperties":128}
                    }}
                }
            }}}
        });
    }
    if path == "/api/v1/missions" && method == "POST" {
        op["description"] = json!("JSON body includes mission.create parameters and an optional worker. Without worker the coordinator places the mission on the online worker that allows control and creation, has a requested provider ready in its latest usage snapshot and has the fewest active missions (ties by name), and the response carries placement {worker, reason}; with no eligible worker the answer is 409 no-eligible-worker with a reason per worker in error.details.workers. A named worker always wins. The worker's local allow-create and real-path policy remain authoritative. A command template and a verifier command or file return unsupported-remote-option; verifier_name selects a verifier declared in the worker's configuration (unknown-verifier otherwise).");
        op["requestBody"]["content"]["application/json"]["schema"] = json!({
            "allOf": [
                {"$ref":"#/components/schemas/BoundedRequestObject"},
                {"type":"object","properties":{
                    "worker":{"type":"string","minLength":1,"maxLength":63,"pattern":"^[a-z0-9][a-z0-9-]*$"},
                    "auto_continue":{"type":"boolean"},
                    "include_config":{"type":"boolean"},
                    "verifier_name":{"type":"string","minLength":1,"maxLength":64,"pattern":"^[a-z0-9][a-z0-9_-]*$"},
                    "verifier_timeout":{"type":"number","exclusiveMinimum":0,"maximum":3600},
                    "log_max_bytes":{"type":"integer","minimum":1024,"maximum":1073741824},
                    "log_rotations":{"type":"integer","minimum":0,"maximum":20},
                    "log_retained_runs":{"type":"integer","minimum":1,"maximum":1000},
                    "capacity_refresh_seconds":{"type":"integer","minimum":5,"maximum":3600}
                }}
            ]
        });
    }
    if path == "/api/v1/workers/{name}/doctor" || path == "/api/v1/workers/{name}/agents" {
        op["parameters"] = json!([{"name":"mission","in":"query","required":false,"schema":{"type":"string","maxLength":63}},
                                  {"name":"wait_ms","in":"query","required":false,"schema":{"type":"integer","minimum":0,"maximum":30000}}]);
    }
    if path == "/api/v1/workers/{name}/missions" {
        op["parameters"] = json!([
            {"name":"include_config","in":"query","required":false,"schema":{"type":"boolean","default":false}},
            {"name":"wait_ms","in":"query","required":false,"schema":{"type":"integer","minimum":0,"maximum":30000}}
        ]);
    }
    if path == "/api/v1/workers/{name}/sessions" {
        op["parameters"] = json!([
            {"name":"mission","in":"query","required":false,"schema":{"type":"string","maxLength":63,"description":"Optional mission selector; omitted lists sessions across the worker."}},
            {"name":"limit","in":"query","required":false,"schema":{"type":"integer","minimum":1,"maximum":1000,"default":100}},
            {"name":"cursor","in":"query","required":false,"schema":{"type":"string","maxLength":2048,"description":"Opaque continuation cursor; cannot be combined with offset."}},
            {"name":"offset","in":"query","required":false,"schema":{"type":"integer","minimum":0,"default":0,"description":"Legacy numeric position; use cursor for continuation."}},
            {"name":"wait_ms","in":"query","required":false,"schema":{"type":"integer","minimum":0,"maximum":30000}}
        ]);
    }
    if path == "/api/v1/workers/{name}/usage" {
        op["parameters"] = json!([{"name":"wait_ms","in":"query","required":false,"schema":{"type":"integer","minimum":0,"maximum":30000}}]);
    }
    if path == "/api/v1/workers/{name}/audit" {
        op["parameters"] = json!([{"name":"limit","in":"query","required":false,"schema":{"type":"integer","minimum":0,"maximum":10000}},
                                  {"name":"wait_ms","in":"query","required":false,"schema":{"type":"integer","minimum":0,"maximum":30000}}]);
    }
    if path == "/api/v1/missions/{id}/settings" && method == "GET" {
        op["responses"]["200"]["content"]["application/json"]["schema"] = json!({
            "type":"object",
            "properties": {
                "schema_version":{"type":"integer"}, "mission_id":{"type":"string"},
                "auto_continue":{"type":"boolean"}, "suspend_when_rate_limited":{"type":"boolean"},
                "colour":{"type":["integer","null"],"minimum":1,"maximum":8},
                "execution_policy":{"type":"object","additionalProperties":true}
            }
        });
    }
    if path == "/api/v1/missions/{id}/settings" && method == "PATCH" {
        op["requestBody"]["content"]["application/json"]["schema"] = json!({
            "allOf":[
                {"$ref":"#/components/schemas/BoundedRequestObject"},
                {"type":"object","properties":{
                    "auto_continue":{"type":"boolean"}, "teams":{"type":"boolean"},
                    "token_spend":{"type":"string","enum":["low","medium","high"]},
                    "suspend_when_rate_limited":{"type":"boolean"},
                    "colour":{"oneOf":[{"type":"string","const":"auto"},{"type":"string","pattern":"^[1-8]$"}]}
                }}
            ]
        });
    }
    if let Some(params) = op.get_mut("parameters").and_then(Value::as_array_mut) {
        for segment in path.split('/') {
            if segment.starts_with('{') && segment.ends_with('}') {
                params.push(json!({"name":segment.trim_matches(['{','}']),"in":"path","required":true,"schema":{"type":"string"}}));
            }
        }
    } else if path.contains('{') {
        op["parameters"] = Value::Array(
            path.split('/')
                .filter(|segment| segment.starts_with('{') && segment.ends_with('}'))
                .map(|segment| {
                    json!({
                        "name":segment.trim_matches(['{','}']),"in":"path","required":true,"schema":{"type":"string"}
                    })
                })
                .collect(),
        );
    }
    if path == "/api/v1/missions/{id}" || path.starts_with("/api/v1/missions/{id}/") {
        let mut params = op["parameters"].as_array().cloned().unwrap_or_default();
        params.push(json!({
            "name":"worker","in":"query","required":true,
            "description":"Worker that owns this mission ID.",
            "schema":{"type":"string","minLength":1,"maxLength":63,"pattern":"^[a-z0-9][a-z0-9-]*$"}
        }));
        if method == "GET" {
            params.push(json!({
                "name":"wait_ms","in":"query","required":false,
                "description":"Wait for the worker response for up to 30 seconds; otherwise return its durable pending command.",
                "schema":{"type":"integer","minimum":0,"maximum":30000}
            }));
        }
        if matches!(path, "/api/v1/missions/{id}/proposals") && method == "GET" {
            params.extend([
                json!({"name":"status","in":"query","required":false,"schema":{"type":"string","enum":["PENDING","ACCEPTED","REJECTED","ALL"]}}),
                json!({"name":"limit","in":"query","required":false,"schema":{"type":"integer","minimum":1,"maximum":1000}}),
                json!({"name":"after","in":"query","required":false,"schema":{"type":"integer","minimum":0}}),
            ]);
        }
        if method == "PATCH" || path.ends_with("/verify") || path.ends_with("/{action}") {
            params.push(json!({
                "name":"If-Match","in":"header","required":false,
                "description":"Task revision ETag returned by GET /missions/{id}/tasks/{n}; maps to expected_revision.",
                "schema":{"type":"string","minLength":3,"maxLength":32,"pattern":"^\\\"[0-9]+\\\"$"}
            }));
        }
        if path == "/api/v1/missions/{id}/tasks/{n}" && method == "GET" {
            op["responses"]["200"]["headers"] = json!({
                "ETag":{"description":"Strong task revision tag, when the worker answered synchronously.","schema":{"type":"string","pattern":"^\\\"[0-9]+\\\"$"}}
            });
        }
        if method == "GET"
            && matches!(
                path,
                "/api/v1/missions/{id}/tasks" | "/api/v1/missions/{id}/events" | "/api/v1/missions/{id}/operations"
            )
        {
            let legacy_key = match path {
                "/api/v1/missions/{id}/events" => "after",
                _ => "offset",
            };
            params.push(json!({
                "name":"cursor","in":"query","required":false,
                "description":"Authenticated and encrypted opaque cursor returned as next_cursor; bound to worker, mission, resource, and limit.",
                "schema":{"type":"string","maxLength":2048}
            }));
            params.push(json!({
                "name":legacy_key,"in":"query","required":false,"deprecated":true,
                "description":"Legacy numeric pagination. Use cursor instead; ignored when cursor is supplied.",
                "schema":{"type":"integer","minimum":0}
            }));
            params.push(json!({
                "name":"limit","in":"query","required":false,
                "schema":{"type":"integer","minimum":1,"maximum":1000}
            }));
        }
        op["parameters"] = Value::Array(params);
    }
    if access == Access::Authed {
        op["security"] = json!([{"bearerAuth":[]}, {"cookieSession":[]}]);
        op["x-required-scope"] = if scope == "terminal:conditional" {
            json!(["terminal:view", "terminal:write"])
        } else {
            json!(scope.split('|').collect::<Vec<_>>())
        };
    } else if access == Access::Session {
        op["security"] = json!([{"cookieSession":[]}]);
        op["x-principal-type"] = json!("browser-session");
    } else if access == Access::WorkerToken {
        op["security"] = json!([{"workerBearer":[]}]);
    } else {
        op["security"] = json!([]);
    }
    op
}

fn bounded_value_schema(depth: usize) -> Value {
    let mut choices = vec![
        json!({"type":"string","maxLength":MAX_JSON_STRING_BYTES}),
        json!({"type":"number"}),
        json!({"type":"integer"}),
        json!({"type":"boolean"}),
        json!({"type":"null"}),
    ];
    if depth < MAX_JSON_DEPTH {
        let next = format!("#/components/schemas/BoundedJsonValueDepth{}", depth + 1);
        choices.push(json!({"type":"array","maxItems":MAX_JSON_ARRAY_ITEMS,"items":{"$ref":next}}));
        choices.push(json!({"type":"object","maxProperties":MAX_JSON_OBJECT_FIELDS,"propertyNames":{"maxLength":128},"additionalProperties":{"$ref":next}}));
    }
    json!({"anyOf":choices})
}

/// Build a stable OpenAPI 3.1 document from the same table used for auth policy enumeration.
pub fn openapi_value() -> Value {
    let mut doc = serde_json::to_value(ApiSchemas::openapi()).expect("OpenAPI schema serializes");
    doc["openapi"] = json!("3.1.0");
    doc["info"] = json!({
        "title":"LLM Bridge Coordinator API",
        "version":"v1",
        "license":{"name":"Apache-2.0","url":"https://www.apache.org/licenses/LICENSE-2.0"},
        "description":"Versioned coordinator API. Additive changes are made within v1; breaking changes require v2."
    });
    doc["servers"] = json!([{"url":"/"}]);
    doc["components"]["securitySchemes"] = json!({
        "bearerAuth":{"type":"http","scheme":"bearer","bearerFormat":"LLM Bridge API token"},
        "cookieSession":{"type":"apiKey","in":"cookie","name":"__Host-bridge_session"},
        "passkeyTicket":{"type":"apiKey","in":"cookie","name":"__Host-bridge_passkey"},
        "workerBearer":{"type":"http","scheme":"bearer","bearerFormat":"Worker token"}
    });
    doc["components"]["schemas"]["BoundedRequestObject"] = json!({
        "type":"object",
        "maxProperties":MAX_JSON_OBJECT_FIELDS,
        "propertyNames":{"maxLength":128},
        "additionalProperties":{"$ref":"#/components/schemas/BoundedJsonValueDepth0"},
        "description":format!("JSON is limited to {MAX_JSON_DEPTH} nested levels, strings of at most {MAX_JSON_STRING_BYTES} UTF-8 bytes, arrays of at most {MAX_JSON_ARRAY_ITEMS} items and objects of at most {MAX_JSON_OBJECT_FIELDS} fields.")
    });
    doc["components"]["schemas"]["MissionListPage"] = json!({
        "type":"object",
        "required":["missions","total","offset","next_cursor","statuses"],
        "properties":{
            "missions":{
                "type":"array",
                "items":{
                    "type":"object",
                    "required":["worker","stale","mission"],
                    "properties":{
                        "worker":{"type":"string"},
                        "stale":{"type":"boolean"},
                        "mission":{
                            "type":"object",
                            "additionalProperties":true,
                            "properties":{
                                "needs_you":{
                                    "oneOf":[
                                        {
                                            "type":"object",
                                            "required":["kind","message","command"],
                                            "properties":{
                                                "kind":{"const":"provider"},
                                                "message":{"type":"string","maxLength":2048},
                                                "command":{"type":"string","maxLength":512}
                                            },
                                            "additionalProperties":false
                                        },
                                        {"type":"null"}
                                    ]
                                },
                                "attention":{
                                    "description":"Why the operator is needed, from the worker's mission status (same kinds as the CLI hint). Absent when the worker predates the field; null when nothing is needed.",
                                    "oneOf":[
                                        {
                                            "type":"object",
                                            "required":["kind","message","tasks"],
                                            "properties":{
                                                "kind":{"type":"string","enum":["approval","failed","blocked","operator","proposal","capacity","provider"]},
                                                "message":{"type":"string","maxLength":240},
                                                "tasks":{"type":"array","maxItems":8,"items":{"type":"integer","minimum":1}}
                                            },
                                            "additionalProperties":false
                                        },
                                        {"type":"null"}
                                    ]
                                },
                                "task_counts":{
                                    "type":"object",
                                    "description":"Tasks per status (QUEUED, READY, RUNNING, PAUSED, BLOCKED, VERIFYING, COMPLETED, FAILED, CANCELLED); statuses without tasks are absent. Absent when the worker predates the field.",
                                    "additionalProperties":{"type":"integer","minimum":1}
                                }
                            }
                        }
                    }
                }
            },
            "total":{"type":"integer","minimum":0},
            "offset":{"type":"integer","minimum":0,"description":"Compatibility field; use next_cursor for subsequent pages."},
            "next_cursor":{"type":["string","null"],"maxLength":2048},
            "statuses":{"type":"object","additionalProperties":{"type":"integer","minimum":0}}
        }
    });
    doc["components"]["schemas"]["CommandOutcome"]["properties"]["result"]["properties"]["result"] = json!({
        "type":"object",
        "additionalProperties":true,
        "properties":{"next_cursor":{"type":["string","null"],"maxLength":2048,"description":"Opaque continuation cursor for task, event, or operation list results."}}
    });
    for field in ["created_at", "updated_at"] {
        doc["components"]["schemas"]["CommandOutcome"]["properties"][field] = json!({"type":"integer"});
    }
    for field in ["created_at", "last_used", "expires_at"] {
        doc["components"]["schemas"]["TokenInfo"]["properties"][field] = if field == "created_at" {
            json!({"type":"string","format":"date-time"})
        } else {
            json!({"type":["string","null"],"format":"date-time"})
        };
    }
    for depth in 0..=MAX_JSON_DEPTH {
        doc["components"]["schemas"][format!("BoundedJsonValueDepth{depth}")] = bounded_value_schema(depth);
    }
    let mut paths = Map::new();
    for (path, methods, access, scope) in ROUTES {
        let item = paths.entry((*path).to_string()).or_insert_with(|| json!({}));
        for method in *methods {
            item[method.to_ascii_lowercase()] = operation(path, method, *access, scope);
        }
    }
    doc["paths"] = Value::Object(paths);
    doc
}

pub async fn document() -> impl IntoResponse {
    axum::Json(openapi_value())
}

/// Small self-hosted reference page. It contains no scripts, remote assets or inline styling.
pub async fn reference() -> impl IntoResponse {
    let doc = openapi_value();
    let mut rows = String::new();
    if let Some(paths) = doc.get("paths").and_then(Value::as_object) {
        for (path, item) in paths {
            if let Some(operations) = item.as_object() {
                for (method, operation) in operations {
                    let summary = operation.get("operationId").and_then(Value::as_str).unwrap_or("API operation");
                    rows.push_str(&format!(
                        "<tr><td>{}</td><td><code>{}</code></td><td><code>{}</code></td></tr>",
                        method.to_ascii_uppercase(),
                        path,
                        summary
                    ));
                }
            }
        }
    }
    let html = format!("<!doctype html><html lang=\"en\"><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\"><title>Coordinator API</title><main><h1>Coordinator API</h1><p>OpenAPI 3.1 document: <a href=\"/api/v1/openapi.json\">/api/v1/openapi.json</a></p><table><thead><tr><th>Method</th><th>Path</th><th>Operation</th></tr></thead><tbody>{rows}</tbody></table></main></html>");
    ([(axum::http::header::CONTENT_TYPE, "text/html; charset=utf-8")], html)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::Value;

    #[test]
    fn openapi_is_31_and_covers_every_declared_route_and_scope() {
        let doc = openapi_value();
        assert_eq!(doc["openapi"], "3.1.0");
        let paths = doc["paths"].as_object().expect("paths object");
        for (path, methods, access, scope) in ROUTES {
            let item = paths.get(*path).expect("route present in OpenAPI");
            for method in *methods {
                let operation = &item[method.to_ascii_lowercase()];
                assert!(!operation.is_null(), "{method} {path} missing");
                if *access == Access::Authed {
                    let expected = if *scope == "terminal:conditional" {
                        json!(["terminal:view", "terminal:write"])
                    } else {
                        json!(scope.split('|').collect::<Vec<_>>())
                    };
                    assert_eq!(operation["x-required-scope"], expected);
                    assert!(operation["security"][0]["bearerAuth"].as_array().unwrap().is_empty());
                } else if *access == Access::Session {
                    assert_eq!(operation["security"], json!([{"cookieSession":[]}]))
                } else if *access == Access::WorkerToken {
                    assert!(operation["security"][0]["workerBearer"].is_array());
                }
                if matches!(*method, "POST" | "PATCH") {
                    assert!(operation["responses"]["415"]["content"]["application/problem+json"].is_object());
                }
            }
        }
        for path in paths.keys() {
            assert!(ROUTES.iter().any(|(declared, _, _, _)| declared == path));
        }
        assert!(doc["components"]["schemas"]["ProblemDetails"].is_object());
        for field in ["created_at", "updated_at"] {
            assert_eq!(doc["components"]["schemas"]["CommandOutcome"]["properties"][field]["type"], "integer");
        }
        let mission_list = &doc["paths"]["/api/v1/missions"]["get"];
        let params = mission_list["parameters"].as_array().expect("mission list query parameters");
        let cursor = params
            .iter()
            .find(|param| param["name"] == "cursor" && param["in"] == "query")
            .expect("opaque cursor query parameter");
        assert_eq!(cursor["schema"]["type"], "string");
        assert_eq!(cursor["schema"]["maxLength"], 2048);
        assert!(cursor["description"].as_str().unwrap().contains("bound to this filter set"));
        assert_eq!(
            mission_list["responses"]["200"]["content"]["application/json"]["schema"]["$ref"],
            "#/components/schemas/MissionListPage"
        );
        assert_eq!(
            doc["components"]["schemas"]["MissionListPage"]["properties"]["next_cursor"]["type"],
            json!(["string", "null"])
        );
        let create = &doc["paths"]["/api/v1/missions"]["post"];
        let body_schema = &create["requestBody"]["content"]["application/json"]["schema"];
        assert!(
            body_schema["allOf"][1].get("required").is_none(),
            "worker is optional: the coordinator places the mission"
        );
        assert_eq!(body_schema["allOf"][1]["properties"]["verifier_name"]["type"], "string");
        assert_eq!(body_schema["allOf"][1]["properties"]["worker"]["type"], "string");
        let settings = &doc["paths"]["/api/v1/missions/{id}/settings"];
        assert_eq!(
            settings["get"]["responses"]["200"]["content"]["application/json"]["schema"]["properties"]["colour"]["type"],
            json!(["integer", "null"])
        );
        assert_eq!(
            settings["patch"]["requestBody"]["content"]["application/json"]["schema"]["allOf"][1]["properties"]["colour"]["oneOf"][0]["const"],
            "auto"
        );
    }

    #[test]
    fn generated_openapi_matches_committed_snapshot() {
        let generated = openapi_value();
        if std::env::var_os("UPDATE_OPENAPI_SNAPSHOT").is_some() {
            let mut bytes = serde_json::to_vec_pretty(&generated).expect("serialize generated OpenAPI");
            bytes.push(b'\n');
            std::fs::write(std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../docs/distributed/openapi.json"), bytes).expect("write OpenAPI snapshot");
            return;
        }
        let snapshot: Value = serde_json::from_str(include_str!("../../docs/distributed/openapi.json")).expect("valid snapshot");
        assert_eq!(generated, snapshot);
    }

    #[test]
    fn login_schema_describes_the_fields_the_handler_accepts() {
        let doc = openapi_value();
        let schema = &doc["paths"]["/api/v1/auth/login"]["post"]["requestBody"]["content"]["application/json"]["schema"];
        assert_eq!(schema["additionalProperties"], false);
        assert_eq!(schema["required"], json!(["username", "password"]));
        assert_eq!(schema["properties"]["username"]["type"], "string");
        assert_eq!(schema["properties"]["password"]["type"], "string");
        // Signing in accepts passwords that were set under the earlier minimum of 12.
        assert_eq!(schema["properties"]["password"]["minLength"], 12);
        assert_eq!(schema["properties"]["remember"]["type"], "boolean");
    }

    #[test]
    fn openapi_documents_safe_request_and_response_examples() {
        let doc = openapi_value();
        let mission_list = &doc["paths"]["/api/v1/missions"]["get"]["responses"]["200"]["content"]["application/json"];
        assert_eq!(mission_list["example"]["missions"], json!([]));
        assert_eq!(mission_list["example"]["next_cursor"], Value::Null);

        let task_add = &doc["paths"]["/api/v1/missions/{id}/tasks"]["post"]["requestBody"]["content"]["application/json"];
        assert_eq!(task_add["example"]["title"], "Review API behavior");
        assert_eq!(task_add["example"]["depends_on"], json!([]));

        let token_create = &doc["paths"]["/api/v1/tokens"]["post"]["requestBody"]["content"]["application/json"];
        assert_eq!(token_create["example"]["scopes"], json!(["read"]));
        assert!(token_create["example"].get("secret").is_none());

        let problem = &doc["paths"]["/api/v1/missions"]["post"]["responses"]["400"]["content"]["application/problem+json"]["example"];
        assert_eq!(problem["type"], "https://llm-tools.dev/problems/invalid-request");
        assert_eq!(problem["status"], 400);
    }

    #[test]
    fn logout_has_no_request_body() {
        let doc = openapi_value();
        assert!(doc["paths"]["/api/v1/auth/logout"]["post"]["requestBody"].is_null());
    }

    #[test]
    fn password_change_schema_matches_the_handler_fields() {
        let doc = openapi_value();
        let schema = &doc["paths"]["/api/v1/auth/password"]["post"]["requestBody"]["content"]["application/json"]["schema"];
        assert_eq!(schema["required"], json!(["current", "new"]));
        assert_eq!(schema["properties"]["current"]["type"], "string");
        assert_eq!(schema["properties"]["new"]["type"], "string");
        assert_eq!(schema["properties"]["keep_api_tokens"]["type"], "boolean");
        assert_eq!(schema["additionalProperties"], false);
    }

    #[test]
    fn timestamp_fields_are_declared_as_they_are_served() {
        let auth = response_schema("/api/v1/auth/state", "GET");
        assert_eq!(auth["properties"]["session"]["properties"]["expires_at"]["type"], "integer");
        let workers = response_schema("/api/v1/workers", "GET");
        assert_eq!(
            workers["properties"]["workers"]["items"]["properties"]["last_seen"]["type"],
            json!(["integer", "null"])
        );
        let worker = response_schema("/api/v1/workers/{name}", "GET");
        assert_eq!(worker["properties"]["last_seen"]["type"], json!(["integer", "null"]));
        let notifications = response_schema("/api/v1/security/notifications", "GET");
        assert_eq!(
            notifications["properties"]["notifications"]["items"]["properties"]["created_at"]["type"],
            "integer"
        );
        let document = openapi_value();
        for field in ["created_at", "last_used", "expires_at"] {
            assert_eq!(document["components"]["schemas"]["TokenInfo"]["properties"][field]["format"], "date-time");
        }
    }

    #[test]
    fn setup_schema_matches_the_handler_fields() {
        let doc = openapi_value();
        let schema = &doc["paths"]["/api/v1/auth/setup"]["post"]["requestBody"]["content"]["application/json"]["schema"];
        assert_eq!(schema["required"], json!(["setup_token", "username", "password"]));
        assert_eq!(schema["properties"]["setup_token"]["type"], "string");
        assert_eq!(schema["properties"]["username"]["type"], "string");
        assert_eq!(schema["properties"]["password"]["minLength"], crate::auth::MIN_PASSWORD_LEN);
        assert_eq!(schema["additionalProperties"], false);
    }

    #[test]
    fn low_level_command_schema_matches_the_handler_fields() {
        let doc = openapi_value();
        let schema = &doc["paths"]["/api/v1/commands"]["post"]["requestBody"]["content"]["application/json"]["schema"];
        assert_eq!(schema["required"], json!(["target", "request"]));
        assert_eq!(
            schema["properties"]["request"]["required"],
            json!(["schema_version", "operation", "request_id"])
        );
        assert_eq!(schema["properties"]["request"]["properties"]["schema_version"]["const"], 1);
        assert_eq!(schema["properties"]["wait_ms"]["maximum"], 30000);
        assert_eq!(schema["additionalProperties"], false);
    }

    #[test]
    fn token_create_schema_matches_the_handler_constraints() {
        let doc = openapi_value();
        let schema = &doc["paths"]["/api/v1/tokens"]["post"]["requestBody"]["content"]["application/json"]["schema"];
        assert_eq!(schema["required"], json!(["name"]));
        assert_eq!(schema["properties"]["name"]["pattern"], "^[a-z0-9][a-z0-9-]*$");
        assert_eq!(
            schema["properties"]["scopes"]["items"]["enum"],
            json!(["read", "operate", "terminal:view", "terminal:write", "admin"])
        );
        assert_eq!(schema["properties"]["expires_days"]["maximum"], 3650);
        assert_eq!(schema["properties"]["allowed_cidrs"]["maxItems"], 32);
        assert_eq!(schema["properties"]["allowed_workers"]["maxItems"], 32);
        assert_eq!(schema["additionalProperties"], false);
        let response = &doc["components"]["schemas"]["TokenInfo"]["properties"];
        assert_eq!(response["last_address"]["type"], json!(["string", "null"]));
        assert_eq!(response["allowed_cidrs"]["type"], "array");
        assert_eq!(response["allowed_workers"]["type"], "array");
        let required = doc["components"]["schemas"]["TokenInfo"]["required"].as_array().unwrap();
        assert!(!required.iter().any(|field| field == "allowed_cidrs" || field == "allowed_workers"));
    }

    #[test]
    fn documented_request_and_response_shapes_match_http_handlers() {
        let doc = openapi_value();
        assert!(doc["paths"]["/api/v1/tokens/{name}"]["delete"]["requestBody"].is_null());
        assert_eq!(
            doc["paths"]["/api/v1/tokens"]["post"]["responses"]["409"]["content"]["application/problem+json"]["schema"]["$ref"],
            "#/components/schemas/ProblemDetails"
        );
        let worker_schema = &doc["paths"]["/api/v1/workers"]["post"]["requestBody"]["content"]["application/json"]["schema"];
        assert_eq!(worker_schema["required"], json!(["name"]));
        assert_eq!(worker_schema["additionalProperties"], false);
        assert_eq!(
            doc["paths"]["/api/docs"]["get"]["responses"]["200"]["content"]["text/html"]["schema"]["type"],
            "string"
        );
        let if_match = &doc["paths"]["/api/v1/missions/{id}/tasks/{n}/verify"]["post"]["parameters"];
        assert!(if_match
            .as_array()
            .unwrap()
            .iter()
            .any(|p| p["name"] == "If-Match" && p["schema"]["minLength"] == 3));
    }
}
