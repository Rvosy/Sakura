use super::{viewer_detail_label, Value};
pub(crate) fn diagnostic_error(code: &str, error: impl std::fmt::Display) -> String {
    let detail = sanitize_diagnostic(&error.to_string(), &[], 4096);
    if detail == code {
        detail
    } else {
        format!("{code}: {detail}")
    }
}

pub(crate) fn diagnostic_code(error: &str) -> &str {
    error.split([':', '\n']).next().unwrap_or(error)
}

pub(crate) fn panic_diagnostic(error: Box<dyn std::any::Any + Send>) -> String {
    error
        .downcast_ref::<String>()
        .cloned()
        .or_else(|| error.downcast_ref::<&str>().map(|text| (*text).to_string()))
        .unwrap_or_else(|| "thread panicked with a non-string payload".to_string())
}

pub(crate) fn error_details(error: &Value) -> String {
    let mut parts = Vec::new();
    for source in [error.pointer("/details/diagnostics"), Some(error)]
        .into_iter()
        .flatten()
    {
        for key in [
            "diagnostic",
            "message",
            "exception_chain",
            "exception_stack",
            "recovery_diagnostic",
            "error_type",
            "cause_type",
            "cause_code",
            "exception_site",
            "stage",
            "validation_field",
            "errno",
            "winerror",
            "plugin_id",
            "section_id",
            "result_type",
            "has_application_state",
            "application_state_type",
            "reason_code",
        ] {
            let text = match source.get(key) {
                Some(Value::String(text)) if !text.trim().is_empty() => text.clone(),
                Some(value @ (Value::Number(_) | Value::Bool(_))) => value.to_string(),
                _ => continue,
            };
            let text = if matches!(key, "message" | "diagnostic") {
                text
            } else {
                format!("{}：{text}", viewer_detail_label(key))
            };
            if !parts.contains(&text) {
                parts.push(text);
            }
        }
    }
    // Core bounds each diagnostic field. Preserve those fields in full when
    // combining them for the dialog; log/telemetry writers own their budgets.
    redact_diagnostic_credentials(&parts.join("\n\n"), &[])
}

pub(crate) fn redact_diagnostic_credentials(value: &str, secrets: &[String]) -> String {
    use regex::{Captures, Regex};
    use std::sync::LazyLock;
    static SECRET: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(
        r#"(?i)(\b(?:api[_-]?key|authorization|cookie|password|secret(?:[_-]?key)?|(?:access[_-]?|refresh[_-]?)?token|credential)["']?\s*[:=]\s*(?:(?:bearer|basic)\s+)?)(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s,;}&]+)|(\bbearer\s+)[^\s,;}&]+|\bsk-[\w.-]{6,}"#
    ).expect("diagnostic credential pattern")
    });
    static URL_AUTH: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/?#\s@]+@").unwrap());
    let mut text = strip_ansi(value);
    for secret in secrets.iter().filter(|secret| !secret.is_empty()) {
        text = text.replace(secret, "[REDACTED]");
    }
    text = SECRET
        .replace_all(&text, |c: &Captures<'_>| {
            format!(
                "{}[REDACTED]",
                c.get(1)
                    .or_else(|| c.get(2))
                    .map(|m| m.as_str())
                    .unwrap_or("")
            )
        })
        .into_owned();
    text = URL_AUTH.replace_all(&text, "${1}[REDACTED]@").into_owned();
    text
}

pub(crate) fn sanitize_diagnostic(value: &str, secrets: &[String], maximum: usize) -> String {
    let text = redact_diagnostic_credentials(value, secrets);
    if maximum == usize::MAX {
        return text;
    }
    let mut text = text.trim().to_owned();
    if text.chars().count() > maximum {
        let chars: Vec<_> = text.chars().collect();
        let marker = format!("\n[truncated: {} characters]\n", chars.len());
        let kept = maximum.saturating_sub(marker.chars().count());
        text = if kept == 0 {
            marker.chars().take(maximum).collect()
        } else {
            format!(
                "{}{}{}",
                chars[..kept / 2].iter().collect::<String>(),
                marker,
                chars[chars.len() - (kept - kept / 2)..]
                    .iter()
                    .collect::<String>()
            )
        };
    }
    text
}

fn strip_ansi(value: &str) -> String {
    let mut output = String::with_capacity(value.len());
    let mut characters = value.chars();
    while let Some(character) = characters.next() {
        if character == '\u{1b}' {
            for nested in characters.by_ref() {
                if nested.is_ascii_alphabetic() {
                    break;
                }
            }
        } else if !character.is_control() || matches!(character, '\t' | '\n') {
            output.push(character);
        }
    }
    output
}

pub(crate) fn environment_secrets() -> Vec<String> {
    let mut values = std::env::vars_os()
        .filter(|(key, _)| super::credential_key(&key.to_string_lossy()))
        .map(|(_, value)| value.to_string_lossy().into_owned())
        .filter(|value| !value.is_empty())
        .collect::<Vec<_>>();
    values.sort_by_key(|value| std::cmp::Reverse(value.len()));
    values.dedup();
    values
}
