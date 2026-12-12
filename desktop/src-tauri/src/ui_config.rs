//! Shared, serialized repository for Runtime v2 `ui.json` domains.

use std::{
    fs::{self, OpenOptions},
    io::Write,
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicU64, Ordering},
        Arc, Mutex,
    },
};

use serde_json::Value;

static NEXT_TEMP: AtomicU64 = AtomicU64::new(0);

#[derive(Clone, Debug)]
pub struct UiConfigRepository {
    path: PathBuf,
    transaction: Arc<Mutex<()>>,
}

impl UiConfigRepository {
    pub fn new(path: PathBuf) -> Self {
        Self {
            path,
            transaction: Arc::new(Mutex::new(())),
        }
    }

    pub(crate) fn path(&self) -> &Path {
        &self.path
    }

    pub fn load(&self, namespace: &str) -> Result<Value, String> {
        let _guard = self.transaction.lock().map_err(|source_error| {
            crate::runtime_log::diagnostic_error(
                &code(namespace, "STATE_UNAVAILABLE"),
                source_error,
            )
        })?;
        self.load_unlocked(namespace)
    }

    pub fn load_pet_anchor(&self) -> Result<Option<[i32; 2]>, String> {
        let document = self.load("PET_POSITION")?;
        match document.pointer("/settings/pet_anchor") {
            None => Ok(None),
            Some(value) => serde_json::from_value(value.clone())
                .map(Some)
                .map_err(|error| {
                    crate::runtime_log::diagnostic_error("PET_POSITION_INVALID", error)
                }),
        }
    }

    pub fn save_pet_anchor(&self, anchor: [i32; 2]) -> Result<(), String> {
        self.update("PET_POSITION", |document| {
            document["settings"]["pet_anchor"] = serde_json::json!(anchor);
            Ok(())
        })
    }

    pub fn update(
        &self,
        namespace: &str,
        mutate: impl FnOnce(&mut Value) -> Result<(), String>,
    ) -> Result<(), String> {
        let _guard = self.transaction.lock().map_err(|source_error| {
            crate::runtime_log::diagnostic_error(
                &code(namespace, "STATE_UNAVAILABLE"),
                source_error,
            )
        })?;
        let mut document = self.load_unlocked(namespace)?;
        mutate(&mut document)?;
        let mut bytes = serde_json::to_vec_pretty(&document).map_err(|source_error| {
            crate::runtime_log::diagnostic_error(&code(namespace, "SERIALIZE_FAILED"), source_error)
        })?;
        bytes.push(b'\n');
        atomic_write(&self.path, &bytes, namespace)
    }

    fn load_unlocked(&self, namespace: &str) -> Result<Value, String> {
        if !self.path.exists() {
            return Ok(serde_json::json!({
                "schema_version": 1,
                "domain": "ui",
                "settings": {}
            }));
        }
        let bytes = fs::read(&self.path).map_err(|source_error| {
            crate::runtime_log::diagnostic_error(&code(namespace, "READ_FAILED"), source_error)
        })?;
        serde_json::from_slice(&bytes).map_err(|source_error| {
            crate::runtime_log::diagnostic_error(&code(namespace, "DOCUMENT_INVALID"), source_error)
        })
    }
}

pub(crate) fn setting_integer<T>(value: &Value, [min, max, default]: [T; 3]) -> T
where
    T: Into<f64> + TryFrom<i64> + Copy,
{
    let number = value
        .as_f64()
        .or_else(|| value.as_str()?.parse().ok())
        .filter(|n| n.is_finite())
        .unwrap_or(default.into());
    T::try_from(number.round().clamp(min.into(), max.into()) as i64).unwrap_or(default)
}

fn code(namespace: &str, suffix: &str) -> String {
    format!("{namespace}_{suffix}")
}

pub(crate) fn atomic_write(path: &Path, bytes: &[u8], namespace: &str) -> Result<(), String> {
    let parent = path
        .parent()
        .ok_or_else(|| code(namespace, "PATH_INVALID"))?;
    fs::create_dir_all(parent).map_err(|error| {
        crate::runtime_log::diagnostic_error(&code(namespace, "DIRECTORY_CREATE_FAILED"), error)
    })?;
    let sequence = NEXT_TEMP.fetch_add(1, Ordering::Relaxed);
    let temp = parent.join(format!(".ui.json.{}.{}.tmp", std::process::id(), sequence));
    let result = (|| {
        let mut file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&temp)
            .map_err(|source_error| {
                crate::runtime_log::diagnostic_error(
                    &code(namespace, "TEMP_CREATE_FAILED"),
                    source_error,
                )
            })?;
        file.write_all(bytes)
            .and_then(|()| file.flush())
            .and_then(|()| file.sync_all())
            .map_err(|source_error| {
                crate::runtime_log::diagnostic_error(&code(namespace, "WRITE_FAILED"), source_error)
            })?;
        drop(file);
        atomic_replace(&temp, path, namespace)?;
        sync_parent(parent, namespace)?;
        Ok(())
    })();
    if result.is_err() {
        let _ = fs::remove_file(&temp);
    }
    result
}

