use base64::{engine::general_purpose::STANDARD, Engine as _};
use serde::{Deserialize, Serialize};
use std::{
    fs,
    io::{self, Write},
    path::{Path, PathBuf},
    sync::atomic::{AtomicU64, Ordering},
    time::{SystemTime, UNIX_EPOCH},
};

use super::ClientType;

const BACKUP_VERSION: u32 = 1;
static TEMP_COUNTER: AtomicU64 = AtomicU64::new(0);

pub trait BackupCipher: Send + Sync {
    fn name(&self) -> &'static str;
    fn encrypt(&self, plaintext: &[u8]) -> Result<Vec<u8>, String>;
    fn decrypt(&self, ciphertext: &[u8]) -> Result<Vec<u8>, String>;
}

#[derive(Clone, Copy, Debug, Default)]
pub struct DpapiCipher;

#[cfg(windows)]
const DPAPI_ENTROPY: &[u8] = b"Shiguang.AssistantConfigBackup.v1";

impl BackupCipher for DpapiCipher {
    fn name(&self) -> &'static str {
        "windows-dpapi"
    }

    fn encrypt(&self, plaintext: &[u8]) -> Result<Vec<u8>, String> {
        #[cfg(windows)]
        {
            dpapi_protect(plaintext, DPAPI_ENTROPY)
        }
        #[cfg(not(windows))]
        {
            let _ = plaintext;
            Err("当前系统不支持 Windows DPAPI 备份加密".to_string())
        }
    }

    fn decrypt(&self, ciphertext: &[u8]) -> Result<Vec<u8>, String> {
        #[cfg(windows)]
        {
            dpapi_unprotect(ciphertext, DPAPI_ENTROPY)
        }
        #[cfg(not(windows))]
        {
            let _ = ciphertext;
            Err("当前系统不支持 Windows DPAPI 备份解密".to_string())
        }
    }
}

#[cfg(windows)]
fn dpapi_protect(data: &[u8], entropy: &[u8]) -> Result<Vec<u8>, String> {
    use windows_sys::Win32::Foundation::LocalFree;
    use windows_sys::Win32::Security::Cryptography::{
        CryptProtectData, CRYPTPROTECT_UI_FORBIDDEN, CRYPT_INTEGER_BLOB,
    };

    let input = CRYPT_INTEGER_BLOB {
        cbData: data.len() as u32,
        pbData: data.as_ptr() as *mut u8,
    };
    let entropy_blob = CRYPT_INTEGER_BLOB {
        cbData: entropy.len() as u32,
        pbData: entropy.as_ptr() as *mut u8,
    };
    let mut output = CRYPT_INTEGER_BLOB {
        cbData: 0,
        pbData: std::ptr::null_mut(),
    };
    let ok = unsafe {
        CryptProtectData(
            &input,
            std::ptr::null(),
            &entropy_blob,
            std::ptr::null(),
            std::ptr::null(),
            CRYPTPROTECT_UI_FORBIDDEN,
            &mut output,
        )
    };
    if ok == 0 {
        return Err(format!(
            "DPAPI 加密配置备份失败（错误代码 {}）",
            io::Error::last_os_error().raw_os_error().unwrap_or(-1)
        ));
    }
    let result = unsafe {
        std::slice::from_raw_parts(output.pbData, output.cbData as usize).to_vec()
    };
    unsafe {
        LocalFree(output.pbData as _);
    }
    Ok(result)
}

