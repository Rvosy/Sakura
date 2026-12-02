use regex::Regex;
use serde_json::{Map, Value};
use std::sync::LazyLock;

pub(super) type ErrorEvidence = Map<String, Value>;

/// Runtime attributes also feed the local log, which may contain arbitrary user text.
/// V3 evidence retains scalar measurements. DiagnosticDetail follows the ingestion schema.
pub(super) fn project(fields: &Map<String, Value>, details: bool) -> ErrorEvidence {
    let secrets = crate::runtime_log::environment_secrets();
    if details {
        return diagnostic_details(fields, &secrets);
    }
    let mut result = Map::new();
    for (key, value) in fields {
        let name = camel_case(key);
        if private_field(&name, value) {
            continue;
        }
        if (name.ends_with("Ms") || name.ends_with("Seconds"))
            && !value.as_f64().is_some_and(|n| n.is_finite() && n >= 0.0)
        {
            continue;
        }
        // Keep local error context in v3 evidence, with the producer's original keys.
        let evidence_only = matches!(
            name.as_str(),
            "diagnostic"
                | "recoveryDiagnostic"
                | "stderr"
                | "path"
                | "endpoint"
                | "url"
                | "code"
                | "provider"
                | "model"
                | "version"
                | "status"
                | "command"
                | "errno"
                | "winerror"
                | "corePid"
                | "childPid"
                | "generationNumber"
                | "processAlive"
                | "httpStatus"
                | "isTimeout"
                | "isConnect"
                | "serviceKey"
                | "startupSnapshot"
                | "validationField"
                | "detailStage"
                | "endpointAlias"
                | "ioErrorKind"
                | "codeSource"
                | "dependencySource"
                | "hasApplicationState"
        ) || matches!(
            name.as_str(),
            "exceptionStack" | "exceptionChain" | "exceptionSite"
        ) || matches!(
            name.as_str(),
            "causeCode"
                | "pluginId"
                | "pluginName"
                | "slotId"
                | "sectionId"
                | "requestId"
                | "errorType"
                | "resultType"
                | "applicationStateType"
                | "providerErrorType"
        );
        let label = matches!(
            name.as_str(),
            "severity"
                | "impact"
                | "stage"
                | "outcome"
                | "file"
                | "surface"
                | "sourceFile"
                | "windowLabel"
                | "fingerprint"
                | "providerId"
                | "bundleVersion"
                | "bundleSourceCommit"
                | "requestedBackend"
                | "backend"
                | "profile"
                | "runtimeMode"
                | "gpuName"
                | "gpuDriver"
                | "language"
                | "referenceCache"
                | "synthesisStatus"
                | "repairReason"
                | "causeType"
        ) || name.ends_with("Code")
            || name.ends_with("Outcome");
        let projected = match value {
            Value::Bool(_) | Value::Number(_) => value.clone(),
            Value::String(s) if label || evidence_only => {
                let limit = match name.as_str() {
                    "exceptionStack" | "exceptionChain" => 8192,
                    "diagnostic" | "recoveryDiagnostic" | "stderr" => 4096,
                    _ => 1024,
                };
                Value::String(crate::runtime_log::sanitize_diagnostic(s, &secrets, limit))
            }
            _ => continue,
        };
        result.insert(key.clone(), projected);
    }
    result
}

// The wire schema is DiagnosticDetail in services/sakura/v2_models.py.
fn diagnostic_details(fields: &Map<String, Value>, secrets: &[String]) -> ErrorEvidence {
    let mut result = Map::new();
    let mut aliases = Map::new();
    let nested = fields.get("diagnostic_detail").and_then(Value::as_object);
    for (key, value) in fields.iter().chain(nested.into_iter().flatten()) {
        let name = camel_case(key);
        let target = match name.as_str() {
            "sourceFile" => "file",
            "sourceLine" => "line",
            "windowLabel" => "surface",
            "deadlineMs" => "timeoutMs",
            "durationMs" => "elapsedMs",
            "returnCode" => "exitCode",
            "providerErrorCode" => "reasonCode",
            other => other,
        };
        if let Some(value) = detail_value(target, value, secrets) {
            if target == name {
                result.insert(name, value);
            } else {
                aliases.insert(target.into(), value);
            }
        }
    }
    for (target, value) in aliases {
        result.entry(target).or_insert(value);
    }
    if !result.contains_key("file") {
        result.remove("line");
        result.remove("column");
    }
    result
}

fn detail_value(key: &str, value: &Value, secrets: &[String]) -> Option<Value> {
    let valid = match key {
        "timeoutMs" | "elapsedMs" | "occurrenceCount" | "dropped" | "failed" | "rejected"
        | "gpuMemoryMib" | "textChars" => value.as_u64().is_some_and(|n| n < (1 << 53)),
        "line" | "column" => value
            .as_u64()
            .is_some_and(|n| (1..=10_000_000).contains(&n)),
        "exitCode" => value
            .as_i64()
            .is_some_and(|n| (i32::MIN as i64..=u32::MAX as i64).contains(&n)),
        "queueMs" | "requestMs" | "engineTotalMs" | "inferenceMs" | "referenceMs"
        | "frontendMs" | "gptMs" | "sovitsMs" | "audioSeconds" => {
            value.as_f64().is_some_and(|n| n.is_finite() && n >= 0.0)
        }
        "childExited" | "sourceExists" | "stagedExists" | "backupExists" => value.is_boolean(),
        _ => {
            let text = value.as_str()?;
            if !valid_detail_string(key, text) {
                return None;
            }
            let mut safe = value.clone();
            clean_strings(&mut safe, secrets);
            // Redaction can turn an otherwise valid token into "[REDACTED]".
            return (safe == *value || valid_detail_string(key, safe.as_str()?)).then_some(safe);
        }
    };
    valid.then(|| value.clone())
}

