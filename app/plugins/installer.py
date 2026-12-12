"""Local ZIP/folder installation for trusted Plugin API v4 code."""

from __future__ import annotations

import os
import re
import shutil
import stat
import tempfile
import time
import unicodedata
import zipfile
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Iterator

import yaml

from app.plugins.app_compatibility import app_version_reason
from app.plugins.dependencies import PluginDependencyError, PluginDependencyRoots
from app.plugins.models import PLUGIN_API_V4_VERSION, PLUGIN_RUNTIME_MODES, PluginSpec
from app.plugins.inventory import PluginDesiredStateStore, PluginInventory
from app.plugins.visuals import visual_capabilities_from_manifest
from app.storage.atomic import atomic_write_text
from app.storage.paths import StoragePaths, sanitize_directory_component
from app.storage.runtime_roots import RuntimeRoots, coerce_runtime_roots


_PLUGIN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_SERVICE_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,199}$")
_PYTHON_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_INVALID_COMPONENT = re.compile(r'[<>:"\\|?*\x00-\x1f]')
_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{index}" for index in range(1, 10)),
    *(f"LPT{index}" for index in range(1, 10)),
}
_RETRYABLE_WINERRORS = {5, 32}
_IO_RETRY_ATTEMPTS = 5
_IO_RETRY_INITIAL_DELAY_SECONDS = 0.05
_MISSING = object()


class PluginInstallError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class InstalledPlugin:
    plugin_id: str
    code_dir: Path
    config_before: str | None
    install_id: str = ""


@dataclass(frozen=True)
class PendingPluginRemoval:
    plugin_id: str | None
    code_dir: Path
    quarantine_dir: Path
    config_before: str | None
    install_id: str = ""
    dependency_dir: Path | None = None
    dependency_quarantine_dir: Path | None = None


