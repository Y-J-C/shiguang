use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine as _};
use reqwest::{blocking::Client, redirect::Policy, Url};
use serde::{Deserialize, Serialize};
use std::{
    env,
    ffi::OsString,
    io::{BufRead, BufReader, Read},
    path::{Path, PathBuf},
    process::{Child, Command, ExitStatus, Stdio},
    sync::mpsc,
    thread,
    time::{Duration, Instant},
};

#[cfg(windows)]
use std::os::windows::process::CommandExt;

#[derive(Clone, Deserialize, Serialize)]
pub struct Handshake {
    #[serde(rename(serialize = "baseUrl", deserialize = "url"))]
    pub(crate) base_url: String,
    pub(crate) token: String,
}

impl Handshake {
    fn parse(line: &[u8]) -> Result<Self, &'static str> {
        let handshake: Self = serde_json::from_slice(line).map_err(|_| "引擎握手格式无效")?;
        let url = Url::parse(&handshake.base_url).map_err(|_| "引擎地址无效")?;
        let canonical = url.port().map(|port| format!("http://127.0.0.1:{port}"));
        if canonical.as_deref() != Some(handshake.base_url.as_str()) || url.port() == Some(0) {
            return Err("引擎地址必须是 IPv4 回环 HTTP 地址");
        }
        if !matches!(URL_SAFE_NO_PAD.decode(&handshake.token), Ok(bytes) if bytes.len() == 32) {
            return Err("引擎令牌格式无效");
        }
        Ok(handshake)
    }
}

#[derive(Deserialize, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
enum CaptureState {
    Running,
    Draining,
    Stopped,
}

#[derive(Deserialize)]
#[allow(dead_code)]
struct CaptureResponse {
    state: CaptureState,
    #[serde(default)]
    paused: bool,
    #[serde(default)]
    pause_reason: Option<String>,
    #[serde(default)]
    paused_app: Option<String>,
}

pub struct Engine {
    child: Child,
    pub handshake: Handshake,
}

pub trait ManagedEngine: Send {
    fn handshake(&self) -> Handshake;
    fn is_running(&mut self) -> bool;
    fn health_ok(&self, timeout: Duration) -> bool;
    fn stop(&mut self) -> bool;
}

fn service_config_path() -> Option<PathBuf> {
    env::var_os("SHIGUANG_SERVICE_CONFIG")
        .map(PathBuf::from)
        .or_else(|| {
            env::var_os("LOCALAPPDATA").map(|root| {
                PathBuf::from(root)
                    .join("Shiguang")
                    .join("service-config.json")
            })
        })
        .filter(|path| path.is_file())
}