fn valid_detail_string(key: &str, text: &str) -> bool {
    static SAFE_TOKEN: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$").unwrap());
    static ERROR_CODE: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"^[A-Z][A-Z0-9_]{0,127}$").unwrap());
    match key {
        "stage" | "causeType" | "surface" | "fingerprint" | "repairReason" | "language" => {
            SAFE_TOKEN.is_match(text)
        }
        "reasonCode" | "primaryCode" | "recoveryCode" => ERROR_CODE.is_match(text),
        "file" => {
            text.len() <= 240
                && text.split('/').all(|part| {
                    !matches!(part, "" | "." | "..")
                        && part
                            .bytes()
                            .all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b))
                })
        }
        "severity" => matches!(text, "warning" | "error" | "critical"),
        "impact" => matches!(text, "unavailable" | "degraded" | "diagnostic"),
        "probeOutcome" => matches!(
            text,
            "ready" | "timeout" | "spawn_failed" | "exited" | "invalid_output" | "unavailable"
        ),
        "recoveryOutcome" => matches!(text, "success" | "failed" | "skipped" | "unknown"),
        "outcome" => matches!(
            text,
            "success" | "failed" | "cancelled" | "degraded" | "skipped"
        ),
        "repairOutcome" => matches!(text, "valid" | "invalid" | "request_failed" | "cancelled"),
        "referenceCache" => matches!(text, "memory" | "disk" | "package" | "miss"),
        "synthesisStatus" => matches!(text, "completed" | "stopped_at_limit"),
        "providerId" | "bundleVersion" | "bundleSourceCommit" | "requestedBackend" | "backend"
        | "profile" | "runtimeMode" | "gpuName" | "gpuDriver" => text.chars().count() <= 128,
        _ => false,
    }
}

fn private_field(name: &str, value: &Value) -> bool {
    let lower = name.to_ascii_lowercase().replace(['-', '_'], "");
    if crate::runtime_log::credential_key(name)
        || [
            "apikey",
            "secret",
            "password",
            "authorization",
            "credential",
            "cookie",
            "privatekey",
        ]
        .iter()
        .any(|word| lower.contains(word))
    {
        return true;
    }
    let quantity = value.is_number()
        && ["tokens", "chars", "count", "bytes", "messages"]
            .iter()
            .any(|suffix| lower.ends_with(suffix));
    !quantity
        && [
            "prompt",
            "content",
            "message",
            "input",
            "output",
            "reply",
            "text",
            "token",
            "username",
            "useragent",
            "conversation",
            "toolargs",
            "toolresult",
            "transcript",
        ]
        .iter()
        .any(|word| lower.contains(word))
}

pub(super) fn metrics(fields: &Map<String, Value>) -> Map<String, Value> {
    fields
        .iter()
        .filter(|(key, value)| {
            (value.is_number() || value.is_boolean())
                && key.as_str() != "schema"
                && !private_field(key, value)
        })
        .map(|(key, value)| (camel_case(key), value.clone()))
        .collect()
}

fn camel_case(key: &str) -> String {
    let mut parts = key.split('_');
    let mut name = parts.next().unwrap_or_default().to_owned();
    for part in parts {
        let mut chars = part.chars();
        if let Some(first) = chars.next() {
            name.push(first.to_ascii_uppercase());
            name.push_str(chars.as_str());
        }
    }
    name
}

// Apply this to the actual outgoing document, including old reports replayed from disk.
pub(super) fn clean_strings(value: &mut Value, secrets: &[String]) {
    static PATH: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(
            r#"(?im)(?:file:///?|(?:\b[A-Z]:[\\/]|\\\\)|(?:^|[\s=('"\[:])/(?:[^/\s]))[^"'\r\n,;)]*"#,
        )
        .unwrap()
    });
    // Upstream exceptions sometimes echo request JSON or keyword arguments after the reason.
    static BODY: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(
        r#"(?i)\b(?:prompt|content|messages|user[_-]?input|input|output|reply|text|memory|tool[_-]?(?:args|result))(?:["']\s*:|\s*=)\s*"#
    ).unwrap()
    });
    match value {
        Value::Object(fields) => {
            fields.retain(|key, child| {
                if PATH.is_match(key)
                    || crate::runtime_log::redact_diagnostic_credentials(key, secrets) != *key
                {
                    return false;
                }
                clean_strings(child, secrets);
                if key == "file" && child == "[LOCAL_PATH]" {
                    // The receiver expects a relative filename for a stack location.
                    *child = Value::String("LOCAL_PATH".into());
                }
                true
            });
        }
        Value::Array(items) => {
            for child in items {
                clean_strings(child, secrets);
            }
        }
        Value::String(text) => {
            *text = crate::runtime_log::redact_diagnostic_credentials(text, secrets);
            *text = PATH.replace_all(text, "[LOCAL_PATH]").into_owned();
            if let Some(field) = BODY.find(text) {
                text.truncate(field.end());
                text.push_str("[REDACTED]");
            }
        }
        _ => {}
    }
}
