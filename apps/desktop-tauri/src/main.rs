#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod autostart;
mod assistant_setup;
mod engine;
mod engine_supervisor;

use assistant_setup::backup::{BackupStore, DpapiCipher};
use assistant_setup::{detect_all, ClientType, SetupEnv};
use engine::{pause_capture_at, resume_capture_at, Handshake};
use engine_supervisor::{EngineState, EngineStateEvent, EngineSupervisor};
use serde::{Deserialize, Serialize};
use std::ffi::OsString;
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc, Mutex,
};
use std::{
    env, fs,
    io::{self, Write},
    path::{Path, PathBuf},
    time::{SystemTime, UNIX_EPOCH},
};
use tauri::{
    menu::{CheckMenuItem, Menu, MenuItem},
    tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent},
    AppHandle, Emitter, Manager, RunEvent, State, WebviewWindow, WindowEvent,
};

#[derive(Clone, Copy, Serialize)]
#[serde(tag = "status", rename_all = "camelCase")]
enum CaptureExclusion {
    Enabled,
    Disabled,
    Failed { code: i32 },
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
struct DesktopPrefs {
    #[serde(default = "default_hide_window_from_capture")]
    hide_window_from_capture: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    data_dir: Option<String>,
    #[serde(default, skip_serializing_if = "is_false")]
    auto_start: bool,
}

impl Default for DesktopPrefs {
    fn default() -> Self {
        Self {
            hide_window_from_capture: true,
            data_dir: None,
            auto_start: false,
        }
    }
}

fn default_hide_window_from_capture() -> bool {
    true
}

fn is_false(value: &bool) -> bool {
    !*value
}

fn prefs_path() -> Option<PathBuf> {
    env::var_os("SHIGUANG_PREFS_PATH")
        .map(PathBuf::from)
        .or_else(|| {
            env::var_os("LOCALAPPDATA").map(|root| {
                PathBuf::from(root)
                    .join("Shiguang")
                    .join("desktop-prefs.json")
            })
        })
}

fn load_desktop_prefs(path: &Path) -> DesktopPrefs {
    fs::read(path)
        .ok()
        .and_then(|data| serde_json::from_slice::<DesktopPrefs>(&data).ok())
        .unwrap_or_default()
}

fn save_desktop_prefs(path: &Path, prefs: &DesktopPrefs) -> io::Result<()> {
    let parent = path
        .parent()
        .filter(|parent| !parent.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    fs::create_dir_all(parent)?;
    let timestamp = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(io::Error::other)?;
    let temporary = parent.join(format!(
        ".shiguang-desktop-prefs-{}-{}.tmp",
        std::process::id(),
        timestamp.as_nanos()
    ));
    let mut file = fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&temporary)?;
    let written = serde_json::to_writer(&mut file, prefs)
        .map_err(io::Error::other)
        .and_then(|()| file.flush());
    drop(file);
    let result = written.and_then(|()| fs::rename(&temporary, path));
    if result.is_err() {
        let _ = fs::remove_file(&temporary);
    }
    result
}

#[allow(dead_code)]
fn load_capture_preference(path: &Path) -> bool {
    load_desktop_prefs(path).hide_window_from_capture
}

fn save_capture_preference(path: &Path, enabled: bool) -> io::Result<()> {
    let mut prefs = load_desktop_prefs(path);
    prefs.hide_window_from_capture = enabled;
    save_desktop_prefs(path, &prefs)
}

fn default_data_dir() -> Option<PathBuf> {
    env::var_os("LOCALAPPDATA").map(|root| PathBuf::from(root).join("Shiguang").join("data"))
}

fn resolve_data_dir_with(
    env_data_dir: Option<OsString>,
    prefs_file: Option<&Path>,
    local_app_data: Option<OsString>,
) -> Result<(PathBuf, bool), &'static str> {
    if let Some(value) = env_data_dir.filter(|value| !value.to_string_lossy().trim().is_empty()) {
        return Ok((PathBuf::from(value), true));
    }
    if let Some(configured) = prefs_file
        .map(load_desktop_prefs)
        .and_then(|prefs| prefs.data_dir)
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty())
    {
        let path = PathBuf::from(configured);
        if !path.is_absolute() {
            return Err("偏好文件中的数据目录必须是绝对路径");
        }
        return Ok((path, false));
    }
    local_app_data
        .map(|root| PathBuf::from(root).join("Shiguang").join("data"))
        .map(|path| (path, false))
        .ok_or("无法确定拾光数据目录")
}

fn resolve_data_dir() -> Result<(PathBuf, bool), &'static str> {
    resolve_data_dir_with(
        env::var_os("SHIGUANG_DATA_DIR"),
        prefs_path().as_deref(),
        env::var_os("LOCALAPPDATA"),
    )
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct RuntimeHandshake {
    #[serde(flatten)]
    handshake: Option<Handshake>,
    capture_exclusion: CaptureExclusion,
    startup_error: Option<String>,
    data_dir: String,
    data_dir_from_env: bool,
    auto_start: bool,
    generation: u64,
    engine_state: EngineState,
    #[serde(skip_serializing_if = "Option::is_none")]
    migrated_files: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    cleanup_warning: Option<String>,
}

struct Runtime {
    supervisor: EngineSupervisor,
    capture_exclusion: Mutex<CaptureExclusion>,
    protection_item: CheckMenuItem<tauri::Wry>,
    data_dir: Mutex<PathBuf>,
    data_dir_from_env: bool,
    data_switch: Mutex<()>,
    prefs_lock: Mutex<()>,
    autostart: Mutex<bool>,
    exiting: AtomicBool,
    shutdown_complete: AtomicBool,
}

fn runtime_snapshot(runtime: &Runtime) -> Result<RuntimeHandshake, &'static str> {
    let capture_exclusion = *runtime
        .capture_exclusion
        .lock()
        .map_err(|_| "窗口防录屏状态不可用")?;
    let supervisor = runtime.supervisor.snapshot();
    let data_dir = runtime.data_dir.lock().map_err(|_| "数据目录状态不可用")?;
    let auto_start = *runtime.autostart.lock().map_err(|_| "开机自启状态不可用")?;
    Ok(RuntimeHandshake {
        handshake: supervisor.handshake,
        capture_exclusion,
        startup_error: supervisor.error,
        data_dir: data_dir.to_string_lossy().to_string(),
        data_dir_from_env: runtime.data_dir_from_env,
        auto_start,
        generation: supervisor.generation,
        engine_state: supervisor.state,
        migrated_files: None,
        cleanup_warning: None,
    })
}