fn managed_engine_args(data_dir: &Path, service_config: Option<&Path>) -> Vec<OsString> {
    let mut args = vec![
        "-B".into(),
        "-m".into(),
        "shiguang_engine".into(),
        "serve".into(),
        "--managed".into(),
        "--enable-capture".into(),
        "--exclude-pid".into(),
        std::process::id().to_string().into(),
        "--data-dir".into(),
        data_dir.as_os_str().to_owned(),
    ];
    if let Some(config) = service_config {
        args.push("--service-config".into());
        args.push(config.as_os_str().to_owned());
    }
    args
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct EngineRuntime {
    python: OsString,
    pythonpath: Option<OsString>,
    clear_pythonpath: bool,
    tzpath: Option<OsString>,
    isolate_user_site: bool,
}

fn bundled_python_in(app_dir: &Path) -> Option<PathBuf> {
    let candidates: &[&str] = if cfg!(windows) {
        &["runtime/python.exe", "runtime/Scripts/python.exe"]
    } else {
        &["runtime/bin/python3", "runtime/bin/python"]
    };
    candidates
        .iter()
        .map(|relative| app_dir.join(relative))
        .find(|path| path.is_file())
}

fn bundled_tzpath_in(app_dir: &Path) -> Option<PathBuf> {
    let candidates = [
        app_dir.join("runtime/Lib/site-packages/tzdata/zoneinfo"),
        app_dir.join("runtime/share/zoneinfo"),
    ];
    candidates
        .into_iter()
        .find(|zones| zones.join("UTC").is_file())
}

fn resolve_engine_runtime(
    explicit_python: Option<OsString>,
    exe_dir: Option<&Path>,
    checkout: Option<&Path>,
    inherited_pythonpath: Option<OsString>,
    inherited_tzpath: Option<OsString>,
) -> Result<EngineRuntime, &'static str> {
    let explicit = explicit_python.filter(|value| !value.to_string_lossy().trim().is_empty());
    let has_tzpath = inherited_tzpath
        .as_ref()
        .is_some_and(|value| !value.to_string_lossy().trim().is_empty());

    if explicit.is_none() {
        if let Some(app_dir) = exe_dir {
            if let Some(bundled_python) = bundled_python_in(app_dir) {
                let bundled_source = app_dir.join("engine/src");
                let pythonpath = if bundled_source.join("shiguang_engine/__main__.py").is_file() {
                    Some(bundled_source.into_os_string())
                } else {
                    None
                };
                let tzpath = if has_tzpath {
                    None
                } else {
                    bundled_tzpath_in(app_dir).map(PathBuf::into_os_string)
                };
                return Ok(EngineRuntime {
                    python: bundled_python.into_os_string(),
                    clear_pythonpath: pythonpath.is_none(),
                    pythonpath,
                    tzpath,
                    isolate_user_site: true,
                });
            }
        }
    }

    let python = explicit.unwrap_or_else(|| "python".into());
    let mut pythonpath = None;
    let mut tzpath = None;
    if let Some(root) = checkout {
        let source = root.join("engine/src");
        if source.join("shiguang_engine/__main__.py").is_file() {
            let inherited = inherited_pythonpath.unwrap_or_default();
            let paths = std::iter::once(source)
                .chain(env::split_paths(&inherited).filter(|path| !path.as_os_str().is_empty()));
            pythonpath = Some(env::join_paths(paths).map_err(|_| "无法构造 Python 模块路径")?);
            if cfg!(windows) && !has_tzpath {
                tzpath = [".venv", "engine/.venv"]
                    .into_iter()
                    .map(|directory| root.join(directory).join("Lib/site-packages/tzdata/zoneinfo"))
                    .find(|zones| zones.join("UTC").is_file())
                    .map(PathBuf::into_os_string);
            }
        }
    }

    Ok(EngineRuntime {
        python,
        pythonpath,
        clear_pythonpath: false,
        tzpath,
        isolate_user_site: false,
    })
}