#[cfg(windows)]
fn dpapi_unprotect(data: &[u8], entropy: &[u8]) -> Result<Vec<u8>, String> {
    use windows_sys::Win32::Foundation::LocalFree;
    use windows_sys::Win32::Security::Cryptography::{
        CryptUnprotectData, CRYPTPROTECT_UI_FORBIDDEN, CRYPT_INTEGER_BLOB,
    };

    let input = CRYPT_INTEGER_BLOB {
        cbData: data.len() as u32,
        pbData: data.as_ptr() as *mut u8,
    };
    let entropy_blob = CRYPT_INTEGER_BLOB {
        cbData: entropy.len() as u32,
        pbData: entropy.as_ptr() as *mut u8,
    };
    let mut output = CRYPT_INTEGER_BLOB {
        cbData: 0,
        pbData: std::ptr::null_mut(),
    };
    let ok = unsafe {
        CryptUnprotectData(
            &input,
            std::ptr::null_mut(),
            &entropy_blob,
            std::ptr::null(),
            std::ptr::null(),
            CRYPTPROTECT_UI_FORBIDDEN,
            &mut output,
        )
    };
    if ok == 0 {
        return Err(format!(
            "DPAPI 解密配置备份失败（错误代码 {}）",
            io::Error::last_os_error().raw_os_error().unwrap_or(-1)
        ));
    }
    let result = unsafe {
        std::slice::from_raw_parts(output.pbData, output.cbData as usize).to_vec()
    };
    unsafe {
        LocalFree(output.pbData as _);
    }
    Ok(result)
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct BackupRecord {
    pub version: u32,
    pub client_type: ClientType,
    pub agent_id: String,
    pub target_path: String,
    pub original_existed: bool,
    pub original_sha256: Option<String>,
    pub written_sha256: String,
    pub created_ms: u64,
    pub cipher: String,
    pub payload: String,
}

impl BackupRecord {
    pub fn new(
        client_type: ClientType,
        agent_id: &str,
        target_path: &Path,
        original_existed: bool,
        original_sha256: Option<String>,
        written_sha256: String,
        cipher: &str,
        payload: String,
    ) -> Self {
        Self {
            version: BACKUP_VERSION,
            client_type,
            agent_id: agent_id.to_string(),
            target_path: target_path.to_string_lossy().to_string(),
            original_existed,
            original_sha256,
            written_sha256,
            created_ms: now_ms(),
            cipher: cipher.to_string(),
            payload,
        }
    }
}

pub struct BackupStore<C: BackupCipher> {
    pub dir: PathBuf,
    pub cipher: C,
}

impl<C: BackupCipher> BackupStore<C> {
    pub fn new(dir: PathBuf, cipher: C) -> Self {
        Self { dir, cipher }
    }

    pub fn path_for(&self, client: ClientType) -> PathBuf {
        self.dir.join(format!("{}.json", client.as_str()))
    }

    pub fn encrypt_payload(&self, plaintext: &[u8]) -> Result<String, String> {
        let encrypted = self.cipher.encrypt(plaintext)?;
        Ok(STANDARD.encode(encrypted))
    }

    pub fn decrypt_payload(&self, payload: &str) -> Result<Vec<u8>, String> {
        let encrypted = STANDARD
            .decode(payload)
            .map_err(|_| "配置备份内容损坏，无法解码".to_string())?;
        self.cipher.decrypt(&encrypted)
    }

    pub fn save(&self, record: &BackupRecord) -> Result<PathBuf, String> {
        let path = self.path_for(record.client_type);
        let bytes = serde_json::to_vec_pretty(record)
            .map_err(|error| format!("无法生成配置备份：{error}"))?;
        atomic_replace(&path, &bytes, |_| Ok(()))?;
        Ok(path)
    }

    pub fn load(&self, client: ClientType) -> Result<Option<BackupRecord>, String> {
        let path = self.path_for(client);
        match fs::read(&path) {
            Ok(bytes) => {
                let record: BackupRecord = serde_json::from_slice(&bytes)
                    .map_err(|_| "配置备份文件格式无效，无法还原".to_string())?;
                if record.version != BACKUP_VERSION || record.client_type != client {
                    return Err("配置备份文件版本或客户端类型不匹配".to_string());
                }
                Ok(Some(record))
            }
            Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(None),
            Err(error) => Err(format!("无法读取配置备份：{error}")),
        }
    }

    pub fn remove(&self, client: ClientType) -> Result<(), String> {
        match fs::remove_file(self.path_for(client)) {
            Ok(()) => Ok(()),
            Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(()),
            Err(error) => Err(format!("无法清理配置备份：{error}")),
        }
    }
}

pub fn ensure_safe_target(target: &Path) -> Result<(), String> {
    match fs::symlink_metadata(target) {
        Ok(meta) => {
            if meta.file_type().is_symlink() {
                return Err("拒绝修改符号链接格式的配置文件".to_string());
            }
            #[cfg(windows)]
            {
                use std::os::windows::fs::MetadataExt;
                const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x400;
                if meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
                    return Err("拒绝修改重解析点格式的配置文件".to_string());
                }
            }
            if meta.is_dir() {
                return Err("目标配置路径不是普通文件".to_string());
            }
            Ok(())
        }
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(()),
        Err(error) => Err(format!("无法检查目标配置文件：{error}")),
    }
}