#[tauri::command]
async fn runtime_handshake(runtime: State<'_, Runtime>) -> Result<RuntimeHandshake, &'static str> {
    runtime_snapshot(&runtime)
}

fn should_show_window_for_invocation(args: &[String]) -> bool {
    !autostart::is_autostart_invocation(args)
}

fn launched_from_autostart() -> bool {
    autostart::contains_autostart_flag(
        env::args_os()
            .skip(1)
            .map(|arg| arg.to_string_lossy().into_owned()),
    )
}

fn read_autostart_state() -> Result<bool, String> {
    let exe = env::current_exe().map_err(|error| format!("无法确定拾光程序路径（{error}）"))?;
    let backend = autostart::platform_backend();
    autostart::is_enabled(backend.as_ref(), &exe)
}

fn sync_autostart_preference(runtime: &Runtime, enabled: bool) -> Result<(), String> {
    let _prefs_guard = runtime
        .prefs_lock
        .lock()
        .map_err(|_| "偏好文件状态不可用".to_string())?;
    let path = prefs_path().ok_or_else(|| "无法确定偏好文件路径".to_string())?;
    let mut prefs = load_desktop_prefs(&path);
    prefs.auto_start = enabled;
    save_desktop_prefs(&path, &prefs)
        .map_err(|error| format!("保存开机自启偏好失败（{error}）"))
}

fn update_autostart_state(runtime: &Runtime, enabled: bool) -> Result<(), String> {
    let exe = env::current_exe().map_err(|error| format!("无法确定拾光程序路径（{error}）"))?;
    let path = prefs_path().ok_or_else(|| "无法确定偏好文件路径".to_string())?;
    let backend = autostart::platform_backend();
    let _prefs_guard = runtime
        .prefs_lock
        .lock()
        .map_err(|_| "偏好文件状态不可用".to_string())?;
    let previous = backend.read()?;
    autostart::set_enabled(backend.as_ref(), &exe, enabled)?;
    let mut prefs = load_desktop_prefs(&path);
    prefs.auto_start = enabled;
    if let Err(error) = save_desktop_prefs(&path, &prefs) {
        match previous.as_deref() {
            Some(command) => {
                let _ = backend.write(command);
            }
            None => {
                let _ = backend.remove();
            }
        }
        return Err(format!("保存开机自启偏好失败（{error}）"));
    }
    *runtime
        .autostart
        .lock()
        .map_err(|_| "开机自启状态不可用".to_string())? = enabled;
    Ok(())
}

#[tauri::command]
async fn get_autostart(app: AppHandle) -> Result<bool, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let runtime = app.state::<Runtime>();
        let enabled = read_autostart_state()?;
        sync_autostart_preference(&runtime, enabled)?;
        *runtime
            .autostart
            .lock()
            .map_err(|_| "开机自启状态不可用".to_string())? = enabled;
        Ok(enabled)
    })
    .await
    .map_err(|_| "读取开机自启状态任务失败".to_string())?
}

#[tauri::command]
async fn set_autostart(app: AppHandle, enabled: bool) -> Result<bool, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let runtime = app.state::<Runtime>();
        update_autostart_state(&runtime, enabled)?;
        Ok(enabled)
    })
    .await
    .map_err(|_| "更新开机自启状态任务失败".to_string())?
}

fn retry_engine_sync(app: &AppHandle) -> Result<RuntimeHandshake, String> {
    let runtime = app.state::<Runtime>();
    runtime.supervisor.retry()?;
    runtime_snapshot(&runtime).map_err(str::to_string)
}

#[tauri::command]
async fn retry_engine(app: AppHandle) -> Result<RuntimeHandshake, String> {
    tauri::async_runtime::spawn_blocking(move || retry_engine_sync(&app))
        .await
        .map_err(|_| "重试本地引擎任务失败".to_string())?
}

#[tauri::command]
async fn restart_engine(app: AppHandle) -> Result<RuntimeHandshake, String> {
    tauri::async_runtime::spawn_blocking(move || retry_engine_sync(&app))
        .await
        .map_err(|_| "重启本地引擎任务失败".to_string())?
}

#[tauri::command]
async fn set_capture_exclusion(app: AppHandle, enabled: bool) -> Result<CaptureExclusion, String> {
    tauri::async_runtime::spawn_blocking(move || update_capture_exclusion(app, enabled))
        .await
        .map_err(|_| "窗口防录屏更新任务失败")?
}

fn update_capture_exclusion(app: AppHandle, enabled: bool) -> Result<CaptureExclusion, String> {
    let runtime = app.state::<Runtime>();
    let mut state = runtime
        .capture_exclusion
        .lock()
        .map_err(|_| "窗口防录屏状态不可用")?;
    let (sender, receiver) = std::sync::mpsc::sync_channel(1);
    let handle = app.clone();
    app.run_on_main_thread(move || {
        let result = handle
            .get_webview_window("main")
            .ok_or("拾光窗口不可用")
            .and_then(|window| {
                let visible = window.is_visible().map_err(|_| "无法读取窗口可见性")?;
                let minimized = window
                    .is_minimized()
                    .map_err(|_| "无法读取窗口最小化状态")?;
                switch_affinity(
                    visible,
                    minimized,
                    || window.hide().is_ok(),
                    || protect_window(&window, enabled),
                    || restore_window(&window),
                )
            });
        let _ = sender.send(result);
    })
    .map_err(|_| "无法调度窗口防录屏更新")?;
    *state = receiver.recv().map_err(|_| "窗口防录屏更新中断")??;
    let _ = runtime.protection_item.set_checked(matches!(*state, CaptureExclusion::Enabled));
    let _ = app.emit("capture-exclusion-changed", *state);
    if !matches!(*state, CaptureExclusion::Failed { .. }) {
        let _prefs_guard = runtime
            .prefs_lock
            .lock()
            .map_err(|_| "偏好文件状态不可用")?;
        let path = prefs_path().ok_or("窗口防录屏状态已更新，但无法确定偏好文件路径")?;
        save_capture_preference(&path, enabled)
            .map_err(|error| format!("窗口防录屏状态已更新，但保存偏好失败（{error}）"))?;
    }
    Ok(*state)
}

