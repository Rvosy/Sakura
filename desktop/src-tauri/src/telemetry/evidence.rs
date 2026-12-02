use regex::Regex;
use serde_json::{Map, Value};
use std::sync::LazyLock;

pub(super) type ErrorEvidence = Map<String, Value>;

/// Runtime attributes also feed the local log, which may contain arbitrary user text.
/// Measurements can grow freely. Strings cross the network only in diagnostic roles.
pub(super) fn project(fields: &Map<String, Value>, details: bool) -> ErrorEvidence {
    let mut result = Map::new();
    let secrets = crate::runtime_log::environment_secrets();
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
        if details && evidence_only {
            continue;
        }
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
        result.insert(if details { name } else { key.clone() }, projected);
    }
    result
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
