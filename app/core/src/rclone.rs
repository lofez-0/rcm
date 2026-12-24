//! 뒤에 켜 두는 rclone(`rclone rcd`). 매번 새로 실행하지 않아 로그인과 폴더 정보를 다시 읽지 않는다.

use std::net::TcpListener;
use std::os::windows::io::AsRawHandle;
use std::os::windows::process::CommandExt;
use std::process::{Child, Command, Stdio};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use serde::Deserialize;
use serde_json::{json, Value};
use windows_sys::Win32::Foundation::{CloseHandle, HANDLE};
use windows_sys::Win32::System::JobObjects::*;

use crate::scan::Meta;
use crate::{Error, Res};

const CREATE_NO_WINDOW: u32 = 0x0800_0000;

/// 앱이 강제로 꺼져도 rclone이 남지 않게 한다.
struct KillWithUs(HANDLE);
unsafe impl Send for KillWithUs {}
unsafe impl Sync for KillWithUs {}

impl KillWithUs {
    fn attach(child: &Child) -> Self {
        unsafe {
            let job = CreateJobObjectW(std::ptr::null(), std::ptr::null());
            let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            SetInformationJobObject(
                job, JobObjectExtendedLimitInformation, &info as *const _ as *const _,
                std::mem::size_of_val(&info) as u32,
            );
            AssignProcessToJobObject(job, child.as_raw_handle() as HANDLE);
            KillWithUs(job)
        }
    }
}

impl Drop for KillWithUs {
    fn drop(&mut self) {
        unsafe { CloseHandle(self.0) };
    }
}

pub struct Rclone {
    url: String,
    auth: String,
    agent: ureq::Agent,
    child: Mutex<Child>,
    _job: KillWithUs,
}

#[derive(Deserialize)]
#[serde(rename_all = "PascalCase")]
struct Item {
    path: String,
    size: i64,
    #[serde(default)]
    mod_time: String,
    #[serde(default)]
    is_dir: bool,
    #[serde(default, rename = "ID")]
    id: Option<String>,
    #[serde(default)]
    hashes: Option<std::collections::HashMap<String, String>>,
}

impl Item {
    fn meta(self) -> Meta {
        let mtime = chrono::DateTime::parse_from_rfc3339(&self.mod_time).map_or(0, |t| t.timestamp_millis());
        let md5 = self.hashes.and_then(|mut h| h.remove("md5")).filter(|h| !h.is_empty());
        Meta { path: self.path, size: self.size.max(0) as u64, mtime, md5, id: self.id.filter(|i| !i.is_empty()), disk: None }
    }
}

fn base64(bytes: &[u8]) -> String {
    const T: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    bytes.chunks(3).flat_map(|c| {
        let n = (c[0] as u32) << 16 | (*c.get(1).unwrap_or(&0) as u32) << 8 | *c.get(2).unwrap_or(&0) as u32;
        (0..4).map(move |i| if i <= c.len() { T[(n >> (18 - 6 * i) & 63) as usize] as char } else { '=' })
    }).collect()
}