fn switch_affinity(
    visible: bool,
    minimized: bool,
    hide: impl FnOnce() -> bool,
    apply: impl FnOnce() -> CaptureExclusion,
    restore: impl FnOnce(),
) -> Result<CaptureExclusion, &'static str> {
    let was_visible = visible && !minimized;
    if was_visible && !hide() {
        return Err("无法暂时隐藏拾光窗口");
    }
    let result = apply();
    if was_visible {
        restore();
    }
    Ok(result)
}

fn title_bar_visible(window: (i32, i32, u32), area: (i32, i32, u32, u32)) -> bool {
    let (x, y, width) = window;
    let (left, top, w, h) = area;
    let overlap = (i64::from(x) + i64::from(width)).min(i64::from(left) + i64::from(w))
        - i64::from(x.max(left));
    overlap >= 64 && y >= top && i64::from(y) + 24 <= i64::from(top) + i64::from(h)
}

fn recover_position(window: &WebviewWindow) -> tauri::Result<()> {
    let pos = window.outer_position()?;
    let size = window.outer_size()?;
    if window.available_monitors()?.iter().any(|monitor| {
        let area = monitor.work_area();
        title_bar_visible(
            (pos.x, pos.y, size.width),
            (area.position.x, area.position.y, area.size.width, area.size.height),
        )
    }) {
        return Ok(());
    }
    if let Some(primary) = window.primary_monitor()? {
        let area = primary.work_area();
        let x = area.position.x + (area.size.width.saturating_sub(size.width) / 2) as i32;
        let y = area.position.y + (area.size.height.saturating_sub(size.height) / 2) as i32;
        window.set_position(tauri::PhysicalPosition::new(x, y))?;
    }
    Ok(())
}

fn restore_window(window: &WebviewWindow) {
    let was_hidden = !window.is_visible().unwrap_or(true)
        || window.is_minimized().unwrap_or(false);
    let _ = window.unminimize();
    let _ = window.show();
    let _ = recover_position(window);
    #[cfg(windows)]
    if let Ok(handle) = window.hwnd() {
        use windows_sys::Win32::UI::WindowsAndMessaging::{
            SetWindowPos, SWP_FRAMECHANGED, SWP_NOMOVE, SWP_NOSIZE, SWP_NOZORDER,
        };
        unsafe {
            SetWindowPos(
                handle.0 as _,
                std::ptr::null_mut(),
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED,
            );
        }
    }
    if was_hidden {
        let webview: &tauri::Webview = window.as_ref();
        let _ = webview.hide();
        let _ = webview.show();
        if let Ok(size) = window.inner_size() {
            if size.width > 0 && size.height > 0 {
                let _ = webview.set_position(tauri::PhysicalPosition::new(0, 0));
                let _ = webview.set_size(size);
            }
        }
    }
    let _ = window.set_focus();
}

#[cfg(windows)]
fn protect_window(window: &WebviewWindow, enabled: bool) -> CaptureExclusion {
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        SetWindowDisplayAffinity, WDA_EXCLUDEFROMCAPTURE, WDA_NONE,
    };

    let Ok(handle) = window.hwnd() else {
        return CaptureExclusion::Failed { code: -1 };
    };
    let affinity = if enabled {
        WDA_EXCLUDEFROMCAPTURE
    } else {
        WDA_NONE
    };
    if unsafe { SetWindowDisplayAffinity(handle.0 as _, affinity) } != 0 {
        if enabled {
            CaptureExclusion::Enabled
        } else {
            CaptureExclusion::Disabled
        }
    } else {
        CaptureExclusion::Failed {
            code: std::io::Error::last_os_error().raw_os_error().unwrap_or(-1),
        }
    }
}

#[cfg(not(windows))]
fn protect_window(_window: &WebviewWindow, _enabled: bool) -> CaptureExclusion {
    CaptureExclusion::Failed { code: -1 }
}

fn show_window(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        restore_window(&window);
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum PathComparison {
    Equal,
    Child,
    Parent,
    Disjoint,
}

fn normalized_absolute(path: &Path) -> Option<PathBuf> {
    if !path.is_absolute() {
        return None;
    }
    let mut parts: Vec<std::path::Component<'_>> = Vec::new();
    for component in path.components() {
        match component {
            std::path::Component::CurDir => {}
            std::path::Component::ParentDir => {
                if matches!(parts.last(), Some(std::path::Component::Normal(_))) {
                    parts.pop();
                } else {
                    parts.push(component);
                }
            }
            other => parts.push(other),
        }
    }
    Some(parts.iter().collect())
}

fn path_key(path: &Path) -> Vec<String> {
    path.components()
        .map(|component| {
            let value = component.as_os_str().to_string_lossy().to_string();
            if cfg!(windows) {
                value.to_lowercase()
            } else {
                value
            }
        })
        .collect()
}

fn compare_paths(first: &Path, second: &Path) -> PathComparison {
    let first = path_key(first);
    let second = path_key(second);
    if first == second {
        return PathComparison::Equal;
    }
    if first.len() > second.len() && first[..second.len()] == second[..] {
        return PathComparison::Child;
    }
    if second.len() > first.len() && second[..first.len()] == first[..] {
        return PathComparison::Parent;
    }
    PathComparison::Disjoint
}

fn validate_new_data_dir(
    current: &Path,
    requested: &str,
    migrate: bool,
) -> Result<PathBuf, String> {
    let trimmed = requested.trim();
    if trimmed.is_empty() {
        return Err("请输入新的数据存储目录".to_string());
    }
    let raw = Path::new(trimmed);
    if !raw.is_absolute() {
        return Err("新存储目录必须是绝对路径，例如 E:\\ShiguangData".to_string());
    }
    let target = normalized_absolute(raw).ok_or_else(|| "新存储目录无效".to_string())?;
    let current_normalized =
        normalized_absolute(current).ok_or_else(|| "当前数据目录不是绝对路径".to_string())?;
    match compare_paths(&current_normalized, &target) {
        PathComparison::Equal => {
            return Err("新存储目录不能与当前数据目录相同".to_string());
        }
        PathComparison::Child | PathComparison::Parent => {
            return Err("新存储目录不能是当前目录的父目录或子目录，请选择独立目录".to_string());
        }
        PathComparison::Disjoint => {}
    }
    fs::create_dir_all(&target)
        .map_err(|error| format!("无法创建新存储目录：{error}"))?;
    if !target.is_dir() {
        return Err("新存储目录不可用：目标路径不是文件夹".to_string());
    }
    let probe = target.join(format!(
        ".shiguang-write-probe-{}-{}",
        std::process::id(),
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_err(|_| "系统时间不可用".to_string())?
            .as_nanos()
    ));
    fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&probe)
        .map_err(|error| format!("新存储目录不可写：{error}"))?;
    let _ = fs::remove_file(&probe);
    if migrate && target.join("context.sqlite3").exists() {
        return Err(
            "目标目录已存在 context.sqlite3，请选择空目录或新路径以避免覆盖数据".to_string(),
        );
    }
    Ok(target)
}

