use reqwest::blocking::Client;
use serde_json::{json, Value};
use std::{
    env, fs,
    io::{self, BufRead, Write},
    path::{Path, PathBuf},
    time::Duration,
};

const BRIDGE_PROTOCOL_VERSION: &str = "2025-03-26";
const KNOWN_VERSIONS: [&str; 4] = ["2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"];
const USAGE: &str = "用法：shiguang-mcp-bridge --agent-id <agent_id> [--config-path <path>] [--token-env <name>]";

#[derive(Clone, Debug)]
struct Options {
    agent_id: String,
    config_path: PathBuf,
    token_env: Option<String>,
}

impl Options {
    fn parse(args: impl IntoIterator<Item = String>) -> Result<Self, String> {
        let mut agent_id = None;
        let mut config_path = None;
        let mut token_env = None;
        let args: Vec<String> = args.into_iter().collect();
        let mut index = 0usize;
        while index < args.len() {
            let arg = args[index].clone();
            index += 1;
            match arg.as_str() {
                "--agent-id" | "--config-path" | "--token-env" => {
                    let value = args
                        .get(index)
                        .cloned()
                        .ok_or_else(|| format!("{arg} 需要参数"))?;
                    index += 1;
                    match arg.as_str() {
                        "--agent-id" => agent_id = Some(value),
                        "--config-path" => config_path = Some(PathBuf::from(value)),
                        _ => token_env = Some(value),
                    }
                }
                "--help" | "-h" => {
                    println!("{USAGE}");
                    std::process::exit(0);
                }
                other => return Err(format!("未知参数：{other}")),
            }
        }
        let agent_id = agent_id.ok_or_else(|| "缺少 --agent-id 参数".to_string())?;
        if agent_id.is_empty()
            || agent_id.len() > 128
            || !agent_id
                .bytes()
                .all(|byte| byte.is_ascii_alphanumeric() || byte == b'-' || byte == b'_')
        {
            return Err("agent_id 格式无效".to_string());
        }
        let config_path = match config_path {
            Some(path) => path,
            None => default_config_path()?,
        };
        Ok(Self {
            agent_id,
            config_path,
            token_env,
        })
    }
}

