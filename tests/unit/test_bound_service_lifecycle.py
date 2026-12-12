from __future__ import annotations

import threading
from pathlib import Path

import psutil
import pytest

from app.plugins.inventory import PluginInventory
from app.plugins.runtime_v4 import PluginRuntimeError, PluginRuntimeManager
from app.storage.runtime_roots import RuntimeRoots


PLUGIN = "fixture.bound-lifecycle"
SERVICE = "fixture.bound-lifecycle.service"


def _manager(tmp_path: Path, *, plugin_ids=(PLUGIN,)) -> PluginRuntimeManager:
    distribution = tmp_path / "distribution"
    user = tmp_path / "user"
    user.mkdir()
    for plugin_id in plugin_ids:
        plugin = distribution / "plugins" / "builtin" / plugin_id
        plugin.mkdir(parents=True)
        (plugin / "plugin.yaml").write_text(
            f"api: 4\nid: {plugin_id}\nname: Bound lifecycle\nversion: 1.0.0\n"
            f"entry: plugin:Plugin\nprovides: [{plugin_id}.service]\nrequires: []\n", encoding="utf-8",
        )
        (plugin / "plugin.py").write_text(
            f'''
import os
import subprocess
import sys

class Service:
    def child(self):
        child = subprocess.Popen([sys.executable, "-c", "import threading; threading.Event().wait()"])
        return child.pid
    def crash(self):
        os._exit(9)
    def ping(self):
        return "ready"

class Plugin:
    def setup(self, context):
        context.provide("{plugin_id}.service", Service(), exports=("child", "crash", "ping"))
''', encoding="utf-8",
        )
    roots = RuntimeRoots(distribution, user)
    return PluginRuntimeManager(roots, "bound-lifecycle-test", PluginInventory(roots).scan().runtime_specs)


@pytest.mark.parametrize("first_operation", ["disable", "close"])
def test_manager_close_waits_for_cleanup_already_started_elsewhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_operation: str,
) -> None:
    manager = _manager(tmp_path)
    entered = threading.Event()
    release = threading.Event()
    observed = threading.Event()
    waiting = threading.Event()
    closed = threading.Event()
    errors = []
    workers = []
    child = None
    try:
        manager.start()
        process = manager._records[PLUGIN].process
        child = psutil.Process(manager.call_service(SERVICE, "child"))
        cleanup = process._close_owned_process
        wait = process.wait_for_cleanup

        def gated_cleanup(*args):
            entered.set()
            assert release.wait(5)
            cleanup(*args)

        def observed_wait(*, deadline=None):
            waiting.set()
            observed.set()
            wait(deadline=deadline)

        def invoke(operation, *, final=False):
            try:
                operation()
            except BaseException as error:
                errors.append(error)
            finally:
                if final:
                    closed.set()
                    observed.set()

        monkeypatch.setattr(process, "_close_owned_process", gated_cleanup)
        monkeypatch.setattr(process, "wait_for_cleanup", observed_wait)
        first = manager.close if first_operation == "close" else lambda: manager.set_enabled(PLUGIN, False)
        worker = threading.Thread(target=invoke, args=(first,))
        workers.append(worker)
        worker.start()
        assert entered.wait(2)
        assert PLUGIN in manager._draining_processes
        with pytest.raises(PluginRuntimeError) as timed_out:
            wait(deadline=0)
        assert timed_out.value.code == "PLUGIN_CLEANUP_FAILED"
        assert isinstance(timed_out.value.__cause__, TimeoutError)
        worker = threading.Thread(target=invoke, args=(manager.close,), kwargs={"final": True})
        workers.append(worker)
        worker.start()
        assert observed.wait(2)
        assert waiting.is_set(), "Core close must join an in-flight plugin cleanup"
        assert not closed.is_set()
        assert child.is_running()
        release.set()
        for worker in workers:
            worker.join(3)
            assert not worker.is_alive()
        assert errors == []
        assert process._cleanup_complete.is_set()
        assert process._process.poll() is not None
        assert manager._draining_processes == {}
        child.wait(timeout=3)
    finally:
        release.set()
        for worker in workers:
            worker.join(3)
        manager.close()
        if child is not None:
            try:
                child.kill()
                child.wait(timeout=3)
            except psutil.NoSuchProcess:
                pass


