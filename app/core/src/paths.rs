//! 경로와 이름 규칙: 유니코드 정리, rclone의 Windows 이름 변환, 제외 패턴, '의 사본' 이름.

use globset::{GlobBuilder, GlobSet, GlobSetBuilder};
use unicode_normalization::UnicodeNormalization;

/// 비교에 쓰는 키. 맥에서 올린 파일은 한글 자모가 풀려 있어(NFD) 합친다(NFC).
pub fn key(path: &str) -> String {
    path.nfc().collect()
}

fn plain(c: char) -> Option<char> {
    Some(match c {
        '＂' => '"', '＊' => '*', '：' => ':', '＜' => '<', '＞' => '>', '？' => '?', '＼' => '\\', '｜' => '|',
        _ => return None,
    })
}

/// 로컬 파일 이름을 rclone이 쓰는 이름으로 바꾼다.
///
/// rclone은 드라이브의 `a:b`를 Windows에 `a：b`로 저장하고 읽을 때 되돌린다. 우리도 똑같이 되돌려야
/// 같은 파일로 본다. 원래 전각이던 글자 앞에는 rclone이 `‛`를 붙여 둔다.
pub fn from_windows(name: &str) -> String {
    let mut out = String::with_capacity(name.len());
    let mut chars = name.chars().peekable();
    while let Some(c) = chars.next() {
        if c == '‛' {
            if let Some(&next) = chars.peek() {
                if plain(next).is_some() {
                    out.push(next);
                    chars.next();
                    continue;
                }
            }
        }
        out.push(plain(c).unwrap_or(c));
    }
    // 끝의 점과 공백도 Windows에서 쓸 수 없어 바꿔 둔다.
    if let Some(stem) = out.strip_suffix('．') {
        return format!("{stem}.");
    }
    if let Some(stem) = out.strip_suffix('␠') {
        return format!("{stem} ");
    }
    out
}

/// 바꿔 끼우기 전까지 내려받는 파일에 붙이는 꼬리표
pub const TEMP_SUFFIX: &str = ".rcm-new";

pub struct Ignore(GlobSet);

impl Ignore {
    /// rclone 필터와 같은 뜻: `/`로 시작하지 않으면 어느 폴더에서나 맞고, `*`는 `/`를 넘지 않는다.
    pub fn new(patterns: &[String]) -> Self {
        let mut set = GlobSetBuilder::new();
        for p in patterns {
            let globs = match p.strip_prefix('/') {
                Some(rooted) => vec![rooted.to_string()],
                None => vec![p.clone(), format!("**/{p}")],
            };
            for g in globs {
                if let Ok(glob) = GlobBuilder::new(&g).case_insensitive(true).literal_separator(true).build() {
                    set.add(glob);
                }
            }
        }
        Ignore(set.build().unwrap_or_else(|_| GlobSet::empty()))
    }

    pub fn skips(&self, path: &str) -> bool {
        self.0.is_match(path) || is_partial(path) || path.ends_with(TEMP_SUFFIX)
    }
}

/// rclone이 복사하는 동안 만드는 임시 파일: `이름.1a2b3c4d.partial`
fn is_partial(path: &str) -> bool {
    path.strip_suffix(".partial")
        .and_then(|rest| rest.rsplit_once('.'))
        .is_some_and(|(_, hex)| hex.len() == 8 && hex.bytes().all(|b| b.is_ascii_hexdigit()))
}

/// 드라이브 웹의 "사본 만들기"로 생긴 `영상.mp4의 사본`을 `영상의 사본.mp4`로. 고칠 것이 없으면 None.
pub fn fixed_name(path: &str) -> Option<String> {
    let (folder, name) = path.rsplit_once('/').map_or(("", path), |(f, n)| (f, n));
    let mut stem = name;
    let mut copies = String::new();
    while let Some(rest) = strip_copy(stem) {
        copies.insert_str(0, &stem[rest.len()..]);
        stem = rest;
    }
    if copies.is_empty() {
        return None;
    }
    let (base, ext) = stem.rsplit_once('.')?;
    let digits_then_letter = ext.trim_start_matches(|c: char| c.is_ascii_digit()).starts_with(|c: char| c.is_ascii_alphabetic());
    if base.is_empty() || ext.len() > 10 || !ext.bytes().all(|b| b.is_ascii_alphanumeric()) || !digits_then_letter {
        return None; // '버전 1.5의 사본'은 확장자가 아니다.
    }
    let (base, tar) = match base.len().checked_sub(4).and_then(|i| base.get(i..)) {
        Some(t) if t.eq_ignore_ascii_case(".tar") && base.len() > 4 => (&base[..base.len() - 4], t),
        _ => (base, ""),
    };
    let slash = if folder.is_empty() { "" } else { "/" };
    Some(format!("{folder}{slash}{base}{copies}{tar}.{ext}"))
}

/// 끝의 `의 사본` 또는 `의 사본 (1)` 하나를 뗀다.
fn strip_copy(name: &str) -> Option<&str> {
    if let Some(rest) = name.strip_suffix("의 사본") {
        return Some(rest);
    }
    let (rest, digits) = name.strip_suffix(')')?.rsplit_once('(')?;
    if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    rest.strip_suffix(' ').unwrap_or(rest).strip_suffix("의 사본")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn copy_names() {
        for (old, new) in [
            ("영상.mp4의 사본", Some("영상의 사본.mp4")),
            ("폴더.v1/2025-05-09-(25).MP4의 사본", Some("폴더.v1/2025-05-09-(25)의 사본.MP4")),
            ("문서.hwpx의 사본의 사본", Some("문서의 사본의 사본.hwpx")),
            ("압축.7z의 사본 (1)", Some("압축의 사본 (1).7z")),
            ("백업.tar.gz의 사본", Some("백업의 사본.tar.gz")),
            ("영상의 사본.mp4", None),
            ("보고서의 사본", None),
            ("버전 1.5의 사본", None),
            ("사진 (1).jpg", None),
            ("영상.mp4", None),
        ] {
            assert_eq!(fixed_name(old).as_deref(), new, "{old}");
        }
    }

    #[test]
    fn ignore_like_rclone() {
        let i = Ignore::new(&["Thumbs.db", "~$*", "*.tmp", ".rcm-backup/**", "/루트.txt"].map(String::from));
        for p in ["thumbs.db", "a/b/Thumbs.db", "문서/~$보고서.docx", "x.TMP", "a/.rcm-backup/b/c.txt", "루트.txt", "a/C1.MP4.0b08afe3.partial"] {
            assert!(i.skips(p), "{p}");
        }
        for p in ["a/루트.txt", "tmp/x.txt", "a.partial", "보고서~$.docx"] {
            assert!(!i.skips(p), "{p}");
        }
    }

    #[test]
    fn windows_names() {
        assert_eq!(from_windows("회의 10：30？"), "회의 10:30?");
        assert_eq!(from_windows("전각‛：그대로"), "전각：그대로");
        assert_eq!(from_windows("끝．"), "끝.");
    }
}
