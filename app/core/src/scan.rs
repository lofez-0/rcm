//! 로컬 폴더 목록. Windows의 폴더 읽기 결과에 크기와 시각이 들어 있어 파일을 하나씩 열지 않는다.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::time::UNIX_EPOCH;

use serde::{Deserialize, Serialize};

use crate::paths::{from_windows, key, Ignore};
use crate::{Error, Res};

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Meta {
    /// rclone에 넘기는 상대 경로 (`/`로 구분). 비교용 키와 유니코드 형태가 다를 수 있다.
    pub path: String,
    pub size: u64,
    /// 수정 시각 (밀리초)
    pub mtime: i64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub md5: Option<String>,
    /// 드라이브 파일 ID. 이름을 바꾸거나 옮겨도 그대로다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub id: Option<String>,
    /// 디스크의 실제 상대 경로가 path와 다를 때만 (rclone이 바꿔 저장한 글자)
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub disk: Option<String>,
}

pub type Index = BTreeMap<String, Meta>;

/// 폴더가 없으면 None. 일부라도 읽지 못하면 오류: 못 읽은 파일을 '지운 파일'로 보면 안 된다.
pub fn scan_local(root: &Path, ignore: &Ignore) -> Res<Option<Index>> {
    if !root.is_dir() {
        return Ok(None);
    }
    let mut out = Index::new();
    let mut stack: Vec<(PathBuf, String, String)> = vec![(root.to_path_buf(), String::new(), String::new())];
    while let Some((dir, prefix, disk_prefix)) = stack.pop() {
        let entries = std::fs::read_dir(&dir).map_err(|e| Error::new(format!("{} 폴더를 읽지 못했습니다: {e}", dir.display())))?;
        for entry in entries {
            let entry = entry?;
            let kind = entry.file_type()?;
            let disk_name = entry.file_name().to_string_lossy().into_owned();
            let path = format!("{prefix}{}", from_windows(&disk_name));
            let disk = format!("{disk_prefix}{disk_name}");
            if kind.is_dir() {
                stack.push((entry.path(), format!("{path}/"), format!("{disk}/")));
            } else if kind.is_file() && !ignore.skips(&path) {
                let m = entry.metadata()?;
                let mtime = m.modified().ok().map_or(0, |t| match t.duration_since(UNIX_EPOCH) {
                    Ok(d) => d.as_millis() as i64,
                    Err(e) => -(e.duration().as_millis() as i64),
                });
                let disk = (disk != path).then_some(disk);
                out.insert(key(&path), Meta { path, size: m.len(), mtime, md5: None, id: None, disk });
            }
        }
    }
    Ok(Some(out))
}

/// 상대 경로를 디스크 경로로.
pub fn on_disk(root: &Path, m: &Meta) -> PathBuf {
    root.join(m.disk.as_deref().unwrap_or(&m.path).replace('/', "\\"))
}
