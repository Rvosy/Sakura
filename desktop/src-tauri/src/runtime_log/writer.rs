use super::*;

const HISTORY_LINES: usize = 200;

fn read_log_tail(path: &Path) -> std::io::Result<Vec<u8>> {
    use std::io::{Read, Seek, SeekFrom};

    let mut file = File::open(path)?;
    let mut end = file.seek(SeekFrom::End(0))?;
    // Even an old file containing a single unterminated line has bounded startup I/O.
    let start = end.saturating_sub((HISTORY_LINES * PRODUCTION_MAX_RECORD_BYTES) as u64);
    let mut chunks = Vec::new();
    let mut lines = 0;
    while end > start && lines <= HISTORY_LINES {
        let size = (end - start).min(8192);
        end -= size;
        file.seek(SeekFrom::Start(end))?;
        let mut chunk = vec![0; size as usize];
        file.read_exact(&mut chunk)?;
        lines += chunk.iter().filter(|&&b| b == b'\n').count();
        chunks.push(chunk);
    }
    chunks.reverse();
    let mut bytes = chunks.concat();
    if end > 0 {
        let first_complete = bytes
            .iter()
            .position(|&b| b == b'\n')
            .map_or(bytes.len(), |i| i + 1);
        bytes.drain(..first_complete);
    }
    Ok(bytes)
}

fn history_record(line: &str, plugin_file: bool) -> Option<RuntimeLogViewerRecord> {
    use std::sync::LazyLock;
    static FIELD: LazyLock<regex::Regex> =
        LazyLock::new(|| regex::Regex::new(r"(?:^| )([^\s=]+)=").unwrap());

    let (timestamp, rest) = line.strip_prefix('[')?.split_once("] [")?;
    let (category, rest) = rest.split_once("] [")?;
    let (severity, body) = rest.split_once("] ")?;
    let (message, metadata) = body.rsplit_once(" │ ").unwrap_or((body, ""));
    let mut fields = Map::new();
    let mut keys = FIELD.captures_iter(metadata).peekable();
    while let Some(key) = keys.next() {
        let end = keys
            .peek()
            .map_or(metadata.len(), |next| next.get(0).unwrap().start());
        fields.insert(key[1].into(), json!(&metadata[key.get(0)?.end()..end]));
    }
    let source = match take_text(&mut fields, "source").as_deref() {
        Some("core") => LogSource::Core,
        Some("webview") => LogSource::Webview,
        Some("plugin") => LogSource::Plugin,
        _ if plugin_file => LogSource::Plugin,
        _ => LogSource::Rust,
    };
    let event = RuntimeLogEvent {
        source,
        timestamp: timestamp.into(),
        sequence: 0,
        severity: Severity::from_wire(severity).unwrap_or(Severity::Info),
        channel: take_text(&mut fields, "channel").unwrap_or_else(|| category.into()),
        event: take_text(&mut fields, "event").unwrap_or_default(),
        plugin_id: take_text(&mut fields, "plugin_id"),
        plugin_name: take_text(&mut fields, "plugin_name"),
        message: message.into(),
        correlation: Correlation::default(),
        fields,
    };
    let mut record = project_viewer_record(&event);
    record.category = category.into();
    Some(record)
}

pub(super) fn read_recent_records(path: &Path) -> VecDeque<RuntimeLogViewerRecord> {
    let mut records = Vec::new();
    for (path, plugin_file) in [
        (path.to_owned(), false),
        (path.with_file_name("sakura-plugins.log"), true),
    ] {
        if let Ok(bytes) = read_log_tail(&path) {
            records.extend(
                String::from_utf8_lossy(&bytes)
                    .lines()
                    .filter_map(|line| history_record(line, plugin_file)),
            );
        }
    }
    // Time-only lines from older releases predate the dated format.
    records
        .sort_by(|a, b| (a.timestamp.len(), &a.timestamp).cmp(&(b.timestamp.len(), &b.timestamp)));
    let skip = records.len().saturating_sub(HISTORY_LINES);
    records
        .into_iter()
        .skip(skip)
        .enumerate()
        .map(|(index, mut record)| {
            record.sequence = index as u64 + 1;
            record
        })
        .collect()
}

