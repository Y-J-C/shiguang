pub mod adapters;
pub mod backup;

use backup::{BackupCipher, BackupStore};
use serde::{Deserialize, Serialize};
use std::{env, path::PathBuf};

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ClientType {
    Codex,
    ClaudeCode,
    Cursor,
    OpenClaw,
}

impl ClientType {
    pub const ALL: [ClientType; 4] = [
        ClientType::Codex,
        ClientType::ClaudeCode,
        ClientType::Cursor,
        ClientType::OpenClaw,
    ];

    pub fn as_str(self) -> &'static str {
        match self {
            ClientType::Codex => "codex",
            ClientType::ClaudeCode => "claude_code",
            ClientType::Cursor => "cursor",
            ClientType::OpenClaw => "openclaw",
        }
    }

    pub fn parse(value: &str) -> Result<Self, String> {
        match value.trim() {
            "codex" => Ok(ClientType::Codex),
            "claude_code" | "claude" => Ok(ClientType::ClaudeCode),
            "cursor" => Ok(ClientType::Cursor),
            "openclaw" => Ok(ClientType::OpenClaw),
            _ => Err("不支持的助手类型".to_string()),
        }
    }

    pub fn display_name(self) -> &'static str {
        match self {
            ClientType::Codex => "Codex",
            ClientType::ClaudeCode => "Claude Code",
            ClientType::Cursor => "Cursor",
            ClientType::OpenClaw => "OpenClaw",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum AssistantStatus {
    Detected,
    NotInstalled,
    Configured,
    Conflict,
}

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct AssistantDetection {
    pub client_type: ClientType,
    pub display_name: String,
    pub status: AssistantStatus,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub agent_id: Option<String>,
    pub path_hint: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub detail: Option<String>,
}

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ChangeReceipt {
    pub client_type: ClientType,
    pub agent_id: String,
    pub target_path_hint: String,
    pub original_existed: bool,
    pub original_sha256: Option<String>,
    pub written_sha256: String,
}

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct InstallOutcome {
    pub client_type: ClientType,
    pub agent_id: String,
    pub target_path_hint: String,
    pub requires_restart: bool,
    pub receipt: ChangeReceipt,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub bridge_verified: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub bridge_message: Option<String>,
}

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct RestoreOutcome {
    pub client_type: ClientType,
    pub agent_id: Option<String>,
    pub restored_exact: bool,
    pub removed_node: bool,
    pub message: String,
}

#[derive(Clone, Debug)]
pub struct SetupEnv {
    pub home: PathBuf,
    pub codex_home: Option<PathBuf>,
    pub openclaw_config: Option<PathBuf>,
    pub local_app_data: Option<PathBuf>,
    pub backup_dir: Option<PathBuf>,
}

impl SetupEnv {
    pub fn from_process_env() -> Result<Self, String> {
        let home = env::var_os("USERPROFILE")
            .or_else(|| env::var_os("HOME"))
            .map(PathBuf::from)
            .ok_or_else(|| "无法确定当前用户目录".to_string())?;
        let read = |name: &str| {
            env::var_os(name)
                .filter(|value| !value.to_string_lossy().trim().is_empty())
                .map(PathBuf::from)
        };
        Ok(Self {
            home,
            codex_home: read("CODEX_HOME"),
            openclaw_config: read("OPENCLAW_CONFIG_PATH"),
            local_app_data: read("LOCALAPPDATA"),
            backup_dir: read("SHIGUANG_ASSISTANT_BACKUP_DIR"),
        })
    }

    pub fn backup_dir(&self) -> PathBuf {
        if let Some(dir) = &self.backup_dir {
            return dir.clone();
        }
        if let Some(local) = &self.local_app_data {
            return local.join("Shiguang").join("assistant-backups");
        }
        self.home
            .join(".shiguang")
            .join("assistant-backups")
    }
}

pub fn detect_all(env: &SetupEnv) -> Vec<AssistantDetection> {
    ClientType::ALL
        .iter()
        .map(|client| adapters::detect(env, *client))
        .collect()
}

pub fn install<C: BackupCipher>(
    env: &SetupEnv,
    store: &BackupStore<C>,
    client: ClientType,
    agent_id: &str,
    bridge_path: &std::path::Path,
) -> Result<InstallOutcome, String> {
    adapters::install(env, store, client, agent_id, bridge_path)
}

pub fn restore<C: BackupCipher>(
    env: &SetupEnv,
    store: &BackupStore<C>,
    client: ClientType,
) -> Result<RestoreOutcome, String> {
    adapters::restore(env, store, client)
}
