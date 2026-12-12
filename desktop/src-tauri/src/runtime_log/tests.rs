use super::writer::backup_path;
use super::*;

#[test]
fn boundary_errors_keep_native_and_remote_causes_with_stable_codes() {
    let error = diagnostic_error("SPAWN_FAILED", "CreateProcess: win32=5 api_key=private-key");
    assert_eq!(diagnostic_code(&error), "SPAWN_FAILED");
    assert!(error.contains("CreateProcess: win32=5"));
    assert!(!error.contains("private-key"));
    let details = error_details(&json!({"message":"请求失败", "details":{"diagnostics":{
        "diagnostic":"connection reset", "exception_stack":"Traceback\nC:\\runtime\\main.py:12"
    }}}));
    assert!(details.contains("connection reset"));
    assert!(details.contains("Traceback\nC:\\runtime\\main.py:12"));
    let settings_error = crate::shell_lifecycle::settings_response_payload(json!({
            "ok":false, "error":{"code":"SETTINGS_LOAD_FAILED", "message":"读取失败",
            "details":{"feature":"voice", "field":"provider", "diagnostics":{"diagnostic":"Permission denied (os error 5)"}}}
        })).unwrap_err();
    assert_eq!(settings_error.code, "SETTINGS_LOAD_FAILED");
    assert!(settings_error.from_core);
    assert!(settings_error
        .to_string()
        .contains("Permission denied (os error 5)"));
}

#[test]
fn settings_errors_preserve_log_diagnostics_without_truncating_combined_traces() {
    let chain = format!(
        "{}\nCHAIN_END",
        "PluginApiError: remote failure\n".repeat(220)
    );
    let stack = format!("{}\nSTACK_END", "  at provider.py:42\n".repeat(400));
    let recovery = format!("{}\nRECOVERY_END", "  at rollback.py:12\n".repeat(350));
    let error = crate::shell_lifecycle::settings_response_payload(json!({
            "ok": false,
            "error": {"code": "SETTINGS_SAVE_FAILED", "message": "保存失败", "details": {
                "feature": "plugins", "field": "connection",
                "diagnostics": {
                    "diagnostic": "Permission denied password=private-value",
                    "exception_chain": chain, "exception_stack": stack, "recovery_diagnostic": recovery,
                    "cause_type": "PermissionError", "exception_site": "config:save:42", "stage": "apply",
                    "errno": 13, "winerror": 5, "plugin_id": "sakura.provider", "section_id": "connection",
                    "has_application_state": false,
                    "request_body": "must-not-display-private-request"
                }
            }}
        })).unwrap_err();
    assert_eq!(error.feature.as_deref(), Some("plugins"));
    let diagnostics = &error.details.as_ref().unwrap()["diagnostics"];
    assert_eq!(diagnostics["exception_chain"], chain);
    assert_eq!(diagnostics["exception_stack"], stack);
    assert_eq!(diagnostics["recovery_diagnostic"], recovery);
    assert_eq!(diagnostics["errno"], 13);
    assert_eq!(diagnostics["has_application_state"], false);
    let wire = serde_json::to_string(&error).unwrap();
    assert!(!wire.contains("private-value"));
    assert!(!wire.contains("must-not-display-private-request"));
}

fn paused_writer(path: PathBuf) -> (RuntimeLogService, mpsc::Sender<()>) {
    let (resume, paused) = mpsc::channel();
    let log = RuntimeLogService::start_with_writer(test_config(path), move |inner| {
        paused.recv_timeout(Duration::from_secs(10)).unwrap();
        run_writer(inner);
    });
    assert!(log.submit(RuntimeLogEvent::rust(
        Severity::Info,
        "test",
        "test.delayed_writer",
        "Delayed writer event",
    )));
    (log, resume)
}

