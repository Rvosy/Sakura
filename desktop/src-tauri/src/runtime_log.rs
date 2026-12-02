use std::{
    collections::{BTreeMap, VecDeque},
    fs::{self, File, OpenOptions},
    io::{BufWriter, Write},
    path::{Path, PathBuf},
    sync::{mpsc, Arc, Condvar, Mutex},
    thread::{self, JoinHandle},
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

use serde::Serialize;
use serde_json::{json, Map, Value};

use crate::telemetry::TelemetryService;

mod writer;
use writer::run_writer;
mod diagnostic;
pub(crate) use diagnostic::{
    diagnostic_code, diagnostic_error, environment_secrets, error_details, panic_diagnostic,
    redact_diagnostic_credentials, sanitize_diagnostic,
};

pub const CORE_BRIDGE_PREFIX: &str = "SAKURA_RUNTIME_LOG_V1\t";
pub const PRODUCTION_QUEUE_CAPACITY: usize = 1024;
pub const PRODUCTION_MAX_RECORD_BYTES: usize = 32 * 1024;
pub const PRODUCTION_MAX_FILE_BYTES: u64 = 10 * 1024 * 1024;
pub const PRODUCTION_BACKUP_COUNT: usize = 5;
pub const PRODUCTION_FLUSH_INTERVAL: Duration = Duration::from_millis(250);
pub const PRODUCTION_SHUTDOWN_TIMEOUT: Duration = Duration::from_millis(500);
pub const RUNTIME_LOG_VIEWER_CAPACITY: usize = 1000;

const LOG_LEVEL_ENV: &str = "SAKURA_RUNTIME_V2_LOG_LEVEL";

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum Severity {
    Trace,
    Debug,
    Info,
    Warning,
    Error,
}

impl Severity {
    fn as_str(self) -> &'static str {
        match self {
            Self::Trace => "trace",
            Self::Debug => "debug",
            Self::Info => "info",
            Self::Warning => "warning",
            Self::Error => "error",
        }
    }

    fn from_wire(value: &str) -> Option<Self> {
        match value {
            "trace" => Some(Self::Trace),
            "debug" => Some(Self::Debug),
            "info" => Some(Self::Info),
            "warn" | "warning" => Some(Self::Warning),
            "error" => Some(Self::Error),
            _ => None,
        }
    }

    fn is_priority(self) -> bool {
        matches!(self, Self::Warning | Self::Error)
    }

    fn from_environment() -> Self {
        std::env::var(LOG_LEVEL_ENV)
            .ok()
            .as_deref()
            .and_then(Self::from_wire)
            .unwrap_or(Self::Info)
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum LogSource {
    Rust,
    Core,
    Webview,
    Plugin,
}

impl LogSource {
    fn as_str(self) -> &'static str {
        match self {
            Self::Rust => "rust",
            Self::Core => "core",
            Self::Webview => "webview",
            Self::Plugin => "plugin",
        }
    }
}

#[derive(Clone, Debug, Default)]
pub struct Correlation {
    pub generation_id: Option<String>,
    pub generation_number: Option<u64>,
    pub core_pid: Option<u32>,
    pub request_id: Option<String>,
    pub operation_id: Option<String>,
    pub action_id: Option<String>,
    pub trace_id: Option<String>,
}

#[derive(Clone, Debug)]
pub struct RuntimeLogEvent {
    source: LogSource,
    plugin_id: Option<String>,
    plugin_name: Option<String>,
    timestamp: String,
    sequence: u64,
    severity: Severity,
    channel: String,
    event: String,
    message: String,
    correlation: Correlation,
    fields: Map<String, Value>,
}

impl RuntimeLogEvent {
    pub fn message(severity: Severity, component: &str, message: &str, fields: Value) -> Self {
        Self::rust(severity, component, "runtime.message", message).attributes(fields)
    }

    pub fn rust(severity: Severity, channel: &str, event: &str, message: &str) -> Self {
        Self {
            source: LogSource::Rust,
            plugin_id: None,
            plugin_name: None,
            timestamp: local_clock_timestamp(),
            sequence: 0,
            severity,
            channel: channel.into(),
            event: event.into(),
            message: message.into(),
            correlation: Correlation::default(),
            fields: Map::new(),
        }
    }

    pub fn from_core(mut self, context: &CoreLogContext) -> Self {
        self.source = if self.plugin_id.is_some() {
            LogSource::Plugin
        } else {
            LogSource::Core
        };
        self.correlation.generation_id = Some(context.generation_id.clone());
        self.correlation.generation_number = Some(context.generation_number);
        self.correlation.core_pid = Some(context.core_pid);
        self
    }

    pub fn correlation(mut self, correlation: Correlation) -> Self {
        self.correlation = correlation;
        self
    }

    pub fn attributes(mut self, attributes: Value) -> Self {
        if let Value::Object(fields) = attributes {
            self.fields = fields;
        }
        self
    }
}

#[derive(Clone, Debug)]
pub struct CoreLogContext {
    pub generation_id: String,
    pub generation_number: u64,
    pub core_pid: u32,
}

#[derive(Clone, Debug)]
pub struct RuntimeLogConfig {
    pub path: PathBuf,
    pub queue_capacity: usize,
    pub max_record_bytes: usize,
    pub max_file_bytes: u64,
    pub backup_count: usize,
    pub flush_interval: Duration,
    pub level: Severity,
}

impl RuntimeLogConfig {
    pub fn production(path: PathBuf) -> Self {
        Self {
            path,
            queue_capacity: PRODUCTION_QUEUE_CAPACITY,
            max_record_bytes: PRODUCTION_MAX_RECORD_BYTES,
            max_file_bytes: PRODUCTION_MAX_FILE_BYTES,
            backup_count: PRODUCTION_BACKUP_COUNT,
            flush_interval: PRODUCTION_FLUSH_INTERVAL,
            level: Severity::from_environment(),
        }
    }
}

#[derive(Clone)]
pub struct RuntimeLogService {
    inner: Arc<RuntimeLogInner>,
}

impl std::fmt::Debug for RuntimeLogService {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("RuntimeLogService")
            .field("run_id", &self.inner.run_id)
            .field("path", &self.inner.config.path)
            .finish_non_exhaustive()
    }
}