pub(super) fn run_writer(inner: &Arc<RuntimeLogInner>) {
    let mut writers = [FileWriter::new(&inner.config), {
        let mut config = inner.config.clone();
        config.path.set_file_name("sakura-plugins.log");
        FileWriter::new(&config)
    }];
    let mut last_flush = Instant::now();
    loop {
        let (pending, flush_only, stop) = {
            let Ok(state) = inner.state.lock() else {
                break;
            };
            let mut state = state;
            loop {
                if state.stopping
                    && state
                        .shutdown_deadline
                        .is_some_and(|deadline| Instant::now() >= deadline)
                {
                    state.records.clear();
                    state.dropped.clear();
                    break (None, false, true);
                }
                if state.records.is_empty() && !state.dropped.is_empty() {
                    enqueue_drop_summary(&mut state);
                }
                if let Some(pending) = state.records.pop_front() {
                    break (Some(pending), false, false);
                }
                if state.stopping {
                    break (None, false, true);
                }
                let waited = inner.wake.wait_timeout(state, inner.config.flush_interval);
                let Ok((next, outcome)) = waited else {
                    break (None, false, true);
                };
                state = next;
                if outcome.timed_out() {
                    break (None, true, false);
                }
            }
        };

        if flush_only {
            for writer in &mut writers {
                let _ = writer.flush();
            }
            publish_writer_status(inner, &writers);
            last_flush = Instant::now();
            continue;
        }
        if stop {
            break;
        }
        let Some(pending) = pending else {
            continue;
        };
        let priority = pending.severity.is_priority();
        let writer = &mut writers[usize::from(pending.plugin_id.is_some())];
        let _ = writer.write_record(&pending);
        if priority || last_flush.elapsed() >= inner.config.flush_interval {
            for writer in &mut writers {
                let _ = writer.flush();
            }
            last_flush = Instant::now();
        }
        publish_writer_status(inner, &writers);
    }
    for writer in &mut writers {
        let _ = writer.flush();
    }
    publish_writer_status(inner, &writers);
}

fn publish_writer_status(inner: &Arc<RuntimeLogInner>, writers: &[FileWriter; 2]) {
    let mut failures = Vec::new();
    if let Ok(mut state) = inner.state.lock() {
        for (writer, name) in writers.iter().zip(["runtime", "plugins"]) {
            if writer.failure.is_some() && !state.failed_files.iter().any(|old| old == name) {
                state.failed_files.push(name.to_string());
                if let Some(error) = &writer.failure {
                    failures.push((name, sanitize_diagnostic(error, &inner.secrets, 4096)));
                }
            }
        }
    }
    // A broken log file cannot report its own failure through the file queue.
    // Publish once to memory and telemetry, including while draining at exit.
    for (name, diagnostic) in failures {
        let fields = json!({"reason_code": "RUNTIME_LOG_WRITE_FAILED", "log_file": name, "diagnostic": diagnostic});
        let record = RuntimeLogEvent::message(
            Severity::Error,
            "runtime.log",
            "日志文件保存失败",
            fields.clone(),
        );
        if let Ok(telemetry) = inner.telemetry.lock() {
            if let Some(telemetry) = telemetry.as_ref() {
                telemetry.observe_runtime_event(
                    "rust",
                    "error",
                    "runtime.log",
                    "runtime.message",
                    None,
                    Some(&fields),
                );
            }
        }
        if let Ok(mut state) = inner.state.lock() {
            let record = with_sequence(&mut state, record);
            append_viewer_record(&mut state, &record);
        }
    }
}

struct FileWriter {
    path: PathBuf,
    handle: Option<BufWriter<File>>,
    current_bytes: u64,
    max_record_bytes: usize,
    max_file_bytes: u64,
    backup_count: usize,
    failure: Option<String>,
}

impl FileWriter {
    fn new(config: &RuntimeLogConfig) -> Self {
        Self {
            path: config.path.clone(),
            handle: None,
            current_bytes: 0,
            max_record_bytes: config.max_record_bytes,
            max_file_bytes: config.max_file_bytes,
            backup_count: config.backup_count,
            failure: None,
        }
    }