#[test]
fn test_drain_preserves_pending_records_past_the_production_exit_budget() {
    let root = temp_root("delayed-drain");
    let path = root.join("sakura-runtime.log");
    let (log, resume) = paused_writer(path.clone());
    let draining = log.clone();
    let (done, completion) = mpsc::channel();
    let shutdown = thread::spawn(move || {
        draining.drain_and_shutdown_for_test();
        done.send(()).unwrap();
    });
    // Synchronize with stop_writer before delaying the writer. No queue-empty
    // polling: the completion signal must include its final flush and close.
    let (state, wait) = log
        .inner
        .wake
        .wait_timeout_while(
            log.inner.state.lock().unwrap(),
            Duration::from_secs(5),
            |state| !state.stopping,
        )
        .unwrap();
    assert!(!wait.timed_out());
    drop(state);
    let early_completion = completion.recv_timeout(PRODUCTION_SHUTDOWN_TIMEOUT * 2);
    resume.send(()).unwrap();
    let drained = shutdown.join();
    if drained.is_err() {
        if let Some(worker) = log.inner.worker.lock().unwrap().take() {
            worker.join().unwrap();
        }
    }
    drained.unwrap();
    assert!(matches!(
        early_completion,
        Err(mpsc::RecvTimeoutError::Timeout)
    ));
    assert!(fs::read_to_string(&path)
        .unwrap()
        .contains("Delayed writer event"));
    assert!(log.inner.worker.lock().unwrap().is_none());
    fs::remove_dir_all(root).unwrap();
}

#[test]
fn production_shutdown_keeps_its_deadline_when_the_writer_is_stalled() {
    let root = temp_root("delayed-production-shutdown");
    let path = root.join("sakura-runtime.log");
    let (log, resume) = paused_writer(path.clone());
    let stopping = log.clone();
    let (done, completion) = mpsc::channel();
    let shutdown = thread::spawn(move || {
        done.send(stopping.shutdown(Duration::from_secs(30)))
            .unwrap();
    });
    let completed = completion.recv_timeout(Duration::from_secs(5));
    // Always release and join the fixture before asserting the timeout result.
    resume.send(()).unwrap();
    shutdown.join().unwrap();
    log.inner
        .worker
        .lock()
        .unwrap()
        .take()
        .unwrap()
        .join()
        .unwrap();
    assert!(!completed.expect("production shutdown exceeded its bounded wait"));
    let state = log.inner.state.lock().unwrap();
    assert!(state.records.is_empty());
    assert!(!path.exists(), "expired queued records must not be written");
    drop(state);
    let _ = fs::remove_dir_all(root);
}
#[test]
fn wp_4l_01_unified_custom_sanitizer_and_file_failure_are_shared() {
    let root = temp_root("unified-file-failure");
    let path = root.join("logs/sakura-runtime.log");
    fs::create_dir_all(path.with_file_name("sakura-plugins.log")).unwrap();
    let log = RuntimeLogService::start_with_config(test_config(path.clone()));
    let context = CoreLogContext {
        generation_id: "generation-one".into(),
        generation_number: 1,
        core_pid: 42,
    };
    let wire = json!({"severity":"error", "verbosity":"error", "channel":"plugin", "event":"runtime.message",
            "custom":true, "plugin_id":"fixture.one", "message":"token=private-secret", "attributes":{
                "nested":{"password":"PRIVATE PASSWORD", "path":"C:/private/model", "count":2}, "ok":"<b>纯文本</b>"}});
    assert!(log.submit_core_bridge(&wire.to_string(), &context).unwrap());
    assert!(log.submit(RuntimeLogEvent::message(
        Severity::Info,
        "app",
        "软件仍可记录",
        json!({})
    )));
    log.drain_and_shutdown_for_test();
    let snapshot = log.viewer_snapshot(None).unwrap();
    assert_eq!(snapshot.failed_files, ["plugins"]);
    assert_eq!(snapshot.records.len(), 3);
    assert!(snapshot.records.iter().any(|record| record
        .details
        .iter()
        .any(|detail| detail.value.contains("os error"))));
    let serialized = serde_json::to_string(&snapshot).unwrap();
    for private in ["private-secret", "PRIVATE PASSWORD"] {
        assert!(!serialized.contains(private));
    }
    assert!(fs::read_to_string(path).unwrap().contains("软件仍可记录"));
    let _ = fs::remove_dir_all(root);
}