fn directory_file_stats(root: &Path) -> io::Result<(u64, u64)> {
    fn visit(path: &Path, files: &mut u64, bytes: &mut u64) -> io::Result<()> {
        for entry in fs::read_dir(path)? {
            let entry = entry?;
            let file_type = entry.file_type()?;
            if file_type.is_dir() {
                visit(&entry.path(), files, bytes)?;
            } else if file_type.is_file() {
                *files += 1;
                *bytes += entry.metadata()?.len();
            } else {
                return Err(io::Error::other(format!(
                    "不支持的文件类型：{}",
                    entry.path().display()
                )));
            }
        }
        Ok(())
    }
    let mut files = 0;
    let mut bytes = 0;
    if root.is_dir() {
        visit(root, &mut files, &mut bytes)?;
    }
    Ok((files, bytes))
}

fn copy_directory_recursive(source: &Path, target: &Path) -> io::Result<()> {
    fs::create_dir_all(target)?;
    let mut entries = fs::read_dir(source)?.collect::<io::Result<Vec<_>>>()?;
    entries.sort_by_key(|entry| entry.file_name());
    for entry in entries {
        let file_type = entry.file_type()?;
        let destination = target.join(entry.file_name());
        if file_type.is_dir() {
            copy_directory_recursive(&entry.path(), &destination)?;
        } else if file_type.is_file() {
            fs::copy(entry.path(), &destination)?;
        } else {
            return Err(io::Error::other(format!(
                "不支持的文件类型：{}",
                entry.path().display()
            )));
        }
    }
    Ok(())
}

fn copy_data_directory(source: &Path, target: &Path) -> Result<u64, String> {
    fs::create_dir_all(target).map_err(|error| format!("无法创建目标目录：{error}"))?;
    let mut migrated_files = 0u64;
    let mut copied = Vec::new();
    let copy_result = (|| -> Result<(), String> {
    for name in [
        "context.sqlite3",
        "context.sqlite3-wal",
        "context.sqlite3-shm",
    ] {
        let source_file = source.join(name);
        if !source_file.is_file() {
            continue;
        }
        let target_file = target.join(name);
        if name == "context.sqlite3" && target_file.exists() {
            return Err("目标目录已存在 context.sqlite3，拒绝覆盖".to_string());
        }
        fs::copy(&source_file, &target_file)
            .map_err(|error| format!("复制 {name} 失败：{error}"))?;
        copied.push(target_file.clone());
        if name == "context.sqlite3" {
            let source_len = fs::metadata(&source_file)
                .map_err(|error| format!("读取源数据库信息失败：{error}"))?
                .len();
            let target_len = fs::metadata(&target_file)
                .map_err(|error| format!("读取目标数据库信息失败：{error}"))?
                .len();
            if source_len != target_len {
                return Err(format!(
                    "数据库复制校验失败：源 {source_len} 字节，目标 {target_len} 字节"
                ));
            }
        }
        migrated_files += 1;
    }
    let source_frames = source.join("frames");
    if source_frames.is_dir() {
        let target_frames = target.join("frames");
        copied.push(target_frames.clone());
        copy_directory_recursive(&source_frames, &target_frames)
            .map_err(|error| format!("复制 frames 失败：{error}"))?;
        let (source_count, source_bytes) = directory_file_stats(&source_frames)
            .map_err(|error| format!("统计源 frames 失败：{error}"))?;
        let (target_count, target_bytes) = directory_file_stats(&target_frames)
            .map_err(|error| format!("统计目标 frames 失败：{error}"))?;
        if source_count != target_count || source_bytes != target_bytes {
            return Err(format!(
                "frames 复制校验失败：源 {source_count} 个文件/{source_bytes} 字节，目标 {target_count} 个文件/{target_bytes} 字节"
            ));
        }
        migrated_files += target_count;
    }
    Ok(())
    })();
    if let Err(error) = copy_result {
        for path in copied.into_iter().rev() {
            if path.is_dir() {
                let _ = fs::remove_dir_all(&path);
            } else {
                let _ = fs::remove_file(&path);
            }
        }
        return Err(error);
    }
    Ok(migrated_files)
}

