mod contract;
mod evidence;
mod outbox;
use contract::DiagnosticContext;
type DiagnosticDetail = serde_json::Map<String, Value>;
use evidence::ErrorEvidence;
use std::{
    collections::{BTreeMap, BTreeSet, VecDeque},
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        Arc, Mutex,
    },
    thread,
    time::{Duration, Instant},
};

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tokio::sync::{mpsc, watch};
use uuid::Uuid;

use tauri::{State, WebviewWindow};

use crate::{product_shell, runtime_log::CoreLogContext, ui_config::UiConfigRepository};

pub const TELEMETRY_CORE_BRIDGE_PREFIX: &str = "SAKURA_TELEMETRY_V1\t";
pub const TELEMETRY_ENDPOINT: &str = "https://telemetry.cialloo.cn";
pub const TELEMETRY_DOCUMENTATION_URL: &str =
    "https://github.com/Rvosy/Sakura/blob/main/docs/guide/privacy.md";
const TELEMETRY_NAMESPACE: &str = "TELEMETRY_SETTINGS";
const QUEUE_CAPACITY: usize = 128;
const HTTP_TIMEOUT: Duration = Duration::from_millis(2_500);
const ERROR_BODY_LIMIT: usize = 128 * 1024;
const EVENT_BODY_LIMIT: usize = 8 * 1024;
const MODEL_CALL_BODY_LIMIT: usize = 16 * 1024;