struct RuntimeLogInner {
    config: RuntimeLogConfig,
    run_id: String,
    secrets: Vec<String>,
    state: Mutex<QueueState>,
    wake: Condvar,
    completion: Mutex<Option<mpsc::Receiver<()>>>,
    worker: Mutex<Option<JoinHandle<()>>>,
    telemetry: Mutex<Option<TelemetryService>>,
}

#[derive(Debug)]
struct QueueState {
    records: VecDeque<RuntimeLogEvent>,
    viewer_records: VecDeque<RuntimeLogViewerRecord>,
    next_sequence: u64,
    dropped: BTreeMap<String, u64>,
    failed_files: Vec<String>,
    stopping: bool,
    shutdown_deadline: Option<Instant>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct RuntimeLogViewerDetail {
    pub label: String,
    pub value: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct RuntimeLogViewerRecord {
    pub source: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub plugin_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub plugin_name: Option<String>,
    pub sequence: u64,
    pub timestamp: String,
    pub scopes: Vec<String>,
    pub severity: String,
    pub category: String,
    pub event_code: String,
    pub message: String,
    pub details: Vec<RuntimeLogViewerDetail>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub correlation_id: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct RuntimeLogViewerSnapshot {
    pub schema_version: u32,
    pub run_id: String,
    pub latest_sequence: u64,
    pub reset_required: bool,
    pub records: Vec<RuntimeLogViewerRecord>,
    pub failed_files: Vec<String>,
}

pub type WebviewDiagnosticEntry = Value;

fn field_text(value: &Value) -> String {
    match value {
        Value::String(text) => text.clone(),
        Value::Null => String::new(),
        other => other.to_string(),
    }
}

fn take_text(fields: &mut Map<String, Value>, key: &str) -> Option<String> {
    fields
        .remove(key)
        .map(|v| field_text(&v))
        .filter(|s| !s.trim().is_empty())
}

pub(crate) fn credential_key(key: &str) -> bool {
    let key = key.to_ascii_lowercase().replace(['_', '-'], "");
    [
        "apikey",
        "authorization",
        "cookie",
        "password",
        "secret",
        "secretkey",
        "secretaccesskey",
        "token",
        "credential",
        "credentials",
        "privatekey",
    ]
    .iter()
    .any(|suffix| key.ends_with(suffix))
}

fn clean_value(value: Value, secrets: &[String], depth: usize) -> Value {
    match value {
        Value::Object(fields) if depth < 32 => Value::Object(
            fields
                .into_iter()
                .filter_map(|(key, value)| {
                    if matches!(
                        key.as_str(),
                        "operation_id" | "request_id" | "action_id" | "trace_id"
                    ) && (value.is_null() || value.as_str().is_some_and(|s| s.trim().is_empty()))
                    {
                        return None;
                    }
                    let value = if credential_key(&key) {
                        json!("[REDACTED]")
                    } else {
                        clean_value(value, secrets, depth + 1)
                    };
                    Some((redact_diagnostic_credentials(&key, secrets), value))
                })
                .collect(),
        ),
        Value::Array(items) if depth < 32 => Value::Array(
            items
                .into_iter()
                .map(|v| clean_value(v, secrets, depth + 1))
                .collect(),
        ),
        Value::Array(_) | Value::Object(_) => json!("[truncated]"),
        Value::String(text) => Value::String(redact_diagnostic_credentials(&text, secrets)),
        scalar => scalar,
    }
}

impl RuntimeLogService {
    pub fn start(path: PathBuf) -> Self {
        Self::start_with_config(RuntimeLogConfig::production(path))
    }

    pub fn start_with_config(config: RuntimeLogConfig) -> Self {
        Self::start_with_writer(config, run_writer)
    }

    fn start_with_writer(
        mut config: RuntimeLogConfig,
        write: impl FnOnce(&Arc<RuntimeLogInner>) + Send + 'static,
    ) -> Self {
        config.queue_capacity = config.queue_capacity.max(1);
        config.max_record_bytes = config.max_record_bytes.max(512);
        config.flush_interval = config.flush_interval.max(Duration::from_millis(1));
        let run_id = create_run_id();
        let (completion_sender, completion) = mpsc::sync_channel(1);
        let viewer_records = writer::read_recent_records(&config.path);
        let next_sequence = viewer_records.len() as u64 + 1;
        let inner = Arc::new(RuntimeLogInner {
            config,
            run_id,
            secrets: environment_secrets(),
            state: Mutex::new(QueueState {
                records: VecDeque::new(),
                viewer_records,
                next_sequence,
                dropped: BTreeMap::new(),
                failed_files: Vec::new(),
                stopping: false,
                shutdown_deadline: None,
            }),
            wake: Condvar::new(),
            completion: Mutex::new(Some(completion)),
            worker: Mutex::new(None),
            telemetry: Mutex::new(None),
        });
        let worker_inner = Arc::clone(&inner);
        let worker = thread::Builder::new()
            .name("sakura-runtime-log-writer".to_string())
            .spawn(move || {
                write(&worker_inner);
                let _ = completion_sender.send(());
            });
        match worker {
            Ok(worker) => {
                if let Ok(mut target) = inner.worker.lock() {
                    *target = Some(worker);
                }
            }
            Err(error) => {
                if let Ok(mut state) = inner.state.lock() {
                    state.stopping = true;
                }
                eprintln!("{}", diagnostic_error("RUNTIME_LOG_WRITE_FAILED", error));
            }
        }
        Self { inner }
    }

    pub fn submit(&self, event: RuntimeLogEvent) -> bool {
        self.submit_with_secrets(event, &self.inner.secrets)
    }

    fn submit_with_secrets(&self, mut event: RuntimeLogEvent, secrets: &[String]) -> bool {
        let clean = |text: &str| redact_diagnostic_credentials(text, secrets);
        event.message = clean(&event.message);
        event.channel = clean(&event.channel);
        event.event = clean(&event.event);
        event.plugin_id = event
            .plugin_id
            .filter(|id| !id.trim().is_empty())
            .map(|id| clean(&id));
        event.plugin_name = event.plugin_name.map(|name| clean(&name));
        let ctx = &event.correlation;
        for (key, id) in [
            ("generation_id", &ctx.generation_id),
            ("operation_id", &ctx.operation_id),
            ("request_id", &ctx.request_id),
            ("action_id", &ctx.action_id),
            ("trace_id", &ctx.trace_id),
        ] {
            if let Some(value) = id.as_ref().filter(|s| !s.trim().is_empty()) {
                event.fields.insert(key.into(), json!(value));
            }
        }
        if let Some(number) = ctx.generation_number {
            event
                .fields
                .insert("generation_number".into(), json!(number));
        }
        if let Some(pid) = ctx.core_pid {
            event.fields.insert("core_pid".into(), json!(pid));
        }
        let Value::Object(fields) = clean_value(Value::Object(event.fields), secrets, 0) else {
            unreachable!()
        };
        event.fields = fields;
        if let Ok(telemetry) = self.inner.telemetry.lock() {
            if let Some(telemetry) = telemetry
                .as_ref()
                .filter(|t| t.accepts_event_generation(ctx.generation_id.as_deref()))
            {
                let mut evidence = event.fields.clone();
                if let Some(plugin) = &event.plugin_id {
                    evidence.insert("plugin_id".into(), json!(plugin));
                }
                if event.severity.is_priority()
                    && (event.event == "runtime.message" || event.source == LogSource::Plugin)
                {
                    evidence
                        .entry("diagnostic")
                        .or_insert_with(|| json!(event.message));
                }
                telemetry.observe_runtime_event(
                    event.source.as_str(),
                    event.severity.as_str(),
                    &event.channel,
                    &event.event,
                    event.fields.get("operation_id").and_then(Value::as_str),
                    Some(&Value::Object(evidence)),
                );
            }
        }
        if event.severity < self.inner.config.level {
            return true;
        }
        let Ok(mut state) = self.inner.state.lock() else {
            return false;
        };
        if state.stopping {
            return false;
        }

        if !state.dropped.is_empty()
            && state.records.len().saturating_add(2) <= self.inner.config.queue_capacity
        {
            enqueue_drop_summary(&mut state);
        }

        if state.records.len() >= self.inner.config.queue_capacity {
            let evicted = if event.severity.is_priority() {
                state
                    .records
                    .iter()
                    .position(|item| !item.severity.is_priority())
                    .and_then(|index| state.records.remove(index))
            } else {
                None
            };
            if let Some(evicted) = evicted {
                note_dropped(&mut state, evicted.source.as_str(), evicted.severity);
            } else {
                note_dropped(&mut state, event.source.as_str(), event.severity);
                self.inner.wake.notify_one();
                return false;
            }
        }

        enqueue_record(&mut state, event);
        self.inner.wake.notify_one();
        true
    }

    pub fn run_id(&self) -> &str {
        &self.inner.run_id
    }

    pub fn attach_telemetry(&self, telemetry: TelemetryService) {
        if let Ok(mut target) = self.inner.telemetry.lock() {
            *target = Some(telemetry);
        }
    }

    pub fn activate_telemetry_generation(&self, generation_id: &str) {
        if let Ok(telemetry) = self.inner.telemetry.lock() {
            if let Some(telemetry) = telemetry.as_ref() {
                telemetry.activate_generation(generation_id);
            }
        }
    }

    pub fn submit_core_telemetry_bridge(
        &self,
        line: &str,
        context: &CoreLogContext,
        forbidden_secret: Option<&str>,
    ) -> Result<bool, ()> {
        let telemetry = self.inner.telemetry.lock().map_err(|_| ())?;
        let Some(telemetry) = telemetry.as_ref() else {
            return Ok(false);
        };
        telemetry.submit_core_bridge(line, context, forbidden_secret)
    }

    pub fn viewer_snapshot(
        &self,
        after_sequence: Option<u64>,
    ) -> Result<RuntimeLogViewerSnapshot, String> {
        let state = self
            .inner
            .state
            .lock()
            .map_err(|error| diagnostic_error("RUNTIME_LOG_VIEWER_UNAVAILABLE", error))?;
        let cursor = after_sequence.unwrap_or_default();
        let latest_sequence = state.next_sequence - 1;
        let reset_required = cursor > latest_sequence
            || (cursor > 0
                && state
                    .viewer_records
                    .front()
                    .is_some_and(|first| cursor < first.sequence - 1));
        let records = state
            .viewer_records
            .iter()
            .filter(|record| reset_required || record.sequence > cursor)
            .cloned()
            .collect::<Vec<_>>();
        Ok(RuntimeLogViewerSnapshot {
            schema_version: 3,
            run_id: self.inner.run_id.clone(),
            latest_sequence,
            reset_required,
            failed_files: state.failed_files.clone(),
            records,
        })
    }

    #[cfg(test)]
    pub fn submit_core_bridge(&self, line: &str, context: &CoreLogContext) -> Result<bool, ()> {
        self.submit_core_bridge_with_secrets(line, context, &self.inner.secrets)
    }

    pub fn submit_core_bridge_with_secrets(
        &self,
        line: &str,
        context: &CoreLogContext,
        secrets: &[String],
    ) -> Result<bool, ()> {
        let wire = serde_json::from_str(line).map_err(|_| ())?;
        let event = Self::from_wire(wire, "core").from_core(context);
        Ok(self.submit_with_secrets(event, secrets))
    }

    fn from_wire(mut wire: Map<String, Value>, channel: &str) -> RuntimeLogEvent {
        let fields = wire.remove("attributes").or_else(|| wire.remove("fields"));
        let level = take_text(&mut wire, "severity").or_else(|| take_text(&mut wire, "level"));
        let severity = level
            .as_deref()
            .and_then(Severity::from_wire)
            .unwrap_or(Severity::Info);
        let name = take_text(&mut wire, "event").unwrap_or_else(|| "runtime.message".into());
        let message = take_text(&mut wire, "message").unwrap_or_else(|| name.clone());
        let channel = take_text(&mut wire, "channel")
            .or_else(|| take_text(&mut wire, "scope"))
            .unwrap_or_else(|| channel.into());
        let mut event = RuntimeLogEvent::rust(severity, &channel, &name, &message);
        wire.remove("ts");
        wire.remove("timestamp");
        event.plugin_id = take_text(&mut wire, "plugin_id");
        event.plugin_name = take_text(&mut wire, "plugin_name");
        wire.remove("verbosity");
        wire.remove("custom");
        if let Some(Value::Object(fields)) = fields {
            wire.extend(fields);
        }
        event.fields = wire;
        event
    }

    pub fn prepare_webview(
        &self,
        window_label: &str,
        entry: WebviewDiagnosticEntry,
    ) -> RuntimeLogEvent {
        let mut entry = match entry {
            Value::Object(fields) => fields,
            raw => Map::from_iter([("message".into(), json!(field_text(&raw)))]),
        };
        for (from, to) in [
            ("details", "diagnostic_detail"),
            ("operationId", "operation_id"),
            ("requestId", "request_id"),
            ("actionId", "action_id"),
            ("traceId", "trace_id"),
            ("elapsedMs", "elapsed_ms"),
            ("exceptionChain", "exception_chain"),
            ("exceptionStack", "exception_stack"),
        ] {
            if let Some(v) = entry.remove(from) {
                entry.insert(to.into(), v);
            }
        }
        let mut event = Self::from_wire(entry, &format!("webview.{window_label}"));
        event.source = LogSource::Webview;
        event.plugin_id = None;
        event.plugin_name = None;
        event.channel = format!("webview.{window_label}");
        event
            .fields
            .insert("window_label".into(), json!(window_label));
        event
    }

    pub fn directory(&self) -> &Path {
        self.inner.config.path.parent().unwrap_or(Path::new("."))
    }

    pub fn shutdown(&self, timeout: Duration) -> bool {
        let timeout = timeout.min(PRODUCTION_SHUTDOWN_TIMEOUT);
        self.stop_writer(Some(timeout), timeout)
    }

    /// Content tests need the final flush and closed files, not the application's
    /// best-effort exit deadline. Keep a watchdog so a stuck writer still fails.
    #[cfg(test)]
    pub(crate) fn drain_and_shutdown_for_test(&self) {
        assert!(
            self.stop_writer(None, Duration::from_secs(10)),
            "runtime log writer did not finish draining and closing its files"
        );
    }

    fn stop_writer(&self, drain_timeout: Option<Duration>, wait_timeout: Duration) -> bool {
        if let Ok(mut state) = self.inner.state.lock() {
            if !state.stopping {
                state.stopping = true;
                state.shutdown_deadline = drain_timeout.map(|timeout| Instant::now() + timeout);
            }
            self.inner.wake.notify_all();
        } else {
            return false;
        }

        let completion = self
            .inner
            .completion
            .lock()
            .ok()
            .and_then(|mut completion| completion.take());
        let completed =
            completion.is_some_and(|completion| completion.recv_timeout(wait_timeout).is_ok());
        if completed {
            if let Ok(mut worker) = self.inner.worker.lock() {
                if let Some(worker) = worker.take() {
                    let _ = worker.join();
                }
            }
        }
        completed
    }
}

fn with_sequence(state: &mut QueueState, mut event: RuntimeLogEvent) -> RuntimeLogEvent {
    event.sequence = state.next_sequence;
    state.next_sequence += 1;
    event
}

fn enqueue_drop_summary(state: &mut QueueState) {
    let counts = std::mem::take(&mut state.dropped);
    let event = RuntimeLogEvent::rust(
        Severity::Warning,
        "runtime.log",
        "runtime.log.records_dropped",
        "运行日志拥塞，部分记录已丢弃",
    )
    .attributes(json!({"dropped_count": counts.values().sum::<u64>(), "counts": counts}));
    enqueue_record(state, event);
}

fn enqueue_record(state: &mut QueueState, event: RuntimeLogEvent) {
    let event = with_sequence(state, event);
    append_viewer_record(state, &event);
    state.records.push_back(event);
}

fn append_viewer_record(state: &mut QueueState, event: &RuntimeLogEvent) {
    state.viewer_records.push_back(project_viewer_record(event));
    if state.viewer_records.len() > RUNTIME_LOG_VIEWER_CAPACITY {
        state.viewer_records.pop_front();
    }
}

fn note_dropped(state: &mut QueueState, source: &str, severity: Severity) {
    *state
        .dropped
        .entry(format!("{source}.{}", severity.as_str()))
        .or_default() += 1;
}

fn category(event: &RuntimeLogEvent) -> String {
    match event.channel.split('.').next().unwrap_or("app") {
        "shell" | "startup" => "APP".into(),
        "webview" => "UI".into(),
        name => name.to_uppercase(),
    }
}

fn project_viewer_record(event: &RuntimeLogEvent) -> RuntimeLogViewerRecord {
    let scope = if event.event.starts_with("tts.") || event.channel.split('.').next() == Some("tts")
    {
        "tts"
    } else if event.plugin_id.is_some() || event.source == LogSource::Plugin {
        "plugins"
    } else {
        "software"
    };
    RuntimeLogViewerRecord {
        source: event.source.as_str().into(),
        plugin_id: event.plugin_id.clone(),
        plugin_name: event.plugin_name.clone(),
        sequence: event.sequence,
        timestamp: event.timestamp.clone(),
        scopes: vec![scope.into()],
        severity: event.severity.as_str().into(),
        category: category(event),
        event_code: event.event.clone(),
        message: event.message.clone(),
        details: event
            .fields
            .iter()
            .filter(|(key, _)| {
                !matches!(
                    key.as_str(),
                    "generation_id" | "generation_number" | "core_pid"
                )
            })
            .filter_map(|(key, value)| {
                let value = field_text(value);
                if key.trim().is_empty() || value.trim().is_empty() {
                    return None;
                }
                Some(RuntimeLogViewerDetail {
                    label: viewer_detail_label(key).into(),
                    value: if matches!(key.as_str(), "elapsed_ms" | "duration_ms") {
                        format!("{value} ms")
                    } else {
                        value
                    },
                })
            })
            .collect(),
        correlation_id: ["operation_id", "trace_id", "request_id", "action_id"]
            .iter()
            .find_map(|key| {
                event
                    .fields
                    .get(*key)
                    .map(field_text)
                    .filter(|id| !id.trim().is_empty())
            }),
    }
}

fn viewer_detail_label(key: &str) -> &str {
    match key {
        "operation_id" => "操作编号",
        "action_id" => "动作编号",
        "trace_id" => "跟踪编号",
        "request_id" => "请求编号",
        "elapsed_ms" | "duration_ms" => "耗时",
        "tool_name" => "工具",
        "model" => "模型",
        "outcome" => "状态",
        "error" => "原始报错",
        "diagnostic" => "诊断",
        "exception_chain" => "异常链",
        "exception_stack" => "调用栈",
        "recovery_diagnostic" => "回滚报错",
        "exception_site" => "代码位置",
        "cause_type" => "根因类型",
        "error_type" => "类型",
        "reason_code" => "原因码",
        "code" => "错误码",
        "stage" => "阶段",
        "detail_stage" => "子阶段",
        "service_key" => "等待服务",
        "plugin_id" => "插件 ID",
        "recording_id" => "录音编号",
        "validation_field" => "校验字段",
        "section_id" => "设置分区",
        "result_type" => "返回类型",
        "has_application_state" => "包含应用状态",
        "application_state_type" => "应用状态类型",
        "provider_id" => "服务提供方",
        "path" => "路径",
        other => other,
    }
}

fn create_run_id() -> String {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |duration| duration.as_nanos());
    format!("r-{:08x}-{nanos:032x}", std::process::id())
}

fn local_clock_timestamp() -> String {
    let now = time::OffsetDateTime::now_utc();
    let local = time::UtcOffset::current_local_offset()
        .map(|offset| now.to_offset(offset))
        .unwrap_or(now);
    format!(
        "{:04}-{:02}-{:02} {:02}:{:02}:{:02}",
        local.year(),
        local.month() as u8,
        local.day(),
        local.hour(),
        local.minute(),
        local.second()
    )
}

#[cfg(test)]
mod tests;