fn cleanup_old_data(source: &Path, target: &Path) -> Option<String> {
    if compare_paths(source, target) != PathComparison::Disjoint {
        return Some("已切换到新目录，但未清理旧目录（路径校验未通过）".to_string());
    }
    let mut failures = Vec::new();
    for name in [
        "context.sqlite3",
        "context.sqlite3-wal",
        "context.sqlite3-shm",
    ] {
        let path = source.join(name);
        if let Err(error) = fs::remove_file(&path) {
            if error.kind() != io::ErrorKind::NotFound {
                failures.push(format!("{}：{error}", path.display()));
            }
        }
    }
    for name in ["frames", "thumbnails"] {
        let path = source.join(name);
        if let Err(error) = fs::remove_dir_all(&path) {
            if error.kind() != io::ErrorKind::NotFound {
                failures.push(format!("{}：{error}", path.display()));
            }
        }
    }
    for name in [
        "personal.sqlite3",
        "personal.sqlite3-wal",
        "personal.sqlite3-shm",
    ] {
        let path = source.join(name);
        if let Err(error) = fs::remove_file(&path) {
            if error.kind() != io::ErrorKind::NotFound {
                failures.push(format!("{}：{error}", path.display()));
            }
        }
    }
    if failures.is_empty() {
        let _ = fs::remove_dir(source);
    }
    if failures.is_empty() {
        None
    } else {
        Some(format!(
            "已切换到新目录，但旧目录部分文件未能清理（可能被占用）：{}",
            failures.join("；")
        ))
    }
}

fn restore_engine(runtime: &Runtime, data_dir: &Path) -> Result<(), String> {
    runtime.supervisor.resume(data_dir.to_path_buf())
}

fn switch_data_dir(
    runtime: &Runtime,
    prefs_file: &Path,
    new_dir: &str,
    migrate: bool,
    remove_old: bool,
) -> Result<RuntimeHandshake, String> {
    if runtime.data_dir_from_env {
        return Err("当前数据目录由环境变量 SHIGUANG_DATA_DIR 指定，环境变量覆盖期间不可在界面修改目录".to_string());
    }
    let _switch_guard = runtime
        .data_switch
        .lock()
        .map_err(|_| "数据目录切换状态不可用".to_string())?;
    let current = runtime
        .data_dir
        .lock()
        .map_err(|_| "数据目录状态不可用".to_string())?
        .clone();
    let target = validate_new_data_dir(&current, new_dir, migrate)?;

    match runtime.supervisor.suspend() {
        Ok(true) => {}
        Ok(false) => {
            let _ = restore_engine(runtime, &current);
            return Err("本地引擎未能安全停止，已保留原数据目录并尝试恢复旧引擎".to_string());
        }
        Err(error) => return Err(error),
    }

    let migrated_files = if migrate {
        match copy_data_directory(&current, &target) {
            Ok(count) => count,
            Err(error) => {
                let _ = restore_engine(runtime, &current);
                return Err(format!(
                    "迁移数据失败，已保留原目录并恢复旧引擎：{error}"
                ));
            }
        }
    } else {
        0
    };

    if let Err(error) = runtime.supervisor.resume(target.clone()) {
        let _ = restore_engine(runtime, &current);
        return Err(format!(
            "无法在新目录启动本地引擎，已保留原目录并恢复旧引擎：{error}"
        ));
    }

    {
        let _prefs_guard = runtime
            .prefs_lock
            .lock()
            .map_err(|_| "偏好文件状态不可用".to_string())?;
        let mut prefs = load_desktop_prefs(prefs_file);
        prefs.data_dir = Some(target.to_string_lossy().to_string());
        if let Err(error) = save_desktop_prefs(prefs_file, &prefs) {
            let _ = runtime.supervisor.suspend();
            let _ = restore_engine(runtime, &current);
            return Err(format!(
                "保存数据目录偏好失败，已恢复旧目录和旧引擎：{error}"
            ));
        }
    }

    *runtime
        .data_dir
        .lock()
        .map_err(|_| "数据目录状态不可用".to_string())? = target.clone();

    let cleanup_warning = if migrate && remove_old {
        cleanup_old_data(&current, &target)
    } else {
        None
    };
    let mut handshake = runtime_snapshot(runtime).map_err(|error| error.to_string())?;
    handshake.migrated_files = Some(migrated_files);
    handshake.cleanup_warning = cleanup_warning;
    Ok(handshake)
}

#[tauri::command]
async fn set_data_dir(
    app: AppHandle,
    new_dir: String,
    migrate: bool,
    remove_old: bool,
) -> Result<RuntimeHandshake, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let runtime = app.state::<Runtime>();
        let prefs_file = prefs_path().ok_or_else(|| "无法确定偏好文件路径".to_string())?;
        switch_data_dir(&runtime, &prefs_file, &new_dir, migrate, remove_old)
    })
    .await
    .map_err(|_| "数据目录切换任务失败".to_string())?
}

fn bridge_executable() -> Result<PathBuf, String> {
    let exe = env::current_exe().map_err(|error| format!("无法确定拾光程序路径（{error}）"))?;
    let directory = exe
        .parent()
        .ok_or_else(|| "无法确定拾光程序目录".to_string())?;
    let name = if cfg!(windows) {
        "shiguang-mcp-bridge.exe"
    } else {
        "shiguang-mcp-bridge"
    };
    let candidate = directory.join(name);
    if candidate.is_file() {
        return Ok(candidate);
    }
    let dev = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .join("target")
        .join("debug")
        .join(name);
    if dev.is_file() {
        return Ok(dev);
    }
    Err("未找到本机桥接程序 shiguang-mcp-bridge，请重新安装拾光桌面端".to_string())
}

fn probe_bridge(bridge: &Path, agent_id: &str) -> (bool, String) {
    use std::io::{BufRead, BufReader};
    use std::process::{Command, Stdio};

    let mut command = Command::new(bridge);
    command
        .arg("--agent-id")
        .arg(agent_id)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x08000000);
    }
    let mut child = match command.spawn() {
        Ok(child) => child,
        Err(error) => return (false, format!("无法启动桥接校验：{error}")),
    };
    if let Some(mut stdin) = child.stdin.take() {
        let _ = writeln!(
            stdin,
            "{}",
            serde_json::json!({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}})
        );
        let _ = stdin.flush();
    }
    let Some(stdout) = child.stdout.take() else {
        let _ = child.kill();
        let _ = child.wait();
        return (false, "无法读取桥接校验输出".to_string());
    };
    let (sender, receiver) = std::sync::mpsc::sync_channel(1);
    std::thread::spawn(move || {
        let mut reader = BufReader::new(stdout);
        let mut line = String::new();
        let result = reader
            .read_line(&mut line)
            .map(|count| if count == 0 { None } else { Some(line) });
        let _ = sender.send(result);
    });
    let line = match receiver.recv_timeout(std::time::Duration::from_secs(8)) {
        Ok(Ok(Some(line))) => line,
        Ok(_) => {
            let _ = child.kill();
            let _ = child.wait();
            return (false, "桥接程序未返回校验响应".to_string());
        }
        Err(_) => {
            let _ = child.kill();
            let _ = child.wait();
            return (false, "桥接校验超时".to_string());
        }
    };
    let _ = child.kill();
    let _ = child.wait();
    match serde_json::from_str::<serde_json::Value>(&line) {
        Ok(value) if value.get("result").is_some() && value.get("error").is_none() => {
            (true, "桥接与拾光 MCP 协议校验通过".to_string())
        }
        Ok(value) => (
            false,
            value
                .pointer("/error/message")
                .and_then(|item| item.as_str())
                .unwrap_or("桥接校验失败")
                .to_string(),
        ),
        Err(_) => (false, "桥接校验返回格式无效".to_string()),
    }
}