#[test]
fn runtime_error_flushes_pending_plugin_diagnostics_before_shutdown() {
    let root = temp_root("plugin-flush");
    let path = root.join("sakura-runtime.log");
    let mut config = test_config(path.clone());
    config.flush_interval = Duration::from_secs(30);
    let log = RuntimeLogService::start_with_config(config);
    let context = CoreLogContext {
        generation_id: "generation-one".into(),
        generation_number: 1,
        core_pid: 42,
    };
    let wire = json!({"severity":"info", "verbosity":"info", "channel":"plugin", "event":"runtime.message",
            "custom":true, "plugin_id":"fixture.one", "message":"插件正在初始化"});
    assert!(log.submit_core_bridge(&wire.to_string(), &context).unwrap());
    assert!(log.submit(RuntimeLogEvent::message(
        Severity::Error,
        "app",
        "初始化中断",
        json!({})
    )));
    let deadline = Instant::now() + Duration::from_secs(2);
    let plugin_path = path.with_file_name("sakura-plugins.log");
    let persisted = loop {
        if fs::read_to_string(&plugin_path)
            .unwrap_or_default()
            .contains("插件正在初始化")
        {
            break true;
        }
        if Instant::now() >= deadline {
            break false;
        }
        thread::sleep(Duration::from_millis(5));
    };
    log.drain_and_shutdown_for_test();
    let _ = fs::remove_dir_all(root);
    assert!(persisted, "插件诊断应在退出前随运行日志落盘");
}

#[test]
fn wp_4l_01_unified_plugin_rotation_uses_the_same_retention() {
    let root = temp_root("plugin-rotation");
    let path = root.join("logs/sakura-runtime.log");
    let mut config = test_config(path.clone());
    config.queue_capacity = 64;
    config.max_file_bytes = 512;
    config.backup_count = 2;
    let log = RuntimeLogService::start_with_config(config);
    let context = CoreLogContext {
        generation_id: "generation-one".into(),
        generation_number: 1,
        core_pid: 42,
    };
    for index in 0..30 {
        let wire = json!({"severity":"info", "verbosity":"info", "channel":"plugin", "event":"runtime.message",
                "custom":true, "plugin_id":"fixture.one", "message":"插件日志轮转", "attributes":{"index":index}});
        assert!(log.submit_core_bridge(&wire.to_string(), &context).unwrap());
    }
    log.drain_and_shutdown_for_test();
    let plugin_path = path.with_file_name("sakura-plugins.log");
    assert!(
        plugin_path.exists()
            && backup_path(&plugin_path, 1).exists()
            && backup_path(&plugin_path, 2).exists()
    );
    assert!(!backup_path(&plugin_path, 3).exists() && !path.exists());
    let _ = fs::remove_dir_all(root);
}

fn temp_root(label: &str) -> PathBuf {
    let nonce = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    std::env::temp_dir().join(format!(
        "sakura-wp-4l-01-{label}-{}-{nonce}",
        std::process::id()
    ))
}

fn test_config(path: PathBuf) -> RuntimeLogConfig {
    RuntimeLogConfig {
        path,
        queue_capacity: 16,
        max_record_bytes: 4096,
        max_file_bytes: 1024 * 1024,
        backup_count: 2,
        flush_interval: Duration::from_millis(5),
        level: Severity::Trace,
    }
}

#[test]
fn wp_4l_01_rotation_preserves_two_backups_and_bounded_records() {
    let root = temp_root("rotation");
    let path = root.join("data/logs/sakura-runtime.log");
    let mut config = test_config(path.clone());
    config.max_file_bytes = 180;
    let log = RuntimeLogService::start_with_config(config);
    for revision in 0..12 {
        assert!(log.submit(
            RuntimeLogEvent::rust(
                Severity::Info,
                "shell.test",
                "shell.test.rotation",
                "Rotation test event",
            )
            .attributes(json!({"revision": revision}))
        ));
    }
    log.drain_and_shutdown_for_test();
    assert!(path.exists());
    assert!(backup_path(&path, 1).exists());
    assert!(backup_path(&path, 2).exists());
    assert!(!backup_path(&path, 3).exists());
    for candidate in [&path, &backup_path(&path, 1), &backup_path(&path, 2)] {
        for line in fs::read_to_string(candidate).unwrap().lines() {
            assert!(line.len() + 1 <= 4096);
            assert!(line.starts_with('['));
            assert!(line.contains("[APP] [info] Rotation test event"));
        }
    }
    let _ = fs::remove_dir_all(root);
}