pub fn open_documentation() -> Result<(), String> {
    crate::update_settings::open_https_url(
        TELEMETRY_DOCUMENTATION_URL,
        "TELEMETRY_DOCUMENTATION_OPEN_FAILED",
    )
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct TelemetrySettingsSnapshot {
    pub schema_version: u32,
    pub enabled: bool,
    pub installation_id: Option<String>,
}

#[derive(Clone)]
pub struct TelemetryService {
    inner: Arc<TelemetryInner>,
}

struct TelemetryInner {
    outbox: Mutex<outbox::Outbox>,
    repository: UiConfigRepository,
    run_id: String,
    endpoint: String,
    http_timeout: Duration,
    enabled: AtomicBool,
    epoch: AtomicU64,
    stopping: AtomicBool,
    drain_until: AtomicU64,
    runtime: Mutex<TelemetryRuntimeState>,
    breadcrumbs: Mutex<VecDeque<BreadcrumbState>>,
    features: Mutex<BTreeSet<String>>,
    reports: Mutex<BTreeMap<String, ReportCount>>,
    summary_at: AtomicU64,
    summary_sent: Mutex<(u64, u64, u64)>,
    sender: mpsc::Sender<QueuedRecord>,
    control: watch::Sender<u64>,
    diagnostics: Mutex<SenderDiagnostics>,
    started_at: Instant,
}

#[derive(Debug)]
struct TelemetryRuntimeState {
    installation_id: Option<String>,
    settings_error: Option<String>,
    active_generation: Option<String>,
}

#[derive(Debug, Default)]
struct SenderDiagnostics {
    dropped: u64,
    failed: u64,
    rejected: u64,
}

#[derive(Clone, Debug)]
struct BreadcrumbState {
    diagnostic: Option<String>,
    elapsed_ms: u64,
    source: String,
    severity: String,
    channel: String,
    event: String,
    code: Option<String>,
    outcome: Option<String>,
    duration_ms: Option<u64>,
}

#[derive(Clone, Debug)]
struct ReportCount {
    fingerprint: String,
    generation: Option<String>,
    count: u64,
    dirty: bool,
}

#[derive(Debug)]
struct QueuedRecord {
    epoch: u64,
    record: TelemetryRecord,
}

#[derive(Debug)]
enum TelemetryRecord {
    Error(ErrorReport),
    Event(RuntimeEventItem),
    ModelCall(ModelCallItem),
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
struct ErrorReport {
    evidence: ErrorEvidence,
    fingerprint_version: u8,
    details: DiagnosticDetail,
    diagnostics: DiagnosticContext,
    schema: u8,
    report_id: String,
    installation_id: String,
    run_id: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    operation_id: Option<String>,
    app: ErrorApp,
    system: ErrorSystem,
    error: ErrorDescriptor,
    #[serde(skip_serializing_if = "Option::is_none")]
    context: Option<ErrorContext>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    stack: Vec<SafeStackFrame>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    breadcrumbs: Vec<Breadcrumb>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
struct ErrorApp {
    version: String,
    channel: String,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
struct ErrorSystem {
    platform: String,
    os_version: String,
    arch: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    webview_version: Option<String>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
struct ErrorDescriptor {
    component: String,
    event: String,
    code: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    exception_type: Option<String>,
    fingerprint: String,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
struct ErrorContext {
    install_kind: String,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
struct SafeStackFrame {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    module: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    function: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    file: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    line: Option<u32>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
struct Breadcrumb {
    #[serde(skip_serializing_if = "Option::is_none")]
    diagnostic: Option<String>,
    offset_ms: i64,
    source: String,
    severity: String,
    channel: String,
    event: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    code: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    outcome: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    elapsed_ms: Option<u64>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
struct RuntimeEventItem {
    operation_id: Option<String>,
    details: DiagnosticDetail,
    diagnostics: DiagnosticContext,
    installation_id: String,
    run_id: String,
    app_version: String,
    platform: String,
    os_version: String,
    arch: String,
    event: String,
    feature: Option<String>,
    duration_ms: Option<u64>,
    from_version: Option<String>,
    to_version: Option<String>,
    error_code: Option<String>,
}

#[derive(Clone, Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct CoreTelemetryEnvelope {
    kind: String,
    #[serde(default)]
    error: Option<TelemetryErrorCandidate>,
    #[serde(default)]
    model_call: Option<TelemetryModelCallMetricV1>,
}

#[derive(Clone, Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct TelemetryErrorCandidate {
    #[serde(default)]
    evidence: ErrorEvidence,
    #[serde(default)]
    details: DiagnosticDetail,
    component: String,
    event: String,
    code: String,
    #[serde(default)]
    operation_id: Option<String>,
    #[serde(default)]
    exception_type: Option<String>,
    #[serde(default)]
    stack: Vec<SafeStackFrame>,
}

#[derive(Clone, Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct TelemetryModelCallMetricV1 {
    #[serde(default)]
    request: DiagnosticDetail,
    operation_id: Option<String>,
    model_call: u64,
    purpose: String,
    model_family: String,
    outcome: String,
    error_code: Option<String>,
    latency_ms: u64,
    context_window_tokens: u64,
    context_window_source: String,
    #[serde(flatten)]
    metrics: DiagnosticDetail,
    usage: Option<DiagnosticDetail>,
    estimate: Option<DiagnosticDetail>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
struct ModelCallItem {
    request: DiagnosticDetail,
    diagnostics: DiagnosticContext,
    installation_id: String,
    run_id: String,
    operation_id: Option<String>,
    app_version: String,
    model_call: u64,
    purpose: String,
    model_family: String,
    outcome: String,
    error_code: Option<String>,
    latency_ms: u64,
    context_window_tokens: u64,
    context_window_source: String,
    #[serde(skip)]
    metrics: DiagnosticDetail,
    usage: Option<DiagnosticDetail>,
    estimate: Option<DiagnosticDetail>,
}

impl TelemetryService {
    pub fn initialize(repository: UiConfigRepository, run_id: String) -> Self {
        Self::initialize_with_options(
            repository,
            run_id,
            TELEMETRY_ENDPOINT.to_string(),
            QUEUE_CAPACITY,
            HTTP_TIMEOUT,
        )
    }

    fn initialize_with_options(
        repository: UiConfigRepository,
        run_id: String,
        endpoint: String,
        queue_capacity: usize,
        http_timeout: Duration,
    ) -> Self {
        let (sender, receiver) = mpsc::channel(queue_capacity);
        let (control, control_receiver) = watch::channel(1_u64);
        let parsed = repository
            .load(TELEMETRY_NAMESPACE)
            .and_then(|document| telemetry_config(&document));
        let (enabled, installation_id, settings_error) = match parsed {
            Ok((false, installation_id)) => (false, installation_id, None),
            Ok((true, installation_id)) => {
                match ensure_installation_id(&repository, installation_id) {
                    Ok(id) => (true, Some(id), None),
                    Err(error) => (
                        false,
                        None,
                        Some(crate::runtime_log::diagnostic_error(
                            "TELEMETRY_SETTINGS_SAVE_FAILED",
                            error,
                        )),
                    ),
                }
            }
            Err(error) => (
                false,
                None,
                Some(crate::runtime_log::diagnostic_error(
                    "TELEMETRY_SETTINGS_INVALID",
                    error,
                )),
            ),
        };
        let outbox = outbox::Outbox::new(repository.path());
        if !enabled {
            outbox.clear();
        }
        let inner = Arc::new(TelemetryInner {
            outbox: Mutex::new(outbox),
            repository,
            run_id,
            endpoint,
            http_timeout,
            enabled: AtomicBool::new(enabled),
            epoch: AtomicU64::new(1),
            stopping: AtomicBool::new(false),
            drain_until: AtomicU64::new(0),
            runtime: Mutex::new(TelemetryRuntimeState {
                installation_id,
                settings_error,
                active_generation: None,
            }),
            breadcrumbs: Mutex::new(VecDeque::with_capacity(40)),
            features: Mutex::new(BTreeSet::new()),
            reports: Mutex::new(BTreeMap::new()),
            summary_at: AtomicU64::new(0),
            summary_sent: Mutex::new((0, 0, 0)),
            sender,
            control,
            diagnostics: Mutex::new(SenderDiagnostics::default()),
            started_at: Instant::now(),
        });
        spawn_sender(Arc::clone(&inner), receiver, control_receiver);
        Self { inner }
    }

    pub fn snapshot(&self) -> Result<TelemetrySettingsSnapshot, String> {
        let runtime = self.inner.runtime.lock().map_err(|source_error| {
            crate::runtime_log::diagnostic_error(
                "TELEMETRY_SETTINGS_STATE_UNAVAILABLE",
                source_error,
            )
        })?;
        if let Some(error) = runtime.settings_error.as_ref() {
            return Err(error.clone());
        }
        Ok(TelemetrySettingsSnapshot {
            schema_version: 1,
            enabled: self.inner.enabled.load(Ordering::Acquire),
            installation_id: runtime.installation_id.clone(),
        })
    }

    pub fn set_enabled(&self, enabled: bool) -> Result<TelemetrySettingsSnapshot, String> {
        if !enabled {
            self.pause();
            let saved_id =
                persist_telemetry(&self.inner.repository, false, None).map_err(|source_error| {
                    crate::runtime_log::diagnostic_error(
                        "TELEMETRY_SETTINGS_SAVE_FAILED",
                        source_error,
                    )
                })?;
            let mut runtime = self.inner.runtime.lock().map_err(|source_error| {
                crate::runtime_log::diagnostic_error(
                    "TELEMETRY_SETTINGS_STATE_UNAVAILABLE",
                    source_error,
                )
            })?;
            runtime.installation_id = saved_id;
            runtime.settings_error = None;
            return Ok(TelemetrySettingsSnapshot {
                schema_version: 1,
                enabled: false,
                installation_id: runtime.installation_id.clone(),
            });
        }

        let id = persist_telemetry(&self.inner.repository, true, None)
            .map_err(|source_error| {
                crate::runtime_log::diagnostic_error("TELEMETRY_SETTINGS_SAVE_FAILED", source_error)
            })?
            .ok_or_else(|| "TELEMETRY_SETTINGS_SAVE_FAILED".to_string())?;
        {
            let mut runtime = self.inner.runtime.lock().map_err(|source_error| {
                crate::runtime_log::diagnostic_error(
                    "TELEMETRY_SETTINGS_STATE_UNAVAILABLE",
                    source_error,
                )
            })?;
            runtime.installation_id = Some(id);
            runtime.settings_error = None;
        }
        self.inner.enabled.store(true, Ordering::Release);
        self.bump_epoch();
        self.snapshot()
    }

    pub fn regenerate_installation_id(&self) -> Result<TelemetrySettingsSnapshot, String> {
        let was_enabled = self.inner.enabled.swap(false, Ordering::AcqRel);
        self.bump_epoch();
        if let Ok(outbox) = self.inner.outbox.lock() {
            outbox.clear();
        }
        let new_id = Uuid::new_v4().hyphenated().to_string();
        if let Err(error) = persist_telemetry(&self.inner.repository, was_enabled, Some(&new_id)) {
            self.inner.enabled.store(was_enabled, Ordering::Release);
            self.bump_epoch();
            return Err(crate::runtime_log::diagnostic_error(
                "TELEMETRY_SETTINGS_SAVE_FAILED",
                error,
            ));
        }
        let mut runtime = self.inner.runtime.lock().map_err(|source_error| {
            crate::runtime_log::diagnostic_error(
                "TELEMETRY_SETTINGS_STATE_UNAVAILABLE",
                source_error,
            )
        })?;
        runtime.installation_id = Some(new_id);
        runtime.settings_error = None;
        drop(runtime);
        self.inner.enabled.store(was_enabled, Ordering::Release);
        self.bump_epoch();
        self.snapshot()
    }

    pub fn shutdown(&self) {
        self.flush_summaries(true);
        self.inner.drain_until.store(
            self.inner.started_at.elapsed().as_millis() as u64 + 2500,
            Ordering::Release,
        );
        self.inner.stopping.store(true, Ordering::Release);
        let _ = self
            .inner
            .control
            .send(self.inner.epoch.load(Ordering::Acquire));
    }

    pub(crate) fn accepts_event_generation(&self, generation: Option<&str>) -> bool {
        let accepted = generation.is_none_or(|generation| {
            self.inner
                .runtime
                .lock()
                .ok()
                .is_some_and(|r| r.active_generation.as_deref() == Some(generation))
        });
        if !accepted {
            if let Ok(mut d) = self.inner.diagnostics.lock() {
                d.dropped = d.dropped.saturating_add(1);
            }
        }
        accepted
    }

    pub fn activate_generation(&self, generation_id: &str) {
        if let Ok(mut runtime) = self.inner.runtime.lock() {
            runtime.active_generation =
                (!generation_id.is_empty()).then(|| generation_id.to_owned());
        }
    }

    pub fn submit_core_bridge(
        &self,
        payload: &str,
        context: &CoreLogContext,
        forbidden_secret: Option<&str>,
    ) -> Result<bool, ()> {
        let result = self.submit_core_bridge_inner(payload, context, forbidden_secret);
        if result.is_err() {
            if let Ok(mut d) = self.inner.diagnostics.lock() {
                d.rejected = d.rejected.saturating_add(1);
            }
        }
        result
    }

    fn submit_core_bridge_inner(
        &self,
        payload: &str,
        context: &CoreLogContext,
        forbidden_secret: Option<&str>,
    ) -> Result<bool, ()> {
        if payload.len() > ERROR_BODY_LIMIT {
            return Err(());
        }
        let active = self
            .inner
            .runtime
            .lock()
            .map_err(|_| ())?
            .active_generation
            .clone();
        if active.as_deref() != Some(context.generation_id.as_str()) {
            return Ok(false);
        }
        let mut wire: Value = serde_json::from_str(payload).map_err(|_| ())?;
        let secrets = forbidden_secret
            .into_iter()
            .map(str::to_owned)
            .collect::<Vec<_>>();
        if !secrets.is_empty() {
            evidence::clean_strings(&mut wire, &secrets);
        }
        let envelope: CoreTelemetryEnvelope = serde_json::from_value(wire).map_err(|_| ())?;
        match (envelope.kind.as_str(), envelope.error, envelope.model_call) {
            ("error", Some(candidate), None) => {
                let mut fields = candidate.evidence.clone();
                fields.insert("code".into(), json!(candidate.code));
                for (source, key) in [
                    ("reasonCode", "reason_code"),
                    ("causeType", "cause_type"),
                    ("causeCode", "cause_code"),
                ] {
                    if let Some(value) = candidate.details.get(source) {
                        fields.insert(key.into(), value.clone());
                    }
                }
                if let Some(kind) = &candidate.exception_type {
                    fields.entry("error_type").or_insert(json!(kind));
                }
                if expected_cancellation(Some(&Value::Object(fields))) {
                    return Ok(false);
                }
                self.submit_error_candidate(candidate)
            }
            ("modelCall", None, Some(candidate)) => self.submit_model_call(candidate),
            _ => Err(()),
        }
    }

    pub fn observe_runtime_event(
        &self,
        source: &str,
        severity: &str,
        channel: &str,
        event: &str,
        operation_id: Option<&str>,
        attributes: Option<&Value>,
    ) {
        if !self.inner.enabled.load(Ordering::Acquire) {
            return;
        }
        self.push_breadcrumb(source, severity, channel, event, operation_id, attributes);
        let cancelled = expected_cancellation(attributes);
        let runtime_event = match event {
            "runtime.message"
                if source == "plugin"
                    && attributes
                        .and_then(|a| a.get("event"))
                        .and_then(Value::as_str)
                        == Some("tts.operation.finished") =>
            {
                Some("tts.operation.finished")
            }
            "core.initialize.completed" => Some("core.ready"),
            "core.readiness.reached"
                if attributes
                    .and_then(|a| a.get("host_state"))
                    .and_then(Value::as_str)
                    == Some("ready") =>
            {
                Some("chat.ready")
            }
            "chat.finished" => Some("chat.finished"),
            "tts.operation.finished" => Some("tts.operation.finished"),
            "tts.synthesis.finished"
            | "tts.synthesis.ready"
            | "tts.synthesis.failed"
            | "tts.synthesis.cancelled" => Some("tts.finished"),
            "reply.repair.finished" => Some("reply.repair.finished"),
            _ => None,
        };
        if let Some(name) = runtime_event {
            let mut details = details_from_attributes(severity, attributes);
            let outcome = if cancelled {
                details.remove("severity");
                details.remove("impact");
                "cancelled".to_owned()
            } else {
                outcome_attribute(attributes).unwrap_or_else(|| {
                    if event.ends_with("failed") {
                        "failed"
                    } else if event.ends_with("cancelled") {
                        "cancelled"
                    } else {
                        "success"
                    }
                    .into()
                })
            };
            details.insert("outcome".into(), json!(outcome));
            self.submit_detailed_event(name, operation_id, details);
        }

        if let Some(feature) = feature_for_event(event) {
            self.submit_feature_once(feature);
        }
        // Cancellation still contributes its business terminal and breadcrumb,
        // but must not fall through to the generic diagnostic error collector.
        if cancelled {
            return;
        }
        if matches!(severity, "error" | "warning" | "critical")
            && !matches!(event, "core.error.unhandled" | "core.stderr.detected")
        {
            let component = match event.split('.').next() {
                Some(part @ ("tts" | "memory" | "context" | "screen" | "reply")) => part,
                _ => source,
            };
            let code = ["provider_error_code", "reason_code", "code"]
                .into_iter()
                .find_map(|key| stable_attribute(attributes, key))
                .unwrap_or_else(|| {
                    match event {
                        "shell.error.unhandled" => "RUST_PANIC",
                        "first_run.state.failed" => "FIRST_RUN_STATE_FAILED",
                        "memory.recall.failed" => "MEMORY_RECALL_FAILED",
                        "core.spawn.failed" => {
                            match attributes.and_then(|a| a["category"].as_str()) {
                                Some("hello_timeout") => "CORE_HELLO_TIMEOUT",
                                Some("unexpected_exit") => "CORE_UNEXPECTED_EXIT",
                                _ => "CORE_SPAWN_FAILED",
                            }
                        }
                        _ => "RUNTIME_ERROR",
                    }
                    .into()
                });
            let candidate = TelemetryErrorCandidate {
                evidence: attributes
                    .and_then(Value::as_object)
                    .cloned()
                    .unwrap_or_default(),
                details: details_from_attributes(severity, attributes),
                component: component.to_string(),
                event: event.to_string(),
                code,
                operation_id: operation_id.filter(|id| !id.is_empty()).map(str::to_owned),
                exception_type: stable_attribute(attributes, "error_type"),
                stack: Vec::new(),
            };
            let _ = self.submit_error_candidate(candidate);
        }
    }

    fn submit_detailed_event(
        &self,
        name: &str,
        operation_id: Option<&str>,
        details: DiagnosticDetail,
    ) {
        let generation = self.diagnostic_context().generation;
        self.submit_detailed_event_generation(name, operation_id, details, generation);
    }

    fn submit_detailed_event_generation(
        &self,
        name: &str,
        operation_id: Option<&str>,
        details: DiagnosticDetail,
        generation: Option<String>,
    ) -> bool {
        let Some((installation_id, epoch)) = self.installation_context() else {
            return false;
        };
        let mut diagnostics = self.diagnostic_context();
        diagnostics.generation = generation;
        let item = RuntimeEventItem {
            installation_id,
            run_id: self.inner.run_id.clone(),
            app_version: env!("CARGO_PKG_VERSION").into(),
            platform: platform_name().into(),
            os_version: os_version(),
            arch: std::env::consts::ARCH.into(),
            event: name.into(),
            feature: None,
            // TelemetryEventItem.durationMs has a narrower range than DiagnosticDetail.elapsedMs.
            duration_ms: details
                .get("elapsedMs")
                .and_then(Value::as_u64)
                .filter(|n| *n <= 604_800_000),
            from_version: None,
            to_version: None,
            error_code: None,
            operation_id: operation_id.filter(|id| !id.is_empty()).map(str::to_owned),
            details,
            diagnostics,
        };
        self.enqueue_at_epoch(TelemetryRecord::Event(item), epoch)
    }

    fn diagnostic_context(&self) -> DiagnosticContext {
        DiagnosticContext {
            build_id: env!("SAKURA_BUILD_ID").to_string(),
            environment: env!("SAKURA_TELEMETRY_ENV").to_string(),
            generation: self
                .inner
                .runtime
                .lock()
                .ok()
                .and_then(|r| r.active_generation.clone()),
            occurred_ms: self.inner.started_at.elapsed().as_millis() as u64,
        }
    }

    pub fn submit_app_started(&self) {
        self.submit_runtime_event("app.started", None, None, None, None, None);
    }

    pub fn submit_app_ready(&self) {
        self.submit_runtime_event(
            "shell.ready",
            None,
            Some(self.inner.started_at.elapsed().as_millis() as u64),
            None,
            None,
            None,
        );
    }

    fn pause(&self) {
        self.inner.enabled.store(false, Ordering::Release);
        if let Ok(outbox) = self.inner.outbox.lock() {
            outbox.clear();
        }
        self.bump_epoch();
    }

    fn bump_epoch(&self) {
        if let Ok(mut ring) = self.inner.breadcrumbs.lock() {
            ring.clear();
        }
        if let Ok(mut reports) = self.inner.reports.lock() {
            reports.clear();
        }
        if let Ok(mut d) = self.inner.diagnostics.lock() {
            *d = SenderDiagnostics::default();
        }
        if let Ok(mut last) = self.inner.summary_sent.lock() {
            *last = (0, 0, 0);
        }
        let epoch = self.inner.epoch.fetch_add(1, Ordering::AcqRel) + 1;
        let _ = self.inner.control.send(epoch);
    }

    fn installation_context(&self) -> Option<(String, u64)> {
        if !self.inner.enabled.load(Ordering::Acquire)
            || self.inner.stopping.load(Ordering::Acquire)
        {
            return None;
        }
        let epoch = self.inner.epoch.load(Ordering::Acquire);
        let installation_id = self
            .inner
            .runtime
            .lock()
            .ok()
            .and_then(|runtime| runtime.installation_id.clone())?;
        (self.inner.enabled.load(Ordering::Acquire)
            && !self.inner.stopping.load(Ordering::Acquire)
            && self.inner.epoch.load(Ordering::Acquire) == epoch)
            .then_some((installation_id, epoch))
    }

    #[cfg(test)]
    fn installation_id(&self) -> Option<String> {
        self.installation_context().map(|(id, _)| id)
    }

    fn submit_feature_once(&self, feature: &str) {
        let Ok(mut features) = self.inner.features.lock() else {
            return;
        };
        if !features.insert(feature.to_string()) {
            return;
        }
        drop(features);
        self.submit_runtime_event("feature.used", Some(feature), None, None, None, None);
    }

    fn flush_summaries(&self, force: bool) {
        let now = self.inner.started_at.elapsed().as_millis() as u64;
        let previous = self.inner.summary_at.load(Ordering::Acquire);
        if !force && now.saturating_sub(previous) < 60_000 {
            return;
        }
        if self
            .inner
            .summary_at
            .compare_exchange(previous, now, Ordering::AcqRel, Ordering::Acquire)
            .is_err()
        {
            return;
        }
        let reports = self
            .inner
            .reports
            .lock()
            .map(|mut reports| {
                reports
                    .iter_mut()
                    .filter_map(|(key, r)| {
                        if !r.dirty {
                            return None;
                        }
                        r.dirty = false;
                        Some((key.clone(), r.clone()))
                    })
                    .collect::<Vec<_>>()
            })
            .unwrap_or_default();
        for (key, report) in reports {
            let accepted = self.submit_detailed_event_generation(
                "error.repeated",
                None,
                DiagnosticDetail::from_iter([
                    ("fingerprint".into(), json!(report.fingerprint)),
                    ("occurrenceCount".into(), json!(report.count)),
                ]),
                report.generation.clone(),
            );
            if !accepted {
                if let Ok(mut reports) = self.inner.reports.lock() {
                    if let Some(item) = reports.get_mut(&key) {
                        if item.fingerprint == report.fingerprint {
                            item.dirty = true;
                        }
                    }
                }
            }
        }
        let counters = self
            .inner
            .diagnostics
            .lock()
            .ok()
            .map(|d| (d.dropped, d.failed, d.rejected));
        if let Some(current) = counters.filter(|c| *c != (0, 0, 0)) {
            let details = DiagnosticDetail::from_iter([
                ("dropped".into(), json!(current.0)),
                ("failed".into(), json!(current.1)),
                ("rejected".into(), json!(current.2)),
            ]);
            if let Ok(mut last) = self.inner.summary_sent.lock() {
                if *last != current
                    && self.submit_detailed_event_generation(
                        "diagnostics.summary",
                        None,
                        details,
                        self.diagnostic_context().generation,
                    )
                {
                    *last = current;
                }
            }
        }
    }

    fn submit_runtime_event(
        &self,
        event: &str,
        feature: Option<&str>,
        duration_ms: Option<u64>,
        from_version: Option<&str>,
        error_code: Option<String>,
        to_version: Option<&str>,
    ) {
        let Some((installation_id, epoch)) = self.installation_context() else {
            return;
        };
        let item = RuntimeEventItem {
            operation_id: None,
            details: DiagnosticDetail::default(),
            diagnostics: self.diagnostic_context(),
            installation_id,
            run_id: self.inner.run_id.clone(),
            app_version: env!("CARGO_PKG_VERSION").to_string(),
            platform: platform_name().to_string(),
            os_version: os_version(),
            arch: std::env::consts::ARCH.to_string(),
            event: event.to_string(),
            feature: feature.map(str::to_string),
            duration_ms,
            from_version: from_version.map(str::to_string),
            to_version: to_version.map(str::to_string),
            error_code,
        };
        self.enqueue_at_epoch(TelemetryRecord::Event(item), epoch);
    }

    fn submit_error_candidate(&self, mut candidate: TelemetryErrorCandidate) -> Result<bool, ()> {
        candidate.details = evidence::project(&candidate.details, true);
        if candidate.details.get("stage").and_then(Value::as_str) != Some("cleanup")
            && [
                Some(candidate.code.as_str()),
                candidate.details.get("reasonCode").and_then(Value::as_str),
            ]
            .into_iter()
            .flatten()
            .any(|code| {
                matches!(
                    code,
                    "TTS_DISABLED"
                        | "TTS_PROVIDER_NOT_SELECTED"
                        | "TTS_PORT_IN_USE"
                        | "MEMORY_NOT_READY"
                        | "GENERATION_INVALIDATED"
                        | "SERVICE_BINDING_EXPIRED"
                )
            })
        {
            return Ok(false);
        }
        if [&candidate.component, &candidate.event, &candidate.code]
            .iter()
            .any(|s| s.trim().is_empty())
        {
            return Err(());
        }
        candidate.evidence = evidence::project(&candidate.evidence, false);
        candidate
            .details
            .entry("severity")
            .or_insert(json!("error"));
        candidate
            .details
            .entry("impact")
            .or_insert(json!("unavailable"));
        let Some((installation_id, epoch)) = self.installation_context() else {
            return Ok(false);
        };
        let now_ms = self.inner.started_at.elapsed().as_millis() as u64;
        let breadcrumb_state = self.inner.breadcrumbs.lock().map_err(|_| ())?;
        let breadcrumbs = project_breadcrumbs(&breadcrumb_state, now_ms);
        drop(breadcrumb_state);
        // Compare the actual failure, not a lossy code or a home-grown digest.
        let generation = self.diagnostic_context().generation;
        let mut failure_context = vec![
            "plugin_id",
            "section_id",
            "validation_field",
            "detail_stage",
            "command",
            "service_key",
            "error_type",
            "cause_type",
            "cause_code",
        ]
        .into_iter()
        .map(|field| candidate.evidence.get(field))
        .collect::<Vec<_>>();
        if ["slot_id", "provider_id"]
            .iter()
            .any(|field| candidate.evidence.contains_key(*field))
        {
            failure_context
                .extend(["slot_id", "provider_id"].map(|field| candidate.evidence.get(field)));
        }
        if candidate.evidence.contains_key("bundle_version") {
            failure_context.extend(
                [
                    "bundle_version",
                    "bundle_source_commit",
                    "backend",
                    "requested_backend",
                    "profile",
                    "runtime_mode",
                    "gpu_name",
                    "gpu_memory_mib",
                    "gpu_driver",
                ]
                .map(|field| candidate.evidence.get(field)),
            );
        }
        let key = serde_json::to_string(&json!([
            generation,
            candidate.component,
            candidate.event,
            candidate.code,
            candidate.details.get("reasonCode"),
            candidate.details.get("stage"),
            candidate.evidence.get("diagnostic"),
            candidate.evidence.get("exception_stack"),
            candidate.evidence.get("exception_chain"),
            candidate.stack,
            failure_context,
        ]))
        .map_err(|_| ())?;
        let fingerprint = Uuid::new_v4().to_string();
        if let Ok(mut reports) = self.inner.reports.lock() {
            if let Some(report) = reports.get_mut(&key) {
                report.count = report.count.saturating_add(1);
                report.dirty = true;
                return Ok(false);
            }
            if reports.len() < 128 {
                reports.insert(
                    key.clone(),
                    ReportCount {
                        fingerprint: fingerprint.clone(),
                        generation,
                        count: 1,
                        dirty: false,
                    },
                );
            }
        }
        let mut report = ErrorReport {
            evidence: candidate.evidence,
            fingerprint_version: 3,
            details: candidate.details,
            diagnostics: self.diagnostic_context(),
            schema: 3,
            report_id: Uuid::new_v4().hyphenated().to_string(),
            installation_id,
            run_id: self.inner.run_id.clone(),
            operation_id: candidate.operation_id,
            app: ErrorApp {
                version: env!("CARGO_PKG_VERSION").to_string(),
                channel: release_channel().to_string(),
            },
            system: ErrorSystem {
                platform: platform_name().to_string(),
                os_version: os_version(),
                arch: std::env::consts::ARCH.to_string(),
                webview_version: tauri::webview_version()
                    .ok()
                    .filter(|value| !value.is_empty()),
            },
            error: ErrorDescriptor {
                component: candidate.component,
                event: candidate.event,
                code: candidate.code,
                exception_type: candidate.exception_type,
                fingerprint,
            },
            context: Some(ErrorContext {
                install_kind: "unknown".to_string(),
            }),
            stack: candidate.stack,
            breadcrumbs,
        };
        // Bound the transport by bytes, including UTF-8 and JSON escaping.
        // Trim individual large fields visibly, never discard an entire error.
        while serde_json::to_vec(&report).map_err(|_| ())?.len() > ERROR_BODY_LIMIT {
            let Some((_, largest)) = report
                .evidence
                .iter_mut()
                .filter(|(_, v)| v.as_str().is_some_and(|s| s.chars().count() > 128))
                .max_by_key(|(_, v)| v.as_str().map_or(0, str::len))
            else {
                if report.breadcrumbs.pop().is_none() {
                    return Err(());
                }
                continue;
            };
            let text = largest.as_str().unwrap();
            *largest = Value::String(crate::runtime_log::sanitize_diagnostic(
                text,
                &[],
                text.chars().count() / 2,
            ));
        }
        let accepted = self.enqueue_at_epoch(TelemetryRecord::Error(report), epoch);
        if !accepted {
            if let Ok(mut reports) = self.inner.reports.lock() {
                reports.remove(&key);
            }
        }
        Ok(accepted)
    }

    fn submit_model_call(&self, candidate: TelemetryModelCallMetricV1) -> Result<bool, ()> {
        if candidate.purpose.trim().is_empty()
            || candidate.model_family.trim().is_empty()
            || candidate.outcome.trim().is_empty()
        {
            return Err(());
        }
        let Some((installation_id, epoch)) = self.installation_context() else {
            return Ok(false);
        };
        let item = ModelCallItem {
            metrics: evidence::metrics(&candidate.metrics),
            request: {
                let mut fields = evidence::metrics(&candidate.request);
                for key in [
                    "faultDomain",
                    "reasonCode",
                    "stage",
                    "compatibilityFallback",
                ] {
                    if let Some(text) = candidate.request.get(key).and_then(Value::as_str) {
                        fields.insert(key.into(), json!(text));
                    }
                }
                fields
            },
            diagnostics: self.diagnostic_context(),
            installation_id,
            run_id: self.inner.run_id.clone(),
            operation_id: candidate.operation_id,
            app_version: env!("CARGO_PKG_VERSION").to_string(),
            model_call: candidate.model_call,
            purpose: candidate.purpose,
            model_family: candidate.model_family,
            outcome: candidate.outcome,
            error_code: candidate.error_code,
            latency_ms: candidate.latency_ms,
            context_window_tokens: candidate.context_window_tokens,
            context_window_source: candidate.context_window_source,
            usage: candidate.usage.map(|fields| evidence::metrics(&fields)),
            estimate: candidate.estimate.map(|fields| evidence::metrics(&fields)),
        };
        Ok(self.enqueue_at_epoch(TelemetryRecord::ModelCall(item), epoch))
    }

    fn push_breadcrumb(
        &self,
        source: &str,
        severity: &str,
        channel: &str,
        event: &str,
        operation_id: Option<&str>,
        attributes: Option<&Value>,
    ) {
        if matches!(
            event,
            "webview.command.started"
                | "webview.command.completed"
                | "ipc.request.started"
                | "ipc.request.completed"
        ) {
            return;
        }
        if source.is_empty() || event.is_empty() || channel.is_empty() {
            return;
        }
        let mut ring = match self.inner.breadcrumbs.lock() {
            Ok(ring) => ring,
            Err(_) => return,
        };
        if ring.len() == 40 {
            ring.pop_front();
        }
        ring.push_back(BreadcrumbState {
            diagnostic: breadcrumb_diagnostic(operation_id, attributes),
            elapsed_ms: self.inner.started_at.elapsed().as_millis() as u64,
            source: source.to_string(),
            severity: if severity == "trace" {
                "debug"
            } else {
                severity
            }
            .to_string(),
            channel: channel.to_string(),
            event: event.to_string(),
            code: stable_attribute(attributes, "code")
                .or_else(|| stable_attribute(attributes, "reason_code")),
            outcome: outcome_attribute(attributes),
            duration_ms: integer_attribute(attributes, "duration_ms")
                .or_else(|| integer_attribute(attributes, "elapsed_ms"))
                .filter(|value| *value <= 86_400_000),
        });
    }

    #[cfg(test)]
    fn enqueue(&self, record: TelemetryRecord) -> bool {
        self.enqueue_at_epoch(record, self.inner.epoch.load(Ordering::Acquire))
    }

    fn enqueue_at_epoch(&self, record: TelemetryRecord, epoch: u64) -> bool {
        if !self.inner.enabled.load(Ordering::Acquire)
            || self.inner.stopping.load(Ordering::Acquire)
            || self.inner.epoch.load(Ordering::Acquire) != epoch
        {
            return false;
        }
        let ordinary = match &record {
            TelemetryRecord::ModelCall(item) => item.outcome == "success",
            TelemetryRecord::Event(item) => !matches!(
                item.event.as_str(),
                "chat.finished"
                    | "tts.finished"
                    | "tts.operation.finished"
                    | "diagnostics.summary"
                    | "error.repeated"
            ),
            TelemetryRecord::Error(_) => false,
        };
        if ordinary && self.inner.sender.max_capacity() >= 128 && self.inner.sender.capacity() <= 32
        {
            if let Ok(mut d) = self.inner.diagnostics.lock() {
                d.dropped += 1;
            }
            return false;
        }
        let mut durable = false;
        if let TelemetryRecord::Error(report) = &record {
            if let Ok(outbox) = self.inner.outbox.lock() {
                if !self.inner.enabled.load(Ordering::Acquire)
                    || self.inner.epoch.load(Ordering::Acquire) != epoch
                {
                    return false;
                }
                durable = outbox.save(report).is_ok();
                if !durable {
                    if let Ok(mut d) = self.inner.diagnostics.lock() {
                        d.failed += 1;
                    }
                }
            }
        }
        let queued = QueuedRecord { epoch, record };
        match self.inner.sender.try_send(queued) {
            Ok(()) => true,
            Err(_) => {
                if let Ok(mut diagnostics) = self.inner.diagnostics.lock() {
                    diagnostics.dropped = diagnostics.dropped.saturating_add(1);
                }
                durable
            }
        }
    }
}

fn spawn_sender(
    inner: Arc<TelemetryInner>,
    receiver: mpsc::Receiver<QueuedRecord>,
    control: watch::Receiver<u64>,
) {
    let id = inner
        .runtime
        .lock()
        .ok()
        .and_then(|r| r.installation_id.clone());
    let restored = inner
        .outbox
        .lock()
        .map(|o| o.pending(id.as_deref()))
        .unwrap_or_default();
    let _ = thread::Builder::new()
        .name("sakura-telemetry-sender".to_string())
        .spawn(move || {
            let runtime = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build();
            if let Ok(runtime) = runtime {
                runtime.block_on(sender_loop(inner, receiver, control, restored));
            }
        });
}

async fn sender_loop(
    inner: Arc<TelemetryInner>,
    mut receiver: mpsc::Receiver<QueuedRecord>,
    mut control: watch::Receiver<u64>,
    restored: Vec<ErrorReport>,
) {
    let mut deferred: VecDeque<_> = restored
        .into_iter()
        .map(|report| QueuedRecord {
            epoch: inner.epoch.load(Ordering::Acquire),
            record: TelemetryRecord::Error(report),
        })
        .collect();
    let mut retry_at = Instant::now() + Duration::from_secs(60);
    while !inner.stopping.load(Ordering::Acquire)
        || (inner.started_at.elapsed().as_millis() as u64)
            < inner.drain_until.load(Ordering::Acquire)
    {
        TelemetryService {
            inner: Arc::clone(&inner),
        }
        .flush_summaries(false);
        let first = if let Some(item) = deferred.pop_front() {
            item
        } else {
            loop {
                if inner.stopping.load(Ordering::Acquire) && receiver.is_empty() {
                    return;
                }
                if control.has_changed().unwrap_or(false) {
                    let _ = control.borrow_and_update();
                    retain_current_epoch(&inner, &mut receiver, &mut deferred);
                    if let Some(item) = deferred.pop_front() {
                        break item;
                    }
                    continue;
                }
                if Instant::now() >= retry_at
                    && inner.enabled.load(Ordering::Acquire)
                    && receiver.is_empty()
                {
                    retry_at = Instant::now() + Duration::from_secs(60);
                    if let Ok(outbox) = inner.outbox.lock() {
                        // Read identity and epoch together while reset cannot clear
                        // or replace the pending files. Old reports keep this epoch.
                        let service = TelemetryService {
                            inner: Arc::clone(&inner),
                        };
                        if let Some((id, epoch)) = service.installation_context() {
                            for report in outbox.pending(Some(&id)) {
                                deferred.push_back(QueuedRecord {
                                    epoch,
                                    record: TelemetryRecord::Error(report),
                                });
                            }
                        }
                    }
                    if let Some(item) = deferred.pop_front() {
                        break item;
                    }
                }
                match tokio::time::timeout(Duration::from_millis(25), receiver.recv()).await {
                    Ok(Some(item)) => break item,
                    Ok(None) => return,
                    Err(_) => {
                        TelemetryService {
                            inner: Arc::clone(&inner),
                        }
                        .flush_summaries(false);
                        continue;
                    }
                }
            }
        };
        let epoch = inner.epoch.load(Ordering::Acquire);
        if first.epoch != epoch || !inner.enabled.load(Ordering::Acquire) {
            continue;
        }
        let endpoint = record_endpoint(&first.record);
        let mut records = vec![first.record];
        if endpoint != "/v3/errors" {
            while records.len() < 10 {
                match receiver.try_recv() {
                    Ok(next)
                        if next.epoch == epoch && record_endpoint(&next.record) == endpoint =>
                    {
                        records.push(next.record);
                        if encode_records(endpoint, &records).is_none() {
                            let record = records.pop().expect("just added");
                            deferred.push_back(QueuedRecord { epoch, record });
                            break;
                        }
                    }
                    Ok(next) => {
                        deferred.push_back(next);
                        break;
                    }
                    Err(_) => break,
                }
            }
        }
        let body = match encode_records(endpoint, &records) {
            Some(body) => body,
            None => {
                if let Ok(mut diagnostics) = inner.diagnostics.lock() {
                    diagnostics.rejected =
                        diagnostics.rejected.saturating_add(records.len() as u64);
                }
                continue;
            }
        };
        // A new batch observes proxy changes without restarting the sender.
        let request_client = match reqwest::Client::builder()
            .timeout(inner.http_timeout)
            .build()
        {
            Ok(client) => client,
            Err(_) => {
                if let Ok(mut diagnostics) = inner.diagnostics.lock() {
                    diagnostics.failed = diagnostics.failed.saturating_add(records.len() as u64);
                }
                continue;
            }
        };
        let request_url = format!("{}{endpoint}", inner.endpoint);
        let request = tokio::spawn(async move {
            request_client
                .post(request_url)
                .header(reqwest::header::CONTENT_TYPE, "application/json")
                .body(body)
                .send()
                .await
        });
        let result = loop {
            if inner.stopping.load(Ordering::Acquire)
                && (inner.started_at.elapsed().as_millis() as u64)
                    >= inner.drain_until.load(Ordering::Acquire)
            {
                request.abort();
                return;
            }
            if control.has_changed().unwrap_or(false) {
                let control_epoch = *control.borrow_and_update();
                if control_epoch != epoch
                    || !inner.enabled.load(Ordering::Acquire)
                    || inner.stopping.load(Ordering::Acquire)
                {
                    request.abort();
                    break None;
                }
            }
            if request.is_finished() {
                break request.await.ok();
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        };
        let Some(result) = result else {
            continue;
        };
        if result.is_ok_and(|response| response.status() == reqwest::StatusCode::ACCEPTED) {
            if let Ok(outbox) = inner.outbox.lock() {
                for record in &records {
                    if let TelemetryRecord::Error(report) = record {
                        outbox.remove(&report.report_id);
                    }
                }
            }
        } else if let Ok(mut diagnostics) = inner.diagnostics.lock() {
            diagnostics.failed = diagnostics.failed.saturating_add(records.len() as u64);
        }
    }
}

fn retain_current_epoch(
    inner: &TelemetryInner,
    receiver: &mut mpsc::Receiver<QueuedRecord>,
    deferred: &mut VecDeque<QueuedRecord>,
) {
    let epoch = inner.epoch.load(Ordering::Acquire);
    let enabled = inner.enabled.load(Ordering::Acquire);
    deferred.retain(|record| record.epoch == epoch && enabled);
    if !deferred.is_empty() {
        return;
    }
    while let Ok(record) = receiver.try_recv() {
        let current_epoch = inner.epoch.load(Ordering::Acquire);
        if record.epoch == current_epoch && inner.enabled.load(Ordering::Acquire) {
            deferred.push_back(record);
            break;
        }
    }
}

fn record_endpoint(record: &TelemetryRecord) -> &'static str {
    match record {
        TelemetryRecord::Error(_) => "/v3/errors",
        TelemetryRecord::Event(_) => "/v2/events",
        TelemetryRecord::ModelCall(_) => "/v2/model-calls",
    }
}

fn encode_records(endpoint: &str, records: &[TelemetryRecord]) -> Option<Vec<u8>> {
    let (mut value, limit) = match endpoint {
        "/v3/errors" => {
            if records.len() != 1 {
                return None;
            }
            let TelemetryRecord::Error(report) = records.first()? else {
                return None;
            };
            (serde_json::to_value(report).ok()?, ERROR_BODY_LIMIT)
        }
        "/v2/events" => {
            if records.is_empty() || records.len() > 10 {
                return None;
            }
            let items = records
                .iter()
                .map(|record| match record {
                    TelemetryRecord::Event(item) => serde_json::to_value(item).ok(),
                    _ => None,
                })
                .collect::<Option<Vec<_>>>()?;
            (json!({"schema": 2, "items": items}), EVENT_BODY_LIMIT)
        }
        "/v2/model-calls" => {
            if records.is_empty() || records.len() > 10 {
                return None;
            }
            let items = records
                .iter()
                .map(|record| match record {
                    TelemetryRecord::ModelCall(item) => {
                        let mut wire = serde_json::to_value(item).ok()?;
                        let fields = wire.as_object_mut()?;
                        for (key, value) in &item.metrics {
                            fields.entry(key).or_insert_with(|| value.clone());
                        }
                        Some(wire)
                    }
                    _ => None,
                })
                .collect::<Option<Vec<_>>>()?;
            (json!({"schema": 2, "items": items}), MODEL_CALL_BODY_LIMIT)
        }
        _ => return None,
    };
    evidence::clean_strings(&mut value, &crate::runtime_log::environment_secrets());
    let bytes = serde_json::to_vec(&value).ok()?;
    (bytes.len() <= limit).then_some(bytes)
}

fn telemetry_config(document: &Value) -> Result<(bool, Option<String>), String> {
    let root = document
        .as_object()
        .ok_or_else(|| "TELEMETRY_SETTINGS_INVALID".to_string())?;
    if root.get("schema_version").and_then(Value::as_u64) != Some(1)
        || root.get("domain").and_then(Value::as_str) != Some("ui")
    {
        return Err("TELEMETRY_SETTINGS_INVALID".to_string());
    }
    let settings = root
        .get("settings")
        .and_then(Value::as_object)
        .ok_or_else(|| "TELEMETRY_SETTINGS_INVALID".to_string())?;
    let Some(raw) = settings.get("telemetry") else {
        return Ok((true, None));
    };
    let telemetry = raw
        .as_object()
        .ok_or_else(|| "TELEMETRY_SETTINGS_INVALID".to_string())?;
    let enabled = match telemetry.get("enabled") {
        None => true,
        Some(Value::Bool(value)) => *value,
        _ => return Err("TELEMETRY_SETTINGS_INVALID".to_string()),
    };
    let installation_id = match telemetry.get("installation_id") {
        None => None,
        Some(Value::String(value)) if valid_uuid_v4(value) => Some(value.clone()),
        _ => return Err("TELEMETRY_SETTINGS_INVALID".to_string()),
    };
    Ok((enabled, installation_id))
}

fn ensure_installation_id(
    repository: &UiConfigRepository,
    existing: Option<String>,
) -> Result<String, String> {
    if let Some(id) = existing {
        return Ok(id);
    }
    let id = Uuid::new_v4().hyphenated().to_string();
    let _ = persist_telemetry(repository, true, Some(&id))?;
    Ok(id)
}

fn persist_telemetry(
    repository: &UiConfigRepository,
    enabled: bool,
    installation_id: Option<&str>,
) -> Result<Option<String>, String> {
    let mut saved_id = None;
    repository.update(TELEMETRY_NAMESPACE, |document| {
        let root = document
            .as_object_mut()
            .ok_or_else(|| "TELEMETRY_SETTINGS_INVALID".to_string())?;
        if root.get("schema_version").and_then(Value::as_u64) != Some(1)
            || root.get("domain").and_then(Value::as_str) != Some("ui")
        {
            return Err("TELEMETRY_SETTINGS_INVALID".to_string());
        }
        let settings = root
            .get_mut("settings")
            .and_then(Value::as_object_mut)
            .ok_or_else(|| "TELEMETRY_SETTINGS_INVALID".to_string())?;
        let mut telemetry = settings
            .get("telemetry")
            .and_then(Value::as_object)
            .cloned()
            .unwrap_or_default();
        telemetry.insert("enabled".to_string(), Value::Bool(enabled));
        let effective_id = if let Some(id) = installation_id {
            if !valid_uuid_v4(id) {
                return Err("TELEMETRY_SETTINGS_INVALID".to_string());
            }
            Some(id.to_string())
        } else {
            settings
                .get("telemetry")
                .and_then(Value::as_object)
                .and_then(|item| item.get("installation_id"))
                .and_then(Value::as_str)
                .filter(|value| valid_uuid_v4(value))
                .map(str::to_string)
                .or_else(|| enabled.then(|| Uuid::new_v4().hyphenated().to_string()))
        };
        if let Some(id) = effective_id.as_ref() {
            telemetry.insert("installation_id".to_string(), Value::String(id.clone()));
        } else {
            telemetry.remove("installation_id");
        }
        saved_id = effective_id;
        settings.insert("telemetry".to_string(), Value::Object(telemetry));
        Ok(())
    })?;
    Ok(saved_id)
}

fn valid_uuid_v4(value: &str) -> bool {
    Uuid::parse_str(value)
        .is_ok_and(|uuid| uuid.get_version_num() == 4 && uuid.hyphenated().to_string() == value)
}

fn details_from_attributes(severity: &str, attributes: Option<&Value>) -> DiagnosticDetail {
    let mut detail = DiagnosticDetail::new();
    if let Some(fields) = attributes.and_then(Value::as_object) {
        detail = evidence::project(fields, true);
    }
    if matches!(severity, "warning" | "error" | "critical") {
        detail.insert("severity".into(), json!(severity));
        detail.insert(
            "impact".into(),
            json!(if severity == "warning" {
                "degraded"
            } else {
                "unavailable"
            }),
        );
    }
    detail
}

fn stable_attribute(attributes: Option<&Value>, key: &str) -> Option<String> {
    attributes?
        .get(key)?
        .as_str()
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
}

fn outcome_attribute(attributes: Option<&Value>) -> Option<String> {
    let value = attributes
        .and_then(Value::as_object)
        .and_then(|map| map.get("outcome"))
        .and_then(Value::as_str)?;
    match value {
        "completed" | "success" => Some("success".to_string()),
        "failed" | "cancelled" | "degraded" | "skipped" => Some(value.to_string()),
        _ => None,
    }
}

fn project_breadcrumbs(items: &VecDeque<BreadcrumbState>, now_ms: u64) -> Vec<Breadcrumb> {
    items
        .iter()
        .filter(|item| now_ms.saturating_sub(item.elapsed_ms) <= 86_400_000)
        .map(|item| Breadcrumb {
            diagnostic: item.diagnostic.clone(),
            offset_ms: item.elapsed_ms as i64 - now_ms as i64,
            source: item.source.clone(),
            severity: item.severity.clone(),
            channel: item.channel.clone(),
            event: item.event.clone(),
            code: item.code.clone(),
            outcome: item.outcome.clone(),
            elapsed_ms: item.duration_ms,
        })
        .collect()
}

// Keep this within v3's existing diagnostic field so installed receivers can
// accept it. Only the operation's identity and phase are copied, never payloads.
fn breadcrumb_diagnostic(operation_id: Option<&str>, attributes: Option<&Value>) -> Option<String> {
    let mut context = Vec::new();
    if let Some(operation) = operation_id.filter(|value| !value.is_empty()) {
        context.push(format!("operation_id={operation}"));
    }
    for key in [
        "plugin_id",
        "stage",
        "detail_stage",
        "command",
        "service_key",
        "request_id",
    ] {
        if let Some(value) = stable_attribute(attributes, key) {
            context.push(format!("{key}={value}"));
        }
    }
    let diagnostic = attributes
        .and_then(|a| a.get("diagnostic"))
        .and_then(Value::as_str);
    if context.is_empty() && diagnostic.is_none() {
        return None;
    }
    let mut text = context.join(" ");
    if let Some(diagnostic) = diagnostic {
        if !text.is_empty() {
            text.push('\n');
        }
        text.push_str(diagnostic);
    }
    Some(crate::runtime_log::sanitize_diagnostic(&text, &[], 512))
}

fn integer_attribute(attributes: Option<&Value>, key: &str) -> Option<u64> {
    attributes
        .and_then(Value::as_object)
        .and_then(|map| map.get(key))
        .and_then(|value| {
            value.as_u64().or_else(|| {
                value
                    .as_f64()
                    .filter(|value| value.is_finite() && *value >= 0.0)
                    .map(|value| value as u64)
            })
        })
}

fn feature_for_event(event: &str) -> Option<&'static str> {
    if matches!(event, "webview.chat.send" | "agent.turn.started") {
        Some("chat")
    } else if matches!(
        event,
        "tts.synthesis.started" | "tts.request.started" | "tts.playback.started"
    ) {
        Some("tts")
    } else if event.starts_with("memory.recall.") || event.starts_with("memory.curation.") {
        Some("memory")
    } else if event == "tool.execution.started" {
        Some("tools")
    } else if event == "plugin.loaded" || event == "plugin.execution.started" {
        Some("plugins")
    } else {
        None
    }
}

fn expected_cancellation(attributes: Option<&Value>) -> bool {
    // A failed rollback/cleanup is a separate fault even when cancellation was
    // the original cause. Generation retirement alone is not a cancellation.
    if attributes
        .and_then(|a| a.get("recovery_diagnostic"))
        .and_then(Value::as_str)
        .is_some_and(|text| !text.is_empty())
    {
        return false;
    }
    let is_cancel_code = |code: &str| {
        matches!(
            code,
            "CANCELLED" | "REQUEST_CANCELLED" | "TTS_SYNTHESIS_CANCELLED"
        )
    };
    let primary_codes = ["provider_error_code", "reason_code", "code"]
        .into_iter()
        .filter_map(|key| stable_attribute(attributes, key))
        .collect::<Vec<_>>();
    if primary_codes.iter().any(|code| {
        !is_cancel_code(code)
            && !matches!(
                code.as_str(),
                "PLUGIN_CALL_FAILED"
                    | "RUNTIME_ERROR"
                    | "PYTHON_EXCEPTION"
                    | "TTS_SYNTHESIS_FAILED"
                    | "CHAT_EXECUTION_FAILED"
            )
    }) {
        return false;
    }
    let error_type = attributes
        .and_then(|a| a.get("error_type"))
        .and_then(Value::as_str);
    if error_type == Some("OperationCancelled") {
        return true;
    }
    if primary_codes.iter().any(|code| is_cancel_code(code)) {
        return matches!(
            error_type,
            None | Some("RuntimeError" | "PluginApiError" | "PluginRuntimeError")
        );
    }
    // Python's implicit context can be cancellation while the active exception
    // is a new PermissionError/RuntimeError from cleanup. Only known RPC wrappers
    // may inherit cancellation from a remote cause without a primary cancel code.
    matches!(
        error_type,
        None | Some("PluginApiError" | "PluginRuntimeError")
    ) && (stable_attribute(attributes, "cause_code").is_some_and(|code| is_cancel_code(&code))
        || attributes
            .and_then(|a| a.get("cause_type"))
            .and_then(Value::as_str)
            == Some("OperationCancelled"))
}

fn platform_name() -> &'static str {
    if cfg!(target_os = "windows") {
        "windows"
    } else if cfg!(target_os = "macos") {
        "macos"
    } else {
        "linux"
    }
}

fn release_channel() -> &'static str {
    if cfg!(debug_assertions) {
        "development"
    } else if env!("CARGO_PKG_VERSION").contains('-') {
        "prerelease"
    } else {
        "stable"
    }
}

#[cfg(unix)]
fn os_version() -> String {
    let mut value = std::mem::MaybeUninit::<libc::utsname>::uninit();
    let result = unsafe { libc::uname(value.as_mut_ptr()) };
    if result != 0 {
        return std::env::consts::OS.to_string();
    }
    let value = unsafe { value.assume_init() };
    let bytes = unsafe { std::ffi::CStr::from_ptr(value.release.as_ptr()) }.to_bytes();
    std::str::from_utf8(bytes)
        .ok()
        .filter(|text| !text.is_empty())
        .unwrap_or(std::env::consts::OS)
        .to_string()
}

#[cfg(windows)]
fn os_version() -> String {
    let version = windows_version::OsVersion::current();
    format!("{}.{}.{}", version.major, version.minor, version.build)
}

#[tauri::command]
pub(crate) fn settings_telemetry_get(
    window: WebviewWindow,
    telemetry: State<'_, TelemetryService>,
) -> Result<TelemetrySettingsSnapshot, String> {
    product_shell::validate_settings_window(&window)?;
    telemetry.snapshot()
}

#[tauri::command]
pub(crate) fn settings_telemetry_set_enabled(
    window: WebviewWindow,
    telemetry: State<'_, TelemetryService>,
    enabled: bool,
) -> Result<TelemetrySettingsSnapshot, String> {
    product_shell::validate_settings_window(&window)?;
    telemetry.set_enabled(enabled)
}

#[tauri::command]
pub(crate) fn settings_telemetry_regenerate_installation_id(
    window: WebviewWindow,
    telemetry: State<'_, TelemetryService>,
) -> Result<TelemetrySettingsSnapshot, String> {
    product_shell::validate_settings_window(&window)?;
    telemetry.regenerate_installation_id()
}

#[tauri::command]
pub(crate) fn settings_telemetry_open_documentation(window: WebviewWindow) -> Result<(), String> {
    product_shell::validate_settings_window(&window)?;
    open_documentation()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{
        fs,
        io::{Read, Write},
        net::{TcpListener, TcpStream},
        path::PathBuf,
        sync::{
            atomic::{AtomicBool, Ordering},
            mpsc as std_mpsc, Arc,
        },
        thread::JoinHandle,
        time::Duration,
    };

    // These are deadlock guards, not latency requirements for shared CI runners.
    const TEST_WAIT: Duration = Duration::from_secs(10);
    const BLOCKED_HTTP_TIMEOUT: Duration = Duration::from_secs(60);

    struct TestServer {
        endpoint: String,
        requests: std_mpsc::Receiver<(String, Vec<u8>)>,
        cancellations: std_mpsc::Receiver<()>,
        stopping: Arc<AtomicBool>,
        worker: Option<JoinHandle<()>>,
    }

    impl TestServer {
        fn start(status: u16, response_delay: Duration) -> Self {
            Self::start_with_response(status, Some(response_delay))
        }

        fn blocked() -> Self {
            Self::start_with_response(202, None)
        }

        fn next_request(&self, service: &TelemetryService) -> (String, Vec<u8>) {
            self.requests
                .recv_timeout(TEST_WAIT)
                .unwrap_or_else(|error| {
                    panic!(
                        "loopback request not received: {error}; sender diagnostics: {:?}",
                        service.inner.diagnostics.lock().unwrap()
                    )
                })
        }

        fn start_with_response(status: u16, response_delay: Option<Duration>) -> Self {
            let listener = TcpListener::bind("127.0.0.1:0").unwrap();
            listener.set_nonblocking(true).unwrap();
            let address = listener.local_addr().unwrap();
            let (sender, requests) = std_mpsc::channel();
            let (cancelled, cancellations) = std_mpsc::channel();
            let stopping = Arc::new(AtomicBool::new(false));
            let worker_stopping = Arc::clone(&stopping);
            let worker = std::thread::spawn(move || {
                let mut connections = Vec::new();
                while !worker_stopping.load(Ordering::Acquire) {
                    match listener.accept() {
                        Ok((stream, _)) => {
                            let sender = sender.clone();
                            let cancelled = cancelled.clone();
                            let stopping = Arc::clone(&worker_stopping);
                            connections.push(std::thread::spawn(move || {
                                if let Some(request) = read_request(stream.try_clone().unwrap()) {
                                    let _ = sender.send(request);
                                } else {
                                    return;
                                }
                                let mut stream = stream;
                                if let Some(delay) = response_delay {
                                    std::thread::sleep(delay);
                                } else {
                                    // Hold the response until the client cancels. A fixed sleep
                                    // can finish before the test thread resumes on a busy runner.
                                    stream
                                        .set_read_timeout(Some(Duration::from_millis(100)))
                                        .unwrap();
                                    while !stopping.load(Ordering::Acquire) {
                                        match stream.read(&mut [0_u8; 1]) {
                                            Ok(0) => {
                                                let _ = cancelled.send(());
                                                return;
                                            }
                                            Err(error)
                                                if matches!(
                                                    error.kind(),
                                                    std::io::ErrorKind::ConnectionReset
                                                        | std::io::ErrorKind::ConnectionAborted
                                                ) =>
                                            {
                                                let _ = cancelled.send(());
                                                return;
                                            }
                                            Err(error)
                                                if !matches!(
                                                    error.kind(),
                                                    std::io::ErrorKind::WouldBlock
                                                        | std::io::ErrorKind::TimedOut
                                                ) => return,
                                            _ => {}
                                        }
                                    }
                                    return;
                                }
                                let reason = if status == 202 {
                                    "Accepted"
                                } else {
                                    "Rejected"
                                };
                                let body = if status == 202 {
                                    br#"{"ok":true,"accepted":1}"#.as_slice()
                                } else {
                                    br#"{"ok":false}"#.as_slice()
                                };
                                let response = format!(
                                    "HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                                    body.len()
                                );
                                let _ = stream.write_all(response.as_bytes());
                                let _ = stream.write_all(body);
                            }));
                        }
                        Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                            std::thread::sleep(Duration::from_millis(5));
                        }
                        Err(_) => break,
                    }
                }
                for connection in connections {
                    connection.join().unwrap();
                }
            });
            Self {
                endpoint: format!("http://{address}"),
                requests,
                cancellations,
                stopping,
                worker: Some(worker),
            }
        }
    }

    impl Drop for TestServer {
        fn drop(&mut self) {
            self.stopping.store(true, Ordering::Release);
            if let Some(worker) = self.worker.take() {
                let _ = worker.join();
            }
        }
    }

    fn read_request(mut stream: TcpStream) -> Option<(String, Vec<u8>)> {
        // On Windows an accepted socket inherits the nonblocking listener mode.
        // A read before headers/body arrive would otherwise return WouldBlock
        // and silently discard a valid request instead of honoring the timeout.
        stream.set_nonblocking(false).ok()?;
        stream.set_read_timeout(Some(TEST_WAIT)).ok()?;
        let mut received = Vec::new();
        let mut buffer = [0_u8; 2048];
        let header_end = loop {
            let count = stream.read(&mut buffer).ok()?;
            if count == 0 {
                return None;
            }
            received.extend_from_slice(&buffer[..count]);
            if let Some(index) = received.windows(4).position(|window| window == b"\r\n\r\n") {
                break index + 4;
            }
        };
        let header = std::str::from_utf8(&received[..header_end]).ok()?;
        let path = header.split_whitespace().nth(1)?.to_string();
        let length = header
            .lines()
            .find_map(|line| {
                line.split_once(':').and_then(|(name, value)| {
                    name.eq_ignore_ascii_case("content-length")
                        .then(|| value.trim().parse::<usize>().ok())
                        .flatten()
                })
            })
            .unwrap_or(0);
        while received.len() < header_end + length {
            let count = stream.read(&mut buffer).ok()?;
            if count == 0 {
                return None;
            }
            received.extend_from_slice(&buffer[..count]);
        }
        Some((path, received[header_end..header_end + length].to_vec()))
    }

    #[test]
    fn loopback_reader_waits_for_headers_and_body_on_an_accepted_nonblocking_socket() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let mut client = TcpStream::connect(listener.local_addr().unwrap()).unwrap();
        let (stream, _) = listener.accept().unwrap();
        // Windows accepts inherit the listener's nonblocking mode. Set it
        // explicitly so this regression also exercises that condition on Unix.
        stream.set_nonblocking(true).unwrap();
        let (sender, received) = std_mpsc::channel();
        let reader = std::thread::spawn(move || {
            sender.send(read_request(stream)).unwrap();
        });
        assert!(matches!(
            received.recv_timeout(Duration::from_millis(100)),
            Err(std_mpsc::RecvTimeoutError::Timeout)
        ));
        client
            .write_all(b"POST /v2/events HTTP/1.1\r\nContent-Length: 2\r\n\r\n")
            .unwrap();
        assert!(matches!(
            received.recv_timeout(Duration::from_millis(100)),
            Err(std_mpsc::RecvTimeoutError::Timeout)
        ));
        client.write_all(b"{}").unwrap();
        assert_eq!(
            received.recv_timeout(TEST_WAIT).unwrap(),
            Some(("/v2/events".to_string(), b"{}".to_vec()))
        );
        reader.join().unwrap();
    }

    fn fixture(name: &str, body: &str) -> (PathBuf, UiConfigRepository) {
        let root = std::env::temp_dir().join(format!("sakura-telemetry-{name}-{}", Uuid::new_v4()));
        fs::create_dir_all(&root).unwrap();
        let path = root.join("ui.json");
        fs::write(&path, body).unwrap();
        (root, UiConfigRepository::new(path))
    }

    fn service_for(
        server: &TestServer,
        name: &str,
        capacity: usize,
        timeout: Duration,
    ) -> (PathBuf, TelemetryService) {
        let (root, repository) = fixture(
            name,
            r#"{"schema_version":1,"domain":"ui","settings":{"telemetry":{"enabled":true,"installation_id":"550e8400-e29b-41d4-a716-446655440000"}}}"#,
        );
        let service = TelemetryService::initialize_with_options(
            repository,
            "r-test".to_string(),
            server.endpoint.clone(),
            capacity,
            timeout,
        );
        (root, service)
    }

    fn event_item(service: &TelemetryService, event: &str) -> RuntimeEventItem {
        RuntimeEventItem {
            operation_id: None,
            details: DiagnosticDetail::default(),
            diagnostics: service.diagnostic_context(),
            installation_id: service.installation_id().unwrap(),
            run_id: "r-test".to_string(),
            app_version: "1.0.3".to_string(),
            platform: "macos".to_string(),
            os_version: "25.0".to_string(),
            arch: "aarch64".to_string(),
            event: event.to_string(),
            feature: None,
            duration_ms: (event == "app.ready").then_some(12),
            from_version: None,
            to_version: None,
            error_code: None,
        }
    }

    fn wait_for_diagnostic(
        service: &TelemetryService,
        select: impl Fn(&SenderDiagnostics) -> u64,
    ) -> u64 {
        let deadline = Instant::now() + TEST_WAIT;
        loop {
            let value = service
                .inner
                .diagnostics
                .lock()
                .map(|item| select(&item))
                .unwrap_or(0);
            if value > 0 {
                return value;
            }
            if Instant::now() >= deadline {
                return 0;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
    }

    fn wait_for_sender_exit(service: &TelemetryService) -> bool {
        let deadline = Instant::now() + TEST_WAIT;
        while Instant::now() < deadline {
            if Arc::strong_count(&service.inner) == 1 {
                return true;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        false
    }

    #[test]
    fn config_defaults_enabled_and_generates_v4_without_losing_unknown_settings() {
        let (root, repository) = fixture(
            "default",
            r#"{"schema_version":1,"domain":"ui","settings":{"future":42}}"#,
        );
        let service = TelemetryService::initialize(repository, "r-test".to_string());
        let snapshot = service.snapshot().unwrap();
        assert!(snapshot.enabled);
        assert!(valid_uuid_v4(snapshot.installation_id.as_deref().unwrap()));
        let value: Value =
            serde_json::from_slice(&fs::read(root.join("ui.json")).unwrap()).unwrap();
        assert_eq!(value["settings"]["future"], 42);
        service.shutdown();
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn explicit_false_does_not_generate_id_and_invalid_values_fail_closed() {
        let (root, repository) = fixture(
            "off",
            r#"{"schema_version":1,"domain":"ui","settings":{"telemetry":{"enabled":false}}}"#,
        );
        let service = TelemetryService::initialize(repository, "r-test".to_string());
        assert_eq!(service.snapshot().unwrap().installation_id, None);
        service.shutdown();
        let _ = fs::remove_dir_all(root);

        let (root, repository) = fixture(
            "invalid",
            r#"{"schema_version":1,"domain":"ui","settings":{"telemetry":{"enabled":"yes"}}}"#,
        );
        let service = TelemetryService::initialize(repository, "r-test".to_string());
        assert_eq!(
            service.snapshot(),
            Err("TELEMETRY_SETTINGS_INVALID".to_string())
        );
        assert!(!service.inner.enabled.load(Ordering::Acquire));
        service.shutdown();
        let _ = fs::remove_dir_all(root);

        let (root, repository) = fixture(
            "null-id",
            r#"{"schema_version":1,"domain":"ui","settings":{"telemetry":{"enabled":false,"installation_id":null}}}"#,
        );
        let service = TelemetryService::initialize(repository, "r-test".to_string());
        assert_eq!(
            service.snapshot(),
            Err("TELEMETRY_SETTINGS_INVALID".to_string())
        );
        service.shutdown();
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn explicit_true_preserves_id_and_invalid_id_can_be_repaired_by_disabling() {
        let valid_id = "550e8400-e29b-41d4-a716-446655440000";
        let (root, repository) = fixture(
            "on",
            &format!(
                r#"{{"schema_version":1,"domain":"ui","settings":{{"telemetry":{{"enabled":true,"installation_id":"{valid_id}"}}}}}}"#
            ),
        );
        let service = TelemetryService::initialize(repository, "r-test".to_string());
        assert_eq!(
            service.snapshot().unwrap().installation_id.as_deref(),
            Some(valid_id)
        );
        service.shutdown();
        let _ = fs::remove_dir_all(root);

        let (root, repository) = fixture(
            "invalid-id",
            r#"{"schema_version":1,"domain":"ui","settings":{"future":7,"telemetry":{"enabled":true,"installation_id":"machine-id"}}}"#,
        );
        let service = TelemetryService::initialize(repository, "r-test".to_string());
        assert_eq!(
            service.snapshot(),
            Err("TELEMETRY_SETTINGS_INVALID".to_string())
        );
        let repaired = service.set_enabled(false).unwrap();
        assert!(!repaired.enabled);
        assert_eq!(repaired.installation_id, None);
        let value: Value =
            serde_json::from_slice(&fs::read(root.join("ui.json")).unwrap()).unwrap();
        assert_eq!(value["settings"]["future"], 7);
        assert!(value["settings"]["telemetry"]
            .get("installation_id")
            .is_none());
        service.shutdown();
        let _ = fs::remove_dir_all(root);

        let (root, repository) = fixture(
            "invalid-enabled-valid-id",
            &format!(
                r#"{{"schema_version":1,"domain":"ui","settings":{{"telemetry":{{"enabled":"yes","installation_id":"{valid_id}"}}}}}}"#
            ),
        );
        let service = TelemetryService::initialize(repository, "r-test".to_string());
        let repaired = service.set_enabled(false).unwrap();
        assert_eq!(repaired.installation_id.as_deref(), Some(valid_id));
        service.shutdown();
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn installation_id_save_failure_disables_without_blocking_startup() {
        let root =
            std::env::temp_dir().join(format!("sakura-telemetry-blocked-{}", Uuid::new_v4()));
        fs::write(&root, b"not-a-directory").unwrap();
        let repository = UiConfigRepository::new(root.join("ui.json"));
        let service = TelemetryService::initialize(repository, "r-test".to_string());
        let error = service.snapshot().unwrap_err();
        assert!(error.starts_with("TELEMETRY_SETTINGS_SAVE_FAILED:"));
        assert!(error.contains("os error"));
        assert!(!service.inner.enabled.load(Ordering::Acquire));
        service.shutdown();
        let _ = fs::remove_file(root);
    }

    #[test]
    fn shutdown_returns_immediately_and_stops_the_sender() {
        let server = TestServer::blocked();
        let (root, service) = service_for(&server, "shutdown", 4, BLOCKED_HTTP_TIMEOUT);
        assert!(service.enqueue(TelemetryRecord::Event(event_item(&service, "app.started"))));
        server.next_request(&service);

        let started = Instant::now();
        service.shutdown();
        assert!(started.elapsed() < TEST_WAIT);
        assert!(wait_for_sender_exit(&service));
        server.cancellations.recv_timeout(TEST_WAIT).unwrap();
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn regenerate_and_disable_save_failures_keep_safe_runtime_state() {
        let (root, repository) = fixture(
            "save-failure",
            r#"{"schema_version":1,"domain":"ui","settings":{"telemetry":{"enabled":true,"installation_id":"550e8400-e29b-41d4-a716-446655440000"}}}"#,
        );
        let service = TelemetryService::initialize(repository, "r-test".to_string());
        let original = service.snapshot().unwrap();
        let backup = root.with_extension("backup");
        fs::rename(&root, &backup).unwrap();
        fs::write(&root, b"not-a-directory").unwrap();

        let error = service.regenerate_installation_id().unwrap_err();
        assert!(error.starts_with("TELEMETRY_SETTINGS_SAVE_FAILED:"));
        assert!(error.contains("os error"));
        assert_eq!(service.snapshot().unwrap(), original);
        let error = service.set_enabled(false).unwrap_err();
        assert!(error.starts_with("TELEMETRY_SETTINGS_SAVE_FAILED:"));
        assert!(error.contains("os error"));
        let runtime = service.snapshot().unwrap();
        assert!(!runtime.enabled);
        assert_eq!(runtime.installation_id, original.installation_id);

        service.shutdown();
        fs::remove_file(&root).unwrap();
        fs::rename(&backup, &root).unwrap();
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn extended_model_metric_omits_private_fields_from_http_body() {
        let server = TestServer::start(202, Duration::ZERO);
        let (root, service) = service_for(&server, "extended-model-metric", 4, TEST_WAIT);
        service.activate_generation("active");
        let context = CoreLogContext {
            generation_id: "active".into(),
            generation_number: 1,
            core_pid: 42,
        };
        let wire = json!({"kind": "modelCall", "modelCall": {
            "schema": 2, "modelCall": 1, "purpose": "new.plugin", "modelFamily": "new-family",
            "outcome": "success", "latencyMs": 12, "contextWindowTokens": 32000,
            "contextWindowSource": "configured", "queue_depth": 3, "installationId": 7,
            "usage": {"promptTokens": 99, "futureMetric": 77, "prompt": "private prompt sentinel"},
            "request": {"attemptCount": 2, "retry_delay_ms": 50, "messages": ["private prompt sentinel"]},
            "prompt": "private prompt sentinel", "apiKey": "sk-private-credential-sentinel"
        }});
        assert!(service
            .submit_core_bridge(&wire.to_string(), &context, None)
            .unwrap());
        let (_, bytes) = server.next_request(&service);
        let body = String::from_utf8(bytes).unwrap();
        let batch: Value = serde_json::from_str(&body).unwrap();
        let item = &batch["items"][0];
        assert_eq!(item["usage"]["promptTokens"], 99);
        assert_eq!(item["usage"]["futureMetric"], 77);
        assert_eq!(item["queueDepth"], 3);
        assert_eq!(item["request"]["retryDelayMs"], 50);
        assert!(valid_uuid_v4(item["installationId"].as_str().unwrap()));

        for private in [
            "private prompt sentinel",
            "sk-private-credential-sentinel",
            "apiKey",
        ] {
            assert!(!body.contains(private));
        }
        service.shutdown();
        assert!(wait_for_sender_exit(&service));
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn bridge_error_preserves_new_codes_and_metrics_without_private_fields() {
        let server = TestServer::start(202, Duration::ZERO);
        let (root, service) = service_for(&server, "new-error", 8, TEST_WAIT);
        service.activate_generation("active");
        let context = CoreLogContext {
            generation_id: "active".into(),
            generation_number: 1,
            core_pid: 42,
        };
        let mut error = json!({
            "component": "new.plugin", "event": "plugin.Operation-failed", "code": "new-code",
            "details": {"buffer_fill_ratio": 0.625, "providerErrorCode": "BUFFER_FULL", "userInput": "private-body",
                "replyText": "private-body", "authorization": "private-key"},
            "evidence": {"diagnostic": "read failed token=private-key", "messages": ["private-body"],
                "unknownNote": "private-body", "memory": "private-body", "prediction_count": 8, "buffer_fill_ratio": 0.625,
                "recovery_diagnostic": "decode failed: {\"messages\":[{\"content\":\"private-body\"}]}"},
            "stack": [{"file": "/Users/private/project.py", "function": "Worker<T>::run"}]
        });
        assert!(service
            .submit_core_bridge(
                &json!({"kind":"error", "error":error}).to_string(),
                &context,
                None
            )
            .unwrap());
        let (endpoint, bytes) = server.next_request(&service);
        let body: Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(endpoint, "/v3/errors");
        assert_eq!(body["error"]["code"], "new-code");
        assert!(body["details"].get("bufferFillRatio").is_none());
        assert_eq!(body["details"]["reasonCode"], "BUFFER_FULL");
        assert_eq!(body["evidence"]["buffer_fill_ratio"], 0.625);
        assert_eq!(body["evidence"]["prediction_count"], 8);
        assert_eq!(body["stack"][0]["function"], "Worker<T>::run");
        assert!(body["evidence"]["diagnostic"]
            .as_str()
            .unwrap()
            .contains("read failed"));
        for private in ["private-body", "private-key", "/Users/private"] {
            assert!(!body.to_string().contains(private));
        }
        error["evidence"]
            .as_object_mut()
            .unwrap()
            .remove("recovery_diagnostic");
        error["code"] = json!("REQUEST_CANCELLED");
        assert!(!service
            .submit_core_bridge(
                &json!({"kind":"error", "error":error}).to_string(),
                &context,
                None
            )
            .unwrap());
        service.shutdown();
        assert!(wait_for_sender_exit(&service));
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn internal_webview_error_is_reported() {
        let server = TestServer::start(202, Duration::ZERO);
        let (root, service) = service_for(&server, "webview-error", 4, TEST_WAIT);
        service.observe_runtime_event(
            "webview",
            "error",
            "webview",
            "webview.error.unhandled",
            Some("operation-7"),
            Some(&json!({"code": "WEBVIEW_UNHANDLED_ERROR"})),
        );
        let request = server.next_request(&service);
        assert_eq!(request.0, "/v3/errors");
        let body: Value = serde_json::from_slice(&request.1).unwrap();
        assert_eq!(body["error"]["component"], "webview");
        assert_eq!(body["error"]["event"], "webview.error.unhandled");
        assert_eq!(body["error"]["code"], "WEBVIEW_UNHANDLED_ERROR");

        service.shutdown();
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn tts_errors_preserve_provider_code_and_evidence() {
        let server = TestServer::start(202, Duration::ZERO);
        let (root, service) = service_for(&server, "tts-error", 4, TEST_WAIT);
        service.observe_runtime_event(
            "core",
            "warning",
            "tts",
            "tts.synthesis.failed",
            Some("operation-tts-7"),
            Some(&json!({
                "code": "TTS_SYNTHESIS_FAILED",
                "provider_error_code": "TTS_JOB_RESULT_INVALID",
                "error_type": "RuntimeError",
                "diagnostic": "PRIVATE PROVIDER RESPONSE"
            })),
        );

        let terminal = server.next_request(&service);
        assert_eq!(terminal.0, "/v2/events");
        let request = server.next_request(&service);
        assert_eq!(request.0, "/v3/errors");
        let body: Value = serde_json::from_slice(&request.1).unwrap();
        assert_eq!(body["operationId"], "operation-tts-7");
        assert_eq!(body["error"]["component"], "tts");
        assert_eq!(body["error"]["event"], "tts.synthesis.failed");
        assert_eq!(body["error"]["code"], "TTS_JOB_RESULT_INVALID");
        assert_eq!(body["error"]["exceptionType"], "RuntimeError");
        assert_eq!(body["evidence"]["diagnostic"], "PRIVATE PROVIDER RESPONSE");

        service.shutdown();
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn repeated_runtime_warning_is_reported_only_once_per_run() {
        let server = TestServer::start(202, Duration::ZERO);
        let (root, service) = service_for(&server, "warning-dedupe", 4, TEST_WAIT);
        let attributes = json!({
            "reason_code": "MEMORY_RECALL_FAILED",
            "error_type": "MemoryUnavailable",
            "diagnostic": "PRIVATE MEMORY STATE"
        });

        for _ in 0..2 {
            service.observe_runtime_event(
                "core",
                "warning",
                "memory",
                "memory.recall.failed",
                Some("operation-memory-7"),
                Some(&attributes),
            );
        }

        let first = server.next_request(&service);
        assert_eq!(first.0, "/v2/events");
        let request = server.next_request(&service);
        assert_eq!(request.0, "/v3/errors");
        let body: Value = serde_json::from_slice(&request.1).unwrap();
        assert_eq!(body["error"]["component"], "memory");
        assert_eq!(body["error"]["event"], "memory.recall.failed");
        assert_eq!(body["error"]["code"], "MEMORY_RECALL_FAILED");
        assert_eq!(body["error"]["exceptionType"], "MemoryUnavailable");
        assert_eq!(body["evidence"]["diagnostic"], "PRIVATE MEMORY STATE");
        assert!(server
            .requests
            .recv_timeout(Duration::from_millis(100))
            .is_err());

        service.shutdown();
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn envelopes_keep_batches_bounded_and_body_free() {
        let event = RuntimeEventItem {
            operation_id: None,
            details: DiagnosticDetail::default(),
            diagnostics: DiagnosticContext {
                build_id: "test".into(),
                environment: "acceptance".into(),
                generation: None,
                occurred_ms: 0,
            },
            installation_id: Uuid::new_v4().to_string(),
            run_id: "r-test".to_string(),
            app_version: "1.0.3".to_string(),
            platform: "macos".to_string(),
            os_version: "25.0".to_string(),
            arch: "aarch64".to_string(),
            event: "feature.used".to_string(),
            feature: Some("chat".to_string()),
            duration_ms: None,
            from_version: None,
            to_version: None,
            error_code: None,
        };
        let body = encode_records("/v2/events", &[TelemetryRecord::Event(event)]).unwrap();
        let text = String::from_utf8(body).unwrap();
        assert!(text.contains("\"items\""));
        for forbidden in [
            "prompt",
            "message",
            "authorization",
            "cookie",
            "apiKey",
            "toolArgs",
            "agentTrace",
        ] {
            assert!(!text.contains(forbidden));
        }
        assert!(encode_records("/v2/events", &[]).is_none());
        let ten = (0..10)
            .map(|_| TelemetryRecord::Event(event_item_for_encoding()))
            .collect::<Vec<_>>();
        assert!(encode_records("/v2/events", &ten).is_some());
        let eleven = (0..11)
            .map(|_| TelemetryRecord::Event(event_item_for_encoding()))
            .collect::<Vec<_>>();
        assert!(encode_records("/v2/events", &eleven).is_none());
        let mut oversized = event_item_for_encoding();
        oversized.app_version = "x".repeat(EVENT_BODY_LIMIT);
        assert!(encode_records("/v2/events", &[TelemetryRecord::Event(oversized)]).is_none());
    }

    fn event_item_for_encoding() -> RuntimeEventItem {
        RuntimeEventItem {
            operation_id: None,
            details: DiagnosticDetail::default(),
            diagnostics: DiagnosticContext {
                build_id: "test".into(),
                environment: "acceptance".into(),
                generation: None,
                occurred_ms: 0,
            },
            installation_id: "550e8400-e29b-41d4-a716-446655440000".to_string(),
            run_id: "r-test".to_string(),
            app_version: "1.0.3".to_string(),
            platform: "macos".to_string(),
            os_version: "25.0".to_string(),
            arch: "aarch64".to_string(),
            event: "app.started".to_string(),
            feature: None,
            duration_ms: None,
            from_version: None,
            to_version: None,
            error_code: None,
        }
    }

    #[test]
    fn disable_cancels_inflight_drops_old_queue_and_accepts_no_new_records() {
        let server = TestServer::blocked();
        let (root, service) = service_for(&server, "disable", 8, BLOCKED_HTTP_TIMEOUT);
        assert!(service.enqueue(TelemetryRecord::Event(event_item(&service, "app.started"))));
        let first = server.next_request(&service);
        assert_eq!(first.0, "/v2/events");
        for _ in 0..5 {
            assert!(service.enqueue(TelemetryRecord::Event(event_item(&service, "app.started"))));
        }
        service.set_enabled(false).unwrap();
        assert!(!service.enqueue(TelemetryRecord::Event(event_item_for_encoding())));
        service.set_enabled(true).unwrap();
        assert!(service.enqueue(TelemetryRecord::Event(event_item(&service, "shell.ready"))));
        let second = server.next_request(&service);
        let body: Value = serde_json::from_slice(&second.1).unwrap();
        assert_eq!(body["items"].as_array().unwrap().len(), 1);
        assert_eq!(body["items"][0]["event"], "shell.ready");
        server.cancellations.recv_timeout(TEST_WAIT).unwrap();
        assert!(server
            .requests
            .recv_timeout(Duration::from_millis(400))
            .is_err());
        service.shutdown();
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn regenerate_cancels_old_epoch_and_next_request_uses_new_id() {
        let server = TestServer::blocked();
        let (root, service) = service_for(&server, "regenerate", 8, BLOCKED_HTTP_TIMEOUT);
        let old_id = service.snapshot().unwrap().installation_id.unwrap();
        assert!(service.enqueue(TelemetryRecord::Event(event_item(&service, "app.started"))));
        let first = server.next_request(&service);
        let first_body: Value = serde_json::from_slice(&first.1).unwrap();
        assert_eq!(first_body["items"][0]["installationId"], old_id);
        let stale_epoch = service.inner.epoch.load(Ordering::Acquire);
        let new_id = service
            .regenerate_installation_id()
            .unwrap()
            .installation_id
            .unwrap();
        assert_ne!(new_id, old_id);
        let mut stale = event_item_for_encoding();
        stale.installation_id = old_id;
        assert!(!service.enqueue_at_epoch(TelemetryRecord::Event(stale), stale_epoch));
        assert!(service.enqueue(TelemetryRecord::Event(event_item(&service, "shell.ready"))));
        let second = server.next_request(&service);
        let second_body: Value = serde_json::from_slice(&second.1).unwrap();
        assert_eq!(second_body["items"][0]["installationId"], new_id);
        assert_eq!(second_body["items"].as_array().unwrap().len(), 1);
        assert_eq!(second_body["items"][0]["event"], "shell.ready");
        server.cancellations.recv_timeout(TEST_WAIT).unwrap();
        service.shutdown();
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn delayed_response_within_budget_preserves_order_without_failure() {
        // Reproduce a loopback response taking longer than the former one-second
        // test HTTP deadline. Waiting longer on the channel alone cannot fix it.
        let server = TestServer::start(202, Duration::from_millis(1_200));
        let (root, service) = service_for(&server, "slow-loopback", 4, TEST_WAIT);
        service.submit_app_started();
        server.next_request(&service);
        service.submit_app_ready();
        let second = server.next_request(&service);
        let body: Value = serde_json::from_slice(&second.1).unwrap();
        assert_eq!(body["items"][0]["event"], "shell.ready");
        // The sender processes responses serially: receiving the second request
        // proves it finished handling the first response.
        assert_eq!(service.inner.diagnostics.lock().unwrap().failed, 0);
        service.shutdown();
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn queue_overflow_timeout_and_http_rejection_are_isolated() {
        let slow = TestServer::blocked();
        let (root, service) = service_for(&slow, "overflow", 2, BLOCKED_HTTP_TIMEOUT);
        assert!(service.enqueue(TelemetryRecord::Event(event_item(&service, "app.started"))));
        slow.next_request(&service);
        for _ in 0..20 {
            let _ = service.enqueue(TelemetryRecord::Event(event_item(&service, "app.started")));
        }
        assert!(wait_for_diagnostic(&service, |item| item.dropped) > 0);
        service.shutdown();
        let _ = fs::remove_dir_all(root);

        let offline = TestServer::start(202, Duration::ZERO);
        let (root, service) = service_for(&offline, "offline", 4, TEST_WAIT);
        drop(offline);
        assert!(service.enqueue(TelemetryRecord::Event(event_item(&service, "app.started"))));
        assert!(wait_for_diagnostic(&service, |item| item.failed) > 0);
        service.shutdown();
        let _ = fs::remove_dir_all(root);

        let rejected = TestServer::start(500, Duration::ZERO);
        let (root, service) = service_for(&rejected, "rejected", 4, TEST_WAIT);
        assert!(service.enqueue(TelemetryRecord::Event(event_item(&service, "app.started"))));
        assert!(wait_for_diagnostic(&service, |item| item.failed) > 0);
        service.shutdown();
        let _ = fs::remove_dir_all(root);

        let timeout = TestServer::blocked();
        let (root, service) = service_for(&timeout, "timeout", 4, Duration::from_millis(50));
        assert!(service.enqueue(TelemetryRecord::Event(event_item(&service, "app.started"))));
        assert!(wait_for_diagnostic(&service, |item| item.failed) > 0);
        service.shutdown();
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn core_generation_stack_breadcrumb_and_fingerprint_boundaries_are_stable() {
        let server = TestServer::start(202, Duration::ZERO);
        let (root, service) = service_for(&server, "bounds", 4, TEST_WAIT);
        service.activate_generation("generation-a");
        let context = CoreLogContext {
            generation_id: "generation-b".to_string(),
            generation_number: 2,
            core_pid: 42,
        };
        let payload = r#"{"kind":"error","error":{"schema":1,"component":"core","event":"core.error.unhandled","code":"CORE_UNHANDLED_ERROR","operationId":null,"exceptionType":"RuntimeError","stack":[]}}"#;
        assert!(!service.submit_core_bridge(payload, &context, None).unwrap());

        for index in 0..45 {
            service.push_breadcrumb(
                "core",
                "info",
                "runtime",
                "agent.turn.started",
                None,
                Some(&json!({"elapsed_ms": index})),
            );
        }
        assert_eq!(service.inner.breadcrumbs.lock().unwrap().len(), 40);
        service.push_breadcrumb(
            "core",
            "trace",
            "runtime",
            "agent.turn.completed",
            None,
            Some(&json!({"outcome": "completed", "elapsed_ms": 86_400_001_u64})),
        );
        let ring = service.inner.breadcrumbs.lock().unwrap();
        let latest = ring.back().unwrap();
        assert_eq!(latest.severity, "debug");
        assert_eq!(latest.outcome.as_deref(), Some("success"));
        assert_eq!(latest.duration_ms, None);
        assert_eq!(
            outcome_attribute(Some(&json!({"outcome": "started"}))),
            None
        );
        assert_eq!(outcome_attribute(Some(&json!({"outcome": "ready"}))), None);

        let old = VecDeque::from([BreadcrumbState {
            diagnostic: None,
            elapsed_ms: 1,
            source: "core".to_string(),
            severity: "info".to_string(),
            channel: "runtime".to_string(),
            event: "agent.turn.started".to_string(),
            code: None,
            outcome: None,
            duration_ms: None,
        }]);
        assert!(project_breadcrumbs(&old, 86_400_002).is_empty());
        drop(ring);
        service.shutdown();
        let _ = fs::remove_dir_all(root);
    }
    #[test]
    fn tts_provider_results_cross_custom_log_bridge() {
        use crate::runtime_log::{CoreLogContext, RuntimeLogService};
        let server = TestServer::start(202, Duration::ZERO);
        let (root, service) = service_for(&server, "tts-results", 16, TEST_WAIT);
        let log = RuntimeLogService::start(root.join("runtime.log"));
        log.attach_telemetry(service.clone());
        let context = CoreLogContext {
            generation_id: "tts-results".into(),
            generation_number: 1,
            core_pid: 42,
        };
        log.activate_telemetry_generation(&context.generation_id);
        for (plugin_id, outcome) in [
            ("sakura.tts.sakuratts", "success"),
            ("third.party.tts", "success"),
            ("third.party.tts", "failed"),
            ("third.party.tts", "cancelled"),
        ] {
            let wire = json!({
                "severity": if outcome == "failed" { "error" } else { "info" },
                "verbosity": "info", "channel": "tts", "event": "runtime.message",
                "custom": true, "plugin_id": plugin_id,
                "message": "TTS operation finished", "attributes": {
                    "event": "tts.operation.finished", "stage": "synthesis", "outcome": outcome,
                    "provider_id": plugin_id, "bundle_version": "1.0.0",
                    "backend": "cuda", "gpu_name": "NVIDIA GeForce RTX 4060", "gpu_memory_mib": 8192,
                    "elapsed_ms": 125, "diagnostic": "fixture result",
                    "queue_ms": 10.5, "request_ms": 110.25, "engine_total_ms": 100.125,
                    "inference_ms": 90.75, "reference_ms": 10.25, "frontend_ms": 1.5,
                    "gpt_ms": 60.25, "sovits_ms": 18.75, "audio_seconds": 0.125,
                    "text_chars": 10, "language": "ja", "reference_cache": "memory",
                    "synthesis_status": "completed", "text": "private utterance"
                }
            });
            assert!(log.submit_core_bridge(&wire.to_string(), &context).unwrap());
            let (endpoint, bytes) = server.next_request(&service);
            assert_eq!(endpoint, "/v2/events");
            let body: Value = serde_json::from_slice(&bytes).unwrap();
            assert_eq!(body["items"][0]["event"], "tts.operation.finished");
            assert_eq!(body["items"][0]["details"]["outcome"], outcome);
            let details = &body["items"][0]["details"];
            assert_eq!(details["requestMs"], 110.25);
            assert_eq!(details["engineTotalMs"], 100.125);
            assert_eq!(details["inferenceMs"], 90.75);
            assert_eq!(details["audioSeconds"], 0.125);
            assert_eq!(details["queueMs"], 10.5);
            assert_eq!(details["referenceMs"], 10.25);
            assert_eq!(details["frontendMs"], 1.5);
            assert_eq!(details["gptMs"], 60.25);
            assert_eq!(details["sovitsMs"], 18.75);
            assert_eq!(details["textChars"], 10);
            assert_eq!(details["language"], "ja");
            assert_eq!(details["referenceCache"], "memory");
            assert_eq!(details["synthesisStatus"], "completed");
            assert!(!body.to_string().contains("private utterance"));
            assert_eq!(
                body["items"][0]["details"]["gpuName"],
                "NVIDIA GeForce RTX 4060"
            );
            if outcome == "failed" {
                let (endpoint, bytes) = server.next_request(&service);
                assert_eq!(endpoint, "/v3/errors");
                let body: Value = serde_json::from_slice(&bytes).unwrap();
                assert_eq!(body["details"]["backend"], "cuda");
                assert_eq!(body["evidence"]["bundle_version"], "1.0.0");
            }
        }
        log.drain_and_shutdown_for_test();
        drop(log);
        service.shutdown();
        assert!(wait_for_sender_exit(&service));
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn tts_performance_ignores_invalid_numbers_without_losing_context() {
        let detail = details_from_attributes(
            "info",
            Some(&json!({
                "outcome": "success", "stage": "synthesis", "backend": "cuda",
                "request_ms": -1, "audio_seconds": "10", "gpt_ms": true, "reference_ms": 0.25
            })),
        );
        assert_eq!(detail["stage"], "synthesis");
        assert_eq!(detail["backend"], "cuda");
        assert_eq!(detail["referenceMs"], 0.25);
        for key in ["requestMs", "audioSeconds", "gptMs"] {
            assert!(!detail.contains_key(key));
        }
    }

    #[test]
    fn detail_schema_validates_aliases_types_and_location_as_one_record() {
        let attributes = json!({
            "source_file": "app/worker.py", "windowLabel": "settings", "deadline_ms": 4,
            "durationMs": 55, "elapsed_ms": 16, "return_code": u32::MAX,
            "provider_error_code": "TTS_FAILED", "sourceLine": 12, "line": 0, "column": 10_000_001,
            "diagnostic_detail": {"source_line": 37, "child_exited": false},
            "stage": "not a token", "recovery_code": "BadCode", "probe_outcome": "unknown",
            "outcome": "none", "repair_outcome": "success", "referenceCache": "unknown",
            "synthesisStatus": "ready", "severity": "debug", "impact": "high",
            "recoveryOutcome": "error", "failed": 1.5, "textChars": true, "gpu_memory_mib": -1,
            "profile": "界".repeat(129), "staged_exists": 1, "occurrence_count": 1_u64 << 53,
            "audio_seconds": 0.25, "bytes": 256, "segment_index": 0, "cache_hit": true,
        });
        let details = details_from_attributes("info", Some(&attributes));
        assert_eq!(
            json!(details),
            json!({
                "file":"app/worker.py", "line":37, "surface":"settings", "timeoutMs":4,
                "elapsedMs":16, "exitCode":u32::MAX, "reasonCode":"TTS_FAILED",
                "childExited":false, "audioSeconds":0.25
            })
        );
        let original = evidence::project(attributes.as_object().unwrap(), false);
        for key in ["segment_index", "bytes", "cache_hit"] {
            assert_eq!(original[key], attributes[key]);
        }
        for file in ["/tmp/log", "C:/local/file", "../other", "a//b"] {
            assert!(details_from_attributes(
                "info",
                Some(&json!({
                    "source_file":file, "source_line":1, "column":2, "returnCode":-2147483649_i64
                }))
            )
            .is_empty());
        }
    }

    #[test]
    fn complete_plugin_failure_fields_reach_log_file_and_telemetry() {
        use crate::runtime_log::{CoreLogContext, RuntimeLogService};
        let server = TestServer::start(202, Duration::ZERO);
        let (root, service) = service_for(&server, "complete-plugin-failure", 16, TEST_WAIT);
        let log = RuntimeLogService::start(root.join("runtime.log"));
        log.attach_telemetry(service.clone());
        let context = CoreLogContext {
            generation_id: "generation-plugin-failure".into(),
            generation_number: 1,
            core_pid: 42,
        };
        log.activate_telemetry_generation(&context.generation_id);
        for (code, extra, elapsed) in [
            (
                "TTS_RUNTIME_TIMEOUT",
                json!({"probe_outcome": "timeout"}),
                90001,
            ),
            (
                "TTS_RUNTIME_EXITED",
                json!({"child_exited": true, "exit_code": 7}),
                1234,
            ),
        ] {
            // Complete GPT-SoVITS service-failure record at the Core bridge,
            // including the adapter's generic plugin attribution.
            let mut attributes = json!({
                "component": "tts", "event": "tts.service.failed",
                "provider": "sakura.tts.gpt-sovits",
                "stage": "runtime_start", "status": "failed",
                "source_file": "plugins/optional/sakura_gpt_sovits/_support.py",
                "source_line": 400, "code": code, "reason_code": code,
                "timeout_ms": 90000, "error_type": "RuntimeError",
                "elapsed_ms": elapsed,
                "diagnostic": "service startup failed token=fixture-private",
                "exception_stack": "_support.py:400 in ensure_ready"
            });
            attributes
                .as_object_mut()
                .unwrap()
                .extend(extra.as_object().unwrap().clone());
            let wire = json!({
                "severity": "warning", "verbosity": "warn", "channel": "tts",
                "event": "runtime.message", "custom": true,
                "plugin_id": "sakura.tts.gpt-sovits", "plugin_name": "GPT-SoVITS",
                "message": "TTS service startup failed", "attributes": attributes
            });
            assert!(log.submit_core_bridge(&wire.to_string(), &context).unwrap());
            let (endpoint, bytes) = server.next_request(&service);
            assert_eq!(endpoint, "/v3/errors");
            let report: Value = serde_json::from_slice(&bytes).unwrap();
            assert_eq!(report["details"]["reasonCode"], code);
            assert_eq!(report["details"]["timeoutMs"], 90000);
            assert_eq!(report["details"]["elapsedMs"], elapsed);
            for (key, value) in extra.as_object().unwrap() {
                let remote_key = match key.as_str() {
                    "probe_outcome" => "probeOutcome",
                    "child_exited" => "childExited",
                    "exit_code" => "exitCode",
                    _ => unreachable!(),
                };
                assert_eq!(&report["details"][remote_key], value);
            }
            assert_eq!(
                report["evidence"]["diagnostic"],
                "service startup failed token=[REDACTED]"
            );
        }
        log.drain_and_shutdown_for_test();
        drop(log);
        let contents = fs::read_to_string(root.join("sakura-plugins.log")).unwrap();
        service.shutdown();
        assert!(wait_for_sender_exit(&service));
        let _ = fs::remove_dir_all(root);
        for field in [
            "timeout_ms=90000",
            "probe_outcome=timeout",
            "child_exited=true",
            "exit_code=7",
            "elapsed_ms=90001",
            "elapsed_ms=1234",
        ] {
            assert!(
                contents.contains(field),
                "missing failure detail: {field}\n{contents}"
            );
        }
        assert!(!contents.contains("fixture-private"));
    }

    #[test]
    fn original_errors_cross_log_projection_and_keep_distinct_causes() {
        use crate::runtime_log::{RuntimeLogConfig, RuntimeLogEvent, RuntimeLogService, Severity};
        let server = TestServer::start(202, Duration::ZERO);
        let (root, service) = service_for(&server, "original-errors", 128, TEST_WAIT);
        let mut config = RuntimeLogConfig::production(root.join("runtime.log"));
        config.level = Severity::Error; // warning telemetry must not depend on the local severity threshold
        let log = RuntimeLogService::start_with_config(config);
        log.attach_telemetry(service.clone());
        for message in [
            "no such table: memories",
            "UNIQUE constraint failed: memories.id",
        ] {
            log.submit(
                RuntimeLogEvent::rust(
                    Severity::Warning,
                    "plugin",
                    "plugin.storage.failed",
                    "Plugin storage failed",
                )
                .attributes(json!({
                    "code": "PLUGIN_STORAGE_FAILED", "diagnostic": message,
                    "exception_chain": format!("RuntimeError: storage failed\nCaused by: {message}"),
                    "exception_stack": "at storage::write_rows:42",
                    "source_file": "desktop/src-tauri/src/storage.rs", "source_line": 42,
                    "path": "C:\\Users\\测试 用户\\Sakura\\data\\memory.db",
                    "endpoint": "https://example.test/v1?token=test-secret&model=demo",
                    "repair_reason": "duplicate_rows", "repair_outcome": "invalid",
                })),
            );
            let (endpoint, bytes) = server.next_request(&service);
            assert_eq!(endpoint, "/v3/errors");
            let report: Value = serde_json::from_slice(&bytes).unwrap();
            assert_eq!(report["schema"], 3);
            assert_eq!(report["evidence"]["diagnostic"], message);
            assert_eq!(report["evidence"]["path"], "[LOCAL_PATH]");
            assert_eq!(
                report["evidence"]["endpoint"],
                "https://example.test/v1?token=[REDACTED]&model=demo"
            );
            assert_eq!(report["details"]["line"], 42);
            assert_eq!(report["details"]["repairReason"], "duplicate_rows");
        }
        assert!(log.shutdown(TEST_WAIT));
        drop(log);
        service.shutdown();
        assert!(wait_for_sender_exit(&service));
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn failed_errors_survive_restart_and_disable_clears_pending_reports() {
        let failing = TestServer::start(503, Duration::ZERO);
        let (root, service) = service_for(&failing, "durable-errors", 128, TEST_WAIT);
        service.observe_runtime_event(
            "rust",
            "error",
            "runtime",
            "future.error",
            None,
            Some(&json!({"diagnostic": "cannot load dependency", "code": "UNKNOWN_FAILURE"})),
        );
        let (_, sent) = failing.next_request(&service);
        let sent: Value = serde_json::from_slice(&sent).unwrap();
        assert!(wait_for_diagnostic(&service, |d| d.failed) > 0);
        service.shutdown();
        assert!(wait_for_sender_exit(&service));
        let successful = TestServer::start(202, Duration::ZERO);
        let resumed = TelemetryService::initialize_with_options(
            UiConfigRepository::new(root.join("ui.json")),
            "new-run".into(),
            successful.endpoint.clone(),
            128,
            TEST_WAIT,
        );
        let (_, replayed) = successful.next_request(&resumed);
        let replayed: Value = serde_json::from_slice(&replayed).unwrap();
        assert_eq!(replayed, sent); // including report ID and original run/generation
        resumed.set_enabled(false).unwrap();
        assert!(resumed
            .inner
            .outbox
            .lock()
            .unwrap()
            .pending(resumed.installation_id().as_deref())
            .is_empty());
        resumed.shutdown();
        assert!(wait_for_sender_exit(&resumed));
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn cancellations_keep_terminals_without_entering_error_reports() {
        let server = TestServer::start(202, Duration::ZERO);
        let (root, service) = service_for(&server, "cancelled-diagnostics", 128, TEST_WAIT);
        for attributes in [
            json!({"reason_code":"TTS_DISABLED"}),
            json!({"code":"MEMORY_NOT_READY"}),
            json!({"reason_code":"SERVICE_BINDING_EXPIRED"}),
            json!({"reason_code":"REQUEST_CANCELLED"}),
            json!({"code":"TTS_SYNTHESIS_CANCELLED"}),
            json!({"error_type":"OperationCancelled"}),
            json!({"cause_type":"OperationCancelled", "code":"PLUGIN_CALL_FAILED"}),
            json!({"cause_code":"TTS_SYNTHESIS_CANCELLED", "code":"PLUGIN_CALL_FAILED"}),
        ] {
            let mut fields = attributes.as_object().unwrap().clone();
            fields.insert("diagnostic".into(), json!("job cancelled"));
            fields.insert("exception_stack".into(), json!("at cancel:12"));
            service.observe_runtime_event(
                "core",
                "warning",
                "tts",
                "runtime.message",
                None,
                Some(&Value::Object(fields)),
            );
        }
        assert!(service.inner.reports.lock().unwrap().is_empty());
        service.observe_runtime_event(
            "core",
            "warning",
            "tts",
            "tts.synthesis.failed",
            Some("tts-cancelled"),
            Some(&json!({"elapsed_ms":25, "reason_code":"TTS_SYNTHESIS_CANCELLED"})),
        );
        let (endpoint, body) = server.next_request(&service);
        assert_eq!(endpoint, "/v2/events");
        let batch: Value = serde_json::from_slice(&body).unwrap();
        let terminal = batch["items"]
            .as_array()
            .unwrap()
            .iter()
            .find(|item| item["event"] == "tts.finished")
            .unwrap();
        assert_eq!(terminal["details"]["outcome"], "cancelled");
        assert_eq!(terminal["durationMs"], 25);
        assert!(terminal["details"]["severity"].is_null());
        // Unknown errors and real cleanup failures remain actionable, even if
        // the surrounding operation was cancelled or its generation retired.
        for (event, fields) in [
            (
                "runtime.message",
                json!({"code":"GENERATION_INVALIDATED", "stage":"cleanup", "diagnostic":"unregister failed"}),
            ),
            (
                "tts.process.cleanup.failed",
                json!({"code":"TTS_STALE_PROCESS_KILL_FAILED", "outcome":"cancelled", "diagnostic":"permission denied"}),
            ),
            ("future.failed", json!({"diagnostic":"new failure"})),
            (
                "runtime.message",
                json!({"code":"REQUEST_CANCELLED", "recovery_diagnostic":"process cleanup failed", "diagnostic":"job cancelled"}),
            ),
            (
                "runtime.message",
                json!({"error_type":"PermissionError", "cause_type":"OperationCancelled", "reason_code":"PROCESS_CLEANUP_FAILED", "diagnostic":"cleanup permission denied"}),
            ),
            (
                "runtime.message",
                json!({"error_type":"RuntimeError", "cause_type":"OperationCancelled", "diagnostic":"cleanup unexpectedly failed"}),
            ),
        ] {
            service.observe_runtime_event("core", "warning", "tts", event, None, Some(&fields));
            let (endpoint, _) = server.next_request(&service);
            assert_eq!(endpoint, "/v3/errors");
        }
        assert_eq!(service.inner.reports.lock().unwrap().len(), 6);
        service.shutdown();
        assert!(wait_for_sender_exit(&service));
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn plugin_boundary_evidence_survives_core_log_projection() {
        use crate::runtime_log::{RuntimeLogConfig, RuntimeLogService};
        let server = TestServer::start(202, Duration::ZERO);
        let (root, service) = service_for(&server, "boundary-evidence", 128, TEST_WAIT);
        service.activate_generation("boundary-generation");
        let log = RuntimeLogService::start_with_config(RuntimeLogConfig::production(
            root.join("runtime.log"),
        ));
        log.attach_telemetry(service.clone());
        let context = CoreLogContext {
            generation_id: "boundary-generation".into(),
            generation_number: 1,
            core_pid: 42,
        };
        let wire = json!({
            "severity":"warning", "verbosity":"warn", "channel":"memory", "event":"memory.boundary.failed", "message":"Boundary failed",
            "attributes": {"code":"PLUGIN_CALL_FAILED", "cause_code":"MEMORY_ROUND_TRIP_MISMATCH", "validation_field":"category", "cause_type":"MemoryBoundaryError", "diagnostic":"round trip mismatch", "content":"private fixture"}
        });
        assert!(log.submit_core_bridge(&wire.to_string(), &context).unwrap());
        let (endpoint, bytes) = server.next_request(&service);
        assert_eq!(endpoint, "/v3/errors");
        let report: Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(
            report["evidence"]["cause_code"],
            "MEMORY_ROUND_TRIP_MISMATCH"
        );
        assert_eq!(report["evidence"]["validation_field"], "category");
        assert!(!report.to_string().contains("private fixture"));
        log.drain_and_shutdown_for_test();
        drop(log);
        service.shutdown();
        assert!(wait_for_sender_exit(&service));
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn plugin_startup_failure_keeps_phase_request_and_waiting_service() {
        use crate::runtime_log::{RuntimeLogConfig, RuntimeLogService};
        let server = TestServer::start(202, Duration::ZERO);
        let (root, service) = service_for(&server, "startup-evidence", 128, TEST_WAIT);
        service.activate_generation("startup-generation");
        let log = RuntimeLogService::start_with_config(RuntimeLogConfig::production(
            root.join("runtime.log"),
        ));
        log.attach_telemetry(service.clone());
        let context = CoreLogContext {
            generation_id: "startup-generation".into(),
            generation_number: 1,
            core_pid: 42,
        };
        let phase = json!({
            "severity":"info", "verbosity":"info", "channel":"plugin", "event":"plugin.start.phase.completed",
            "message":"Plugin startup phase completed", "plugin_id":"sakura.model.openai_compatible",
            "attributes":{"stage":"import", "elapsed_ms":200, "duration_ms":150}
        });
        assert!(log
            .submit_core_bridge(&phase.to_string(), &context)
            .unwrap());
        let failure = json!({
            "severity":"warning", "verbosity":"warn", "channel":"plugin", "event":"plugin.start.failed",
            "message":"Plugin startup failed", "plugin_id":"sakura.model.openai_compatible",
            "request_id":"initialize-1", "operation_id":"startup-1",
            "attributes":{"code":"PLUGIN_CALL_TIMEOUT", "stage":"initialize", "detail_stage":"setup",
                "elapsed_ms":8001, "duration_ms":7801, "timeout_ms":8000, "child_pid":123, "process_alive":true,
                "command":"emit", "service_key":"sakura.host.logging", "startup_snapshot":"available",
                "exception_stack":"plugin.py:12 in setup", "diagnostic":"timed out token=fixture-secret"}
        });
        assert!(log
            .submit_core_bridge(&failure.to_string(), &context)
            .unwrap());
        let (endpoint, body) = server.next_request(&service);
        assert_eq!(endpoint, "/v3/errors");
        let report: Value = serde_json::from_slice(&body).unwrap();
        for key in [
            "detail_stage",
            "elapsed_ms",
            "duration_ms",
            "timeout_ms",
            "child_pid",
            "process_alive",
            "command",
            "service_key",
            "startup_snapshot",
        ] {
            assert_eq!(
                report["evidence"][key], failure["attributes"][key],
                "missing {key}"
            );
        }
        assert_eq!(report["evidence"]["request_id"], "initialize-1");
        assert_eq!(report["operationId"], "startup-1");
        let breadcrumbs = report["breadcrumbs"].as_array().unwrap();
        let completed = breadcrumbs
            .iter()
            .find(|b| b["event"] == "plugin.start.phase.completed")
            .unwrap();
        assert_eq!(completed["elapsedMs"], 150);
        assert!(completed["diagnostic"]
            .as_str()
            .unwrap()
            .contains("stage=import"));
        assert!(completed["diagnostic"]
            .as_str()
            .unwrap()
            .contains("plugin_id=sakura.model.openai_compatible"));
        let last = breadcrumbs.last().unwrap()["diagnostic"].as_str().unwrap();
        assert!(
            last.contains("operation_id=startup-1") && last.contains("request_id=initialize-1")
        );
        assert!(!String::from_utf8(body).unwrap().contains("fixture-secret"));
        // The WebView receives the public rejection later: retain the route,
        // but do not create another failure sample from its info breadcrumb.
        let before = service.inner.reports.lock().unwrap().len();
        service.observe_runtime_event("webview", "info", "ipc", "webview.command.failed", None,
            Some(&json!({"code":"PLUGIN_CALL_TIMEOUT", "command":"settings_plugins_get", "diagnostic":"timed out"})));
        assert_eq!(service.inner.reports.lock().unwrap().len(), before);
        let snapshot = log.viewer_snapshot(None).unwrap();
        let failure_view = snapshot
            .records
            .iter()
            .find(|record| record.event_code == "plugin.start.failed")
            .unwrap();
        assert!(failure_view
            .details
            .iter()
            .any(|detail| detail.label == "阶段" && detail.value == "initialize"));
        assert!(failure_view
            .details
            .iter()
            .any(|detail| detail.label == "子阶段" && detail.value == "setup"));
        assert!(failure_view
            .details
            .iter()
            .any(|detail| detail.label == "等待服务" && detail.value == "sakura.host.logging"));
        log.drain_and_shutdown_for_test();
        let text = fs::read_to_string(root.join("sakura-plugins.log")).unwrap();
        assert!(
            text.contains("startup_snapshot=available")
                && text.contains("service_key=sakura.host.logging")
        );
        drop(log);
        service.shutdown();
        assert!(wait_for_sender_exit(&service));
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn successful_and_cancelled_chat_have_real_duration_and_no_error_severity() {
        let server = TestServer::start(202, Duration::ZERO);
        let (root, service) = service_for(&server, "chat-outcomes", 128, TEST_WAIT);
        for outcome in ["success", "cancelled"] {
            service.observe_runtime_event(
                "core",
                "info",
                "chat",
                "chat.finished",
                Some("chat-1"),
                Some(&json!({"elapsed_ms": 120, "outcome": outcome})),
            );
            let (endpoint, bytes) = server.next_request(&service);
            assert_eq!(endpoint, "/v2/events");
            let batch: Value = serde_json::from_slice(&bytes).unwrap();
            assert_eq!(batch["items"][0]["details"]["outcome"], outcome);
            assert_eq!(batch["items"][0]["durationMs"], 120);
            assert!(batch["items"][0]["details"]["severity"].is_null());
        }
        service.shutdown();
        assert!(wait_for_sender_exit(&service));
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn acceptance_wire_capture_preserves_core_location_and_terminal() {
        let server = TestServer::start(202, Duration::ZERO);
        let (root, service) = service_for(&server, "acceptance-wire", 128, TEST_WAIT);
        service.activate_generation("acceptance-generation");
        let context = CoreLogContext {
            generation_id: "acceptance-generation".into(),
            generation_number: 1,
            core_pid: 42,
        };
        let logs = crate::runtime_log::RuntimeLogService::start(root.join("runtime.log"));
        logs.attach_telemetry(service.clone());
        let payloads=std::env::var("SAKURA_ACCEPTANCE_CORE_WIRE").ok().map(|p|fs::read_to_string(p).unwrap())
            .unwrap_or_else(|| r#"{"kind":"error","error":{"schema":2,"component":"core","event":"core.error.unhandled","code":"CORE_HOST_TRANSPORT_ERROR","operationId":"op-acceptance","exceptionType":"WriterError","stack":[{"file":"app/core_host/server.py","function":"send","line":737}],"details":{"severity":"error","impact":"unavailable","stage":"process_boundary","reasonCode":"TRANSPORT_WRITE_FAILED"}}}"#.into());
        let mut captured = Vec::new();
        let mut operation = "op-acceptance".to_string();
        for payload in payloads.lines().filter(|p| !p.trim().is_empty()) {
            let parsed: Value = serde_json::from_str(payload).unwrap();
            if let Some(id) = parsed
                .pointer("/modelCall/operationId")
                .and_then(Value::as_str)
            {
                operation = id.into();
            }
            if parsed["kind"] == "runtimeLog" {
                assert!(logs
                    .submit_core_bridge(&parsed["record"].to_string(), &context)
                    .unwrap());
            } else {
                assert!(service.submit_core_bridge(payload, &context, None).unwrap());
            }
            let (endpoint, body) = server.next_request(&service);
            captured.push(
                json!({"endpoint":endpoint,"body":serde_json::from_slice::<Value>(&body).unwrap()}),
            );
        }
        service.observe_runtime_event(
            "core",
            "info",
            "chat",
            "chat.finished",
            Some(&operation),
            Some(&json!({"outcome":"failed","stage":"final_reply"})),
        );
        let (endpoint, body) = server.next_request(&service);
        captured.push(
            json!({"endpoint":endpoint,"body":serde_json::from_slice::<Value>(&body).unwrap()}),
        );
        service.observe_runtime_event(
            "core",
            "info",
            "tts",
            "tts.synthesis.ready",
            Some(&operation),
            Some(&json!({"segment_index":1, "segment_count":3, "bytes":4096, "elapsed_ms":25})),
        );
        let (endpoint, body) = server.next_request(&service);
        assert_eq!(endpoint, "/v2/events");
        let batch: Value = serde_json::from_slice(&body).unwrap();
        let event = &batch["items"][0];
        assert_eq!(event["event"], "tts.finished");
        assert_eq!(event["durationMs"], 25);
        assert_eq!(
            event["details"],
            json!({"elapsedMs":25, "outcome":"success"})
        );
        captured.push(json!({"endpoint":endpoint, "body":batch}));
        if let Ok(path) = std::env::var("SAKURA_ACCEPTANCE_WIRE_OUTPUT") {
            fs::write(path, serde_json::to_vec_pretty(&captured).unwrap()).unwrap();
        }
        logs.drain_and_shutdown_for_test();
        drop(logs);
        service.shutdown();
        assert!(wait_for_sender_exit(&service));
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn same_code_keeps_distinct_plugin_and_failure_context() {
        let server = TestServer::start(202, Duration::ZERO);
        let (root, service) = service_for(&server, "failure-context", 128, TEST_WAIT);
        let base = json!({
            "code":"PLUGIN_CALL_FAILED", "diagnostic":"invalid configuration",
            "exception_stack":"settings.py:42 in save", "plugin_id":"sakura.first",
            "section_id":"profiles", "validation_field":"/profiles/0/model",
            "detail_stage":"save", "service_key":"sakura.host.settings"
        });
        for changed in [
            json!({}),
            json!({"plugin_id":"sakura.second"}),
            json!({"validation_field":"/profiles/1/model"}),
            json!({"detail_stage":"load"}),
            json!({"slot_id":"chat"}),
            json!({"slot_id":"summary"}),
            json!({"provider_id":"sakura.tts.first"}),
            json!({"provider_id":"sakura.tts.second"}),
        ] {
            let mut attributes = base.clone();
            attributes
                .as_object_mut()
                .unwrap()
                .extend(changed.as_object().unwrap().clone());
            service.observe_runtime_event(
                "core",
                "warning",
                "ipc",
                "ipc.request.failed",
                None,
                Some(&attributes),
            );
        }
        assert_eq!(service.inner.reports.lock().unwrap().len(), 8);
        let mut repeated = base;
        repeated["request_id"] = json!("another-request");
        repeated["elapsed_ms"] = json!(932);
        service.observe_runtime_event(
            "core",
            "warning",
            "ipc",
            "ipc.request.failed",
            Some("another-operation"),
            Some(&repeated),
        );
        let reports = service.inner.reports.lock().unwrap();
        assert_eq!(reports.len(), 8);
        assert_eq!(reports.values().map(|report| report.count).sum::<u64>(), 9);
        drop(reports);
        service.shutdown();
        assert!(wait_for_sender_exit(&service));
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn repeat_summary_is_cumulative_and_not_regrouped_by_line() {
        let server = TestServer::start(202, Duration::ZERO);
        let (root, service) = service_for(&server, "repeat-v2", 128, TEST_WAIT);
        service.activate_generation("generation-repeat");
        for line in [10, 11, 12] {
            service.observe_runtime_event("core","warning","tts","tts.service.failed",Some("op-repeat"),Some(&json!({"reason_code":"TTS_RUNTIME_TIMEOUT","source_file":"app/voice/tts.py","source_line":line,"failed":999,"count":999})));
        }
        let (_, first) = server.next_request(&service);
        let first: Value = serde_json::from_slice(&first).unwrap();
        service.flush_summaries(true);
        let (_, summary) = server.next_request(&service);
        let summary: Value = serde_json::from_slice(&summary).unwrap();
        assert_eq!(summary["items"][0]["details"]["occurrenceCount"], 3);
        assert!(summary["items"][0]["details"]["failed"].is_null());
        assert_eq!(
            summary["items"][0]["details"]["fingerprint"],
            first["error"]["fingerprint"]
        );
        assert_eq!(
            summary["items"][0]["diagnostics"]["generation"],
            "generation-repeat"
        );
        service.shutdown();
        assert!(wait_for_sender_exit(&service));
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn repeat_summary_retries_after_queue_rejection_without_a_new_failure() {
        let server = TestServer::start(202, Duration::ZERO);
        let (root, service) = service_for(&server, "repeat-rejected-v2", 1, TEST_WAIT);
        for _ in 0..2 {
            service.observe_runtime_event(
                "core",
                "warning",
                "tts",
                "tts.service.failed",
                None,
                Some(&json!({"reason_code": "TTS_RUNTIME_TIMEOUT"})),
            );
        }
        let (endpoint, first) = server.next_request(&service);
        assert_eq!(endpoint, "/v3/errors");
        let first: Value = serde_json::from_slice(&first).unwrap();

        // Reserving the only slot makes rejection deterministic without racing
        // the sender or adding sleeps. Releasing it restores the same queue.
        let reserved = service.inner.sender.clone().try_reserve_owned().unwrap();
        service.flush_summaries(true);
        drop(reserved);
        service.flush_summaries(true);
        let (endpoint, summary) = server.next_request(&service);
        assert_eq!(endpoint, "/v2/events");
        let summary: Value = serde_json::from_slice(&summary).unwrap();
        let repeated = summary["items"]
            .as_array()
            .unwrap()
            .iter()
            .find(|item| item["event"] == "error.repeated")
            .expect("the rejected summary remains pending without another failure");
        assert_eq!(repeated["details"]["occurrenceCount"], 2);
        assert_eq!(
            repeated["details"]["fingerprint"],
            first["error"]["fingerprint"]
        );
        service.shutdown();
        assert!(wait_for_sender_exit(&service));
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn event_batches_split_by_serialized_bytes_and_reserve_failure_capacity() {
        let server = TestServer::start(202, Duration::from_millis(150));
        let (root, service) = service_for(&server, "byte-split", 128, TEST_WAIT);
        service.submit_app_started();
        server.next_request(&service);
        for _ in 0..10 {
            let mut item = event_item(&service, "chat.finished");
            item.details = details_from_attributes(
                "error",
                Some(&json!({
                    "stage": "s".repeat(128), "cause_type": "C".repeat(128), "surface": "p".repeat(128),
                    "repair_reason": "r".repeat(128), "file": format!("app/{}.py", "x".repeat(200))
                })),
            );
            assert!(service.enqueue(TelemetryRecord::Event(item)));
        }
        let mut received = 0;
        let mut batches = 0;
        while received < 10 {
            let (_, body) = server.next_request(&service);
            assert!(body.len() <= EVENT_BODY_LIMIT);
            let body: Value = serde_json::from_slice(&body).unwrap();
            let count = body["items"].as_array().unwrap().len();
            assert!(count <= 10);
            received += count;
            batches += 1;
        }
        assert!(batches > 1);
        service.shutdown();
        let _ = fs::remove_dir_all(root);
        let blocked = TestServer::blocked();
        let (root, service) = service_for(&blocked, "reserved-capacity", 128, BLOCKED_HTTP_TIMEOUT);
        service.submit_app_started();
        blocked.next_request(&service);
        for _ in 0..96 {
            assert!(service.enqueue(TelemetryRecord::Event(event_item(&service, "app.started"))));
        }
        assert!(!service.enqueue(TelemetryRecord::Event(event_item(&service, "app.started"))));
        for _ in 0..32 {
            assert!(service.enqueue(TelemetryRecord::Event(event_item(
                &service,
                "chat.finished"
            ))));
        }
        service.set_enabled(false).unwrap();
        service.shutdown();
        assert!(wait_for_sender_exit(&service));
        let _ = fs::remove_dir_all(root);
    }
}
