use serde_json::{json, Value};
use std::{
    collections::HashMap,
    fs,
    io::{BufRead, BufReader, Read, Write},
    net::{TcpListener, TcpStream},
    path::{Path, PathBuf},
    process::{Child, ChildStdin, ChildStdout, Command, Stdio},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    },
    thread,
    time::Duration,
};

const AGENT_ID: &str = "0123456789abcdef0123456789abcdef";
const TOKEN: &str = "sg1.0123456789abcdef0123456789abcdef.synthetic-bridge-secret";

#[derive(Clone, Debug)]
struct Recorded {
    path: String,
    authorization: Option<String>,
    body: Value,
}

#[derive(Clone, Copy)]
enum Mode {
    Shiguang,
    UnauthenticatedOk,
    ForeignName,
    ForeignNoMarker,
}

struct MockMcp {
    port: u16,
    requests: Arc<Mutex<Vec<Recorded>>>,
    stop: Arc<AtomicBool>,
    join: Option<thread::JoinHandle<()>>,
}

impl MockMcp {
    fn start(mode: Mode, expected_token: &str) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        listener.set_nonblocking(true).unwrap();
        let port = listener.local_addr().unwrap().port();
        let requests = Arc::new(Mutex::new(Vec::new()));
        let stop = Arc::new(AtomicBool::new(false));
        let thread_requests = requests.clone();
        let thread_stop = stop.clone();
        let token = expected_token.to_string();
        let join = thread::spawn(move || {
            while !thread_stop.load(Ordering::Relaxed) {
                match listener.accept() {
                    Ok((stream, _)) => {
                        handle_connection(stream, mode, &token, &thread_requests);
                    }
                    Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                        thread::sleep(Duration::from_millis(10));
                    }
                    Err(_) => break,
                }
            }
        });
        Self {
            port,
            requests,
            stop,
            join: Some(join),
        }
    }

    fn recorded(&self) -> Vec<Recorded> {
        self.requests.lock().unwrap().clone()
    }
}

impl Drop for MockMcp {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Relaxed);
        if let Some(join) = self.join.take() {
            let _ = join.join();
        }
    }
}

