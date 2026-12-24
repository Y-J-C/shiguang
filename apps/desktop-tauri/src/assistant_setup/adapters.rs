use super::backup::{
    atomic_replace, ensure_safe_target, sha256_hex, BackupCipher, BackupRecord, BackupStore,
};
use super::{
    AssistantDetection, AssistantStatus, ChangeReceipt, ClientType, InstallOutcome,
    RestoreOutcome, SetupEnv,
};
use serde_json::{Map, Value};
use std::{fs, io, path::Path, path::PathBuf};

#[derive(Debug, PartialEq, Eq)]
enum NodeState {
    Absent,
    Ours { agent_id: String },
    Foreign,
}

pub fn config_path(env: &SetupEnv, client: ClientType) -> PathBuf {
    match client {
        ClientType::Codex => env
            .codex_home
            .clone()
            .unwrap_or_else(|| env.home.join(".codex"))
            .join("config.toml"),
        ClientType::ClaudeCode => env.home.join(".claude.json"),
        ClientType::Cursor => env.home.join(".cursor").join("mcp.json"),
        ClientType::OpenClaw => env
            .openclaw_config
            .clone()
            .unwrap_or_else(|| env.home.join(".openclaw").join("openclaw.json")),
    }
}

pub fn path_hint(env: &SetupEnv, client: ClientType) -> String {
    match client {
        ClientType::Codex => {
            if env.codex_home.is_some() {
                "$CODEX_HOME/config.toml".to_string()
            } else {
                "~/.codex/config.toml".to_string()
            }
        }
        ClientType::ClaudeCode => "~/.claude.json".to_string(),
        ClientType::Cursor => "~/.cursor/mcp.json".to_string(),
        ClientType::OpenClaw => {
            if env.openclaw_config.is_some() {
                "$OPENCLAW_CONFIG_PATH".to_string()
            } else {
                "~/.openclaw/openclaw.json".to_string()
            }
        }
    }
}

fn is_installed(env: &SetupEnv, client: ClientType) -> bool {
    if config_path(env, client).is_file() {
        return true;
    }
    match client {
        ClientType::Codex => env
            .codex_home
            .clone()
            .unwrap_or_else(|| env.home.join(".codex"))
            .is_dir(),
        ClientType::ClaudeCode => env.home.join(".claude").is_dir(),
        ClientType::Cursor => env.home.join(".cursor").is_dir(),
        ClientType::OpenClaw => config_path(env, client)
            .parent()
            .map(Path::is_dir)
            .unwrap_or(false),
    }
}

fn valid_agent_id(value: &str) -> bool {
    value.len() == 32
        && value
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

fn is_bridge_command(command: &str) -> bool {
    let trimmed = command.trim().trim_matches('"');
    let name = trimmed.rsplit(['\\', '/']).next().unwrap_or(trimmed);
    let lower = name.to_ascii_lowercase();
    lower == "shiguang-mcp-bridge.exe" || lower == "shiguang-mcp-bridge"
}

fn agent_from_args(args: &[String]) -> Option<String> {
    args.windows(2).find_map(|pair| {
        (pair[0] == "--agent-id" && valid_agent_id(&pair[1])).then(|| pair[1].clone())
    })
}

fn toml_header_path(line: &str) -> Option<Vec<String>> {
    let trimmed = line.trim();
    if trimmed.len() < 3 || !trimmed.starts_with('[') || !trimmed.ends_with(']') {
        return None;
    }
    let inner = if trimmed.starts_with("[[") && trimmed.ends_with("]]") {
        &trimmed[2..trimmed.len() - 2]
    } else {
        &trimmed[1..trimmed.len() - 1]
    };
    let mut parts = Vec::new();
    let mut current = String::new();
    let mut quote: Option<char> = None;
    let mut escaped = false;
    for ch in inner.chars() {
        if let Some(q) = quote {
            if escaped {
                current.push(ch);
                escaped = false;
            } else if ch == '\\' && q == '"' {
                escaped = true;
            } else if ch == q {
                quote = None;
            } else {
                current.push(ch);
            }
        } else if ch == '"' || ch == '\'' {
            quote = Some(ch);
        } else if ch == '.' {
            parts.push(current.trim().to_string());
            current.clear();
        } else {
            current.push(ch);
        }
    }
    if quote.is_some() {
        return None;
    }
    parts.push(current.trim().to_string());
    Some(parts)
}

fn codex_section_range(lines: &[&str]) -> Option<(usize, usize)> {
    let mut start = None;
    for (index, line) in lines.iter().enumerate() {
        let Some(parts) = toml_header_path(line) else {
            continue;
        };
        let is_target = parts.first().map(|part| part == "mcp_servers").unwrap_or(false)
            && parts.get(1).map(|part| part == "shiguang").unwrap_or(false);
        if is_target && start.is_none() {
            start = Some(index);
        } else if let Some(begin) = start {
            return Some((begin, trim_trailing_blank(lines, begin, index, true)));
        }
    }
    start.map(|begin| (begin, trim_trailing_blank(lines, begin, lines.len(), false)))
}

fn trim_trailing_blank(
    lines: &[&str],
    begin: usize,
    mut end: usize,
    include_comments: bool,
) -> usize {
    while end > begin + 1 {
        let trimmed = lines[end - 1].trim();
        if trimmed.is_empty() || (include_comments && trimmed.starts_with('#')) {
            end -= 1;
        } else {
            break;
        }
    }
    end
}

fn codex_inline_conflict(lines: &[&str]) -> bool {
    let mut in_mcp_servers = false;
    for line in lines {
        if let Some(parts) = toml_header_path(line) {
            in_mcp_servers = parts.len() == 1 && parts[0] == "mcp_servers";
            continue;
        }
        let trimmed = line.trim();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }
        let Some((key, _)) = trimmed.split_once('=') else {
            continue;
        };
        let key = key.trim();
        if key == "mcp_servers.shiguang" || key.starts_with("mcp_servers.shiguang.") {
            return true;
        }
        if in_mcp_servers && (key == "shiguang" || key.starts_with("shiguang.")) {
            return true;
        }
    }
    false
}