    fn write_record(&mut self, record: &RuntimeLogEvent) -> Result<(), String> {
        if let Some(error) = &self.failure {
            return Err(error.clone());
        }
        let result = (|| -> std::io::Result<()> {
            let line = encode_record(record, self.max_record_bytes);
            self.ensure_open()?;
            if self.max_file_bytes > 0
                && self.current_bytes.saturating_add(line.len() as u64) > self.max_file_bytes
            {
                self.rotate()?;
            }
            self.handle
                .as_mut()
                .ok_or_else(|| std::io::Error::other("log file is not open"))?
                .write_all(&line)?;
            self.current_bytes = self.current_bytes.saturating_add(line.len() as u64);
            Ok(())
        })();
        result.map_err(|error| self.fail_once(error))
    }

    fn ensure_open(&mut self) -> std::io::Result<()> {
        if self.handle.is_some() {
            return Ok(());
        }
        let parent = self
            .path
            .parent()
            .ok_or_else(|| std::io::Error::other("log path has no parent"))?;
        fs::create_dir_all(parent)?;
        let file = OpenOptions::new()
            .create(true)
            .append(true)
            .open(&self.path)?;
        self.current_bytes = file.metadata()?.len();
        self.handle = Some(BufWriter::new(file));
        Ok(())
    }

    fn rotate(&mut self) -> std::io::Result<()> {
        if let Some(mut handle) = self.handle.take() {
            handle.flush()?;
        }
        if self.backup_count == 0 {
            File::create(&self.path)?;
        } else {
            for index in (1..self.backup_count).rev() {
                let source = backup_path(&self.path, index);
                if !source.exists() {
                    continue;
                }
                let target = backup_path(&self.path, index + 1);
                if target.exists() {
                    fs::remove_file(&target)?;
                }
                fs::rename(source, target)?;
            }
            let first = backup_path(&self.path, 1);
            if first.exists() {
                fs::remove_file(&first)?;
            }
            if self.path.exists() {
                fs::rename(&self.path, first)?;
            }
        }
        self.current_bytes = 0;
        self.ensure_open()
    }

    fn flush(&mut self) -> Result<(), String> {
        if let Some(error) = &self.failure {
            return Err(error.clone());
        }
        if let Some(handle) = self.handle.as_mut() {
            if let Err(error) = handle.flush() {
                return Err(self.fail_once(error));
            }
        }
        Ok(())
    }

    fn fail_once(&mut self, error: std::io::Error) -> String {
        if let Some(failure) = &self.failure {
            return failure.clone();
        }
        self.handle = None;
        let detail = diagnostic_error(
            "RUNTIME_LOG_WRITE_FAILED",
            format!("{}: {error}", self.path.display()),
        );
        self.failure = Some(detail.clone());
        eprintln!("{detail}");
        detail
    }
}

fn encode_record(event: &RuntimeLogEvent, max_bytes: usize) -> Vec<u8> {
    use std::fmt::Write;
    let mut text = format!(
        "[{}] [{}] [{}] {} │ source={} event={} channel={}",
        event.timestamp,
        category(event),
        event.severity.as_str(),
        event.message,
        event.source.as_str(),
        event.event,
        event.channel
    );
    for (key, value) in [
        ("plugin_id", &event.plugin_id),
        ("plugin_name", &event.plugin_name),
    ] {
        if let Some(value) = value {
            let _ = write!(text, " {key}={value}");
        }
    }
    for (key, value) in &event.fields {
        let _ = write!(text, " {key}={}", field_text(value));
    }
    let mut line = text.replace('\r', "\\r").replace('\n', "\\n");
    line.push('\n');
    truncate_utf8_line(line, max_bytes)
}
fn truncate_utf8_line(mut text: String, max_bytes: usize) -> Vec<u8> {
    if text.len() <= max_bytes {
        return text.into_bytes();
    }
    let suffix = "…\n";
    let limit = max_bytes.saturating_sub(suffix.len());
    let mut boundary = limit.min(text.len());
    while boundary > 0 && !text.is_char_boundary(boundary) {
        boundary -= 1;
    }
    text.truncate(boundary);
    while text.ends_with(['\r', '\n', ' ', '│']) {
        text.pop();
    }
    text.push_str(suffix);
    text.into_bytes()
}

pub(super) fn backup_path(path: &Path, index: usize) -> PathBuf {
    path.with_file_name(format!(
        "{}.{}",
        path.file_name()
            .and_then(|name| name.to_str())
            .unwrap_or("sakura-runtime.log"),
        index
    ))
}