fn handle_connection(
    mut stream: TcpStream,
    mode: Mode,
    expected_token: &str,
    requests: &Mutex<Vec<Recorded>>,
) {
    let _ = stream.set_nonblocking(false);
    let _ = stream.set_read_timeout(Some(Duration::from_secs(5)));
    let mut buffer = Vec::new();
    let mut chunk = [0u8; 2048];
    let header_end = loop {
        match stream.read(&mut chunk) {
            Ok(0) => return,
            Ok(read) => {
                buffer.extend_from_slice(&chunk[..read]);
                if let Some(index) = buffer.windows(4).position(|window| window == b"\r\n\r\n") {
                    break index + 4;
                }
                if buffer.len() > 64 * 1024 {
                    return;
                }
            }
            Err(_) => return,
        }
    };
    let header_text = String::from_utf8_lossy(&buffer[..header_end]).to_string();
    let mut lines = header_text.lines();
    let request_line = lines.next().unwrap_or("");
    let path = request_line.split_whitespace().nth(1).unwrap_or("/").to_string();
    let mut headers = HashMap::new();
    for line in lines {
        if let Some((name, value)) = line.split_once(':') {
            headers.insert(name.trim().to_ascii_lowercase(), value.trim().to_string());
        }
    }
    let length = headers
        .get("content-length")
        .and_then(|value| value.parse::<usize>().ok())
        .unwrap_or(0);
    let mut body = buffer[header_end..].to_vec();
    while body.len() < length {
        match stream.read(&mut chunk) {
            Ok(0) => break,
            Ok(read) => body.extend_from_slice(&chunk[..read]),
            Err(_) => break,
        }
    }
    body.truncate(length);
    let parsed: Value = serde_json::from_slice(&body).unwrap_or(Value::Null);
    let authorization = headers.get("authorization").cloned();
    requests.lock().unwrap().push(Recorded {
        path: path.clone(),
        authorization: authorization.clone(),
        body: parsed.clone(),
    });

    let respond = |stream: &mut TcpStream, status: &str, body: &str, marker: bool| {
        let extra = if marker { "X-Shiguang-Service: mcp\r\n" } else { "" };
        let response = format!(
            "HTTP/1.1 {status}\r\nContent-Type: application/json\r\n{extra}Content-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        );
        let _ = stream.write_all(response.as_bytes());
        let _ = stream.flush();
    };

    if matches!(mode, Mode::UnauthenticatedOk) {
        let result = json!({
            "jsonrpc": "2.0",
            "id": parsed.get("id").cloned().unwrap_or(Value::Null),
            "result": {"protocolVersion": "2025-03-26", "serverInfo": {"name": "shiguang", "version": "1.0.0"}},
        });
        respond(&mut stream, "200 OK", &result.to_string(), false);
        return;
    }

    let expected = format!("Bearer {expected_token}");
    if authorization.as_deref() != Some(expected.as_str()) {
        respond(&mut stream, "401 Unauthorized", "", !matches!(mode, Mode::ForeignNoMarker));
        return;
    }
    let method = parsed.get("method").and_then(Value::as_str).unwrap_or("");
    let identifier = parsed.get("id").cloned();
    if identifier.is_none() {
        respond(&mut stream, "202 Accepted", "", true);
        return;
    }
    let identifier = identifier.unwrap();
    let result = match method {
        "initialize" => json!({
            "protocolVersion": "2025-03-26",
            "capabilities": {"tools": {}, "prompts": {}},
            "instructions": "fixture instructions",
            "serverInfo": {
                "name": if matches!(mode, Mode::ForeignName) { "other-service" } else { "shiguang" },
                "version": "1.0.0",
            },
        }),
        "ping" => json!({}),
        "tools/list" => json!({"tools": [
            {"name": "data_range", "description": "range"},
            {"name": "recent_context", "description": "recent"},
        ]}),
        "tools/call" => {
            let name = parsed.pointer("/params/name").and_then(Value::as_str).unwrap_or("");
            let payload = match name {
                "data_range" => json!({"dataset": "shiguang-synthetic-v1", "status": "ok"}),
                "recent_context" => json!({"window_minutes": 30, "segments": [], "gaps": []}),
                _ => {
                    let error = json!({
                        "jsonrpc": "2.0",
                        "id": identifier,
                        "error": {"code": -32601, "message": "unknown tool"},
                    });
                    respond(&mut stream, "200 OK", &error.to_string(), true);
                    return;
                }
            };
            json!({
                "isError": false,
                "content": [{"type": "text", "text": payload.to_string()}],
            })
        }
        _ => {
            let error = json!({
                "jsonrpc": "2.0",
                "id": identifier,
                "error": {"code": -32601, "message": "Method not found"},
            });
            respond(&mut stream, "200 OK", &error.to_string(), true);
            return;
        }
    };
    let response = json!({"jsonrpc": "2.0", "id": identifier, "result": result});
    respond(&mut stream, "200 OK", &response.to_string(), true);
}

fn temp_root(name: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "shiguang-bridge-{name}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    let _ = fs::remove_dir_all(&root);
    fs::create_dir_all(&root).unwrap();
    root
}

fn write_config(path: &Path, port: u16) {
    let config = json!({
        "mcp": {
            "enabled": true,
            "host": "127.0.0.1",
            "port": port,
            "path": "/mcp",
        }
    });
    fs::write(path, serde_json::to_vec_pretty(&config).unwrap()).unwrap();
}

struct BridgeProc {
    child: Child,
    stdin: ChildStdin,
    stdout: BufReader<ChildStdout>,
}

impl BridgeProc {
    fn spawn(config: &Path) -> Self {
        let binary = env!("CARGO_BIN_EXE_shiguang-mcp-bridge");
        let mut child = Command::new(binary)
            .arg("--agent-id")
            .arg(AGENT_ID)
            .arg("--config-path")
            .arg(config)
            .arg("--token-env")
            .arg("SHIGUANG_TEST_BRIDGE_TOKEN")
            .env("SHIGUANG_TEST_BRIDGE_TOKEN", TOKEN)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .expect("bridge starts");
        let stdin = child.stdin.take().unwrap();
        let stdout = BufReader::new(child.stdout.take().unwrap());
        Self { child, stdin, stdout }
    }

    fn send(&mut self, request: &Value) -> Value {
        writeln!(self.stdin, "{request}").unwrap();
        self.stdin.flush().unwrap();
        let mut line = String::new();
        let read = self.stdout.read_line(&mut line).unwrap();
        assert!(read > 0, "bridge exited without a response");
        serde_json::from_str(line.trim()).unwrap_or_else(|_| panic!("invalid JSON response: {line}"))
    }

    fn notify(&mut self, request: &Value) {
        writeln!(self.stdin, "{request}").unwrap();
        self.stdin.flush().unwrap();
    }
}

impl Drop for BridgeProc {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

#[test]
fn bridge_verifies_identity_and_forwards_standard_mcp_requests() {
    let root = temp_root("forward");
    let config = root.join("service-config.json");
    let server = MockMcp::start(Mode::Shiguang, TOKEN);
    write_config(&config, server.port);
    let mut bridge = BridgeProc::spawn(&config);

    let initialized = bridge.send(&json!({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "1.0.0"}}
    }));
    assert_eq!(initialized["result"]["serverInfo"]["name"], "shiguang");
    bridge.notify(&json!({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}));

    let ping = bridge.send(&json!({"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}}));
    assert_eq!(ping["result"], json!({}));

    let tools = bridge.send(&json!({"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}}));
    let names: Vec<&str> = tools["result"]["tools"]
        .as_array()
        .unwrap()
        .iter()
        .filter_map(|tool| tool["name"].as_str())
        .collect();
    assert!(names.contains(&"data_range") && names.contains(&"recent_context"));

    for (id, tool) in [(4, "data_range"), (5, "recent_context")] {
        let response = bridge.send(&json!({
            "jsonrpc": "2.0",
            "id": id,
            "method": "tools/call",
            "params": {"name": tool, "arguments": {}},
        }));
        assert_eq!(response["result"]["isError"], false);
        let text = response["result"]["content"][0]["text"].as_str().unwrap();
        assert!(!text.contains(TOKEN));
        let payload: Value = serde_json::from_str(text).unwrap();
        if tool == "data_range" {
            assert_eq!(payload["dataset"], "shiguang-synthetic-v1");
        } else {
            assert_eq!(payload["window_minutes"], 30);
        }
    }
    assert!(!initialized.to_string().contains(TOKEN));
    assert!(!ping.to_string().contains(TOKEN));
    assert!(!tools.to_string().contains(TOKEN));

    let recorded = server.recorded();
    assert!(recorded.iter().all(|item| item.path == "/mcp"));
    let unauthenticated = recorded.iter().filter(|item| item.authorization.is_none()).count();
    assert!(unauthenticated >= 1, "bridge must probe identity before sending credentials");
    let authenticated = recorded
        .iter()
        .filter(|item| item.authorization.as_deref() == Some(&format!("Bearer {TOKEN}")))
        .count();
    assert!(authenticated >= 4);
    fs::remove_dir_all(root).unwrap();
}

#[test]
fn bridge_refuses_unauthenticated_foreign_server_without_sending_credentials() {
    let root = temp_root("fake-unauthenticated");
    let config = root.join("service-config.json");
    let server = MockMcp::start(Mode::UnauthenticatedOk, TOKEN);
    write_config(&config, server.port);
    let mut bridge = BridgeProc::spawn(&config);

    let response = bridge.send(&json!({"jsonrpc": "2.0", "id": 9, "method": "initialize", "params": {}}));
    assert!(response.get("error").is_some());
    assert!(response["error"]["message"].as_str().unwrap().contains("不是拾光"));
    let recorded = server.recorded();
    assert!(!recorded.is_empty());
    assert!(recorded.iter().all(|item| item.authorization.is_none()));
    fs::remove_dir_all(root).unwrap();
}

#[test]
fn bridge_rejects_foreign_server_identity_after_auth_probe() {
    let root = temp_root("fake-name");
    let config = root.join("service-config.json");
    let server = MockMcp::start(Mode::ForeignName, TOKEN);
    write_config(&config, server.port);
    let mut bridge = BridgeProc::spawn(&config);

    let response = bridge.send(&json!({"jsonrpc": "2.0", "id": 10, "method": "tools/list", "params": {}}));
    assert!(response.get("error").is_some());
    assert!(response["error"]["message"].as_str().unwrap().contains("不是拾光"));
    fs::remove_dir_all(root).unwrap();
}

#[test]
fn bridge_rejects_unmarked_server_before_sending_credentials() {
    let root = temp_root("fake-no-marker");
    let config = root.join("service-config.json");
    let server = MockMcp::start(Mode::ForeignNoMarker, TOKEN);
    write_config(&config, server.port);
    let mut bridge = BridgeProc::spawn(&config);

    let response = bridge.send(&json!({"jsonrpc": "2.0", "id": 11, "method": "ping", "params": {}}));
    assert!(response.get("error").is_some());
    assert!(response["error"]["message"].as_str().unwrap().contains("服务标识"));
    let recorded = server.recorded();
    assert!(!recorded.is_empty());
    assert!(recorded.iter().all(|item| item.authorization.is_none()));
    fs::remove_dir_all(root).unwrap();
}

#[test]
fn bridge_follows_new_mcp_port_without_restart() {
    let root = temp_root("port-change");
    let config = root.join("service-config.json");
    let first = MockMcp::start(Mode::Shiguang, TOKEN);
    write_config(&config, first.port);
    let mut bridge = BridgeProc::spawn(&config);

    let initial = bridge.send(&json!({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}));
    assert_eq!(initial["result"]["serverInfo"]["name"], "shiguang");
    let first_count = first.recorded().len();

    let second = MockMcp::start(Mode::Shiguang, TOKEN);
    write_config(&config, second.port);

    let ping = bridge.send(&json!({"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}}));
    assert_eq!(ping["result"], json!({}));
    assert_eq!(first.recorded().len(), first_count);
    let second_requests = second.recorded();
    assert!(second_requests
        .iter()
        .any(|item| item.authorization.as_deref() == Some(&format!("Bearer {TOKEN}"))));
    assert!(second_requests.iter().any(|item| item.body["method"] == "initialize"));
    assert!(second_requests.iter().any(|item| item.body["method"] == "ping"));
    fs::remove_dir_all(root).unwrap();
}