fn default_config_path() -> Result<PathBuf, String> {
    if let Some(value) = env::var_os("SHIGUANG_SERVICE_CONFIG") {
        if !value.to_string_lossy().trim().is_empty() {
            return Ok(PathBuf::from(value));
        }
    }
    env::var_os("LOCALAPPDATA")
        .map(|root| PathBuf::from(root).join("Shiguang").join("service-config.json"))
        .ok_or_else(|| "无法确定拾光服务配置路径".to_string())
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct Endpoint {
    host: String,
    port: u16,
    path: String,
}

impl Endpoint {
    fn url(&self) -> String {
        format!("http://{}:{}{}", self.host, self.port, self.path)
    }
}

fn read_endpoint(path: &Path) -> Result<Endpoint, String> {
    let bytes = fs::read(path).map_err(|error| {
        if error.kind() == io::ErrorKind::NotFound {
            "未找到拾光服务配置，请确认拾光正在运行并已开启 AI 助手访问".to_string()
        } else {
            format!("无法读取拾光服务配置：{error}")
        }
    })?;
    let root: Value = serde_json::from_slice(&bytes).map_err(|_| "拾光服务配置格式无效".to_string())?;
    let section = match root.get("mcp") {
        Some(Value::Object(_)) => root.get("mcp").unwrap(),
        Some(Value::Null) => {
            return Ok(Endpoint {
                host: "127.0.0.1".to_string(),
                port: 8765,
                path: "/mcp".to_string(),
            })
        }
        None => {
            return Ok(Endpoint {
                host: "127.0.0.1".to_string(),
                port: 8765,
                path: "/mcp".to_string(),
            })
        }
        _ => return Err("拾光服务配置格式无效".to_string()),
    };
    let enabled = section.get("enabled").and_then(Value::as_bool).unwrap_or(true);
    if !enabled {
        return Err("拾光 AI 助手访问尚未开启，请先在拾光设置中开启".to_string());
    }
    let host = section
        .get("host")
        .and_then(Value::as_str)
        .unwrap_or("127.0.0.1")
        .to_string();
    if host != "127.0.0.1" {
        return Err("本机桥接仅支持 127.0.0.1 回环地址上的拾光 MCP 服务".to_string());
    }
    let port = section
        .get("port")
        .and_then(Value::as_u64)
        .unwrap_or(8765);
    if !(1..=65535).contains(&port) {
        return Err("拾光服务配置中的 MCP 端口无效".to_string());
    }
    let path = section
        .get("path")
        .and_then(Value::as_str)
        .unwrap_or("/mcp")
        .to_string();
    if !path.starts_with('/')
        || path.starts_with("//")
        || path.contains(['?', '#', ' '])
        || path.chars().any(|ch| (ch as u32) < 33 || ch == '\u{7f}')
    {
        return Err("拾光服务配置中的 MCP 路径无效".to_string());
    }
    Ok(Endpoint {
        host,
        port: port as u16,
        path,
    })
}

fn validate_token(token: &str) -> Result<(), String> {
    if token.is_empty()
        || token.len() > 4096
        || !token.bytes().all(|byte| (33..=126).contains(&byte))
    {
        return Err("助手授权凭据格式无效".to_string());
    }
    Ok(())
}

fn load_token(options: &Options) -> Result<String, String> {
    if let Some(name) = &options.token_env {
        let token = env::var(name)
            .map_err(|_| format!("环境变量 {name} 未设置助手凭据"))?;
        validate_token(&token)?;
        return Ok(token);
    }
    read_windows_credential("Shiguang.MCP", &format!("agents/{}", options.agent_id))
}

#[cfg(windows)]
fn read_windows_credential(service: &str, account: &str) -> Result<String, String> {
    use windows_sys::Win32::Foundation::GetLastError;
    use windows_sys::Win32::Security::Credentials::{
        CredFree, CredReadW, CREDENTIALW, CRED_TYPE_GENERIC,
    };

    let target = format!("{service}/{account}");
    let target_wide: Vec<u16> = target.encode_utf16().chain(std::iter::once(0)).collect();
    let mut pointer: *mut CREDENTIALW = std::ptr::null_mut();
    let ok = unsafe { CredReadW(target_wide.as_ptr(), CRED_TYPE_GENERIC, 0, &mut pointer) };
    if ok == 0 {
        let code = unsafe { GetLastError() };
        if code == 1168 {
            return Err(format!("未找到助手 {account} 的授权凭据，请在拾光中重新接入"));
        }
        return Err(format!("无法读取 Windows 凭据管理器（错误代码 {code}）"));
    }
    struct CredentialGuard(*mut CREDENTIALW);
    impl Drop for CredentialGuard {
        fn drop(&mut self) {
            if !self.0.is_null() {
                unsafe { CredFree(self.0 as _) };
            }
        }
    }
    let _guard = CredentialGuard(pointer);
    let credential = unsafe { &*pointer };
    if !credential.UserName.is_null() {
        let mut len = 0usize;
        while unsafe { *credential.UserName.add(len) } != 0 {
            len += 1;
        }
        let username = String::from_utf16_lossy(unsafe {
            std::slice::from_raw_parts(credential.UserName, len)
        });
        if username != account {
            return Err(format!("助手 {account} 的授权凭据账户不匹配"));
        }
    }
    if credential.CredentialBlobSize == 0 || credential.CredentialBlob.is_null() {
        return Err("助手授权凭据为空".to_string());
    }
    let blob = unsafe {
        std::slice::from_raw_parts(
            credential.CredentialBlob,
            credential.CredentialBlobSize as usize,
        )
    };
    let token = decode_credential_blob(blob).ok_or_else(|| "助手授权凭据格式无效".to_string())?;
    validate_token(&token)?;
    Ok(token)
}

#[cfg(windows)]
fn decode_credential_blob(blob: &[u8]) -> Option<String> {
    if blob.len() % 2 == 0 {
        let units: Vec<u16> = blob
            .chunks_exact(2)
            .map(|pair| u16::from_le_bytes([pair[0], pair[1]]))
            .collect();
        if let Ok(text) = String::from_utf16(&units) {
            if !text.is_empty() && text.bytes().all(|byte| (33..=126).contains(&byte)) {
                return Some(text);
            }
        }
    }
    std::str::from_utf8(blob)
        .ok()
        .filter(|text| !text.is_empty())
        .map(str::to_string)
}

#[cfg(not(windows))]
fn read_windows_credential(_service: &str, _account: &str) -> Result<String, String> {
    Err("当前系统不支持 Windows 凭据管理器，请使用 --token-env 仅进行隔离测试".to_string())
}

#[derive(Clone, Debug)]
struct Verified {
    endpoint: Endpoint,
    protocol_version: String,
}

enum BridgeError {
    Setup(String),
    Identity(String),
    Auth(String),
    Transport(String),
    Rpc { code: i64, message: String },
}

impl BridgeError {
    fn code(&self) -> i64 {
        match self {
            BridgeError::Identity(_) => -32003,
            BridgeError::Auth(_) => -32001,
            BridgeError::Setup(_) | BridgeError::Transport(_) => -32002,
            BridgeError::Rpc { code, .. } => *code,
        }
    }

    fn message(&self) -> String {
        match self {
            BridgeError::Setup(message)
            | BridgeError::Identity(message)
            | BridgeError::Auth(message)
            | BridgeError::Transport(message) => message.clone(),
            BridgeError::Rpc { message, .. } => message.clone(),
        }
    }
}

struct Bridge {
    options: Options,
    client: Client,
    token: Result<String, String>,
    verified: Option<Verified>,
}

impl Bridge {
    fn new(options: Options) -> Result<Self, String> {
        let client = Client::builder()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .timeout(Duration::from_secs(30))
            .build()
            .map_err(|_| "无法初始化本机 HTTP 客户端".to_string())?;
        let token = load_token(&options);
        Ok(Self {
            options,
            client,
            token,
            verified: None,
        })
    }

    fn ensure_verified(&mut self) -> Result<Verified, BridgeError> {
        let endpoint = read_endpoint(&self.options.config_path).map_err(BridgeError::Setup)?;
        if let Some(verified) = &self.verified {
            if verified.endpoint == endpoint {
                return Ok(verified.clone());
            }
        }
        self.verified = None;
        let verified = self.verify(&endpoint)?;
        self.verified = Some(verified.clone());
        Ok(verified)
    }

    fn verify(&self, endpoint: &Endpoint) -> Result<Verified, BridgeError> {
        let initialize = json!({
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {
                "protocolVersion": BRIDGE_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "shiguang-mcp-bridge", "version": "1.0.0"},
            }
        })
        .to_string();
        let probe = self
            .client
            .post(endpoint.url())
            .header("Content-Type", "application/json")
            .header("Accept", "application/json")
            .body(initialize.clone())
            .send()
            .map_err(|_| {
                BridgeError::Transport(
                    "无法连接拾光本机 MCP 服务，请确认拾光正在运行并已开启 AI 助手访问".to_string(),
                )
            })?;
        let status = probe.status().as_u16();
        if status == 200 {
            return Err(BridgeError::Identity(format!(
                "端口 {} 上的服务不是拾光 MCP（未要求身份验证），已拒绝发送凭据",
                endpoint.port
            )));
        }
        if status != 401 && status != 403 {
            return Err(BridgeError::Identity(format!(
                "端口 {} 上的服务返回 HTTP {status}，不是拾光 MCP，已拒绝发送凭据",
                endpoint.port
            )));
        }
        let marker = probe
            .headers()
            .get("x-shiguang-service")
            .and_then(|value| value.to_str().ok())
            .unwrap_or("");
        if marker != "mcp" {
            return Err(BridgeError::Identity(format!(
                "端口 {} 上的服务缺少拾光 MCP 服务标识，已拒绝发送凭据",
                endpoint.port
            )));
        }
        let token = self.token.clone().map_err(BridgeError::Auth)?;
        let response = self
            .client
            .post(endpoint.url())
            .bearer_auth(&token)
            .header("Content-Type", "application/json")
            .header("Accept", "application/json")
            .header("MCP-Protocol-Version", BRIDGE_PROTOCOL_VERSION)
            .body(initialize)
            .send()
            .map_err(|_| BridgeError::Transport("无法连接拾光本机 MCP 服务".to_string()))?;
        let status = response.status().as_u16();
        if status != 200 {
            return Err(match status {
                401 => BridgeError::Auth("助手授权无效或已吊销，请在拾光中重新接入".to_string()),
                403 => BridgeError::Auth("拾光尚未开启 AI 助手访问，或当前助手无权访问".to_string()),
                404 => BridgeError::Identity("拾光 MCP 路径不匹配，请检查服务配置".to_string()),
                _ => BridgeError::Rpc {
                    code: -32603,
                    message: format!("拾光 MCP 初始化失败（HTTP {status}）"),
                },
            });
        }
        let body = response.text().unwrap_or_default();
        let value = parse_response_body(&body).ok_or_else(|| {
            BridgeError::Identity("端口上的服务不是拾光 MCP（初始化响应无效）".to_string())
        })?;
        if value.pointer("/result/serverInfo/name").and_then(Value::as_str) != Some("shiguang") {
            return Err(BridgeError::Identity(
                "端口上的服务不是拾光 MCP（服务标识不匹配）".to_string(),
            ));
        }
        let protocol_version = value
            .pointer("/result/protocolVersion")
            .and_then(Value::as_str)
            .filter(|version| KNOWN_VERSIONS.contains(version))
            .unwrap_or(BRIDGE_PROTOCOL_VERSION)
            .to_string();
        Ok(Verified {
            endpoint: endpoint.clone(),
            protocol_version,
        })
    }

    fn forward(&self, verified: &Verified, raw: &str) -> Result<Option<String>, BridgeError> {
        let token = self.token.clone().map_err(BridgeError::Auth)?;
        let response = self
            .client
            .post(verified.endpoint.url())
            .bearer_auth(&token)
            .header("Content-Type", "application/json")
            .header("Accept", "application/json")
            .header("MCP-Protocol-Version", &verified.protocol_version)
            .body(raw.to_string())
            .send()
            .map_err(|_| BridgeError::Transport("无法连接拾光本机 MCP 服务".to_string()))?;
        let status = response.status().as_u16();
        if status == 202 {
            return Ok(None);
        }
        if status == 200 {
            let body = response
                .text()
                .map_err(|_| BridgeError::Transport("读取拾光 MCP 响应失败".to_string()))?;
            let value = parse_response_body(&body).ok_or_else(|| BridgeError::Rpc {
                code: -32603,
                message: "拾光 MCP 返回了无效响应".to_string(),
            })?;
            return Ok(Some(serde_json::to_string(&value).unwrap_or(body)));
        }
        Err(match status {
            401 => BridgeError::Auth("助手授权无效或已吊销，请在拾光中重新接入".to_string()),
            403 => BridgeError::Auth("拾光尚未开启 AI 助手访问，或当前助手无权访问".to_string()),
            404 => BridgeError::Identity("拾光 MCP 路径不匹配，请检查服务配置".to_string()),
            400 => BridgeError::Rpc {
                code: -32600,
                message: "拾光 MCP 拒绝了请求格式".to_string(),
            },
            other => BridgeError::Rpc {
                code: -32603,
                message: format!("拾光 MCP 暂不可用（HTTP {other}）"),
            },
        })
    }

    fn handle(&mut self, line: &str, out: &mut impl Write) {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            return;
        }
        let request: Value = match serde_json::from_str::<Value>(trimmed) {
            Ok(value) if value.is_object() => value,
            _ => {
                write_error(out, Value::Null, -32700, "Parse error");
                return;
            }
        };
        let notification = request.get("id").is_none();
        let identifier = request.get("id").cloned().unwrap_or(Value::Null);
        let mut retried = false;
        loop {
            let verified = match self.ensure_verified() {
                Ok(verified) => verified,
                Err(error) => {
                    if !notification {
                        write_bridge_error(out, &identifier, &error);
                    }
                    return;
                }
            };
            match self.forward(&verified, trimmed) {
                Ok(Some(body)) => {
                    let _ = writeln!(out, "{body}");
                    let _ = out.flush();
                    return;
                }
                Ok(None) => return,
                Err(BridgeError::Transport(_)) if !retried => {
                    retried = true;
                    self.verified = None;
                    continue;
                }
                Err(error) => {
                    if !notification {
                        write_bridge_error(out, &identifier, &error);
                    }
                    return;
                }
            }
        }
    }
}