#[cfg(windows)]
fn atomic_replace(temp: &Path, target: &Path, namespace: &str) -> Result<(), String> {
    use std::os::windows::ffi::OsStrExt;
    use std::{thread, time::Duration};
    use windows::{
        core::PCWSTR,
        Win32::Storage::FileSystem::{
            MoveFileExW, ReplaceFileW, MOVEFILE_WRITE_THROUGH, REPLACEFILE_WRITE_THROUGH,
        },
    };
    let wide = |path: &Path| {
        path.as_os_str()
            .encode_wide()
            .chain(std::iter::once(0))
            .collect::<Vec<_>>()
    };
    let temp_wide = wide(temp);
    let target_wide = wide(target);
    let replace = || unsafe {
        if target.is_file() {
            return ReplaceFileW(
                PCWSTR(target_wide.as_ptr()),
                PCWSTR(temp_wide.as_ptr()),
                PCWSTR::null(),
                REPLACEFILE_WRITE_THROUGH,
                None,
                None,
            );
        }
        MoveFileExW(
            PCWSTR(temp_wide.as_ptr()),
            PCWSTR(target_wide.as_ptr()),
            MOVEFILE_WRITE_THROUGH,
        )
    };
    let mut last_error = None;
    for delay_ms in [0, 60, 160, 320] {
        if delay_ms > 0 {
            thread::sleep(Duration::from_millis(delay_ms));
        }
        match replace() {
            Ok(()) => return Ok(()),
            Err(error) if matches!(error.code().0 as u32 & 0xffff, 5 | 32) => {
                last_error = Some(error);
                continue;
            }
            Err(error) => {
                return Err(crate::runtime_log::diagnostic_error(
                    &code(namespace, "ATOMIC_REPLACE_FAILED"),
                    error,
                ))
            }
        }
    }
    Err(crate::runtime_log::diagnostic_error(
        &code(namespace, "ATOMIC_REPLACE_FAILED"),
        last_error.unwrap(),
    ))
}

#[cfg(not(windows))]
fn atomic_replace(temp: &Path, target: &Path, namespace: &str) -> Result<(), String> {
    fs::rename(temp, target).map_err(|source_error| {
        crate::runtime_log::diagnostic_error(
            &code(namespace, "ATOMIC_REPLACE_FAILED"),
            source_error,
        )
    })
}

#[cfg(unix)]
fn sync_parent(parent: &Path, namespace: &str) -> Result<(), String> {
    fs::File::open(parent)
        .and_then(|directory| directory.sync_all())
        .map_err(|source_error| {
            crate::runtime_log::diagnostic_error(
                &code(namespace, "DIRECTORY_SYNC_FAILED"),
                source_error,
            )
        })
}

#[cfg(not(unix))]
fn sync_parent(_parent: &Path, _namespace: &str) -> Result<(), String> {
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pet_position_survives_restart_without_overwriting_other_settings() {
        let root = std::env::temp_dir().join(format!("sakura-position-{}", uuid::Uuid::new_v4()));
        let path = root.join("ui.json");
        let repository = UiConfigRepository::new(path.clone());
        assert_eq!(repository.load_pet_anchor().unwrap(), None);
        repository
            .update("FIXTURE", |document| {
                document["settings"]["portrait_scale_percent"] = serde_json::json!(50);
                Ok(())
            })
            .unwrap();
        repository.save_pet_anchor([-640, 700]).unwrap();
        let reopened = UiConfigRepository::new(path);
        assert_eq!(reopened.load_pet_anchor().unwrap(), Some([-640, 700]));
        assert_eq!(
            reopened.load("FIXTURE").unwrap()["settings"]["portrait_scale_percent"],
            50
        );
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn invalid_document_keeps_parser_location_and_write_keeps_os_error() {
        let root = std::env::temp_dir().join(format!("sakura-ui-error-{}", uuid::Uuid::new_v4()));
        fs::create_dir_all(&root).unwrap();
        let path = root.join("ui.json");
        fs::write(&path, b"{\n  invalid}").unwrap();
        let error = UiConfigRepository::new(path.clone())
            .load("FIXTURE")
            .unwrap_err();
        assert!(error.starts_with("FIXTURE_DOCUMENT_INVALID:"));
        assert!(error.contains("line 2 column"));
        let target = path.join("blocked.json");
        let original = fs::create_dir_all(&path).unwrap_err();
        let error = atomic_write(&target, b"{}", "FIXTURE").unwrap_err();
        assert!(error.starts_with("FIXTURE_DIRECTORY_CREATE_FAILED:"));
        assert!(error.contains(&original.to_string()));
        fs::remove_dir_all(root).unwrap();
    }
}
