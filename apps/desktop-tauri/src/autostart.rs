use std::path::Path;

pub const VALUE_NAME: &str = "Shiguang";

pub trait AutostartBackend {
    fn read(&self) -> Result<Option<String>, String>;
    fn write(&self, command: &str) -> Result<(), String>;
    fn remove(&self) -> Result<(), String>;
}

pub fn command_for_exe(exe: &Path) -> String {
    format!("\"{}\" --autostart", exe.display())
}

pub fn contains_autostart_flag<I, S>(args: I) -> bool
where
    I: IntoIterator<Item = S>,
    S: AsRef<str>,
{
    args.into_iter().any(|arg| arg.as_ref() == "--autostart")
}

pub fn is_autostart_invocation(args: &[String]) -> bool {
    contains_autostart_flag(args.iter().skip(1))
}

pub fn is_enabled(
    backend: &dyn AutostartBackend,
    _exe: &Path,
) -> Result<bool, String> {
    let value = backend.read()?;
    Ok(value
        .as_deref()
        .map(|command| contains_autostart_flag(command.split_whitespace()))
        .unwrap_or(false))
}

pub fn set_enabled(
    backend: &dyn AutostartBackend,
    exe: &Path,
    enabled: bool,
) -> Result<(), String> {
    if enabled {
        backend.write(&command_for_exe(exe))
    } else {
        backend.remove()
    }
}

#[cfg(windows)]
pub fn platform_backend() -> Box<dyn AutostartBackend> {
    Box::new(WindowsRunBackend)
}

#[cfg(not(windows))]
pub fn platform_backend() -> Box<dyn AutostartBackend> {
    Box::new(UnsupportedBackend)
}

#[cfg(not(windows))]
struct UnsupportedBackend;

#[cfg(not(windows))]
impl AutostartBackend for UnsupportedBackend {
    fn read(&self) -> Result<Option<String>, String> {
        Err("仅 Windows 支持开机自启".to_string())
    }

    fn write(&self, _command: &str) -> Result<(), String> {
        Err("仅 Windows 支持开机自启".to_string())
    }

    fn remove(&self) -> Result<(), String> {
        Err("仅 Windows 支持开机自启".to_string())
    }
}

#[cfg(windows)]
struct WindowsRunBackend;

#[cfg(windows)]
const RUN_KEY: &str = r"Software\Microsoft\Windows\CurrentVersion\Run";

#[cfg(windows)]
fn wide(value: &str) -> Vec<u16> {
    value.encode_utf16().chain(std::iter::once(0)).collect()
}

#[cfg(windows)]
fn registry_error(action: &str, code: u32) -> String {
    format!("{action}失败（Windows 错误代码 {code}）")
}

#[cfg(windows)]
fn open_run_key(access: u32) -> Result<windows_sys::Win32::System::Registry::HKEY, u32> {
    use windows_sys::Win32::Foundation::ERROR_SUCCESS;
    use windows_sys::Win32::System::Registry::{RegOpenKeyExW, HKEY, HKEY_CURRENT_USER};

    let subkey = wide(RUN_KEY);
    let mut key: HKEY = std::ptr::null_mut();
    let status = unsafe { RegOpenKeyExW(HKEY_CURRENT_USER, subkey.as_ptr(), 0, access, &mut key) };
    if status == ERROR_SUCCESS {
        Ok(key)
    } else {
        Err(status)
    }
}

#[cfg(windows)]
impl AutostartBackend for WindowsRunBackend {
    fn read(&self) -> Result<Option<String>, String> {
        use windows_sys::Win32::Foundation::{ERROR_FILE_NOT_FOUND, ERROR_SUCCESS};
        use windows_sys::Win32::System::Registry::{
            RegCloseKey, RegQueryValueExW, KEY_QUERY_VALUE, REG_SZ,
        };

        let key = match open_run_key(KEY_QUERY_VALUE) {
            Ok(key) => key,
            Err(ERROR_FILE_NOT_FOUND) => return Ok(None),
            Err(code) => return Err(registry_error("读取开机自启注册表", code)),
        };
        let result = (|| {
            let name = wide(VALUE_NAME);
            let mut kind = 0u32;
            let mut size = 0u32;
            let status = unsafe {
                RegQueryValueExW(
                    key,
                    name.as_ptr(),
                    std::ptr::null(),
                    &mut kind,
                    std::ptr::null_mut(),
                    &mut size,
                )
            };
            if status == ERROR_FILE_NOT_FOUND {
                return Ok(None);
            }
            if status != ERROR_SUCCESS {
                return Err(registry_error("读取开机自启注册表", status));
            }
            if kind != REG_SZ {
                return Err("开机自启注册表值类型无效".to_string());
            }
            let mut bytes = vec![0u8; size as usize];
            let mut actual = size;
            let status = unsafe {
                RegQueryValueExW(
                    key,
                    name.as_ptr(),
                    std::ptr::null(),
                    &mut kind,
                    bytes.as_mut_ptr(),
                    &mut actual,
                )
            };
            if status != ERROR_SUCCESS {
                return Err(registry_error("读取开机自启注册表", status));
            }
            bytes.truncate(actual as usize);
            if bytes.len() % 2 != 0 {
                return Err("开机自启注册表值格式无效".to_string());
            }
            let mut units: Vec<u16> = bytes
                .chunks_exact(2)
                .map(|chunk| u16::from_le_bytes([chunk[0], chunk[1]]))
                .collect();
            while units.last() == Some(&0) {
                units.pop();
            }
            String::from_utf16(&units)
                .map(Some)
                .map_err(|_| "开机自启注册表文本无效".to_string())
        })();
        unsafe {
            RegCloseKey(key);
        }
        result
    }