#[test]
fn wp_4l_01_queue_prefers_warning_and_counts_evicted_info() {
    let mut config = test_config(PathBuf::from("unused"));
    config.queue_capacity = 2;
    let inner = Arc::new(RuntimeLogInner {
        config,
        run_id: "test-run".to_string(),
        secrets: Vec::new(),
        state: Mutex::new(QueueState {
            records: VecDeque::new(),
            viewer_records: VecDeque::new(),
            next_sequence: 1,
            dropped: BTreeMap::new(),
            failed_files: Vec::new(),
            stopping: false,
            shutdown_deadline: None,
        }),
        wake: Condvar::new(),
        completion: Mutex::new(None),
        worker: Mutex::new(None),
        telemetry: Mutex::new(None),
    });
    let log = RuntimeLogService {
        inner: Arc::clone(&inner),
    };
    assert!(log.submit(RuntimeLogEvent::rust(
        Severity::Info,
        "test",
        "test.info.first",
        "Test info event",
    )));
    assert!(log.submit(RuntimeLogEvent::rust(
        Severity::Debug,
        "test",
        "test.info.second",
        "Test debug event",
    )));
    assert!(log.submit(RuntimeLogEvent::rust(
        Severity::Error,
        "test",
        "test.error.priority",
        "Test error event",
    )));
    let mut state = inner.state.lock().unwrap();
    assert_eq!(state.records.len(), 2);
    assert!(state
        .records
        .iter()
        .any(|pending| pending.severity == Severity::Error));
    assert_eq!(state.dropped.get("rust.info"), Some(&1));
    state.records.clear();
    drop(state);
    assert!(log.submit(RuntimeLogEvent::rust(
        Severity::Info,
        "test",
        "test.info.after_overload",
        "Test info event",
    )));
    let state = inner.state.lock().unwrap();
    assert_eq!(state.records.len(), 2);
    assert_eq!(
        state.records.front().unwrap().event,
        "runtime.log.records_dropped"
    );
    assert_eq!(
        json!(state.records.front().unwrap().fields),
        json!({"dropped_count": 1, "counts": {"rust.info": 1}})
    );
}

#[test]
fn wp_4l_01_concurrent_producers_receive_one_monotonic_sequence() {
    let root = temp_root("sequence");
    let path = root.join("data/logs/sakura-runtime.log");
    let mut config = test_config(path.clone());
    config.queue_capacity = 2048;
    let log = RuntimeLogService::start_with_config(config);
    let mut producers = Vec::new();
    for producer in 0..8 {
        let producer_log = log.clone();
        producers.push(thread::spawn(move || {
            for revision in 0..25 {
                assert!(producer_log.submit(
                    RuntimeLogEvent::rust(
                        Severity::Info,
                        "test.concurrent",
                        "test.concurrent.record",
                        "Concurrent test event",
                    )
                    .attributes(json!({"revision": producer * 25 + revision}))
                ));
            }
        }));
    }
    for producer in producers {
        producer.join().unwrap();
    }
    log.drain_and_shutdown_for_test();

    let records = fs::read_to_string(path)
        .unwrap()
        .lines()
        .map(str::to_string)
        .collect::<Vec<_>>();
    assert_eq!(records.len(), 200);
    assert!(records.iter().all(|line| line.starts_with('[')));
    assert!(records
        .iter()
        .all(|line| line.contains("[TEST] [info] Concurrent test event")));
    let _ = fs::remove_dir_all(root);
}