impl Engine {
    #[allow(dead_code)]
    pub fn start() -> Result<Self, &'static str> {
        let data_dir = env::var_os("SHIGUANG_DATA_DIR")
            .filter(|value| !value.to_string_lossy().trim().is_empty())
            .map(PathBuf::from)
            .or_else(|| {
                env::var_os("LOCALAPPDATA")
                    .map(|root| PathBuf::from(root).join("Shiguang").join("data"))
            })
            .ok_or("无法确定拾光数据目录")?;
        Self::start_in(&data_dir)
    }

    pub fn start_in(data_dir: &Path) -> Result<Self, &'static str> {
        if !data_dir.is_absolute() {
            return Err("数据目录必须是绝对路径");
        }
        let exe_dir = env::current_exe()
            .ok()
            .and_then(|path| path.parent().map(Path::to_path_buf));
        let checkout = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../..");
        let runtime = resolve_engine_runtime(
            env::var_os("SHIGUANG_PYTHON"),
            exe_dir.as_deref(),
            Some(checkout.as_path()),
            env::var_os("PYTHONPATH"),
            env::var_os("PYTHONTZPATH"),
        )?;
        let service_config = service_config_path();
        let mut command = Command::new(&runtime.python);
        command
            .args(managed_engine_args(data_dir, service_config.as_deref()))
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null());
        if runtime.isolate_user_site {
            command.env("PYTHONNOUSERSITE", "1");
            command.env("PYTHONUTF8", "1");
        }
        if runtime.clear_pythonpath {
            command.env_remove("PYTHONPATH");
        } else if let Some(pythonpath) = &runtime.pythonpath {
            command.env("PYTHONPATH", pythonpath);
        }
        if let Some(tzpath) = &runtime.tzpath {
            command.env("PYTHONTZPATH", tzpath);
        }
        #[cfg(windows)]
        command.creation_flags(0x08000000);

        let mut child = command.spawn().map_err(|_| "无法启动 Python 本地引擎")?;
        let stdout = child.stdout.take().expect("piped stdout");
        let (send, receive) = mpsc::sync_channel(1);
        thread::spawn(move || {
            let mut line = Vec::new();
            let result = BufReader::new(stdout)
                .take(4096)
                .read_until(b'\n', &mut line)
                .map_err(|_| "无法读取引擎握手")
                .and_then(|_| {
                    if line.last() == Some(&b'\n') {
                        Handshake::parse(&line)
                    } else {
                        Err("引擎未返回完整握手")
                    }
                });
            let _ = send.send(result);
        });
        match receive
            .recv_timeout(Duration::from_secs(45))
            .unwrap_or(Err("等待引擎握手超时"))
        {
            Ok(handshake) => Ok(Self { child, handshake }),
            Err(error) => {
                child.stdin.take();
                if wait_for_exit(&mut child, Duration::from_secs(2)).is_none() {
                    let _ = child.kill();
                    let _ = child.wait();
                }
                Err(error)
            }
        }
    }

    pub fn is_running(&mut self) -> bool {
        matches!(self.child.try_wait(), Ok(None))
    }

    pub fn health_ok(&self, timeout: Duration) -> bool {
        health_at(
            &self.handshake.base_url,
            &self.handshake.token,
            timeout,
        )
    }

    pub fn stop(&mut self) -> bool {
        let drained = self.drain_capture();
        self.child.stdin.take();
        if let Some(status) = wait_for_exit(&mut self.child, Duration::from_secs(5)) {
            return drained && status.success();
        }
        let _ = self.child.kill();
        let _ = self.child.wait();
        false
    }

    #[allow(dead_code)]
    pub fn shutdown(mut self) -> bool {
        self.stop()
    }

    fn drain_capture(&self) -> bool {
        drain_capture_at(&self.handshake.base_url, &self.handshake.token)
    }

    #[allow(dead_code)]
    pub fn pause_capture(&self, duration_minutes: Option<u32>) -> bool {
        pause_capture_at(&self.handshake.base_url, &self.handshake.token, duration_minutes)
    }

    #[allow(dead_code)]
    pub fn resume_capture(&self) -> bool {
        resume_capture_at(&self.handshake.base_url, &self.handshake.token)
    }
}

impl ManagedEngine for Engine {
    fn handshake(&self) -> Handshake {
        self.handshake.clone()
    }

    fn is_running(&mut self) -> bool {
        Engine::is_running(self)
    }

    fn health_ok(&self, timeout: Duration) -> bool {
        Engine::health_ok(self, timeout)
    }

    fn stop(&mut self) -> bool {
        Engine::stop(self)
    }
}

fn health_at(base: &str, token: &str, timeout: Duration) -> bool {
    let Ok(client) = Client::builder()
        .no_proxy()
        .redirect(Policy::none())
        .timeout(timeout)
        .build()
    else {
        return false;
    };
    client
        .get(format!("{base}/v1/health"))
        .bearer_auth(token)
        .send()
        .and_then(|response| response.error_for_status())
        .is_ok()
}

fn drain_capture_at(base: &str, token: &str) -> bool {
    let Ok(client) = Client::builder()
        .no_proxy()
        .redirect(Policy::none())
        .timeout(Duration::from_secs(1))
        .build()
    else {
        return false;
    };
    let stop = client
        .post(format!("{base}/v1/capture/stop?persist=false"))
        .bearer_auth(token);
    let status = client.get(format!("{base}/v1/capture")).bearer_auth(token);
    let stopped = |request: reqwest::blocking::RequestBuilder| {
        request
            .send()
            .and_then(|response| response.error_for_status())
            .and_then(|response| response.json::<CaptureResponse>())
            .is_ok_and(|response| response.state == CaptureState::Stopped)
    };
    wait_for_drain(stopped(stop), Duration::from_secs(8), || {
        stopped(status.try_clone().expect("status has no body"))
    })
}