fn quoted_strings(lines: &[&str]) -> Vec<String> {
    let mut strings = Vec::new();
    for line in lines {
        let mut chars = line.chars();
        while let Some(ch) = chars.next() {
            if ch == '#' {
                break;
            }
            if ch != '"' {
                continue;
            }
            let mut value = String::new();
            let mut closed = false;
            while let Some(next) = chars.next() {
                match next {
                    '\\' => match chars.next() {
                        Some('n') => value.push('\n'),
                        Some('t') => value.push('\t'),
                        Some('"') => value.push('"'),
                        Some('\\') => value.push('\\'),
                        Some(other) => {
                            value.push('\\');
                            value.push(other);
                        }
                        None => {}
                    },
                    '"' => {
                        closed = true;
                        break;
                    }
                    other => value.push(other),
                }
            }
            if closed {
                strings.push(value);
            }
        }
    }
    strings
}

fn codex_node_state(content: &str) -> NodeState {
    let lines: Vec<&str> = content.split_inclusive('\n').collect();
    let Some((start, end)) = codex_section_range(&lines) else {
        return if codex_inline_conflict(&lines) {
            NodeState::Foreign
        } else {
            NodeState::Absent
        };
    };
    let strings = quoted_strings(&lines[start..end]);
    if !strings.iter().any(|value| is_bridge_command(value)) {
        return NodeState::Foreign;
    }
    match agent_from_args(&strings) {
        Some(agent_id) => NodeState::Ours { agent_id },
        None => NodeState::Foreign,
    }
}

fn upsert_codex(content: &str, bridge: &Path, agent_id: &str) -> Result<String, String> {
    if matches!(codex_node_state(content), NodeState::Foreign) {
        return Err("已有同名非拾光 shiguang 配置节点，为避免覆盖已取消".to_string());
    }
    let escaped_command = serde_json::to_string(&bridge.to_string_lossy().to_string())
        .map_err(|error| format!("无法生成桥接命令配置：{error}"))?;
    let block = format!(
        "[mcp_servers.shiguang]\ncommand = {escaped_command}\nargs = [\"--agent-id\", \"{agent_id}\"]\n"
    );
    let lines: Vec<&str> = content.split_inclusive('\n').collect();
    let mut output = String::new();
    if let Some((start, end)) = codex_section_range(&lines) {
        for line in &lines[..start] {
            output.push_str(line);
        }
        output.push_str(&block);
        for line in &lines[end..] {
            output.push_str(line);
        }
    } else {
        if !content.is_empty() {
            output.push_str(content);
            if !content.ends_with('\n') {
                output.push('\n');
            }
            if !content.ends_with("\n\n") {
                output.push('\n');
            }
        }
        output.push_str(&block);
    }
    Ok(output)
}

fn remove_codex(content: &str) -> (String, bool) {
    let lines: Vec<&str> = content.split_inclusive('\n').collect();
    let Some((start, end)) = codex_section_range(&lines) else {
        return (content.to_string(), false);
    };
    let mut output = String::new();
    for line in &lines[..start] {
        output.push_str(line);
    }
    for line in &lines[end..] {
        output.push_str(line);
    }
    (output, true)
}

