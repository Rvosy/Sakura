use serde::{Deserialize, Serialize};

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub(super) struct DiagnosticContext {
    pub build_id: String,
    pub environment: String,
    pub generation: Option<String>,
    pub occurred_ms: u64,
}