pub fn atomic_replace(
    target: &Path,
    bytes: &[u8],
    verify: impl FnOnce(&[u8]) -> Result<(), String>,
) -> Result<(), String> {
    ensure_safe_target(target)?;
    let parent = target
        .parent()
        .filter(|parent| !parent.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    fs::create_dir_all(parent).map_err(|error| format!("无法创建配置目录：{error}"))?;

    let name = target
        .file_name()
        .map(|value| value.to_string_lossy().to_string())
        .unwrap_or_else(|| "config".to_string());
    let temp = parent.join(format!(
        ".{name}.shiguang-{}-{}-{}.tmp",
        std::process::id(),
        now_ms(),
        TEMP_COUNTER.fetch_add(1, Ordering::Relaxed)
    ));

    let write_result = (|| -> Result<(), String> {
        let mut file = fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&temp)
            .map_err(|error| format!("无法创建临时配置文件：{error}"))?;
        file.write_all(bytes)
            .map_err(|error| format!("写入临时配置文件失败：{error}"))?;
        file.flush()
            .map_err(|error| format!("刷新临时配置文件失败：{error}"))?;
        file.sync_all()
            .map_err(|error| format!("同步临时配置文件失败：{error}"))?;
        drop(file);
        let written = fs::read(&temp)
            .map_err(|error| format!("重新读取临时配置文件失败：{error}"))?;
        verify(&written)?;
        replace_file(&temp, target)
    })();

    if write_result.is_err() {
        let _ = fs::remove_file(&temp);
    }
    write_result
}

#[cfg(windows)]
fn replace_file(source: &Path, target: &Path) -> Result<(), String> {
    use std::os::windows::ffi::OsStrExt;
    use windows_sys::Win32::Storage::FileSystem::{
        MoveFileExW, MOVEFILE_REPLACE_EXISTING, MOVEFILE_WRITE_THROUGH,
    };

    let source_wide: Vec<u16> = source.as_os_str().encode_wide().chain(Some(0)).collect();
    let target_wide: Vec<u16> = target.as_os_str().encode_wide().chain(Some(0)).collect();
    let ok = unsafe {
        MoveFileExW(
            source_wide.as_ptr(),
            target_wide.as_ptr(),
            MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH,
        )
    };
    if ok == 0 {
        return Err(format!(
            "原子替换配置文件失败（错误代码 {}）",
            io::Error::last_os_error().raw_os_error().unwrap_or(-1)
        ));
    }
    Ok(())
}

#[cfg(not(windows))]
fn replace_file(source: &Path, target: &Path) -> Result<(), String> {
    fs::rename(source, target).map_err(|error| format!("原子替换配置文件失败：{error}"))
}

pub fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_millis().min(u64::MAX as u128) as u64)
        .unwrap_or(0)
}

const SHA256_K: [u32; 64] = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4,
    0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe,
    0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f,
    0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
    0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc,
    0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b,
    0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116,
    0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
    0xc67178f2,
];