fn parse_response_body(body: &str) -> Option<Value> {
    let trimmed = body.trim();
    if trimmed.is_empty() {
        return None;
    }
    if let Ok(value) = serde_json::from_str::<Value>(trimmed) {
        return Some(value);
    }
    for line in trimmed.lines() {
        if let Some(data) = line.strip_prefix("data:") {
            if let Ok(value) = serde_json::from_str::<Value>(data.trim()) {
                return Some(value);
            }
        }
    }
    None
}

fn write_bridge_error(out: &mut impl Write, identifier: &Value, error: &BridgeError) {
    write_error(out, identifier.clone(), error.code(), &error.message());
}

fn write_error(out: &mut impl Write, identifier: Value, code: i64, message: &str) {
    let payload = json!({
        "jsonrpc": "2.0",
        "id": identifier,
        "error": {"code": code, "message": message}
    });
    let _ = writeln!(out, "{payload}");
    let _ = out.flush();
}

fn main() {
    let options = match Options::parse(env::args().skip(1)) {
        Ok(options) => options,
        Err(error) => {
            eprintln!("{error}");
            eprintln!("{USAGE}");
            std::process::exit(2);
        }
    };
    let mut bridge = match Bridge::new(options) {
        Ok(bridge) => bridge,
        Err(error) => {
            eprintln!("{error}");
            std::process::exit(2);
        }
    };
    let stdin = io::stdin();
    let stdout = io::stdout();
    let mut out = stdout.lock();
    for line in stdin.lock().lines() {
        let line = match line {
            Ok(line) => line,
            Err(_) => break,
        };
        bridge.handle(&line, &mut out);
    }
}
