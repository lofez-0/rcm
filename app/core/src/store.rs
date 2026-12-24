//! 파일에 남기는 것: 페어 설정(명령어 rcm과 공유), 앱 설정, 마지막 목록, 작업 기록, 잠금.

use std::collections::BTreeMap;
use std::fs::{self, File, OpenOptions};
use std::io::Write;
use std::os::windows::io::AsRawHandle;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};
use serde_json::Value;
use toml_edit::{value, Array, DocumentMut, Item, Table};
use windows_sys::Win32::Storage::FileSystem::{LockFile, UnlockFile};

use crate::plan::{BaseIndex, OnDelete};
use crate::scan::Index;
use crate::{Error, Res};

const DEFAULT_IGNORE: &[&str] = &["Thumbs.db", "desktop.ini", ".DS_Store", "~$*", "*.tmp", ".rcm-backup/**"];

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Pair {
    pub name: String,
    pub local: String,
    pub remote: String,
    pub ignore: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct Settings {
    pub on_delete: BTreeMap<String, OnDelete>,
    /// 드라이브를 몇 분마다 다시 확인할지
    pub check_minutes: u64,
    /// 동시에 복사할 파일 수
    pub transfers: usize,
}

impl Default for Settings {
    fn default() -> Self {
        Settings { on_delete: BTreeMap::new(), check_minutes: 5, transfers: 4 }
    }
}

/// 앱을 켜자마자 보여 줄 마지막 상태와, 지운 파일을 알아보기 위한 base.
#[derive(Debug, Default, Clone, Serialize, Deserialize)]
pub struct Snapshot {
    /// 폴더 설정이 바뀌면 옛 기억을 쓰지 않으려고 함께 적는다.
    pub roots: (String, String),
    pub local: Index,
    pub remote: Index,
    pub base: BaseIndex,
    pub dupes: Vec<String>,
    pub checked_at: i64,
}

pub struct Store {
    home: PathBuf,
}

impl Store {
    pub fn new(home: PathBuf) -> Res<Self> {
        for dir in ["app/state", "locks"] {
            fs::create_dir_all(home.join(dir))?;
        }
        Ok(Store { home })
    }

    pub fn default_home() -> PathBuf {
        std::env::var_os("RCM_HOME").map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from(std::env::var_os("USERPROFILE").unwrap_or_default()).join(".rcm"))
    }

    fn write(&self, path: &Path, text: &str) -> Res<()> {
        // 쓰다가 꺼져도 예전 파일이 남도록 옆에 쓰고 바꿔 끼운다.
        let temp = path.with_extension("new");
        let mut f = File::create(&temp)?;
        f.write_all(text.as_bytes())?;
        f.sync_all()?;
        drop(f);
        fs::rename(&temp, path)?;
        Ok(())
    }

    fn config(&self) -> Res<DocumentMut> {
        match fs::read_to_string(self.home.join("config.toml")) {
            Ok(text) => text.parse().map_err(|e| Error::new(format!("config.toml을 읽지 못했습니다: {e}"))),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(DocumentMut::new()),
            Err(e) => Err(e.into()),
        }
    }

    pub fn pairs(&self) -> Res<Vec<Pair>> {
        let doc = self.config()?;
        let Some(pairs) = doc.get("pairs").and_then(Item::as_table_like) else { return Ok(vec![]) };
        Ok(pairs.iter().filter_map(|(name, p)| {
            let text = |k: &str| p.get(k).and_then(Item::as_str).map(String::from);
            let ignore = p.get("ignore").and_then(Item::as_array)
                .map(|a| a.iter().filter_map(|v| v.as_str().map(String::from)).collect())
                .unwrap_or_else(|| DEFAULT_IGNORE.iter().map(|s| s.to_string()).collect());
            Some(Pair { name: name.into(), local: text("local")?, remote: text("remote")?, ignore })
        }).collect())
    }

    /// 새 페어를 넣거나 고친다. 다른 설정은 그대로 둔다.
    pub fn save_pair(&self, name: &str, local: &str, remote: &str, ignore: Option<&[String]>) -> Res<()> {
        let mut doc = self.config()?;
        if doc.get("pairs").is_none() {
            let mut t = Table::new();
            t.set_implicit(true);
            doc["pairs"] = Item::Table(t);
        }
        let fresh = doc["pairs"].get(name).is_none();
        if fresh {
            doc["pairs"][name] = Item::Table(Table::new());
            doc["pairs"][name]["compare"] = value("size");
        }
        let p = &mut doc["pairs"][name];
        p["local"] = value(local);
        p["remote"] = value(remote);
        if let Some(list) = ignore.map(<[String]>::to_vec).or_else(|| fresh.then(|| DEFAULT_IGNORE.iter().map(|s| s.to_string()).collect())) {
            p["ignore"] = value(list.into_iter().collect::<Array>());
        }
        self.write(&self.home.join("config.toml"), &doc.to_string())
    }

    /// 설정에서만 지운다. 파일은 건드리지 않는다.
    pub fn remove_pair(&self, name: &str) -> Res<()> {
        let mut doc = self.config()?;
        if let Some(pairs) = doc.get_mut("pairs").and_then(Item::as_table_like_mut) {
            pairs.remove(name);
        }
        self.write(&self.home.join("config.toml"), &doc.to_string())?;
        let _ = fs::remove_file(self.snapshot_path(name));
        Ok(())
    }

    pub fn settings(&self) -> Settings {
        fs::read_to_string(self.home.join("app/settings.json")).ok()
            .and_then(|t| serde_json::from_str(&t).ok()).unwrap_or_default()
    }

    pub fn save_settings(&self, s: &Settings) -> Res<()> {
        self.write(&self.home.join("app/settings.json"), &serde_json::to_string_pretty(s).unwrap())
    }

    fn snapshot_path(&self, pair: &str) -> PathBuf {
        self.home.join("app/state").join(format!("{pair}.json"))
    }

    pub fn snapshot(&self, pair: &Pair) -> Snapshot {
        let roots = (pair.local.clone(), pair.remote.clone());
        fs::read(self.snapshot_path(&pair.name)).ok()
            .and_then(|b| serde_json::from_slice::<Snapshot>(&b).ok())
            .filter(|s| s.roots == roots)
            .unwrap_or(Snapshot { roots, ..Default::default() })
    }

    pub fn save_snapshot(&self, pair: &str, s: &Snapshot) -> Res<()> {
        self.write(&self.snapshot_path(pair), &serde_json::to_string(s).unwrap())
    }

    pub fn append_history(&self, record: &Value) -> Res<()> {
        let mut f = OpenOptions::new().create(true).append(true).open(self.home.join("history.jsonl"))?;
        writeln!(f, "{record}")?;
        Ok(())
    }

    /// 최근 것부터
    pub fn history(&self, limit: usize) -> Vec<Value> {
        let text = fs::read_to_string(self.home.join("history.jsonl")).unwrap_or_default();
        text.lines().rev().filter_map(|l| serde_json::from_str(l).ok()).take(limit).collect()
    }

    /// 명령어 rcm과 같은 잠금 파일을 써서 같은 페어를 동시에 건드리지 않는다.
    pub fn lock(&self, pair: &str) -> Res<PairLock> {
        let file = OpenOptions::new().create(true).truncate(false).read(true).write(true)
            .open(self.home.join("locks").join(format!("{pair}.lock")))?;
        if unsafe { LockFile(file.as_raw_handle() as _, 0, 0, 1, 0) } == 0 {
            return Err(Error { message: format!("다른 rcm이 '{pair}'을(를) 맞추는 중입니다."), hint: Some("그 작업이 끝난 뒤 다시 시작하세요.".into()) });
        }
        Ok(PairLock(file))
    }
}

pub struct PairLock(File);

impl Drop for PairLock {
    fn drop(&mut self) {
        unsafe { UnlockFile(self.0.as_raw_handle() as _, 0, 0, 1, 0) };
    }
}