fn classify_node_value(node: &Value) -> NodeState {
    let Some(object) = node.as_object() else {
        return NodeState::Foreign;
    };
    let command = object.get("command").and_then(Value::as_str).unwrap_or("");
    if !is_bridge_command(command) {
        return NodeState::Foreign;
    }
    let args: Vec<String> = object
        .get("args")
        .and_then(Value::as_array)
        .map(|items| {
            items
                .iter()
                .filter_map(Value::as_str)
                .map(str::to_string)
                .collect()
        })
        .unwrap_or_default();
    match agent_from_args(&args) {
        Some(agent_id) => NodeState::Ours { agent_id },
        None => NodeState::Foreign,
    }
}

fn json_node_state(root: &Value, client: ClientType) -> NodeState {
    if !root.is_object() {
        return NodeState::Foreign;
    }
    let node = match client {
        ClientType::ClaudeCode | ClientType::Cursor => {
            root.get("mcpServers").and_then(|value| value.get("shiguang"))
        }
        ClientType::OpenClaw => root
            .get("mcp")
            .and_then(|value| value.get("servers"))
            .and_then(|value| value.get("shiguang")),
        ClientType::Codex => None,
    };
    match node {
        None => NodeState::Absent,
        Some(value) => classify_node_value(value),
    }
}

fn parse_json(content: &str, client: ClientType) -> Result<Value, String> {
    let value: Value = serde_json::from_str(content).map_err(|_| {
        format!(
            "{} 配置格式无法安全解析（可能包含注释或尾逗号），已停止自动修改",
            client.display_name()
        )
    })?;
    if !value.is_object() {
        return Err("配置文件顶层必须是 JSON 对象".to_string());
    }
    Ok(value)
}

fn to_pretty(value: &Value) -> Result<String, String> {
    let mut text = serde_json::to_string_pretty(value)
        .map_err(|error| format!("无法生成配置文件内容：{error}"))?;
    text.push('\n');
    Ok(text)
}

fn upsert_json(
    content: Option<&str>,
    client: ClientType,
    bridge: &Path,
    agent_id: &str,
) -> Result<String, String> {
    let mut root = match content {
        Some(text) if !text.trim().is_empty() => parse_json(text, client)?,
        _ => Value::Object(Map::new()),
    };
    let root_object = root
        .as_object_mut()
        .ok_or_else(|| "配置文件顶层必须是 JSON 对象".to_string())?;
    let container = match client {
        ClientType::ClaudeCode | ClientType::Cursor => {
            let entry = root_object
                .entry("mcpServers".to_string())
                .or_insert_with(|| Value::Object(Map::new()));
            entry
                .as_object_mut()
                .ok_or_else(|| "mcpServers 字段不是对象，已停止自动修改".to_string())?
        }
        ClientType::OpenClaw => {
            let mcp = root_object
                .entry("mcp".to_string())
                .or_insert_with(|| Value::Object(Map::new()));
            let mcp_object = mcp
                .as_object_mut()
                .ok_or_else(|| "mcp 字段不是对象，已停止自动修改".to_string())?;
            let servers = mcp_object
                .entry("servers".to_string())
                .or_insert_with(|| Value::Object(Map::new()));
            servers
                .as_object_mut()
                .ok_or_else(|| "mcp.servers 字段不是对象，已停止自动修改".to_string())?
        }
        ClientType::Codex => return Err("内部错误：Codex 使用 TOML 配置".to_string()),
    };
    if let Some(existing) = container.get("shiguang") {
        if !matches!(classify_node_value(existing), NodeState::Ours { .. }) {
            return Err("已有同名非拾光 shiguang 配置节点，为避免覆盖已取消".to_string());
        }
    }
    let mut node = Map::new();
    node.insert(
        "command".to_string(),
        Value::String(bridge.to_string_lossy().to_string()),
    );
    node.insert(
        "args".to_string(),
        Value::Array(vec![
            Value::String("--agent-id".to_string()),
            Value::String(agent_id.to_string()),
        ]),
    );
    container.insert("shiguang".to_string(), Value::Object(node));
    to_pretty(&root)
}