#[test]
fn wp_4l_01_writer_open_failure_does_not_block_submit_or_shutdown() {
    let root = temp_root("write-failure");
    fs::create_dir_all(&root).unwrap();
    let blocker = root.join("blocked");
    fs::write(&blocker, b"not a directory").unwrap();
    let path = blocker.join("sakura-runtime.log");
    let log = RuntimeLogService::start_with_config(test_config(path));
    assert!(log.submit(RuntimeLogEvent::rust(
        Severity::Error,
        "test.failure",
        "test.failure.write",
        "Writer failure test event",
    )));
    log.drain_and_shutdown_for_test();
    assert_eq!(fs::read(&blocker).unwrap(), b"not a directory");
    let snapshot = log.viewer_snapshot(None).unwrap();
    let failures: Vec<_> = snapshot
        .records
        .iter()
        .filter(|record| {
            record
                .details
                .iter()
                .any(|detail| detail.value.contains("RUNTIME_LOG_WRITE_FAILED"))
        })
        .collect();
    assert_eq!(failures.len(), 1);
    assert!(failures[0]
        .details
        .iter()
        .any(|detail| detail.value.contains("blocked") && detail.value.contains("os error")));
    let _ = fs::remove_dir_all(root);
}

#[test]
fn wp_5_06_viewer_ring_reports_reset_and_preserves_tts_scopes() {
    let root = temp_root("viewer-ring");
    let mut config = test_config(root.join("runtime.log"));
    config.queue_capacity = 2048;
    let log = RuntimeLogService::start_with_config(config);
    for index in 0..=RUNTIME_LOG_VIEWER_CAPACITY {
        assert!(log.submit(
            RuntimeLogEvent::rust(Severity::Info, "shell", "shell.started", "ignored",)
                .attributes(json!({"revision": index}))
        ));
    }
    assert!(log.submit(RuntimeLogEvent::rust(
        Severity::Info,
        "tts",
        "tts.synthesis.finished",
        "ignored",
    )));

    let initial = log.viewer_snapshot(None).unwrap();
    assert_eq!(initial.records.len(), RUNTIME_LOG_VIEWER_CAPACITY);
    assert_eq!(initial.records.last().unwrap().scopes, ["tts"]);
    let reset = log.viewer_snapshot(Some(1)).unwrap();
    assert!(reset.reset_required);
    assert_eq!(reset.records.len(), RUNTIME_LOG_VIEWER_CAPACITY);
    let incremental = log
        .viewer_snapshot(Some(initial.latest_sequence.saturating_sub(1)))
        .unwrap();
    assert!(!incremental.reset_required);
    assert_eq!(incremental.records.len(), 1);
    log.drain_and_shutdown_for_test();
    let _ = fs::remove_dir_all(root);
}