#[tauri::command]
async fn detect_local_assistants() -> Result<Vec<assistant_setup::AssistantDetection>, String> {
    tauri::async_runtime::spawn_blocking(|| {
        let env = SetupEnv::from_process_env()?;
        Ok(detect_all(&env))
    })
    .await
    .map_err(|_| "检测本机助手任务失败".to_string())?
}

#[tauri::command]
async fn install_local_assistant(
    client_type: String,
    agent_id: String,
) -> Result<assistant_setup::InstallOutcome, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let client = ClientType::parse(&client_type)?;
        let env = SetupEnv::from_process_env()?;
        let bridge = bridge_executable()?;
        let store = BackupStore::new(env.backup_dir(), DpapiCipher);
        let mut outcome = assistant_setup::install(&env, &store, client, &agent_id, &bridge)?;
        let (verified, message) = probe_bridge(&bridge, &agent_id);
        outcome.bridge_verified = Some(verified);
        outcome.bridge_message = Some(message);
        Ok(outcome)
    })
    .await
    .map_err(|_| "接入本机助手任务失败".to_string())?
}

#[tauri::command]
async fn restore_local_assistant(
    client_type: String,
) -> Result<assistant_setup::RestoreOutcome, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let client = ClientType::parse(&client_type)?;
        let env = SetupEnv::from_process_env()?;
        let store = BackupStore::new(env.backup_dir(), DpapiCipher);
        assistant_setup::restore(&env, &store, client)
    })
    .await
    .map_err(|_| "还原本机助手任务失败".to_string())?
}