    fn write(&self, command: &str) -> Result<(), String> {
        use windows_sys::Win32::Foundation::ERROR_SUCCESS;
        use windows_sys::Win32::System::Registry::{
            RegCloseKey, RegSetValueExW, KEY_SET_VALUE, REG_SZ,
        };

        let key = open_run_key(KEY_SET_VALUE).map_err(|code| registry_error("写入开机自启注册表", code))?;
        let name = wide(VALUE_NAME);
        let data = wide(command);
        let bytes: Vec<u8> = data.iter().flat_map(|unit| unit.to_le_bytes()).collect();
        let status = unsafe {
            RegSetValueExW(
                key,
                name.as_ptr(),
                0,
                REG_SZ,
                bytes.as_ptr(),
                bytes.len() as u32,
            )
        };
        unsafe {
            RegCloseKey(key);
        }
        if status == ERROR_SUCCESS {
            Ok(())
        } else {
            Err(registry_error("写入开机自启注册表", status))
        }
    }

    fn remove(&self) -> Result<(), String> {
        use windows_sys::Win32::Foundation::{ERROR_FILE_NOT_FOUND, ERROR_SUCCESS};
        use windows_sys::Win32::System::Registry::{
            RegCloseKey, RegDeleteValueW, KEY_SET_VALUE,
        };

        let key = open_run_key(KEY_SET_VALUE).map_err(|code| registry_error("打开开机自启注册表", code))?;
        let name = wide(VALUE_NAME);
        let status = unsafe { RegDeleteValueW(key, name.as_ptr()) };
        unsafe {
            RegCloseKey(key);
        }
        if status == ERROR_SUCCESS || status == ERROR_FILE_NOT_FOUND {
            Ok(())
        } else {
            Err(registry_error("移除开机自启注册表", status))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex;

    struct MemoryBackend {
        value: Mutex<Option<String>>,
    }

    impl MemoryBackend {
        fn new() -> Self {
            Self {
                value: Mutex::new(None),
            }
        }
    }

    impl AutostartBackend for MemoryBackend {
        fn read(&self) -> Result<Option<String>, String> {
            Ok(self.value.lock().unwrap().clone())
        }

        fn write(&self, command: &str) -> Result<(), String> {
            *self.value.lock().unwrap() = Some(command.to_string());
            Ok(())
        }

        fn remove(&self) -> Result<(), String> {
            *self.value.lock().unwrap() = None;
            Ok(())
        }
    }

    #[test]
    fn writes_quoted_command_with_autostart_flag_and_tracks_state() {
        let backend = MemoryBackend::new();
        let exe = Path::new(r"C:\Program Files\Shiguang\Shiguang.exe");
        assert!(!is_enabled(&backend, exe).unwrap());

        set_enabled(&backend, exe, true).unwrap();
        assert_eq!(
            backend.read().unwrap().as_deref(),
            Some(r#""C:\Program Files\Shiguang\Shiguang.exe" --autostart"#)
        );
        assert!(is_enabled(&backend, exe).unwrap());

        set_enabled(&backend, exe, false).unwrap();
        assert_eq!(backend.read().unwrap(), None);
        assert!(!is_enabled(&backend, exe).unwrap());
    }

    #[test]
    fn detects_silent_autostart_only_from_process_arguments() {
        let manual = vec!["Shiguang.exe".to_string()];
        let autostart = vec!["Shiguang.exe".to_string(), "--autostart".to_string()];
        let flag_only = vec!["--autostart".to_string()];
        assert!(!is_autostart_invocation(&manual));
        assert!(is_autostart_invocation(&autostart));
        assert!(!is_autostart_invocation(&flag_only));
    }
}