def test_manager_close_finishes_other_plugins_before_reporting_cleanup_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _manager(tmp_path, plugin_ids=(PLUGIN, "fixture.other"))
    processes = []
    child = None
    failure = OSError("fixture cleanup failure after process exit")
    try:
        manager.start()
        failed_id = manager._activation_order[-1]
        healthy_id = manager._activation_order[0]
        failed = manager._records[failed_id].process
        healthy = manager._records[healthy_id].process
        processes = [failed, healthy]
        child = psutil.Process(manager.call_service(f"{healthy_id}.service", "child"))
        cleanup = failed._close_owned_process

        def failed_cleanup(*args):
            cleanup(*args)
            raise failure

        monkeypatch.setattr(failed, "_close_owned_process", failed_cleanup)
        with pytest.raises(PluginRuntimeError, match="PLUGIN_CLEANUP_FAILED") as raised:
            manager.close()
        assert raised.value.__cause__ is failure
        assert healthy._cleanup_complete.is_set()
        assert healthy._process.poll() is not None
        child.wait(timeout=3)
        assert set(manager._draining_processes) == {failed_id}
        assert manager._draining_processes[failed_id].process is failed
        with pytest.raises(PluginRuntimeError, match="PLUGIN_CLEANUP_FAILED") as repeated:
            manager.close()
        assert repeated.value.__cause__ is failure
    finally:
        for process in processes:
            try:
                process.close()
            except PluginRuntimeError:
                pass
        if child is not None:
            try:
                child.kill()
                child.wait(timeout=3)
            except psutil.NoSuchProcess:
                pass


@pytest.mark.parametrize("source", ["process_exit", "manager_close"])
def test_repeated_stop_waits_for_removed_process_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str,
) -> None:
    manager = _manager(tmp_path)
    cleanup_entered = threading.Event()
    release_cleanup = threading.Event()
    wait_entered = threading.Event()
    stopped = threading.Event()
    observed = threading.Event()
    errors = []
    closing_thread = None
    stopping_thread = None
    child = None
    scopes_cleared = []
    try:
        manager.start()
        process = manager._records[PLUGIN].process
        assert process is not None
        child = psutil.Process(manager.call_service(SERVICE, "child"))
        original_clear = manager._clear_plugin_scope

        def clear_scope(plugin_id, scope_id=None):
            scopes_cleared.append(plugin_id)
            original_clear(plugin_id, scope_id)

        monkeypatch.setattr(manager, "_clear_plugin_scope", clear_scope)
        method = "_terminate_failed_process" if source == "process_exit" else "_close_owned_process"
        original_cleanup = getattr(process, method)

        def gated_cleanup(*args, **kwargs):
            cleanup_entered.set()
            assert release_cleanup.wait(5)
            return original_cleanup(*args, **kwargs)

        original_wait = process.wait_for_cleanup

        def observed_wait(*, deadline=None):
            wait_entered.set()
            observed.set()
            original_wait(deadline=deadline)

        monkeypatch.setattr(process, method, gated_cleanup)
        monkeypatch.setattr(process, "wait_for_cleanup", observed_wait, raising=False)
        if source == "process_exit":
            with pytest.raises(PluginRuntimeError):
                manager.call_service(SERVICE, "crash")
        else:
            closing_thread = threading.Thread(target=manager.close)
            closing_thread.start()
        assert cleanup_entered.wait(3)
        with pytest.raises(PluginRuntimeError):
            manager.service_identity(SERVICE)

        def stop_again():
            try:
                manager._stop_process(PLUGIN, reason="TEST_STOP", failed=True)
            except BaseException as error:
                errors.append(error)
            finally:
                stopped.set()
                observed.set()

        stopping_thread = threading.Thread(target=stop_again)
        stopping_thread.start()
        assert observed.wait(2)
        assert wait_entered.is_set(), "service removal must not be treated as process cleanup completion"
        assert not stopped.is_set()
        assert scopes_cleared == []
        assert child.is_running()
        release_cleanup.set()
        assert stopped.wait(3)
        assert errors == []
        assert process._process.poll() is not None
        child.wait(timeout=3)
    finally:
        release_cleanup.set()
        if stopping_thread is not None:
            stopping_thread.join(3)
        if closing_thread is not None:
            closing_thread.join(3)
        manager.close()
        if child is not None:
            try:
                child.kill()
                child.wait(timeout=3)
            except psutil.NoSuchProcess:
                pass