impl Rclone {
    pub fn start(env: &[(String, String)]) -> Res<Self> {
        let mut secret = [0u8; 24];
        getrandom::fill(&mut secret).map_err(|e| Error::new(e.to_string()))?;
        let pass: String = secret.iter().map(|b| format!("{b:02x}")).collect();
        let port = TcpListener::bind("127.0.0.1:0")?.local_addr()?.port();
        let child = Command::new("rclone")
            .args(["rcd", "--rc-addr", &format!("127.0.0.1:{port}")])
            // 비밀번호는 다른 프로그램이 볼 수 있는 명령줄 대신 환경 변수로 넘긴다.
            .env("RCLONE_RC_USER", "rcm").env("RCLONE_RC_PASS", &pass)
            .envs(env.iter().map(|(k, v)| (k, v)))
            .stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null())
            .creation_flags(CREATE_NO_WINDOW)
            .spawn()
            .map_err(|e| match e.kind() {
                std::io::ErrorKind::NotFound => Error {
                    message: "rclone이 설치되어 있지 않습니다.".into(),
                    hint: Some("터미널에서 `winget install Rclone.Rclone`을 실행한 뒤 앱을 다시 여세요.".into()),
                },
                _ => Error::new(format!("rclone을 켜지 못했습니다: {e}")),
            })?;
        let job = KillWithUs::attach(&child);
        let agent = ureq::Agent::config_builder().http_status_as_error(false).proxy(None).build().new_agent();
        let rc = Rclone {
            url: format!("http://127.0.0.1:{port}/"),
            auth: format!("Basic {}", base64(format!("rcm:{pass}").as_bytes())),
            agent, child: Mutex::new(child), _job: job,
        };
        let started = Instant::now();
        while rc.call("rc/noop", json!({})).is_err() {
            if !rc.alive() || started.elapsed() > Duration::from_secs(20) {
                return Err(Error::new("rclone이 응답하지 않습니다. 앱을 다시 열어 보세요."));
            }
            std::thread::sleep(Duration::from_millis(20));
        }
        Ok(rc)
    }

    pub fn alive(&self) -> bool {
        matches!(self.child.lock().unwrap().try_wait(), Ok(None))
    }

    pub fn call(&self, path: &str, body: Value) -> Res<Value> {
        let mut answer = self.agent.post(format!("{}{path}", self.url))
            .header("Authorization", &self.auth)
            .send_json(&body)
            .map_err(|e| Error::new(format!("rclone과 연결이 끊겼습니다: {e}")))?;
        let ok = answer.status().is_success();
        let value: Value = answer.body_mut().with_config().limit(1 << 30).read_json()
            .map_err(|e| Error::new(format!("rclone의 답을 읽지 못했습니다: {e}")))?;
        if ok {
            Ok(value)
        } else {
            Err(Error::new(value["error"].as_str().unwrap_or("알 수 없는 rclone 오류")))
        }
    }

    /// 파일 전체 목록. 폴더가 없으면 None. Google 문서처럼 크기가 없는 것은 뺀다.
    pub fn list(&self, fs: &str) -> Res<Option<Vec<Meta>>> {
        let opt = json!({"recurse": true, "noMimeType": true, "showHash": true, "hashTypes": ["md5"], "filesOnly": true});
        // 로컬 폴더를 드라이브 대신 쓸 때 해시를 구하느라 파일을 전부 읽지 않게 한다 (시험용).
        let opt = if is_disk(fs) { json!({"recurse": true, "noMimeType": true, "filesOnly": true}) } else { opt };
        match self.call("operations/list", json!({"fs": fs, "remote": "", "opt": opt, "_config": {"UseListR": true}})) {
            Ok(mut v) => {
                let items: Vec<Item> = serde_json::from_value(v["list"].take()).map_err(|e| Error::new(e.to_string()))?;
                Ok(Some(items.into_iter().filter(|i| !i.is_dir && i.size >= 0).map(Item::meta).collect()))
            }
            Err(e) if e.message.contains("directory not found") => Ok(None),
            Err(e) => Err(e),
        }
    }

    pub fn stat(&self, fs: &str, path: &str) -> Res<Option<Meta>> {
        let mut v = self.call("operations/stat", json!({"fs": fs, "remote": path}))?;
        if v["item"].is_null() {
            return Ok(None);
        }
        let item: Item = serde_json::from_value(v["item"].take()).map_err(|e| Error::new(e.to_string()))?;
        Ok(Some(item.meta()))
    }

    /// 하위 폴더 이름 (폴더 고르기용)
    pub fn folders(&self, fs: &str) -> Res<Vec<String>> {
        let v = self.call("operations/list", json!({"fs": fs, "remote": "", "opt": {"dirsOnly": true, "noModTime": true, "noMimeType": true}}))?;
        let mut names: Vec<String> = v["list"].as_array().into_iter().flatten().filter_map(|i| Some(i["Name"].as_str()?.to_string())).collect();
        names.sort_by_key(|n| n.to_lowercase());
        Ok(names)
    }

    pub fn remotes(&self) -> Res<Vec<String>> {
        let v = self.call("config/listremotes", json!({}))?;
        Ok(v["remotes"].as_array().into_iter().flatten().filter_map(|n| Some(format!("{}:", n.as_str()?))).collect())
    }

    /// 리모트 종류 (`drive` 등). 로컬 경로면 빈 글.
    pub fn kind(&self, fs: &str) -> Res<String> {
        match fs.split_once(':') {
            Some((name, _)) if !is_disk(fs) => {
                let v = self.call("config/get", json!({"name": name}))?;
                Ok(v["type"].as_str().unwrap_or("").to_string())
            }
            _ => Ok(String::new()),
        }
    }

    /// (남은 공간, 전체 공간)
    pub fn about(&self, fs: &str) -> Res<(Option<u64>, Option<u64>)> {
        let root = fs.split_once(':').map_or(fs.to_string(), |(n, _)| format!("{n}:"));
        let v = self.call("operations/about", json!({"fs": root}))?;
        Ok((v["free"].as_u64(), v["total"].as_u64()))
    }

    pub fn quit(&self) {
        let _ = self.call("core/quit", json!({}));
    }
}

pub fn is_disk(fs: &str) -> bool {
    let b = fs.as_bytes();
    fs.starts_with(['\\', '/']) || (b.len() > 1 && b[1] == b':' && b[0].is_ascii_alphabetic())
}

/// 사용자 설정과 상관없이 지운 파일이 드라이브 휴지통으로 가게 한다.
pub fn with_trash(fs: &str) -> String {
    match fs.split_once(':') {
        Some((name, path)) if !is_disk(fs) => format!("{name},use_trash=true:{path}"),
        _ => fs.to_string(),
    }
}