#[test]
fn wp_5_06_core_and_webview_preserve_free_fields_and_hide_internal_context() {
    let dir = temp_root("free-fields");
    let path = dir.join("sakura-runtime.log");
    let log = RuntimeLogService::start_with_config(test_config(path.clone()));
    let ctx = CoreLogContext {
        generation_id: "generation-one".into(),
        generation_number: 1,
        core_pid: 42,
    };
    let windows = r"C:\Users\alice\模型.bin";
    let url = "https://example.org/数据?q=1";
    for id in [None, Some(" "), Some("排查 / 17")] {
        let mut wire = json!({"severity":"info", "channel":"新模块", "event":"module.ready", "message":"资源已载入"});
        if let Some(id) = id {
            wire["operation_id"] = json!(id);
        }
        assert!(log.submit_core_bridge(&wire.to_string(), &ctx).unwrap());
    }
    let entry = serde_json::from_value(json!({
        "event":"future.custom.event","message":"无法读取配置","operationId":"",
        "future":42, "fields":{"路径":windows, "url":url, "prompt_tokens":23, "secret_key":"private-secret",
        "error":"缺少文件", "auth_url":"https://user:pass@example.org", "authorization":"Bearer private-bearer"}
    })).unwrap();
    assert!(log.submit(log.prepare_webview("main", entry)));
    log.drain_and_shutdown_for_test();
    let snapshot = log.viewer_snapshot(None).unwrap();
    for row in &snapshot.records[..2] {
        assert!(row.details.is_empty());
        assert!(row.correlation_id.is_none());
    }
    assert_eq!(
        snapshot.records[2].correlation_id.as_deref(),
        Some("排查 / 17")
    );
    let row = &snapshot.records[3];
    assert_eq!(row.message, "无法读取配置");
    assert_eq!(row.event_code, "future.custom.event");
    for (label, value) in [
        ("路径", windows),
        ("url", url),
        ("future", "42"),
        ("secret_key", "[REDACTED]"),
        ("prompt_tokens", "23"),
    ] {
        assert!(row
            .details
            .iter()
            .any(|d| d.label == label && d.value == value));
    }
    let disk = fs::read_to_string(path).unwrap();
    for value in [
        windows,
        url,
        "future=42",
        "core_pid=42",
        "generation_id=generation-one",
        "资源已载入",
        "error=缺少文件",
    ] {
        assert!(disk.contains(value));
    }
    for value in ["private-secret", "private-bearer", "user:pass"] {
        assert!(!disk.contains(value));
    }
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn wp_4l_01_unified_real_core_plugins_and_webview_share_writer_and_snapshot() {
    let root = temp_root("unified-real-processes");
    let repo = Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap()
        .parent()
        .unwrap();
    let python = repo.join(if cfg!(windows) {
        "runtime/python.exe"
    } else {
        "runtime/bin/python"
    });
    let result = std::process::Command::new(python)
        .current_dir(repo)
        .args(["-I", "-X", "utf8"])
        .arg("-c")
        .arg(include_str!(
            "../../../../tests/fixtures/runtime_v2/unified_logging_producer.py"
        ))
        .arg(root.join("fixture"))
        .arg(repo)
        .output()
        .unwrap();
    assert!(
        result.status.success(),
        "fixture failed: {}",
        String::from_utf8_lossy(&result.stderr)
    );
    let bridge_output = String::from_utf8(result.stderr).unwrap();
    let bridge_records: Vec<_> = bridge_output
        .lines()
        .filter_map(|line| line.strip_prefix(CORE_BRIDGE_PREFIX))
        .collect();
    let path = root.join("logs/sakura-runtime.log");
    let mut config = test_config(path.clone());
    // This projection fixture replays a complete startup burst synchronously.
    // Queue saturation has separate tests; reserve space for this batch and two local events.
    config.queue_capacity = bridge_records.len() + 2;
    let log = RuntimeLogService::start_with_config(config);
    let context = CoreLogContext {
        generation_id: "generation-unified-test".into(),
        generation_number: 1,
        core_pid: 42,
    };
    for record in bridge_records {
        assert!(log.submit_core_bridge(record, &context).unwrap());
    }
    log.submit(RuntimeLogEvent::message(
        Severity::Info,
        "app",
        "宿主运行正常",
        json!({"count": 1}),
    ));
    let entry = serde_json::from_value(
        json!({"level":"info", "event":"runtime.message", "message":"前端运行正常",
            "fields":{"window_label":"forged", "count":2}}),
    )
    .unwrap();
    log.submit(log.prepare_webview("settings", entry));
    let snapshot = log.viewer_snapshot(None).unwrap();
    assert_eq!(snapshot.schema_version, 3);
    assert!(snapshot
        .records
        .windows(2)
        .all(|pair| pair[0].sequence < pair[1].sequence));
    for id in ["fixture.one", "fixture.two"] {
        let records: Vec<_> = snapshot
            .records
            .iter()
            .filter(|r| r.plugin_id.as_deref() == Some(id))
            .collect();
        assert!(records
            .iter()
            .any(|record| record.message == "插件资源加载完成"));
        assert!(records.iter().any(|r| r.event_code == "plugin.loaded"));
        assert!(records
            .iter()
            .all(|r| r.plugin_name.as_deref() == Some("日志示例")));
        assert!(records
            .iter()
            .all(|r| r.source == "plugin" && r.scopes == ["plugins"]));
    }
    let frontend = snapshot
        .records
        .iter()
        .find(|r| r.source == "webview")
        .unwrap();
    assert!(frontend
        .details
        .iter()
        .any(|d| d.label == "window_label" && d.value == "settings"));
    log.drain_and_shutdown_for_test();
    let software = fs::read_to_string(&path).unwrap();
    let plugins = fs::read_to_string(path.with_file_name("sakura-plugins.log")).unwrap();
    assert!(software.contains("Core 资源加载完成") && software.contains("前端运行正常"));
    assert!(!software.contains("插件资源加载完成"));
    assert!(plugins.contains("插件资源加载完成") && plugins.contains("插件清理完成"));
    assert!(plugins.contains("fixture.one") && plugins.contains("fixture.two"));
    let _ = fs::remove_dir_all(root);
}

#[test]
fn wp_4l_02_appends_one_bounded_utf8_line_to_an_existing_log() {
    let dir = temp_root("append");
    fs::create_dir_all(&dir).unwrap();
    let path = dir.join("sakura-runtime.log");
    fs::write(&path, "上次运行\n").unwrap();
    let log = RuntimeLogService::start(path.clone());
    log.submit(RuntimeLogEvent::message(
        Severity::Error,
        "app",
        "加载失败\n请检查文件",
        json!({"exception_stack": format!("token=private-value\n{}", "异常栈\n".repeat(5000))}),
    ));
    log.drain_and_shutdown_for_test();
    let contents = fs::read_to_string(path).unwrap();
    let lines: Vec<_> = contents.lines().collect();
    assert_eq!(lines.len(), 2);
    assert_eq!(lines[0], "上次运行");
    assert!(lines[1].contains(r"加载失败\n请检查文件"));
    assert!(lines[1].ends_with('…'));
    assert!(lines[1].len() < PRODUCTION_MAX_RECORD_BYTES);
    assert!(!contents.contains("private-value"));
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn restart_recovers_both_active_tails_and_continues_sequence() {
    let dir = temp_root("restart-viewer");
    fs::create_dir_all(&dir).unwrap();
    let path = dir.join("sakura-runtime.log");
    let old = (0..220).map(|i| format!(
        "[2026-12-01 23:59:59] [APP] [info] previous {i} │ source=core event=runtime.message channel=app generation_id=old core_pid=42 generation_number=3\n"
    )).collect::<String>();
    fs::write(&path, old + "broken tail\n").unwrap();
    fs::write(dir.join("sakura-plugins.log"),
        "[2026-12-02 00:00:01] [PLUGIN] [error] failed │ source=plugin event=test.failed channel=plugin plugin_id=test plugin_name=Test Plugin core_pid=42 diagnostic=disk full\n").unwrap();
    let log = RuntimeLogService::start(path);
    let before = log.viewer_snapshot(None).unwrap();
    assert_eq!(before.records.len(), 200);
    assert_eq!(before.records[0].message, "previous 21");
    assert!(before
        .records
        .iter()
        .take(199)
        .all(|r| r.details.is_empty()));
    let plugin = &before.records[199];
    assert_eq!(plugin.scopes, ["plugins"]);
    assert_eq!(plugin.plugin_id.as_deref(), Some("test"));
    assert_eq!(plugin.plugin_name.as_deref(), Some("Test Plugin"));
    assert_eq!(plugin.details.len(), 1);
    assert_eq!(plugin.details[0].value, "disk full");
    log.submit(RuntimeLogEvent::message(
        Severity::Info,
        "app",
        "new",
        json!({}),
    ));
    let live = log.viewer_snapshot(Some(before.latest_sequence)).unwrap();
    assert_eq!(live.records.len(), 1);
    assert_eq!(live.records[0].timestamp.len(), 19);
    assert_eq!(live.records[0].message, "new");
    log.drain_and_shutdown_for_test();
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn history_skips_partial_first_line_even_when_it_looks_like_a_record() {
    let dir = temp_root("partial-history");
    fs::create_dir_all(&dir).unwrap();
    let path = dir.join("sakura-runtime.log");
    let fake = "[2026-12-02 10:00:00] [APP] [info] partial\n";
    let real = "[2026-12-02 10:00:01] [APP] [info] whole\n";
    // The last 8192 bytes start exactly at the misleading header inside a longer line.
    let padding = "\n".repeat(8192 - fake.len() - real.len());
    fs::write(&path, format!("prefix{fake}{padding}{real}")).unwrap();
    let records = writer::read_recent_records(&path);
    assert_eq!(records.len(), 1);
    assert_eq!(records[0].message, "whole");
    fs::remove_dir_all(dir).unwrap();
}