def test_old_exit_tail_preserves_reloaded_scopes_and_consumers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    consumer_id = "fixture.bound-consumer"
    consumer_service = "fixture.bound-consumer.service"
    host_service = "sakura.host.fixture_registration"
    distribution = tmp_path / "distribution"
    user = tmp_path / "user"
    user.mkdir()
    for plugin_id, service_key, dependencies in (
        (PLUGIN, SERVICE, [host_service]),
        (consumer_id, consumer_service, [host_service, SERVICE]),
    ):
        plugin = distribution / "plugins" / "builtin" / plugin_id
        plugin.mkdir(parents=True)
        (plugin / "plugin.yaml").write_text(
            f"api: 4\nid: {plugin_id}\nname: Exit tail fixture\nversion: 1.0.0\n"
            f"entry: plugin:Plugin\nprovides: [{service_key}]\n"
            f"requires: [{', '.join(dependencies)}]\n", encoding="utf-8",
        )
        (plugin / "plugin.py").write_text(
            f'''
import os

class Service:
    def crash(self):
        os._exit(9)
    def ping(self):
        return "ready"

class Plugin:
    def setup(self, context):
        context.get("{host_service}").register(context.plugin_id)
        context.provide("{service_key}", Service(), exports=("crash", "ping"))
''', encoding="utf-8",
        )

    class Registrations:
        def __init__(self):
            self.active = {}
            self.sequence = 0

        def register(self, plugin_id):
            self.sequence += 1
            registration_id = f"registration-{self.sequence}"
            self.active[registration_id] = plugin_id
            return {"registrationId": registration_id}

        def unregister(self, registration_id):
            self.active.pop(registration_id, None)

    roots = RuntimeRoots(distribution, user)
    manager = PluginRuntimeManager(
        roots, "exit-tail-test", PluginInventory(roots).scan().runtime_specs,
    )
    registrations = Registrations()
    manager.install_host_service(host_service, registrations, exports=("register", "unregister"))
    cleanup_done = threading.Event()
    release_tail = threading.Event()
    tail_done = threading.Event()
    try:
        manager.start()
        old_provider = manager._records[PLUGIN].process
        old_consumer = manager._records[consumer_id].process
        assert old_provider is not None and old_consumer is not None
        original_cleanup = old_provider.terminate_after_transport_failure
        original_exit = old_provider._on_exit

        def gate_exit_tail():
            original_cleanup()
            cleanup_done.set()
            assert release_tail.wait(8)

        def observe_exit(*args):
            try:
                original_exit(*args)
            finally:
                tail_done.set()

        monkeypatch.setattr(old_provider, "terminate_after_transport_failure", gate_exit_tail)
        monkeypatch.setattr(old_provider, "_on_exit", observe_exit)
        with pytest.raises(PluginRuntimeError):
            manager.call_service(SERVICE, "crash")
        assert cleanup_done.wait(3)
        manager.reload_plugin(PLUGIN)
        replacement_provider = manager._records[PLUGIN].process
        replacement_consumer = manager._records[consumer_id].process
        assert replacement_provider is not None and replacement_provider is not old_provider
        assert replacement_consumer is not None and replacement_consumer is not old_consumer
        replacement_registrations = dict(registrations.active)
        assert sorted(replacement_registrations.values()) == sorted([PLUGIN, consumer_id])

        release_tail.set()
        assert tail_done.wait(3)
        assert registrations.active == replacement_registrations
        assert manager._records[PLUGIN].process is replacement_provider
        assert manager._records[consumer_id].process is replacement_consumer
        assert manager.call_service(SERVICE, "ping") == "ready"
        assert manager.call_service(consumer_service, "ping") == "ready"
    finally:
        release_tail.set()
        manager.close()