fn main() {
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, args, _| {
            if should_show_window_for_invocation(&args) {
                show_window(app);
            }
        }))
        .invoke_handler(tauri::generate_handler![
            runtime_handshake,
            get_autostart,
            set_autostart,
            retry_engine,
            restart_engine,
            set_capture_exclusion,
            set_data_dir,
            detect_local_assistants,
            install_local_assistant,
            restore_local_assistant
        ])
        .setup(|app| {
            let window = app
                .get_webview_window("main")
                .expect("configured main window");
            let prefs = prefs_path()
                .as_deref()
                .map(load_desktop_prefs)
                .unwrap_or_default();
            let enabled = prefs.hide_window_from_capture;
            let capture_exclusion = protect_window(&window, enabled);
            let show = MenuItem::with_id(app, "show", "显示拾光", true, None::<&str>)?;
            let protection_item = CheckMenuItem::with_id(
                app, "protection", "截屏时隐藏拾光（窗口保护）", true,
                matches!(capture_exclusion, CaptureExclusion::Enabled), None::<&str>,
            )?;
            let pause = MenuItem::with_id(app, "pause", "暂停记录 1 小时", true, None::<&str>)?;
            let resume = MenuItem::with_id(app, "resume", "恢复记录", true, None::<&str>)?;
            let quit = MenuItem::with_id(app, "quit", "退出拾光", true, None::<&str>)?;
            TrayIconBuilder::new()
                .icon(app.default_window_icon().expect("bundled icon").clone())
                .tooltip("拾光")
                .menu(&Menu::with_items(app, &[&show, &protection_item, &pause, &resume, &quit])?)
                .show_menu_on_left_click(false)
                .on_menu_event(|app, event| {
                    let handshake = || {
                        let runtime = app.state::<Runtime>();
                        runtime.supervisor.snapshot().handshake
                    };
                    match event.id().as_ref() {
                        "show" => show_window(app),
                        "protection" => {
                            let handle = app.clone();
                            let item = app.state::<Runtime>().protection_item.clone();
                            if let Ok(enabled) = item.is_checked() {
                                std::thread::spawn(move || {
                                    let result = update_capture_exclusion(handle.clone(), enabled);
                                    if result.is_err() {
                                        let runtime = handle.state::<Runtime>();
                                        if let Ok(state) = runtime.capture_exclusion.lock() {
                                            let _ = item.set_checked(matches!(*state, CaptureExclusion::Enabled));
                                        };
                                    }
                                    if !enabled {
                                        show_window(&handle);
                                    }
                                });
                            }
                        }
                        "pause" => {
                            if let Some(handshake) = handshake() {
                                std::thread::spawn(move || {
                                    let _ = pause_capture_at(
                                        &handshake.base_url,
                                        &handshake.token,
                                        Some(60),
                                    );
                                });
                            }
                        }
                        "resume" => {
                            if let Some(handshake) = handshake() {
                                std::thread::spawn(move || {
                                    let _ = resume_capture_at(
                                        &handshake.base_url,
                                        &handshake.token,
                                    );
                                });
                            }
                        }
                        "quit" => app.exit(0),
                        _ => {}
                    }
                })
                .on_tray_icon_event(|tray, event| {
                    if let TrayIconEvent::Click {
                        button: MouseButton::Left,
                        button_state: MouseButtonState::Up,
                        ..
                    } = event
                    {
                        show_window(tray.app_handle());
                    }
                })
                .build(app)?;
            let (data_dir, data_dir_from_env, resolve_error) = match resolve_data_dir() {
                Ok((data_dir, from_env)) => (data_dir, from_env, None),
                Err(error) => (
                    default_data_dir().unwrap_or_default(),
                    false,
                    Some(error.to_string()),
                ),
            };
            let event_handle = app.handle().clone();
            let emitter = Arc::new(move |payload: EngineStateEvent| {
                let _ = event_handle.emit("engine-state-changed", payload);
            });
            let supervisor = if let Some(error) = resolve_error {
                EngineSupervisor::unavailable(data_dir.clone(), error, emitter)
            } else {
                let (supervisor, _) = EngineSupervisor::start(data_dir.clone(), emitter);
                supervisor
            };
            let auto_start = read_autostart_state().unwrap_or(prefs.auto_start);
            app.manage(Runtime {
                supervisor,
                capture_exclusion: Mutex::new(capture_exclusion),
                protection_item,
                data_dir: Mutex::new(data_dir),
                data_dir_from_env,
                data_switch: Mutex::new(()),
                prefs_lock: Mutex::new(()),
                autostart: Mutex::new(auto_start),
                exiting: AtomicBool::new(false),
                shutdown_complete: AtomicBool::new(false),
            });
            if !launched_from_autostart() {
                show_window(app.handle());
            }
            Ok(())
        })
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                api.prevent_close();
                let _ = window.hide();
            }
        })
        .build(tauri::generate_context!())
        .expect("could not initialize Shiguang");

    app.run(|app, event| {
        if let RunEvent::ExitRequested { api, .. } = event {
            let runtime = app.state::<Runtime>();
            if runtime.shutdown_complete.load(Ordering::Acquire) {
                return;
            }
            api.prevent_exit();
            if runtime.exiting.swap(true, Ordering::AcqRel) {
                return;
            }
            let app = app.clone();
            std::thread::spawn(move || {
                let drained = app.state::<Runtime>().supervisor.shutdown();
                if !drained {
                    eprintln!("拾光引擎未确认排空后退出");
                }
                let runtime = app.state::<Runtime>();
                runtime.shutdown_complete.store(true, Ordering::Release);
                runtime.exiting.store(false, Ordering::Release);
                app.exit(i32::from(!drained));
            });
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn recover_disconnected_screen_and_unreachable_title_bar() {
        let primary = (0, 0, 1920, 1040);
        let left = (-1600, 0, 1600, 900);
        assert!(title_bar_visible((25, 25, 1160), primary));
        assert!(title_bar_visible((-1450, 40, 1160), left));
        assert!(!title_bar_visible((-1450, 40, 1160), primary));
        assert!(!title_bar_visible((1900, 20, 1160), primary));
        assert!(!title_bar_visible((25, -500, 1160), primary));
    }

    #[test]
    fn restores_visible_window_even_when_affinity_fails() {
        let steps = std::cell::RefCell::new(Vec::new());
        let result = switch_affinity(
            true,
            false,
            || {
                steps.borrow_mut().push("hide");
                true
            },
            || {
                steps.borrow_mut().push("apply");
                CaptureExclusion::Failed { code: 5 }
            },
            || steps.borrow_mut().push("restore"),
        );
        assert!(matches!(result, Ok(CaptureExclusion::Failed { code: 5 })));
        assert_eq!(*steps.borrow(), ["hide", "apply", "restore"]);
    }

    #[test]
    fn preserves_tray_and_minimized_windows_and_aborts_on_hide_failure() {
        for (visible, minimized) in [(false, false), (true, true), (false, true)] {
            let result = switch_affinity(
                visible,
                minimized,
                || panic!(),
                || CaptureExclusion::Enabled,
                || panic!(),
            );
            assert!(matches!(result, Ok(CaptureExclusion::Enabled)));
        }
        assert!(switch_affinity(true, false, || false, || panic!(), || panic!()).is_err());
    }

    #[test]
    fn serializes_capture_exclusion_states() {
        assert_eq!(
            serde_json::to_value(CaptureExclusion::Failed { code: 5 }).unwrap(),
            serde_json::json!({"status": "failed", "code": 5}),
        );
        assert_eq!(
            serde_json::to_value(CaptureExclusion::Enabled).unwrap(),
            serde_json::json!({"status": "enabled"}),
        );
        assert_eq!(
            serde_json::to_value(CaptureExclusion::Disabled).unwrap(),
            serde_json::json!({"status": "disabled"}),
        );
    }

    #[test]
    fn capture_preference_defaults_and_replaces_existing_file() {
        let root = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../target")
            .join(format!("prefs-test-{}", std::process::id()));
        let path = root.join("desktop-prefs.json");
        assert!(load_capture_preference(&path));
        save_capture_preference(&path, false).unwrap();
        assert!(!load_capture_preference(&path));
        assert_eq!(
            fs::read_to_string(&path).unwrap(),
            r#"{"hideWindowFromCapture":false}"#
        );
        save_capture_preference(&path, true).unwrap();
        assert!(load_capture_preference(&path));
        fs::write(&path, b"{invalid").unwrap();
        assert!(load_capture_preference(&path));
        fs::remove_file(path).unwrap();
        fs::remove_dir(root).unwrap();
    }

    fn temp_test_root(name: &str) -> PathBuf {
        let root = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../target")
            .join(format!("{name}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        fs::create_dir_all(&root).unwrap();
        root
    }

    #[test]
    fn desktop_prefs_keeps_legacy_json_and_merges_both_fields() {
        let root = temp_test_root("prefs-compat");
        let path = root.join("desktop-prefs.json");
        fs::write(&path, r#"{"hideWindowFromCapture":false}"#).unwrap();
        let loaded = load_desktop_prefs(&path);
        assert!(!loaded.hide_window_from_capture);
        assert_eq!(loaded.data_dir, None);
        assert!(!loaded.auto_start);

        let mut prefs = load_desktop_prefs(&path);
        prefs.data_dir = Some("E:\\ShiguangData".to_string());
        prefs.auto_start = true;
        save_desktop_prefs(&path, &prefs).unwrap();
        save_capture_preference(&path, true).unwrap();
        let saved = load_desktop_prefs(&path);
        assert!(saved.hide_window_from_capture);
        assert_eq!(saved.data_dir.as_deref(), Some("E:\\ShiguangData"));
        assert!(saved.auto_start);
        let raw = fs::read_to_string(&path).unwrap();
        assert!(raw.contains(r#""autoStart":true"#));

        save_capture_preference(&path, false).unwrap();
        let mut update = load_desktop_prefs(&path);
        update.data_dir = Some("D:\\ShiguangData".to_string());
        save_desktop_prefs(&path, &update).unwrap();
        let saved = load_desktop_prefs(&path);
        assert!(!saved.hide_window_from_capture);
        assert_eq!(saved.data_dir.as_deref(), Some("D:\\ShiguangData"));

        fs::write(&path, r#"{"dataDir":"E:\\ShiguangData"}"#).unwrap();
        let saved = load_desktop_prefs(&path);
        assert!(saved.hide_window_from_capture);
        assert_eq!(saved.data_dir.as_deref(), Some("E:\\ShiguangData"));
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn only_autostart_invocations_start_hidden() {
        let manual = vec!["Shiguang.exe".to_string()];
        let silent = vec!["Shiguang.exe".to_string(), "--autostart".to_string()];
        assert!(should_show_window_for_invocation(&manual));
        assert!(!should_show_window_for_invocation(&silent));
    }

    #[test]
    fn data_dir_resolution_prefers_env_then_prefs_then_default() {
        let root = temp_test_root("data-dir-resolution");
        let prefs_path = root.join("desktop-prefs.json");
        fs::write(&prefs_path, r#"{"dataDir":"D:\\FromPrefs"}"#).unwrap();
        let (resolved, from_env) = resolve_data_dir_with(
            Some(OsString::from("E:\\FromEnv")),
            Some(&prefs_path),
            Some(OsString::from("C:\\LocalAppData")),
        )
        .unwrap();
        assert_eq!(resolved, PathBuf::from("E:\\FromEnv"));
        assert!(from_env);

        let (resolved, from_env) = resolve_data_dir_with(
            Some(OsString::from("   ")),
            Some(&prefs_path),
            Some(OsString::from("C:\\LocalAppData")),
        )
        .unwrap();
        assert_eq!(resolved, PathBuf::from("D:\\FromPrefs"));
        assert!(!from_env);

        let empty_prefs = root.join("empty-prefs.json");
        fs::write(&empty_prefs, r#"{"dataDir":"  "}"#).unwrap();
        let (resolved, from_env) = resolve_data_dir_with(
            None,
            Some(&empty_prefs),
            Some(OsString::from("C:\\LocalAppData")),
        )
        .unwrap();
        assert_eq!(
            resolved,
            PathBuf::from("C:\\LocalAppData").join("Shiguang").join("data")
        );
        assert!(!from_env);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn validates_new_data_dir_and_rejects_unsafe_paths() {
        let root = temp_test_root("validate-data-dir");
        let current = root.join("current");
        fs::create_dir_all(&current).unwrap();

        assert!(validate_new_data_dir(&current, "relative\\data", false)
            .unwrap_err()
            .contains("绝对路径"));
        assert!(validate_new_data_dir(&current, "   ", false)
            .unwrap_err()
            .contains("请输入"));
        assert!(validate_new_data_dir(&current, &current.to_string_lossy(), false)
            .unwrap_err()
            .contains("相同"));
        let child = current.join("nested");
        assert!(validate_new_data_dir(&current, &child.to_string_lossy(), false)
            .unwrap_err()
            .contains("父目录或子目录"));
        let parent = root.to_string_lossy().to_string();
        assert!(validate_new_data_dir(&current, &parent, false)
            .unwrap_err()
            .contains("父目录或子目录"));

        let target = root.join("target");
        fs::create_dir_all(&target).unwrap();
        fs::write(target.join("context.sqlite3"), b"existing").unwrap();
        assert!(validate_new_data_dir(&current, &target.to_string_lossy(), true)
            .unwrap_err()
            .contains("context.sqlite3"));
        assert!(validate_new_data_dir(&current, &target.to_string_lossy(), false).is_ok());
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn copies_data_directory_verifies_and_cleans_legacy_cache() {
        let root = temp_test_root("copy-data-dir");
        let source = root.join("source");
        let target = root.join("target");
        fs::create_dir_all(source.join("frames/2026/12/18")).unwrap();
        fs::create_dir_all(source.join("thumbnails")).unwrap();
        fs::write(source.join("context.sqlite3"), b"sqlite-synthetic").unwrap();
        fs::write(source.join("context.sqlite3-wal"), b"wal").unwrap();
        fs::write(source.join("frames/2026/12/18/a.jpg"), b"frame-a").unwrap();
        fs::write(source.join("frames/2026/12/18/b.jpg"), b"frame-bb").unwrap();
        fs::write(source.join("thumbnails/old.jpg"), b"cache").unwrap();
        fs::write(source.join("personal.sqlite3"), b"legacy").unwrap();

        let count = copy_data_directory(&source, &target).unwrap();
        assert_eq!(count, 4);
        assert_eq!(
            fs::read(target.join("context.sqlite3")).unwrap(),
            b"sqlite-synthetic"
        );
        assert_eq!(
            fs::read(target.join("frames/2026/12/18/a.jpg")).unwrap(),
            b"frame-a"
        );
        assert!(!target.join("thumbnails").exists());
        assert!(!target.join("personal.sqlite3").exists());

        let failure_target = root.join("failure-target");
        fs::create_dir_all(failure_target.join("frames")).unwrap();
        fs::write(failure_target.join("context.sqlite3"), b"keep").unwrap();
        assert!(copy_data_directory(&source, &failure_target)
            .unwrap_err()
            .contains("拒绝覆盖"));
        assert_eq!(fs::read(failure_target.join("context.sqlite3")).unwrap(), b"keep");

        assert!(copy_data_directory(&source, &target)
            .unwrap_err()
            .contains("拒绝覆盖"));

        assert_eq!(cleanup_old_data(&source, &target), None);
        assert!(!source.join("context.sqlite3").exists());
        assert!(!source.join("context.sqlite3-wal").exists());
        assert!(!source.join("frames").exists());
        assert!(!source.join("thumbnails").exists());
        assert!(!source.join("personal.sqlite3").exists());
        assert!(!source.exists());
        fs::remove_dir_all(root).unwrap();
    }
}