pub fn sha256_hex(data: &[u8]) -> String {
    let mut state: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab,
        0x5be0cd19,
    ];
    let bit_len = (data.len() as u64).wrapping_mul(8);
    let mut message = data.to_vec();
    message.push(0x80);
    while message.len() % 64 != 56 {
        message.push(0);
    }
    message.extend_from_slice(&bit_len.to_be_bytes());

    for chunk in message.chunks_exact(64) {
        let mut words = [0u32; 64];
        for index in 0..16 {
            words[index] = u32::from_be_bytes([
                chunk[index * 4],
                chunk[index * 4 + 1],
                chunk[index * 4 + 2],
                chunk[index * 4 + 3],
            ]);
        }
        for index in 16..64 {
            let s0 = words[index - 15].rotate_right(7)
                ^ words[index - 15].rotate_right(18)
                ^ (words[index - 15] >> 3);
            let s1 = words[index - 2].rotate_right(17)
                ^ words[index - 2].rotate_right(19)
                ^ (words[index - 2] >> 10);
            words[index] = words[index - 16]
                .wrapping_add(s0)
                .wrapping_add(words[index - 7])
                .wrapping_add(s1);
        }
        let mut a = state[0];
        let mut b = state[1];
        let mut c = state[2];
        let mut d = state[3];
        let mut e = state[4];
        let mut f = state[5];
        let mut g = state[6];
        let mut h = state[7];
        for index in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ ((!e) & g);
            let temp1 = h
                .wrapping_add(s1)
                .wrapping_add(ch)
                .wrapping_add(SHA256_K[index])
                .wrapping_add(words[index]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let temp2 = s0.wrapping_add(maj);
            h = g;
            g = f;
            f = e;
            e = d.wrapping_add(temp1);
            d = c;
            c = b;
            b = a;
            a = temp1.wrapping_add(temp2);
        }
        state[0] = state[0].wrapping_add(a);
        state[1] = state[1].wrapping_add(b);
        state[2] = state[2].wrapping_add(c);
        state[3] = state[3].wrapping_add(d);
        state[4] = state[4].wrapping_add(e);
        state[5] = state[5].wrapping_add(f);
        state[6] = state[6].wrapping_add(g);
        state[7] = state[7].wrapping_add(h);
    }

    state
        .iter()
        .map(|value| format!("{value:08x}"))
        .collect::<Vec<_>>()
        .join("")
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_root(name: &str) -> PathBuf {
        let root = std::env::temp_dir().join(format!(
            "shiguang-backup-{name}-{}-{}",
            std::process::id(),
            now_ms()
        ));
        let _ = fs::remove_dir_all(&root);
        fs::create_dir_all(&root).unwrap();
        root
    }

    #[test]
    fn sha256_matches_standard_vectors() {
        assert_eq!(
            sha256_hex(b""),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
        assert_eq!(
            sha256_hex(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
        assert_eq!(
            sha256_hex(b"The quick brown fox jumps over the lazy dog"),
            "d7a8fbb307d7809469ca9abcb0082e4f8d5651e46d3cdb762d02d0bf37c9e592"
        );
    }

    #[test]
    fn atomic_replace_cleans_temp_and_preserves_original_on_verify_failure() {
        let root = temp_root("atomic-failure");
        let target = root.join("config.json");
        fs::write(&target, b"original").unwrap();
        let result = atomic_replace(&target, b"replacement", |_| Err("synthetic verify".into()));
        assert!(result.unwrap_err().contains("synthetic verify"));
        assert_eq!(fs::read(&target).unwrap(), b"original");
        let names: Vec<_> = fs::read_dir(&root)
            .unwrap()
            .map(|entry| entry.unwrap().file_name().to_string_lossy().to_string())
            .collect();
        assert_eq!(names, vec!["config.json"]);
        fs::remove_dir_all(root).unwrap();
    }

    #[cfg(windows)]
    #[test]
    fn dpapi_round_trips_without_plaintext() {
        let plaintext = b"synthetic-config-original";
        let encrypted = DpapiCipher.encrypt(plaintext).unwrap();
        assert_ne!(encrypted, plaintext);
        assert!(!encrypted.windows(plaintext.len()).any(|window| window == plaintext));
        assert_eq!(DpapiCipher.decrypt(&encrypted).unwrap(), plaintext);
    }
}