@pytest.mark.parametrize("source", ["close", "transport_failure", "process_exit"])
def test_cleanup_failure_wakes_waiters_and_blocks_same_id_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str,
) -> None:
    from app.core import runtime_log

    manager = _manager(tmp_path)
    process = None
    child = None
    original_close_job = None
    failure = OSError("fixture cleanup I/O failure")
    error_logged = threading.Event()
    original_log = runtime_log.log_event

    def log_cleanup(*args, **kwargs):
        original_log(*args, **kwargs)
        if kwargs.get("event") == "plugin.cleanup.failed":
            error_logged.set()

    try:
        manager.start()
        process = manager._records[PLUGIN].process
        child = psutil.Process(manager.call_service(SERVICE, "child"))
        original_close_job = process._close_windows_job

        def failed_cleanup():
            raise failure

        monkeypatch.setattr(process, "_close_windows_job", failed_cleanup)
        monkeypatch.setattr(runtime_log, "log_event", log_cleanup)
        if source == "process_exit":
            with pytest.raises(PluginRuntimeError):
                manager.call_service(SERVICE, "crash")
            assert error_logged.wait(2)
        elif source == "transport_failure":
            with pytest.raises(PluginRuntimeError, match="PLUGIN_CLEANUP_FAILED") as raised:
                process.terminate_after_transport_failure()
            assert raised.value.__cause__ is failure

        with pytest.raises(PluginRuntimeError, match="PLUGIN_CLEANUP_FAILED") as raised:
            manager.set_enabled(PLUGIN, False)
        assert raised.value.__cause__ is failure
        assert process._cleanup_complete.is_set()
        with pytest.raises(PluginRuntimeError, match="PLUGIN_CLEANUP_FAILED") as waiter:
            process.wait_for_cleanup()
        assert waiter.value.__cause__ is failure
        with pytest.raises(PluginRuntimeError, match="PLUGIN_CLEANUP_FAILED"):
            process.close()
        assert manager._draining_processes[PLUGIN].process is process
        state = manager.set_enabled(PLUGIN, True)["plugins"][0]
        assert state["state"] == "failed"
        assert state["reasonCode"] == "PLUGIN_CLEANUP_FAILED"
        assert str(failure) in state["diagnostics"]["exception_stack"]
        assert manager._records[PLUGIN].process is None
        with pytest.raises(PluginRuntimeError, match="PLUGIN_CLEANUP_FAILED"):
            manager.reload_plugin(PLUGIN)
        assert manager._draining_processes[PLUGIN].process is process
    finally:
        if original_close_job is not None:
            original_close_job()
        if child is not None:
            try:
                child.kill()
                child.wait(timeout=3)
            except psutil.NoSuchProcess:
                pass
        if process is not None and process._process is not None:
            if process._process.poll() is None:
                process._process.kill()
            process._process.wait(timeout=3)
            if process._peer is not None:
                process._peer.close()
            for stream in (process._process.stdin, process._process.stdout):
                if stream is not None:
                    stream.close()
        try:
            manager.close()
        except PluginRuntimeError as error:
            assert error.code == "PLUGIN_CLEANUP_FAILED"