fn capture_control_at(base: &str, token: &str, path: &str, body: Option<serde_json::Value>) -> bool {
    let Ok(client) = Client::builder()
        .no_proxy()
        .redirect(Policy::none())
        .timeout(Duration::from_secs(2))
        .build()
    else {
        return false;
    };
    let mut request = client.post(format!("{base}{path}")).bearer_auth(token);
    if let Some(body) = body {
        request = request.json(&body);
    }
    request
        .send()
        .and_then(|response| response.error_for_status())
        .is_ok()
}

pub(crate) fn pause_capture_at(base: &str, token: &str, duration_minutes: Option<u32>) -> bool {
    let body = match duration_minutes {
        Some(minutes) => serde_json::json!({ "duration_minutes": minutes }),
        None => serde_json::json!({ "duration_minutes": null }),
    };
    capture_control_at(base, token, "/v1/capture/pause", Some(body))
}

pub(crate) fn resume_capture_at(base: &str, token: &str) -> bool {
    capture_control_at(base, token, "/v1/capture/resume", Some(serde_json::json!({})))
}

fn wait_for_drain(stopped: bool, timeout: Duration, mut status: impl FnMut() -> bool) -> bool {
    if stopped {
        return true;
    }
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if status() {
            return true;
        }
        thread::sleep(Duration::from_millis(100));
    }
    false
}