fn remove_json(content: &str, client: ClientType) -> Result<(String, bool), String> {
    let mut root = parse_json(content, client)?;
    let removed = match client {
        ClientType::ClaudeCode | ClientType::Cursor => {
            let mut removed = false;
            let mut empty = false;
            if let Some(root_object) = root.as_object_mut() {
                if let Some(servers) = root_object
                    .get_mut("mcpServers")
                    .and_then(Value::as_object_mut)
                {
                    removed = servers.remove("shiguang").is_some();
                    empty = servers.is_empty();
                }
                if empty {
                    root_object.remove("mcpServers");
                }
            }
            removed
        }
        ClientType::OpenClaw => {
            let mut removed = false;
            let mut mcp_empty = false;
            if let Some(root_object) = root.as_object_mut() {
                let mut servers_empty = false;
                if let Some(mcp) = root_object
                    .get_mut("mcp")
                    .and_then(Value::as_object_mut)
                {
                    if let Some(servers) = mcp.get_mut("servers").and_then(Value::as_object_mut) {
                        removed = servers.remove("shiguang").is_some();
                        servers_empty = servers.is_empty();
                    }
                    if servers_empty {
                        mcp.remove("servers");
                    }
                    mcp_empty = mcp.is_empty();
                }
                if mcp_empty {
                    root_object.remove("mcp");
                }
            }
            removed
        }
        ClientType::Codex => false,
    };
    if !removed {
        return Ok((content.to_string(), false));
    }
    Ok((to_pretty(&root)?, true))
}

fn node_state(client: ClientType, text: &str) -> Result<NodeState, String> {
    match client {
        ClientType::Codex => Ok(codex_node_state(text)),
        _ => {
            let root = parse_json(text, client)?;
            let state = json_node_state(&root, client);
            if root.is_object() {
                Ok(state)
            } else {
                Err("配置文件顶层必须是 JSON 对象".to_string())
            }
        }
    }
}

pub fn detect(env: &SetupEnv, client: ClientType) -> AssistantDetection {
    let target = config_path(env, client);
    let hint = path_hint(env, client);
    let installed = is_installed(env, client);
    let make = |status: AssistantStatus, agent_id: Option<String>, detail: Option<String>| {
        AssistantDetection {
            client_type: client,
            display_name: client.display_name().to_string(),
            status,
            agent_id,
            path_hint: hint.clone(),
            detail,
        }
    };
    match fs::read(&target) {
        Ok(bytes) => {
            let Ok(text) = std::str::from_utf8(&bytes) else {
                return make(
                    AssistantStatus::Conflict,
                    None,
                    Some("配置文件不是有效 UTF-8 文本".to_string()),
                );
            };
            match node_state(client, text) {
                Ok(NodeState::Ours { agent_id }) => {
                    make(AssistantStatus::Configured, Some(agent_id), None)
                }
                Ok(NodeState::Foreign) => make(
                    AssistantStatus::Conflict,
                    None,
                    Some("存在同名但并非拾光的 shiguang 配置节点".to_string()),
                ),
                Ok(NodeState::Absent) => make(AssistantStatus::Detected, None, None),
                Err(error) => make(AssistantStatus::Conflict, None, Some(error)),
            }
        }
        Err(error) if error.kind() == io::ErrorKind::NotFound => {
            if installed {
                make(AssistantStatus::Detected, None, None)
            } else {
                make(AssistantStatus::NotInstalled, None, None)
            }
        }
        Err(_) => make(
            AssistantStatus::Conflict,
            None,
            Some("无法读取配置文件".to_string()),
        ),
    }
}

fn verify_node(client: ClientType, bytes: &[u8], agent_id: &str) -> Result<(), String> {
    let text = std::str::from_utf8(bytes)
        .map_err(|_| "写入后的配置不是有效 UTF-8".to_string())?;
    match node_state(client, text)? {
        NodeState::Ours { agent_id: found } if found == agent_id => Ok(()),
        _ => Err("写入后的配置校验失败，已保留原文件".to_string()),
    }
}

fn verify_absent(client: ClientType, bytes: &[u8]) -> Result<(), String> {
    let text = std::str::from_utf8(bytes)
        .map_err(|_| "还原后的配置不是有效 UTF-8".to_string())?;
    match node_state(client, text)? {
        NodeState::Absent => Ok(()),
        _ => Err("还原后的配置校验失败".to_string()),
    }
}