class LocalPluginInstaller:
    """Install code without importing it; runtime activation remains explicit."""

    def __init__(self, roots: RuntimeRoots | Path) -> None:
        self._roots = coerce_runtime_roots(roots)
        self._user_root = self._roots.user_root
        self._paths = StoragePaths(self._user_root)
        self._dependencies = PluginDependencyRoots(self._user_root, distribution_root=self._roots.distribution_root)

    def install(
        self, source: Path, source_kind: str, *,
        expected: tuple[str, str] | None = None,
        initial_enabled: bool = False,
        expected_plugin_id: str | None = None,
    ) -> InstalledPlugin:
        with self.prepare_package(source, source_kind, expected=expected) as spec:
            if expected_plugin_id is not None and spec.plugin_id != expected_plugin_id:
                raise PluginInstallError("PLUGIN_PACKAGE_IDENTITY_MISMATCH")
            with self.prepare_installation(spec) as prepared:
                return self.install_prepared(spec, prepared, initial_enabled=initial_enabled)

    @contextmanager
    def prepare_package(self, source: Path, source_kind: str, *, expected: tuple[str, str] | None = None):
        source_path = Path(source)
        if not source_path.is_absolute():
            raise PluginInstallError("PLUGIN_INSTALL_SOURCE_INVALID")
        try:
            if self._unsafe_node(source_path):
                raise PluginInstallError("PLUGIN_INSTALL_SYMLINK_FORBIDDEN")
            source_path = source_path.resolve()
            if source_kind == "folder":
                if not source_path.is_dir():
                    raise PluginInstallError("PLUGIN_INSTALL_SOURCE_INVALID")
            elif source_kind == "zip":
                if not source_path.is_file() or source_path.suffix.casefold() != ".zip":
                    raise PluginInstallError("PLUGIN_INSTALL_SOURCE_INVALID")
            else:
                raise PluginInstallError("PLUGIN_INSTALL_SOURCE_INVALID")
        except OSError as error:
            raise PluginInstallError("PLUGIN_INSTALL_SOURCE_INVALID") from error

        destination = self._paths.user_plugins_dir
        destination.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".package-", dir=destination))
        try:
            payload = staging / "payload"
            if source_kind == "zip":
                payload.mkdir()
                self._extract_zip(source_path, payload)
                plugin_root = self._payload_root(payload)
            else:
                plugin_root = self._payload_root(source_path)
                copied = staging / "folder"
                self._copy_folder(plugin_root, copied)
                plugin_root = copied

            spec = self._validated_spec(plugin_root)
            if expected is not None and (spec.plugin_id, spec.version) != expected:
                raise PluginInstallError("PLUGIN_PACKAGE_IDENTITY_MISMATCH")
            yield spec
        except (OSError, UnicodeDecodeError, yaml.YAMLError, zipfile.BadZipFile, NotImplementedError) as error:
            raise PluginInstallError("PLUGIN_INSTALL_IO_FAILED") from error
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def install_prepared(self, spec: PluginSpec, prepared: Path, *, initial_enabled: bool = False) -> InstalledPlugin:
        plugin_root = prepared / "new-code"
        destination = self._paths.user_plugins_dir
        staging = Path(tempfile.mkdtemp(prefix=".install-", dir=destination))
        promoted: Path | None = None
        config_before: str | None | object = _MISSING
        state_reserved = False
        dependency_promoted = False
        dependency_backup: Path | None = None
        rollback_error: PluginInstallError | None = None
        completed = False
        try:
            self._reject_conflicts(spec)
            config_before = self._read_config_text()
            target = destination / sanitize_directory_component(spec.plugin_id)
            if target.exists() or any(
                child.name.casefold() == target.name.casefold()
                for child in destination.iterdir()
                if child != staging
            ):
                raise PluginInstallError("PLUGIN_ID_CONFLICT")
            self._write_enabled_override(spec.plugin_id, initial_enabled)
            state_reserved = True
            dependency_target = self._paths.plugin_dependency_root_for(spec.plugin_id)
            if dependency_target.exists():
                backup = staging / "previous-dependencies"
                self._replace_path(dependency_target, backup)
                dependency_backup = backup
            if (prepared / "new-dependencies").exists():
                dependency_target.parent.mkdir(parents=True, exist_ok=True)
                self._replace_path(prepared / "new-dependencies", dependency_target)
                dependency_promoted = True
            self._replace_path(plugin_root, target)
            promoted = target
            assert config_before is None or isinstance(config_before, str)
            record = next(
                (
                    item
                    for item in PluginInventory(self._roots).scan().records
                    if item.source == "user" and item.directory_name == target.name
                ),
                None,
            )
            completed = True
            return InstalledPlugin(
                spec.plugin_id,
                target,
                config_before,
                record.install_id if record is not None else "",
            )
        except PluginInstallError:
            raise
        except PluginDependencyError as error:
            raise PluginInstallError(error.code) from error
        except (
            OSError,
            UnicodeDecodeError,
            yaml.YAMLError,
            zipfile.BadZipFile,
            NotImplementedError,
        ) as error:
            raise PluginInstallError("PLUGIN_INSTALL_IO_FAILED") from error
        finally:
            if not completed and state_reserved:
                code_removed = promoted is None
                if promoted is not None:
                    try:
                        self._remove_tree_checked(
                            promoted,
                            "PLUGIN_INSTALL_ROLLBACK_FAILED",
                        )
                        code_removed = True
                    except PluginInstallError as error:
                        rollback_error = error
                if code_removed and config_before is not _MISSING:
                    try:
                        assert config_before is None or isinstance(config_before, str)
                        self._restore_config_text(config_before)
                    except PluginInstallError as error:
                        rollback_error = PluginInstallError(
                            "PLUGIN_INSTALL_ROLLBACK_FAILED"
                        )
                if dependency_promoted:
                    try:
                        self._dependencies.remove(spec.plugin_id)
                    except OSError:
                        rollback_error = PluginInstallError("PLUGIN_INSTALL_ROLLBACK_FAILED")
                if dependency_backup is not None:
                    try:
                        self._replace_path(dependency_backup, dependency_target)
                        dependency_backup = None
                    except OSError:
                        rollback_error = PluginInstallError("PLUGIN_INSTALL_ROLLBACK_FAILED")
            if completed or dependency_backup is None:
                shutil.rmtree(staging, ignore_errors=True)
            if rollback_error is not None:
                raise rollback_error

    @contextmanager
    def prepare_installation(self, spec: PluginSpec):
        """旧插件继续运行，候选代码和依赖准备完成后才交给调用方切换。"""
        plugin_id, root = spec.plugin_id, spec.plugin_root
        parent = self._paths.user_plugins_dir
        transaction = parent / f".update-{plugin_id}--{uuid.uuid4().hex}"
        transaction.mkdir()
        try:
            with self._dependencies.prepare(plugin_id, root) as dependencies:
                os.replace(root, transaction / "new-code")
                if dependencies is not None:
                    os.replace(dependencies, transaction / "new-dependencies")
                yield transaction
        except PluginDependencyError as error:
            raise PluginInstallError(error.code) from error
        finally:
            # 已开始切换的目录由事务恢复负责，不能在退出时删掉旧版。
            if not (transaction / "transaction.json").exists():
                shutil.rmtree(transaction, ignore_errors=True)

    def uninstall(self, install_id: str) -> None:
        pending = self.begin_uninstall(install_id)
        self.commit_uninstall(pending)

    def begin_uninstall(self, identity: str, *, expected_plugin_id: str | None = None) -> PendingPluginRemoval:
        inventory = PluginInventory(self._roots).scan()
        record = inventory.record(identity)
        if record is None:
            raise PluginInstallError("PLUGIN_NOT_FOUND")
        if record.source != "user":
            raise PluginInstallError("BUNDLED_PLUGIN_LOCKED")
        if expected_plugin_id is not None and (
            record.plugin_id not in {None, expected_plugin_id}
            or (record.plugin_id is None and record.directory_name != sanitize_directory_component(expected_plugin_id))
        ):
            raise PluginInstallError("PLUGIN_ID_CONFLICT")
        plugin_id = record.plugin_id or expected_plugin_id
        shared = plugin_id is not None and any(
            item.plugin_id == plugin_id and item.install_id != record.install_id
            for item in inventory.records
        )
        user_root = self._paths.user_plugins_dir.resolve()
        code_dir = self._paths.user_plugins_dir / record.directory_name
        if expected_plugin_id is not None and self._unsafe_node(code_dir):
            raise PluginInstallError("PLUGIN_INSTALL_SYMLINK_FORBIDDEN")
        code_dir = code_dir.resolve()
        if code_dir.parent != user_root:
            raise PluginInstallError("PLUGIN_INSTALL_LAYOUT_INVALID")

        config_before = self._read_config_text()
        quarantine_root = Path(tempfile.mkdtemp(prefix=".uninstall-", dir=user_root))
        quarantine = quarantine_root / "code"
        dependency_dir = (
            self._paths.plugin_dependency_root_for(plugin_id)
            if plugin_id is not None and not shared
            else None
        )
        dependency_quarantine = quarantine_root / "dependencies"
        try:
            self._replace_path(code_dir, quarantine)
            if dependency_dir is not None and dependency_dir.exists():
                self._replace_path(dependency_dir, dependency_quarantine)
        except OSError as error:
            code_restored = not quarantine.exists() or code_dir.exists()
            if quarantine.exists() and not code_dir.exists():
                try:
                    self._replace_path(quarantine, code_dir)
                except OSError:
                    code_restored = False
                else:
                    code_restored = True
            if code_restored:
                shutil.rmtree(quarantine_root, ignore_errors=True)
                raise PluginInstallError("PLUGIN_UNINSTALL_FAILED") from error
            raise PluginInstallError("PLUGIN_UNINSTALL_ROLLBACK_FAILED") from error
        try:
            if plugin_id is not None and not shared:
                self._remove_config_entry(plugin_id)
        except PluginInstallError:
            try:
                if (
                    dependency_dir is not None
                    and dependency_quarantine.exists()
                    and not dependency_dir.exists()
                ):
                    self._replace_path(dependency_quarantine, dependency_dir)
                self._replace_path(quarantine, code_dir)
            except OSError as error:
                raise PluginInstallError("PLUGIN_UNINSTALL_ROLLBACK_FAILED") from error
            shutil.rmtree(quarantine.parent, ignore_errors=True)
            raise
        return PendingPluginRemoval(
            plugin_id,
            code_dir,
            quarantine,
            config_before,
            record.install_id,
            dependency_dir,
            dependency_quarantine,
        )

    def commit_uninstall(self, pending: PendingPluginRemoval) -> None:
        self._remove_tree_checked(
            pending.quarantine_dir.parent,
            "PLUGIN_UNINSTALL_CLEANUP_FAILED",
        )

    def rollback_uninstall(self, pending: PendingPluginRemoval) -> None:
        config_restored = False
        restore_error: PluginInstallError | None = None
        try:
            self._restore_config_text(pending.config_before)
            config_restored = True
        except PluginInstallError:
            try:
                if pending.plugin_id is not None:
                    self._write_disabled_override(pending.plugin_id)
            except PluginInstallError:
                restore_error = PluginInstallError("PLUGIN_UNINSTALL_ROLLBACK_FAILED")
        if config_restored or restore_error is None:
            try:
                if (
                    pending.dependency_dir is not None
                    and pending.dependency_quarantine_dir is not None
                    and pending.dependency_quarantine_dir.is_dir()
                    and not pending.dependency_dir.exists()
                ):
                    self._replace_path(
                        pending.dependency_quarantine_dir,
                        pending.dependency_dir,
                    )
                if pending.quarantine_dir.is_dir() and not pending.code_dir.exists():
                    self._replace_path(pending.quarantine_dir, pending.code_dir)
            except OSError as error:
                restore_error = PluginInstallError("PLUGIN_UNINSTALL_ROLLBACK_FAILED")
        if pending.code_dir.is_dir() and not pending.quarantine_dir.exists():
            shutil.rmtree(pending.quarantine_dir.parent, ignore_errors=True)
        else:
            restore_error = PluginInstallError("PLUGIN_UNINSTALL_ROLLBACK_FAILED")
        if not config_restored:
            restore_error = PluginInstallError("PLUGIN_UNINSTALL_ROLLBACK_FAILED")
        if restore_error is not None:
            raise restore_error

    def remove_installed_code(self, installed: InstalledPlugin) -> None:
        """Rollback without ever removing the disabled guard before code is gone."""

        user_root = self._paths.user_plugins_dir.resolve()
        try:
            code_dir = installed.code_dir.resolve()
        except OSError as error:
            raise PluginInstallError("PLUGIN_INSTALL_ROLLBACK_FAILED") from error
        if code_dir.parent != user_root:
            raise PluginInstallError("PLUGIN_INSTALL_ROLLBACK_FAILED")
        if code_dir.exists():
            self._remove_tree_checked(code_dir, "PLUGIN_INSTALL_ROLLBACK_FAILED")
        if code_dir.exists():
            raise PluginInstallError("PLUGIN_INSTALL_ROLLBACK_FAILED")
        try:
            self._dependencies.remove(installed.plugin_id)
        except OSError as error:
            raise PluginInstallError("PLUGIN_INSTALL_ROLLBACK_FAILED") from error
        try:
            self._restore_config_text(installed.config_before)
        except PluginInstallError as error:
            raise PluginInstallError("PLUGIN_INSTALL_ROLLBACK_FAILED") from error

    def _read_config_text(self) -> str | None:
        path = self._paths.plugins_config()
        try:
            return path.read_text(encoding="utf-8") if path.is_file() else None
        except (OSError, UnicodeDecodeError) as error:
            raise PluginInstallError("PLUGIN_CONFIG_INVALID") from error

    def _restore_config_text(self, content: str | None) -> None:
        path = self._paths.plugins_config()
        if content is None:
            if not path.exists():
                return
            try:
                path.unlink()
            except OSError as error:
                raise PluginInstallError("PLUGIN_CONFIG_INVALID") from error
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(path, content)
        except OSError as error:
            raise PluginInstallError("PLUGIN_CONFIG_INVALID") from error

    def _write_enabled_override(self, plugin_id: str, enabled: bool) -> None:
        try:
            store = PluginDesiredStateStore(self._user_root)
            if store.read().get(plugin_id) != enabled:
                store.set(plugin_id, enabled)
        except (OSError, ValueError) as error:
            raise PluginInstallError("PLUGIN_CONFIG_INVALID") from error

    def _remove_config_entry(self, plugin_id: str) -> None:
        try:
            store = PluginDesiredStateStore(self._user_root)
            store.remove(plugin_id)
        except (OSError, ValueError) as error:
            raise PluginInstallError("PLUGIN_CONFIG_INVALID") from error

    def _payload_root(self, root: Path) -> Path:
        if self._unsafe_node(root) or not root.is_dir():
            raise PluginInstallError("PLUGIN_INSTALL_LAYOUT_INVALID")
        if (root / "plugin.yaml").is_file():
            return root
        candidates: list[Path] = []
        for child in root.iterdir():
            if child.is_dir() and not self._unsafe_node(child) and (child / "plugin.yaml").is_file():
                candidates.append(child)
        if len(candidates) != 1:
            raise PluginInstallError("PLUGIN_INSTALL_LAYOUT_INVALID")
        return candidates[0]

    def _validated_spec(self, plugin_root: Path) -> PluginSpec:
        manifest_path = plugin_root / "plugin.yaml"
        try:
            raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as error:
            raise PluginInstallError("PLUGIN_MANIFEST_INVALID") from error
        if not isinstance(raw, dict):
            raise PluginInstallError("PLUGIN_MANIFEST_INVALID")
        self._validate_manifest_shape(raw)
        reason = app_version_reason(raw, self._roots.distribution_root)
        if reason != "READY":
            raise PluginInstallError(reason)
        plugin_id = raw.get("id", "").strip()
        entry = raw.get("entry", "").strip()
        if not plugin_id or not entry:
            raise PluginInstallError("PLUGIN_MANIFEST_INVALID")
        if raw.get("api", 0) != PLUGIN_API_V4_VERSION:
            raise PluginInstallError("API_VERSION_UNSUPPORTED")
        if (
            not _PLUGIN_ID.fullmatch(plugin_id)
            or plugin_id.endswith(".")
            or raw.get("required", False)
        ):
            raise PluginInstallError("PLUGIN_MANIFEST_INVALID")
        declarations = {
            key: tuple(dict.fromkeys(item.strip() for item in raw.get(key, []) if item.strip()))
            for key in ("permissions", "provides", "requires")
        }
        if any(not _SERVICE_KEY.fullmatch(key) for key in (*declarations["provides"], *declarations["requires"])):
            raise PluginInstallError("PLUGIN_MANIFEST_INVALID")
        module_name, separator, class_name = entry.partition(":")
        module_parts = module_name.split(".")
        if (
            separator != ":"
            or not module_parts
            or any(not _PYTHON_NAME.fullmatch(part) for part in module_parts)
            or not _PYTHON_NAME.fullmatch(class_name)
            or not plugin_root.joinpath(*module_parts).with_suffix(".py").is_file()
        ):
            raise PluginInstallError("PLUGIN_ENTRY_INVALID")
        return PluginSpec(
            entry=entry,
            plugin_id=plugin_id,
            name=raw.get("name", "").strip() or plugin_id,
            author=raw.get("author", "").strip(),
            description=raw.get("description", "").strip(),
            version=raw.get("version", "").strip() or "0.0.0",
            api_version=raw["api"],
            enabled=raw.get("enabled", True),
            priority=raw.get("priority", 100),
            permissions=declarations["permissions"],
            provides=declarations["provides"],
            requires=declarations["requires"],
            plugin_root=plugin_root,
            source="user",
            runtime=raw.get("runtime"),
            visuals=visual_capabilities_from_manifest(
                raw.get("visuals", []), declarations["provides"], plugin_root=plugin_root, issues=[],
            ),
        )

    @staticmethod
    def _validate_manifest_shape(raw: dict[str, object]) -> None:
        if "plugin_id" in raw or "api_version" in raw:
            raise PluginInstallError("PLUGIN_MANIFEST_INVALID")
        for key in ("id", "entry", "name", "author", "description", "version"):
            if key in raw and not isinstance(raw[key], str):
                raise PluginInstallError("PLUGIN_MANIFEST_INVALID")
        for key in ("api", "priority"):
            if key in raw and (not isinstance(raw[key], int) or isinstance(raw[key], bool)):
                raise PluginInstallError("PLUGIN_MANIFEST_INVALID")
        for key in ("enabled", "required"):
            if key in raw and not isinstance(raw[key], bool):
                raise PluginInstallError("PLUGIN_MANIFEST_INVALID")
        if "runtime" in raw and raw["runtime"] not in PLUGIN_RUNTIME_MODES:
            raise PluginInstallError("PLUGIN_MANIFEST_INVALID")
        if "optional" in raw:
            raise PluginInstallError("PLUGIN_MANIFEST_INVALID")
        for key in ("permissions", "provides", "requires"):
            if key not in raw:
                continue
            value = raw[key]
            if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                raise PluginInstallError("PLUGIN_MANIFEST_INVALID")

    def _reject_conflicts(self, spec: PluginSpec) -> None:
        try:
            existing = PluginInventory(self._roots).scan().records
        except (OSError, UnicodeDecodeError, yaml.YAMLError, ValueError) as error:
            raise PluginInstallError("PLUGIN_CONFIG_INVALID") from error
        if any(item.plugin_id is not None and item.plugin_id.casefold() == spec.plugin_id.casefold() for item in existing):
            raise PluginInstallError("PLUGIN_ID_CONFLICT")

    def _copy_folder(self, source: Path, destination: Path) -> None:
        try:
            root_stat = source.lstat()
        except OSError as error:
            raise PluginInstallError("PLUGIN_INSTALL_IO_FAILED") from error
        if self._unsafe_node(source):
            raise PluginInstallError("PLUGIN_INSTALL_SYMLINK_FORBIDDEN")
        if not stat.S_ISDIR(root_stat.st_mode):
            raise PluginInstallError("PLUGIN_INSTALL_LAYOUT_INVALID")
        destination.mkdir()
        seen: set[str] = set()
        for path in source.rglob("*"):
            relative = path.relative_to(source)
            self._validate_parts(relative.parts)
            key = unicodedata.normalize("NFC", "/".join(relative.parts)).casefold()
            if key in seen:
                raise PluginInstallError("PLUGIN_INSTALL_PATH_CONFLICT")
            seen.add(key)
            target = destination / relative
            try:
                node_stat = path.lstat()
            except OSError as error:
                raise PluginInstallError("PLUGIN_INSTALL_IO_FAILED") from error
            if self._unsafe_node(path) or stat.S_ISLNK(node_stat.st_mode):
                raise PluginInstallError("PLUGIN_INSTALL_SYMLINK_FORBIDDEN")
            if stat.S_ISDIR(node_stat.st_mode):
                target.mkdir(parents=True, exist_ok=True)
                continue
            if not stat.S_ISREG(node_stat.st_mode):
                raise PluginInstallError("PLUGIN_INSTALL_FILE_TYPE_INVALID")
            target.parent.mkdir(parents=True, exist_ok=True)
            with self._open_regular_source(path) as reader:
                with target.open("xb") as writer:
                    shutil.copyfileobj(reader, writer)

    def _extract_zip(self, source: Path, destination: Path) -> None:
        with self._open_regular_source(source) as source_file:
            with zipfile.ZipFile(source_file) as archive:
                self._extract_zip_entries(archive, destination)

    def _extract_zip_entries(self, archive: zipfile.ZipFile, destination: Path) -> None:
        seen: set[str] = set()
        for info in archive.infolist():
            parts = self._zip_parts(info.filename)
            key = unicodedata.normalize("NFC", "/".join(parts)).casefold()
            if key in seen:
                raise PluginInstallError("PLUGIN_INSTALL_PATH_CONFLICT")
            seen.add(key)
            mode = (info.external_attr >> 16) & 0xFFFF
            file_type = stat.S_IFMT(mode)
            if stat.S_ISLNK(mode):
                raise PluginInstallError("PLUGIN_INSTALL_SYMLINK_FORBIDDEN")
            is_directory = info.is_dir()
            expected_types = {0, stat.S_IFDIR} if is_directory else {0, stat.S_IFREG}
            if file_type not in expected_types or info.flag_bits & 0x1:
                raise PluginInstallError("PLUGIN_INSTALL_FILE_TYPE_INVALID")
            target = destination.joinpath(*parts)
            if is_directory:
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as reader, target.open("xb") as writer:
                shutil.copyfileobj(reader, writer)

    @contextmanager
    def _open_regular_source(self, path: Path) -> Iterator[BinaryIO]:
        try:
            before = path.lstat()
        except OSError as error:
            raise PluginInstallError("PLUGIN_INSTALL_IO_FAILED") from error
        if self._unsafe_node(path) or stat.S_ISLNK(before.st_mode):
            raise PluginInstallError("PLUGIN_INSTALL_SYMLINK_FORBIDDEN")
        if not stat.S_ISREG(before.st_mode):
            raise PluginInstallError("PLUGIN_INSTALL_FILE_TYPE_INVALID")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(path, flags)
        except OSError as error:
            raise PluginInstallError("PLUGIN_INSTALL_IO_FAILED") from error
        try:
            opened = os.fstat(descriptor)
            current = path.lstat()
            if (
                not stat.S_ISREG(opened.st_mode)
                or not stat.S_ISREG(current.st_mode)
                or self._file_identity(before) != self._file_identity(opened)
                or self._file_identity(opened) != self._file_identity(current)
            ):
                raise PluginInstallError("PLUGIN_INSTALL_SOURCE_CHANGED")
            with os.fdopen(descriptor, "rb", closefd=True) as stream:
                descriptor = -1
                yield stream
        except OSError as error:
            raise PluginInstallError("PLUGIN_INSTALL_IO_FAILED") from error
        finally:
            if descriptor >= 0:
                os.close(descriptor)

    @staticmethod
    def _file_identity(value: os.stat_result) -> tuple[int, int, int]:
        inode = int(value.st_ino)
        fallback = int(getattr(value, "st_ctime_ns", int(value.st_ctime * 1_000_000_000)))
        return (int(value.st_dev), inode if inode else fallback, stat.S_IFMT(value.st_mode))

    @staticmethod
    def _replace_path(source: Path, target: Path) -> None:
        for attempt in range(_IO_RETRY_ATTEMPTS):
            try:
                os.replace(source, target)
                return
            except OSError as error:
                if (
                    getattr(error, "winerror", None) not in _RETRYABLE_WINERRORS
                    or attempt == _IO_RETRY_ATTEMPTS - 1
                ):
                    raise
                time.sleep(_IO_RETRY_INITIAL_DELAY_SECONDS * (2**attempt))

    @staticmethod
    def _remove_tree_checked(path: Path, code: str) -> None:
        for attempt in range(_IO_RETRY_ATTEMPTS):
            try:
                shutil.rmtree(path)
            except FileNotFoundError:
                return
            except OSError as error:
                if (
                    getattr(error, "winerror", None) not in _RETRYABLE_WINERRORS
                    or attempt == _IO_RETRY_ATTEMPTS - 1
                ):
                    raise PluginInstallError(code) from error
                time.sleep(_IO_RETRY_INITIAL_DELAY_SECONDS * (2**attempt))
            else:
                if not path.exists():
                    return
        raise PluginInstallError(code)

    @staticmethod
    def _zip_parts(name: str) -> tuple[str, ...]:
        if not name or "\\" in name or "\x00" in name:
            raise PluginInstallError("PLUGIN_INSTALL_PATH_INVALID")
        path = PurePosixPath(name)
        if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
            raise PluginInstallError("PLUGIN_INSTALL_PATH_INVALID")
        LocalPluginInstaller._validate_parts(path.parts)
        return path.parts

    @staticmethod
    def _validate_parts(parts: tuple[str, ...]) -> None:
        if any(
            not part
            or part in {".", ".."}
            or part.endswith((" ", "."))
            or _INVALID_COMPONENT.search(part)
            or part.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES
            or len(part.encode("utf-8")) > 240
            for part in parts
        ):
            raise PluginInstallError("PLUGIN_INSTALL_PATH_INVALID")

    @staticmethod
    def _unsafe_node(path: Path) -> bool:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        return bool(callable(is_junction) and is_junction())


__all__ = [
    "InstalledPlugin",
    "LocalPluginInstaller",
    "PendingPluginRemoval",
    "PluginInstallError",
]