fn wait_for_exit(child: &mut Child, timeout: Duration) -> Option<ExitStatus> {
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if let Ok(Some(status)) = child.try_wait() {
            return Some(status);
        }
        thread::sleep(Duration::from_millis(50));
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;
    use std::net::TcpListener;

    #[test]
    fn passes_desktop_pid_and_optional_service_config_to_managed_engine() {
        let offline = managed_engine_args(Path::new("synthetic-data"), None);
        assert_eq!(offline.len(), 10);
        assert_eq!(offline[6], "--exclude-pid");
        assert_eq!(offline[7], OsString::from(std::process::id().to_string()));
        assert_eq!(offline[8], "--data-dir");
        assert_eq!(offline[9], "synthetic-data");

        let configured = managed_engine_args(
            Path::new("synthetic-data"),
            Some(Path::new("service-config.json")),
        );
        assert_eq!(configured.len(), 12);
        assert_eq!(configured[10], "--service-config");
        assert_eq!(configured[11], "service-config.json");
    }

    #[test]
    fn resolves_bundled_runtime_isolated_from_dev_checkout() {
        let base = env::temp_dir().join(format!(
            "shiguang-runtime-test-{}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&base);
        let app_dir = base.join("app");
        let dev_checkout = base.join("checkout");
        let bundled_python = if cfg!(windows) {
            app_dir.join("runtime/python.exe")
        } else {
            app_dir.join("runtime/bin/python3")
        };
        let tz_utc = app_dir.join("runtime/Lib/site-packages/tzdata/zoneinfo/UTC");
        let dev_main = dev_checkout.join("engine/src/shiguang_engine/__main__.py");
        std::fs::create_dir_all(bundled_python.parent().unwrap()).unwrap();
        std::fs::create_dir_all(tz_utc.parent().unwrap()).unwrap();
        std::fs::create_dir_all(dev_main.parent().unwrap()).unwrap();
        std::fs::write(&bundled_python, b"").unwrap();
        std::fs::write(&tz_utc, b"").unwrap();
        std::fs::write(&dev_main, b"").unwrap();

        let bundled = resolve_engine_runtime(
            None,
            Some(&app_dir),
            Some(&dev_checkout),
            Some(OsString::from("/polluted/site")),
            None,
        )
        .unwrap();
        assert_eq!(bundled.python, bundled_python.as_os_str());
        assert!(bundled.isolate_user_site);
        assert!(bundled.clear_pythonpath);
        assert_eq!(bundled.pythonpath, None);
        assert_eq!(
            bundled.tzpath,
            Some(tz_utc.parent().unwrap().as_os_str().to_owned())
        );

        let overridden = resolve_engine_runtime(
            Some(OsString::from("custom-python")),
            Some(&app_dir),
            Some(&dev_checkout),
            None,
            None,
        )
        .unwrap();
        assert_eq!(overridden.python, OsString::from("custom-python"));
        assert!(!overridden.isolate_user_site);
        assert!(!overridden.clear_pythonpath);
        assert_eq!(
            overridden.pythonpath,
            Some(dev_checkout.join("engine/src").into_os_string())
        );

        let fallback = resolve_engine_runtime(
            Some(OsString::from("   ")),
            Some(&base.join("empty-app")),
            Some(&dev_checkout),
            None,
            None,
        )
        .unwrap();
        assert_eq!(fallback.python, OsString::from("python"));
        assert!(!fallback.isolate_user_site);
        assert_eq!(
            fallback.pythonpath,
            Some(dev_checkout.join("engine/src").into_os_string())
        );

        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn validates_private_handshake() {
        let token = URL_SAFE_NO_PAD.encode([0; 32]);
        let parse = |url: &str, token: &str| {
            Handshake::parse(
                &serde_json::to_vec(&serde_json::json!({"url": url, "token": token})).unwrap(),
            )
        };
        assert!(parse("http://127.0.0.1:3456", &token).is_ok());
        for url in [
            "http://192.0.2.1:3456",
            "http://127.0.0.1:0",
            "http://127.0.0.1:3456/a",
            "http://127.0.0.1:3456?token=x",
        ] {
            assert!(parse(url, &token).is_err());
        }
        assert!(parse("http://127.0.0.1:3456", "short").is_err());
        assert!(Handshake::parse(b"{").is_err());
    }

    #[test]
    fn waits_for_drain_and_bounds_failure() {
        let mut polls = [false, true].into_iter();
        assert!(wait_for_drain(false, Duration::from_secs(1), || polls
            .next()
            .unwrap()));
        assert!(wait_for_drain(true, Duration::ZERO, || panic!(
            "unexpected poll"
        )));
        assert!(!wait_for_drain(false, Duration::ZERO, || panic!(
            "unexpected poll"
        )));
    }

    #[test]
    fn drain_capture_stops_without_overwriting_saved_preference() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        listener.set_nonblocking(true).unwrap();
        let base = format!("http://{}", listener.local_addr().unwrap());
        let token = URL_SAFE_NO_PAD.encode([7; 32]);
        let expected_auth = format!("authorization: bearer {token}").to_ascii_lowercase();
        let server = thread::spawn(move || {
            let deadline = Instant::now() + Duration::from_secs(3);
            loop {
                match listener.accept() {
                    Ok((mut stream, _)) => {
                        stream.set_nonblocking(false).unwrap();
                        stream
                            .set_read_timeout(Some(Duration::from_secs(1)))
                            .unwrap();
                        let mut request = Vec::new();
                        let mut buffer = [0u8; 2048];
                        loop {
                            let read = stream.read(&mut buffer).unwrap();
                            if read == 0 {
                                break;
                            }
                            request.extend_from_slice(&buffer[..read]);
                            if request.windows(4).any(|window| window == b"\r\n\r\n") {
                                break;
                            }
                        }
                        let request = String::from_utf8(request).unwrap();
                        let lowercase = request.to_ascii_lowercase();
                        assert!(lowercase.starts_with(
                            "post /v1/capture/stop?persist=false http/1.1\r\n"
                        ));
                        assert!(lowercase.contains(&expected_auth));
                        let body = r#"{"state":"stopped"}"#;
                        let response = format!(
                            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                            body.len(),
                            body
                        );
                        stream.write_all(response.as_bytes()).unwrap();
                        return;
                    }
                    Err(error)
                        if error.kind() == std::io::ErrorKind::WouldBlock
                            && Instant::now() < deadline =>
                    {
                        thread::sleep(Duration::from_millis(10));
                    }
                    Err(error) => panic!("test server failed: {error}"),
                }
            }
        });
        assert!(drain_capture_at(&base, &token));
        server.join().unwrap();
    }

    #[test]
    fn pause_and_resume_control_requests_are_authenticated() {
        for (path, expected, action) in [
            ("/v1/capture/pause", r#"{"duration_minutes":60}"#, true),
            ("/v1/capture/resume", r#"{}"#, false),
        ] {
            let listener = TcpListener::bind("127.0.0.1:0").unwrap();
            listener.set_nonblocking(true).unwrap();
            let base = format!("http://{}", listener.local_addr().unwrap());
            let token = URL_SAFE_NO_PAD.encode([8; 32]);
            let expected_auth = format!("authorization: bearer {token}").to_ascii_lowercase();
            let expected = expected.to_string();
            let path = path.to_string();
            let server = thread::spawn(move || {
                let deadline = Instant::now() + Duration::from_secs(3);
                loop {
                    match listener.accept() {
                        Ok((mut stream, _)) => {
                            stream.set_nonblocking(false).unwrap();
                            stream.set_read_timeout(Some(Duration::from_secs(1))).unwrap();
                            let mut request = Vec::new();
                            let mut buffer = [0u8; 2048];
                            loop {
                                let read = stream.read(&mut buffer).unwrap();
                                if read == 0 {
                                    break;
                                }
                                request.extend_from_slice(&buffer[..read]);
                                if let Some(index) = request.windows(4).position(|w| w == b"\r\n\r\n") {
                                    let header_end = index + 4;
                                    let length = String::from_utf8_lossy(&request[..header_end])
                                        .lines()
                                        .find_map(|line| {
                                            let lower = line.to_ascii_lowercase();
                                            lower.strip_prefix("content-length:").map(|v| v.trim().parse::<usize>().unwrap_or(0))
                                        }).unwrap_or(0);
                                    if request.len() >= header_end + length {
                                        break;
                                    }
                                }
                            }
                            let split = request.windows(4).position(|w| w == b"\r\n\r\n").unwrap() + 4;
                            let headers = String::from_utf8_lossy(&request[..split]).to_ascii_lowercase();
                            let body = String::from_utf8_lossy(&request[split..]).to_string();
                            assert!(headers.starts_with(&format!("post {path} http/1.1\r\n")));
                            assert!(headers.contains(&expected_auth));
                            assert_eq!(body, expected);
                            let response = "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}";
                            stream.write_all(response.as_bytes()).unwrap();
                            return;
                        }
                        Err(error)
                            if error.kind() == std::io::ErrorKind::WouldBlock
                                && Instant::now() < deadline =>
                        {
                            thread::sleep(Duration::from_millis(10));
                        }
                        Err(error) => panic!("test server failed: {error}"),
                    }
                }
            });
            assert!(if action {
                pause_capture_at(&base, &token, Some(60))
            } else {
                resume_capture_at(&base, &token)
            });
            server.join().unwrap();
        }
    }

    #[test]
    #[ignore = "requires a configured Python engine and isolated SHIGUANG_DATA_DIR"]
    fn managed_engine_smoke() {
        assert!(env::var_os("SHIGUANG_DATA_DIR").is_some());
        let engine = Engine::start().expect("managed engine starts");
        let client = Client::builder()
            .no_proxy()
            .timeout(Duration::from_secs(2))
            .build()
            .unwrap();
        let health = client
            .get(format!("{}/v1/health", engine.handshake.base_url))
            .bearer_auth(&engine.handshake.token)
            .send()
            .and_then(|response| response.error_for_status());
        let capture = client
            .get(format!("{}/v1/capture", engine.handshake.base_url))
            .bearer_auth(&engine.handshake.token)
            .send()
            .and_then(|response| response.error_for_status())
            .and_then(|response| response.json::<CaptureResponse>());
        assert!(engine.shutdown(), "engine drained and exited");
        assert!(health.is_ok(), "engine answered health");
        assert!(matches!(capture, Ok(status) if status.state == CaptureState::Stopped));
    }
}