pub fn install<C: BackupCipher>(
    env: &SetupEnv,
    store: &BackupStore<C>,
    client: ClientType,
    agent_id: &str,
    bridge_path: &Path,
) -> Result<InstallOutcome, String> {
    if !valid_agent_id(agent_id) {
        return Err("助手授权标识无效".to_string());
    }
    if !bridge_path.is_absolute() {
        return Err("桥接程序路径必须是绝对路径".to_string());
    }
    let target = config_path(env, client);
    ensure_safe_target(&target)?;
    let original = match fs::read(&target) {
        Ok(bytes) => Some(bytes),
        Err(error) if error.kind() == io::ErrorKind::NotFound => None,
        Err(error) => return Err(format!("无法读取目标配置文件：{error}")),
    };
    let original_text = match &original {
        Some(bytes) => Some(
            std::str::from_utf8(bytes)
                .map_err(|_| "配置文件不是有效 UTF-8 文本，无法安全修改".to_string())?,
        ),
        None => None,
    };
    let new_text = match client {
        ClientType::Codex => upsert_codex(original_text.unwrap_or(""), bridge_path, agent_id)?,
        ClientType::ClaudeCode | ClientType::Cursor | ClientType::OpenClaw => {
            upsert_json(original_text, client, bridge_path, agent_id)?
        }
    };
    let new_bytes = new_text.into_bytes();
    verify_node(client, &new_bytes, agent_id)?;
    let original_sha256 = original.as_deref().map(sha256_hex);
    let written_sha256 = sha256_hex(&new_bytes);
    let plaintext = original.clone().unwrap_or_default();
    let payload = store.encrypt_payload(&plaintext)?;
    let record = BackupRecord::new(
        client,
        agent_id,
        &target,
        original.is_some(),
        original_sha256.clone(),
        written_sha256.clone(),
        store.cipher.name(),
        payload,
    );
    store.save(&record)?;
    let verify_id = agent_id.to_string();
    if let Err(error) = atomic_replace(&target, &new_bytes, |bytes| {
        verify_node(client, bytes, &verify_id)
    }) {
        let _ = store.remove(client);
        return Err(error);
    }
    Ok(InstallOutcome {
        client_type: client,
        agent_id: agent_id.to_string(),
        target_path_hint: path_hint(env, client),
        requires_restart: true,
        receipt: ChangeReceipt {
            client_type: client,
            agent_id: agent_id.to_string(),
            target_path_hint: path_hint(env, client),
            original_existed: record.original_existed,
            original_sha256,
            written_sha256,
        },
        bridge_verified: None,
        bridge_message: None,
    })
}

