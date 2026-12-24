//! 로컬, 드라이브, 마지막으로 맞았던 상태(base) 셋을 견줘 할 일을 정한다. 디스크도 네트워크도 건드리지 않는다.
//!
//! base가 있어야 "한쪽에만 있는 파일"이 새로 생긴 것인지, 반대쪽에서 지운 것인지 알 수 있다.

use std::collections::{BTreeMap, HashMap, HashSet};

use serde::{Deserialize, Serialize};

use crate::paths::{fixed_name, key};
use crate::scan::{Index, Meta};

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Base {
    pub size: u64,
    pub local_mtime: i64,
    pub md5: Option<String>,
    pub id: Option<String>,
}

pub type BaseIndex = BTreeMap<String, Base>;

/// 한쪽에서 지운 파일을 어떻게 할지. 페어마다 고른다.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum OnDelete {
    /// 보여 주되 골라야만 반대쪽에서도 지운다.
    #[default]
    Ask,
    /// 맞출 때 반대쪽에서도 지운다.
    Mirror,
    /// 지우지 않고 다시 복사한다.
    Restore,
    /// 지우지도 되살리지도 않는다.
    Leave,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Kind {
    Upload,
    Download,
    /// 로컬에서 고친 파일로 드라이브 파일을 바꾼다.
    UpdateRemote,
    /// 드라이브에서 고친 파일로 로컬 파일을 바꾼다. 예전 로컬 파일은 휴지통으로 간다.
    UpdateLocal,
    MoveRemote,
    MoveLocal,
    /// 양쪽의 `영상.mp4의 사본`을 `영상의 사본.mp4`로.
    FixName,
    DeleteRemote,
    DeleteLocal,
    /// 양쪽이 다른데 어느 쪽이 맞는지 모른다. 사람이 골라야 한다.
    Conflict,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Change {
    pub kind: Kind,
    pub path: String,
    /// 옮기거나 이름을 바꾼 뒤의 경로
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub to: Option<String>,
    pub size: u64,
    /// 양쪽 크기가 다를 때 드라이브 쪽 크기
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub remote_size: Option<u64>,
    pub mtime: i64,
    #[serde(default)]
    pub note: String,
    /// 처음부터 골라 둘지
    pub on: bool,
}

#[derive(Debug, Default, Clone, Serialize)]
pub struct Plan {
    pub changes: Vec<Change>,
    pub same: usize,
    /// 한꺼번에 너무 많이 사라졌다. 드라이브 연결이 끊겼거나 실수로 지웠을 수 있다.
    pub mass_delete: bool,
}

/// base에 있던 파일이 이만큼 사라지면 자동으로 고르지 않는다.
const MASS_COUNT: usize = 20;
const MASS_RATIO: f64 = 0.3;

pub fn make(local: &Index, remote: &Index, base: &BaseIndex, on_delete: OnDelete) -> Plan {
    let mut plan = Plan::default();
    let mut only_local: Vec<&String> = vec![];
    let mut only_remote: Vec<&String> = vec![];

    for (k, l) in local {
        match remote.get(k) {
            None => only_local.push(k),
            Some(r) if l.size == r.size => plan.same += 1,
            Some(r) => plan.changes.push(differs(k, l, r, base.get(k))),
        }
    }
    only_remote.extend(remote.keys().filter(|k| !local.contains_key(*k)));

    // 1. 옮긴 파일: 한쪽에서 사라진 옛 경로와 새로 생긴 경로를 짝짓는다.
    let mut done: HashSet<&String> = HashSet::new();
    let gone_remote: Vec<&String> = only_local.iter().copied().filter(|k| base.contains_key(*k)).collect();
    let gone_local: Vec<&String> = only_remote.iter().copied().filter(|k| base.contains_key(*k)).collect();
    let new_remote: Vec<&String> = only_remote.iter().copied().filter(|k| !base.contains_key(*k)).collect();
    let new_local: Vec<&String> = only_local.iter().copied().filter(|k| !base.contains_key(*k)).collect();
    if on_delete != OnDelete::Restore {
        // 드라이브는 옮겨도 ID가 그대로다.
        let by_id: HashMap<&str, &String> =
            new_remote.iter().filter_map(|k| Some((remote[*k].id.as_deref()?, *k))).collect();
        for old in &gone_remote {
            let b = &base[*old];
            let Some(new) = b.id.as_deref().and_then(|id| by_id.get(id).copied()) else { continue };
            if unchanged_local(&local[*old], b) && remote[new].size == b.size && !done.contains(new) {
                plan.changes.push(moved(Kind::MoveLocal, &local[*old], old, new));
                done.extend([*old, new]);
            }
        }
        // 로컬은 옮겨도 크기와 수정 시각이 그대로다. 후보가 하나뿐일 때만 옮긴 것으로 본다.
        let mut by_stat: HashMap<(u64, i64), Vec<&String>> = HashMap::new();
        for k in &new_local {
            by_stat.entry((local[*k].size, local[*k].mtime)).or_default().push(k);
        }
        let mut olds: HashMap<(u64, i64), usize> = HashMap::new();
        for k in &gone_local {
            *olds.entry((base[*k].size, base[*k].local_mtime)).or_default() += 1;
        }
        for old in &gone_local {
            let b = &base[*old];
            let stat = (b.size, b.local_mtime);
            let same_name = |k: &&&String| k.rsplit('/').next() == old.rsplit('/').next();
            let Some(found) = by_stat.get(&stat) else { continue };
            let named: Vec<_> = found.iter().filter(same_name).collect();
            let new: &String = match (found.as_slice(), named.as_slice()) {
                ([one], _) if olds[&stat] == 1 => one,
                (_, [one]) => one,
                _ => continue,
            };
            if b.size > 0 && unchanged_remote(&remote[*old], b) && !done.contains(new) {
                plan.changes.push(moved(Kind::MoveRemote, &remote[*old], old, new));
                done.extend([*old, new]);
            }
        }
    }

    // 2. 지운 파일과 새 파일
    let lost = gone_remote.iter().chain(&gone_local).filter(|k| !done.contains(**k)).count();
    plan.mass_delete = lost >= MASS_COUNT && lost as f64 >= base.len() as f64 * MASS_RATIO;
    let lower_local: HashMap<String, &String> = local.keys().map(|k| (k.to_lowercase(), k)).collect();
    let lower_remote: HashSet<String> = remote.keys().map(|k| k.to_lowercase()).collect();

    for (keys, index, up) in [(&only_local, local, true), (&only_remote, remote, false)] {
        for k in keys.iter().filter(|k| !done.contains(**k)) {
            let m = &index[*k];
            let mut change = Change {
                kind: if up { Kind::Upload } else { Kind::Download },
                path: (*k).clone(), to: None, size: m.size, remote_size: None, mtime: m.mtime, note: String::new(), on: true,
            };
            if let Some(b) = base.get(*k) {
                let untouched = if up { unchanged_local(m, b) } else { unchanged_remote(m, b) };
                let side = if up { "드라이브" } else { "로컬" };
                match on_delete {
                    _ if !untouched => change.note = format!("{side}에서 지웠지만 그 뒤에 고친 파일"),
                    OnDelete::Restore => change.note = format!("{side}에서 지운 파일"),
                    OnDelete::Leave => continue,
                    OnDelete::Ask | OnDelete::Mirror => {
                        change.kind = if up { Kind::DeleteLocal } else { Kind::DeleteRemote };
                        change.on = on_delete == OnDelete::Mirror && !plan.mass_delete;
                        change.note = format!("{side}에서 지움");
                    }
                }
            }
            // Windows에서는 대소문자만 다른 두 파일을 함께 둘 수 없다.
            if change.kind == Kind::Download && lower_local.contains_key(&k.to_lowercase()) {
                change.kind = Kind::Conflict;
                change.on = false;
                change.note = "로컬에 대소문자만 다른 이름이 있음".into();
            }
            if matches!(change.kind, Kind::Upload | Kind::Download) {
                if let Some(new) = fixed_name(k) {
                    let lower = new.to_lowercase();
                    if !lower_local.contains_key(&lower) && !lower_remote.contains(&lower) {
                        change.to = Some(new);
                    }
                }
            }
            plan.changes.push(change);
        }
    }

    // 3. 양쪽에 모두 있는 '의 사본' 이름
    let mut taken = HashSet::new();
    for (k, l) in local.iter().filter(|(k, _)| remote.contains_key(*k)) {
        if let Some(new) = fixed_name(k) {
            let lower = new.to_lowercase();
            if !lower_local.contains_key(&lower) && !lower_remote.contains(&lower) && taken.insert(lower) {
                plan.changes.push(Change {
                    kind: Kind::FixName, path: k.clone(), to: Some(new), size: l.size, remote_size: None,
                    mtime: l.mtime, note: String::new(), on: true,
                });
            }
        }
    }
    plan.changes.sort_by(|a, b| (a.kind, &a.path).cmp(&(b.kind, &b.path)));
    plan
}

fn moved(kind: Kind, m: &Meta, old: &str, new: &str) -> Change {
    let side = if kind == Kind::MoveLocal { "드라이브" } else { "로컬" };
    Change {
        kind, path: old.into(), to: Some(new.into()), size: m.size, remote_size: None, mtime: m.mtime,
        note: format!("{side}에서 옮김"), on: true,
    }
}

fn differs(k: &str, l: &Meta, r: &Meta, base: Option<&Base>) -> Change {
    let (kind, note) = match base {
        Some(b) if unchanged_remote(r, b) => (Kind::UpdateRemote, "로컬에서 고침"),
        Some(b) if unchanged_local(l, b) => (Kind::UpdateLocal, "드라이브에서 고침"),
        Some(_) => (Kind::Conflict, "양쪽에서 모두 고침"),
        None => (Kind::Conflict, "양쪽 크기가 다름"),
    };
    // 덮어쓰는 일은 늘 사람이 골라야 한다.
    Change {
        kind, path: k.into(), to: None, size: l.size, remote_size: Some(r.size), mtime: l.mtime.max(r.mtime),
        note: note.into(), on: false,
    }
}

pub fn unchanged_local(m: &Meta, b: &Base) -> bool {
    m.size == b.size && m.mtime == b.local_mtime
}

pub fn unchanged_remote(m: &Meta, b: &Base) -> bool {
    m.size == b.size && (m.md5.is_none() || b.md5.is_none() || m.md5 == b.md5)
}

/// 새 목록으로 base를 고친다. 양쪽에 같은 크기로 있으면 맞은 것이고, 양쪽에서 사라졌으면 잊는다.
/// 한쪽에서만 사라진 파일은 사용자가 정할 때까지 기억한다.
pub fn update_base(base: &mut BaseIndex, local: &Index, remote: &Index) {
    base.retain(|k, _| local.contains_key(k) || remote.contains_key(k));
    for (k, l) in local {
        if let Some(r) = remote.get(k).filter(|r| r.size == l.size) {
            base.insert(k.clone(), Base { size: l.size, local_mtime: l.mtime, md5: r.md5.clone(), id: r.id.clone() });
        }
    }
}

/// 같은 이름의 파일이 둘 이상이면 (드라이브만 가능) 첫 번째만 쓰고 이름을 알려 준다.
pub fn index_remote(items: Vec<Meta>) -> (Index, Vec<String>) {
    let mut index = Index::new();
    let mut dupes = vec![];
    for m in items {
        let k = key(&m.path);
        if index.contains_key(&k) {
            dupes.push(k);
        } else {
            index.insert(k, m);
        }
    }
    dupes.sort();
    dupes.dedup();
    (index, dupes)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn index(files: &[(&str, u64, i64)]) -> Index {
        files.iter().map(|&(p, size, mtime)| {
            (p.to_string(), Meta { path: p.into(), size, mtime, md5: Some(format!("m{size}")), id: Some(format!("id-{p}")), disk: None })
        }).collect()
    }

    fn base(files: &[(&str, u64, i64)]) -> BaseIndex {
        let mut b = BaseIndex::new();
        update_base(&mut b, &index(files), &index(files));
        b
    }

    fn kinds(p: &Plan) -> Vec<(Kind, &str, Option<&str>, bool)> {
        p.changes.iter().map(|c| (c.kind, c.path.as_str(), c.to.as_deref(), c.on)).collect()
    }

    const TWO: &[(&str, u64, i64)] = &[("a.jpg", 1, 10), ("b.jpg", 2, 20)];

    #[test]
    fn first_time_copies_both_ways() {
        let p = make(&index(&[("a.jpg", 1, 10)]), &index(&[("b.jpg", 2, 20)]), &BaseIndex::new(), OnDelete::Mirror);
        assert_eq!(kinds(&p), [(Kind::Upload, "a.jpg", None, true), (Kind::Download, "b.jpg", None, true)]);
    }

    #[test]
    fn deleted_file_follows_the_policy() {
        let (l, r, b) = (index(&TWO[..1]), index(TWO), base(TWO));
        let run = |policy| kinds(&make(&l, &r, &b, policy)).into_iter().map(|(k, _, _, on)| (k, on)).collect::<Vec<_>>();
        assert_eq!(run(OnDelete::Ask), [(Kind::DeleteRemote, false)]);
        assert_eq!(run(OnDelete::Mirror), [(Kind::DeleteRemote, true)]);
        assert_eq!(run(OnDelete::Restore), [(Kind::Download, true)]);
        assert_eq!(run(OnDelete::Leave), []);
        assert_eq!(kinds(&make(&r, &l, &b, OnDelete::Ask)), [(Kind::DeleteLocal, "b.jpg", None, false)]);
    }

    #[test]
    fn file_edited_after_other_side_deleted_it_is_kept() {
        let p = make(&index(&[("a.jpg", 1, 10), ("b.jpg", 2, 99)]), &index(&TWO[..1]), &base(TWO), OnDelete::Mirror);
        assert_eq!(kinds(&p), [(Kind::Upload, "b.jpg", None, true)]);
    }

    #[test]
    fn moves_are_not_deletes() {
        let b = base(TWO);
        // 로컬에서 옮김: 크기와 시각으로 찾는다.
        let p = make(&index(&[("a.jpg", 1, 10), ("사진/b.jpg", 2, 20)]), &index(TWO), &b, OnDelete::Ask);
        assert_eq!(kinds(&p), [(Kind::MoveRemote, "b.jpg", Some("사진/b.jpg"), true)]);
        // 드라이브에서 옮기고 이름까지 바꿈: ID로 찾는다.
        let mut r = index(&[("a.jpg", 1, 10), ("새/c.jpg", 2, 500)]);
        r.get_mut("새/c.jpg").unwrap().id = Some("id-b.jpg".into());
        let p = make(&index(TWO), &r, &b, OnDelete::Ask);
        assert_eq!(kinds(&p), [(Kind::MoveLocal, "b.jpg", Some("새/c.jpg"), true)]);
    }

    #[test]
    fn ambiguous_move_is_not_guessed() {
        let files = &[("x/1.jpg", 5, 50), ("x/2.jpg", 5, 50)];
        let p = make(&index(&[("y/3.jpg", 5, 50), ("y/4.jpg", 5, 50)]), &index(files), &base(files), OnDelete::Ask);
        assert!(p.changes.iter().all(|c| c.kind == Kind::Upload || (c.kind == Kind::DeleteRemote && !c.on)));
        // 이름이 같으면 짝지을 수 있다 (폴더를 통째로 옮긴 경우).
        let p = make(&index(&[("y/1.jpg", 5, 50), ("y/2.jpg", 5, 50)]), &index(files), &base(files), OnDelete::Ask);
        assert_eq!(kinds(&p), [(Kind::MoveRemote, "x/1.jpg", Some("y/1.jpg"), true), (Kind::MoveRemote, "x/2.jpg", Some("y/2.jpg"), true)]);
    }

    #[test]
    fn edits_and_conflicts_need_a_choice() {
        let b = base(TWO);
        let p = make(&index(&[("a.jpg", 1, 10), ("b.jpg", 3, 30)]), &index(TWO), &b, OnDelete::Mirror);
        assert_eq!(kinds(&p), [(Kind::UpdateRemote, "b.jpg", None, false)]);
        let p = make(&index(TWO), &index(&[("a.jpg", 1, 10), ("b.jpg", 3, 30)]), &b, OnDelete::Mirror);
        assert_eq!(kinds(&p), [(Kind::UpdateLocal, "b.jpg", None, false)]);
        let p = make(&index(&[("b.jpg", 4, 40)]), &index(&[("b.jpg", 3, 30)]), &base(&TWO[1..]), OnDelete::Mirror);
        assert_eq!(kinds(&p), [(Kind::Conflict, "b.jpg", None, false)]);
        let p = make(&index(&[("A.jpg", 1, 10)]), &index(&[("a.jpg", 9, 10)]), &BaseIndex::new(), OnDelete::Mirror);
        assert_eq!(p.changes.iter().find(|c| c.path == "a.jpg").unwrap().kind, Kind::Conflict);
    }

    #[test]
    fn mass_delete_is_never_preselected() {
        let files: Vec<(String, u64, i64)> = (0..100).map(|i| (format!("{i}.jpg"), i + 1, i as i64)).collect();
        let refs: Vec<(&str, u64, i64)> = files.iter().map(|(p, s, m)| (p.as_str(), *s, *m)).collect();
        let p = make(&index(&refs[..60]), &index(&refs), &base(&refs), OnDelete::Mirror);
        assert!(p.mass_delete && p.changes.len() == 40 && p.changes.iter().all(|c| !c.on));
        let p = make(&index(&refs[..95]), &index(&refs), &base(&refs), OnDelete::Mirror);
        assert!(!p.mass_delete && p.changes.iter().all(|c| c.on));
    }

    #[test]
    fn copy_names_are_fixed_once() {
        let bad = &[("v/영상.mp4의 사본", 1, 1)];
        let p = make(&index(bad), &index(bad), &BaseIndex::new(), OnDelete::Ask);
        assert_eq!(kinds(&p), [(Kind::FixName, "v/영상.mp4의 사본", Some("v/영상의 사본.mp4"), true)]);
        let p = make(&Index::new(), &index(bad), &BaseIndex::new(), OnDelete::Ask);
        assert_eq!(kinds(&p), [(Kind::Download, "v/영상.mp4의 사본", Some("v/영상의 사본.mp4"), true)]);
        let both = &[("v/영상.mp4의 사본", 1, 1), ("v/영상의 사본.MP4", 2, 2)];
        assert!(make(&index(both), &index(both), &BaseIndex::new(), OnDelete::Ask).changes.is_empty());
    }

    #[test]
    fn base_remembers_until_resolved() {
        let mut b = base(TWO);
        update_base(&mut b, &index(&TWO[..1]), &index(TWO));
        assert!(b.contains_key("b.jpg"));
        update_base(&mut b, &index(&TWO[..1]), &index(&TWO[..1]));
        assert!(!b.contains_key("b.jpg"));
    }
}