pub fn restore<C: BackupCipher>(
    env: &SetupEnv,
    store: &BackupStore<C>,
    client: ClientType,
) -> Result<RestoreOutcome, String> {
    let Some(record) = store.load(client)? else {
        return Err("没有找到该助手的配置备份，无法还原".to_string());
    };
    let target = config_path(env, client);
    ensure_safe_target(&target)?;
    let current = match fs::read(&target) {
        Ok(bytes) => Some(bytes),
        Err(error) if error.kind() == io::ErrorKind::NotFound => None,
        Err(error) => return Err(format!("无法读取目标配置文件：{error}")),
    };
    let agent_id = Some(record.agent_id.clone());
    if let Some(bytes) = &current {
        if sha256_hex(bytes) == record.written_sha256 {
            if record.original_existed {
                let original = store.decrypt_payload(&record.payload)?;
                atomic_replace(&target, &original, |_| Ok(()))?;
                store.remove(client)?;
                return Ok(RestoreOutcome {
                    client_type: client,
                    agent_id,
                    restored_exact: true,
                    removed_node: false,
                    message: "已精确恢复写入前的原始配置".to_string(),
                });
            }
            fs::remove_file(&target)
                .map_err(|error| format!("无法移除新建的配置文件：{error}"))?;
            store.remove(client)?;
            return Ok(RestoreOutcome {
                client_type: client,
                agent_id,
                restored_exact: true,
                removed_node: true,
                message: "已移除本次新建的配置文件".to_string(),
            });
        }
        let text = std::str::from_utf8(bytes)
            .map_err(|_| "配置文件不是有效 UTF-8 文本，无法安全还原".to_string())?;
        let (new_text, removed) = match client {
            ClientType::Codex => remove_codex(text),
            _ => remove_json(text, client)?,
        };
        if removed {
            let new_bytes = new_text.into_bytes();
            atomic_replace(&target, &new_bytes, |written| verify_absent(client, written))?;
        }
        store.remove(client)?;
        return Ok(RestoreOutcome {
            client_type: client,
            agent_id,
            restored_exact: false,
            removed_node: removed,
            message: if removed {
                "检测到配置已被修改，已仅移除拾光节点并保留其他配置".to_string()
            } else {
                "未发现拾光配置节点，未修改用户配置".to_string()
            },
        });
    }
    store.remove(client)?;
    Ok(RestoreOutcome {
        client_type: client,
        agent_id,
        restored_exact: false,
        removed_node: false,
        message: "配置文件已不存在，已清理备份记录".to_string(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicU64, Ordering};

    static COUNTER: AtomicU64 = AtomicU64::new(0);

    struct FakeCipher;

    impl BackupCipher for FakeCipher {
        fn name(&self) -> &'static str {
            "test-xor"
        }

        fn encrypt(&self, plaintext: &[u8]) -> Result<Vec<u8>, String> {
            let mut out = b"ENC".to_vec();
            out.extend(plaintext.iter().map(|byte| byte ^ 0x5A));
            Ok(out)
        }

        fn decrypt(&self, ciphertext: &[u8]) -> Result<Vec<u8>, String> {
            let body = ciphertext.strip_prefix(b"ENC").ok_or("bad cipher")?;
            Ok(body.iter().map(|byte| byte ^ 0x5A).collect())
        }
    }

    const AGENT_A: &str = "0123456789abcdef0123456789abcdef";
    const AGENT_B: &str = "fedcba9876543210fedcba9876543210";

    fn temp_env(name: &str) -> (PathBuf, SetupEnv) {
        let root = std::env::temp_dir().join(format!(
            "shiguang-assistant-{name}-{}-{}",
            std::process::id(),
            COUNTER.fetch_add(1, Ordering::Relaxed)
        ));
        let _ = fs::remove_dir_all(&root);
        fs::create_dir_all(root.join("home")).unwrap();
        let env = SetupEnv {
            home: root.join("home"),
            codex_home: None,
            openclaw_config: None,
            local_app_data: Some(root.join("local")),
            backup_dir: Some(root.join("backups")),
        };
        (root, env)
    }

    fn store(env: &SetupEnv) -> BackupStore<FakeCipher> {
        BackupStore::new(env.backup_dir(), FakeCipher)
    }

    fn bridge() -> PathBuf {
        std::env::temp_dir().join("shiguang-mcp-bridge.exe")
    }

    #[test]
    fn empty_home_reports_all_clients_not_installed() {
        let (root, env) = temp_env("empty");
        let all = super::super::detect_all(&env);
        assert_eq!(all.len(), 4);
        assert!(all.iter().all(|item| item.status == AssistantStatus::NotInstalled));
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn codex_preserves_comments_other_sections_and_restores_exactly() {
        let (root, env) = temp_env("codex-preserve");
        let target = config_path(&env, ClientType::Codex);
        fs::create_dir_all(target.parent().unwrap()).unwrap();
        let original = "# top comment\nmodel = \"gpt-5\"\n\n# other server\n[mcp_servers.other]\ncommand = \"other-server\"\nargs = [\"--flag\"]\n\n[profiles.default]\ncolor = \"green\"\n";
        fs::write(&target, original).unwrap();
        let store = store(&env);

        let before = detect(&env, ClientType::Codex);
        assert_eq!(before.status, AssistantStatus::Detected);

        let outcome = install(&env, &store, ClientType::Codex, AGENT_A, &bridge()).unwrap();
        assert_eq!(outcome.agent_id, AGENT_A);
        assert!(outcome.receipt.original_existed);
        let written = fs::read_to_string(&target).unwrap();
        assert!(written.contains("# top comment"));
        assert!(written.contains("[mcp_servers.other]"));
        assert!(written.contains("color = \"green\""));
        assert!(written.contains("[mcp_servers.shiguang]"));
        assert!(written.contains("shiguang-mcp-bridge.exe"));
        assert!(written.contains(AGENT_A));

        let backup_raw = fs::read_to_string(store.path_for(ClientType::Codex)).unwrap();
        assert!(!backup_raw.contains("other-server"));
        assert!(!backup_raw.contains("top comment"));

        let after = detect(&env, ClientType::Codex);
        assert_eq!(after.status, AssistantStatus::Configured);
        assert_eq!(after.agent_id.as_deref(), Some(AGENT_A));

        let restored = restore(&env, &store, ClientType::Codex).unwrap();
        assert!(restored.restored_exact);
        assert_eq!(restored.agent_id.as_deref(), Some(AGENT_A));
        assert_eq!(fs::read_to_string(&target).unwrap(), original);
        assert!(!store.path_for(ClientType::Codex).exists());
        assert_eq!(detect(&env, ClientType::Codex).status, AssistantStatus::Detected);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn codex_conflict_is_never_overwritten() {
        let (root, env) = temp_env("codex-conflict");
        let target = config_path(&env, ClientType::Codex);
        fs::create_dir_all(target.parent().unwrap()).unwrap();
        let original = "[mcp_servers.shiguang]\ncommand = \"my-own-tool\"\nargs = []\n";
        fs::write(&target, original).unwrap();
        let store = store(&env);
        let detection = detect(&env, ClientType::Codex);
        assert_eq!(detection.status, AssistantStatus::Conflict);
        let error = install(&env, &store, ClientType::Codex, AGENT_A, &bridge()).unwrap_err();
        assert!(error.contains("同名非拾光"));
        assert_eq!(fs::read_to_string(&target).unwrap(), original);
        assert!(!store.path_for(ClientType::Codex).exists());
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn codex_restore_after_user_edit_removes_only_shiguang_node() {
        let (root, env) = temp_env("codex-user-edit");
        let target = config_path(&env, ClientType::Codex);
        fs::create_dir_all(target.parent().unwrap()).unwrap();
        let original = "# keep me\n[mcp_servers.other]\ncommand = \"other\"\n";
        fs::write(&target, original).unwrap();
        let store = store(&env);
        install(&env, &store, ClientType::Codex, AGENT_A, &bridge()).unwrap();
        let mut modified = fs::read_to_string(&target).unwrap();
        modified.push_str("\n# added later\n[profiles.user]\nmodel = \"new\"\n");
        fs::write(&target, &modified).unwrap();

        let restored = restore(&env, &store, ClientType::Codex).unwrap();
        assert!(!restored.restored_exact);
        assert!(restored.removed_node);
        let after = fs::read_to_string(&target).unwrap();
        assert!(!after.contains("[mcp_servers.shiguang]"));
        assert!(after.contains("# keep me"));
        assert!(after.contains("# added later"));
        assert!(after.contains("[profiles.user]"));
        assert!(after.contains("model = \"new\""));
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn codex_creates_missing_file_and_restore_removes_it() {
        let (root, env) = temp_env("codex-new-file");
        let target = config_path(&env, ClientType::Codex);
        let store = store(&env);
        let outcome = install(&env, &store, ClientType::Codex, AGENT_A, &bridge()).unwrap();
        assert!(!outcome.receipt.original_existed);
        assert!(target.is_file());
        let restored = restore(&env, &store, ClientType::Codex).unwrap();
        assert!(restored.restored_exact);
        assert!(restored.removed_node);
        assert!(!target.exists());
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn json_clients_preserve_other_fields_and_restore() {
        for (client, path_parts) in [
            (ClientType::ClaudeCode, vec![".claude.json"]),
            (ClientType::Cursor, vec![".cursor", "mcp.json"]),
        ] {
            let (root, env) = temp_env(client.as_str());
            let target = path_parts
                .iter()
                .fold(env.home.clone(), |path, part| path.join(part));
            fs::create_dir_all(target.parent().unwrap()).unwrap();
            let original = if client == ClientType::ClaudeCode {
                "{\n  \"theme\": \"dark\",\n  \"mcpServers\": {\n    \"other\": {\n      \"command\": \"other-mcp\",\n      \"args\": []\n    }\n  }\n}\n"
            } else {
                "{\n  \"mcpServers\": {\n    \"other\": {\n      \"command\": \"other-mcp\"\n    }\n  }\n}\n"
            };
            fs::write(&target, original).unwrap();
            let store = store(&env);
            assert_eq!(detect(&env, client).status, AssistantStatus::Detected);
            install(&env, &store, client, AGENT_A, &bridge()).unwrap();
            let written: Value = serde_json::from_str(&fs::read_to_string(&target).unwrap()).unwrap();
            assert_eq!(written["mcpServers"]["other"]["command"], "other-mcp");
            assert_eq!(written["mcpServers"]["shiguang"]["args"][0], "--agent-id");
            assert_eq!(written["mcpServers"]["shiguang"]["args"][1], AGENT_A);
            if client == ClientType::ClaudeCode {
                assert_eq!(written["theme"], "dark");
            }
            let detection = detect(&env, client);
            assert_eq!(detection.status, AssistantStatus::Configured);
            assert_eq!(detection.agent_id.as_deref(), Some(AGENT_A));

            restore(&env, &store, client).unwrap();
            assert_eq!(fs::read_to_string(&target).unwrap(), original);
            fs::remove_dir_all(root).unwrap();
        }
    }

    #[test]
    fn json_conflict_is_never_overwritten() {
        for client in [ClientType::ClaudeCode, ClientType::Cursor, ClientType::OpenClaw] {
            let (root, env) = temp_env(&format!("{}-conflict", client.as_str()));
            let target = config_path(&env, client);
            fs::create_dir_all(target.parent().unwrap()).unwrap();
            let original = if client == ClientType::OpenClaw {
                "{\"mcp\":{\"servers\":{\"shiguang\":{\"command\":\"foreign\"}}}}\n"
            } else {
                "{\"mcpServers\":{\"shiguang\":{\"command\":\"foreign\"}}}\n"
            };
            fs::write(&target, original).unwrap();
            let store = store(&env);
            assert_eq!(detect(&env, client).status, AssistantStatus::Conflict);
            assert!(install(&env, &store, client, AGENT_A, &bridge()).is_err());
            assert_eq!(fs::read_to_string(&target).unwrap(), original);
            fs::remove_dir_all(root).unwrap();
        }
    }

    #[test]
    fn openclaw_nested_node_round_trips_and_user_edit_survives() {
        let (root, env) = temp_env("openclaw-nested");
        let target = config_path(&env, ClientType::OpenClaw);
        fs::create_dir_all(target.parent().unwrap()).unwrap();
        let original = "{\n  \"gateway\": {\n    \"port\": 18789\n  },\n  \"mcp\": {\n    \"servers\": {\n      \"other\": {\n        \"command\": \"other-mcp\"\n      }\n    }\n  }\n}\n";
        fs::write(&target, original).unwrap();
        let store = store(&env);
        assert_eq!(detect(&env, ClientType::OpenClaw).status, AssistantStatus::Detected);
        install(&env, &store, ClientType::OpenClaw, AGENT_A, &bridge()).unwrap();
        let written: Value = serde_json::from_str(&fs::read_to_string(&target).unwrap()).unwrap();
        assert_eq!(written["gateway"]["port"], 18789);
        assert_eq!(written["mcp"]["servers"]["other"]["command"], "other-mcp");
        assert_eq!(written["mcp"]["servers"]["shiguang"]["args"][1], AGENT_A);
        assert_eq!(detect(&env, ClientType::OpenClaw).agent_id.as_deref(), Some(AGENT_A));

        restore(&env, &store, ClientType::OpenClaw).unwrap();
        assert_eq!(fs::read_to_string(&target).unwrap(), original);

        install(&env, &store, ClientType::OpenClaw, AGENT_A, &bridge()).unwrap();
        let mut modified: Value = serde_json::from_str(&fs::read_to_string(&target).unwrap()).unwrap();
        modified["gateway"]["port"] = Value::from(19000);
        fs::write(&target, serde_json::to_string_pretty(&modified).unwrap()).unwrap();
        let restored = restore(&env, &store, ClientType::OpenClaw).unwrap();
        assert!(!restored.restored_exact && restored.removed_node);
        let after: Value = serde_json::from_str(&fs::read_to_string(&target).unwrap()).unwrap();
        assert_eq!(after["gateway"]["port"], 19000);
        assert!(after["mcp"]["servers"].get("shiguang").is_none());
        assert_eq!(after["mcp"]["servers"]["other"]["command"], "other-mcp");
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn openclaw_comments_are_reported_as_conflict_without_modification() {
        let (root, env) = temp_env("openclaw-comments");
        let target = config_path(&env, ClientType::OpenClaw);
        fs::create_dir_all(target.parent().unwrap()).unwrap();
        let original = "{\n  // user comment\n  \"mcp\": { \"servers\": {} },\n}\n";
        fs::write(&target, original).unwrap();
        let store = store(&env);
        let detection = detect(&env, ClientType::OpenClaw);
        assert_eq!(detection.status, AssistantStatus::Conflict);
        assert!(install(&env, &store, ClientType::OpenClaw, AGENT_A, &bridge()).is_err());
        assert_eq!(fs::read_to_string(&target).unwrap(), original);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn rejects_invalid_agent_id_directory_target_and_missing_backup() {
        let (root, env) = temp_env("guards");
        let store = store(&env);
        assert!(install(&env, &store, ClientType::Codex, "short", &bridge()).is_err());
        assert!(install(
            &env,
            &store,
            ClientType::Codex,
            AGENT_A,
            Path::new("relative-bridge.exe")
        )
        .is_err());

        let target = config_path(&env, ClientType::Cursor);
        fs::create_dir_all(&target).unwrap();
        let error = install(&env, &store, ClientType::Cursor, AGENT_A, &bridge()).unwrap_err();
        assert!(error.contains("不是普通文件"));

        let error = restore(&env, &store, ClientType::ClaudeCode).unwrap_err();
        assert!(error.contains("配置备份"));
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn reinstall_replaces_previous_shiguang_agent_id() {
        let (root, env) = temp_env("reinstall");
        let target = config_path(&env, ClientType::ClaudeCode);
        let store = store(&env);
        install(&env, &store, ClientType::ClaudeCode, AGENT_A, &bridge()).unwrap();
        install(&env, &store, ClientType::ClaudeCode, AGENT_B, &bridge()).unwrap();
        let detection = detect(&env, ClientType::ClaudeCode);
        assert_eq!(detection.status, AssistantStatus::Configured);
        assert_eq!(detection.agent_id.as_deref(), Some(AGENT_B));
        let written = fs::read_to_string(&target).unwrap();
        assert!(!written.contains(AGENT_A));
        fs::remove_dir_all(root).unwrap();
    }
}
