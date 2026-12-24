//! 실제 rclone으로 임시 폴더 둘을 맞춰 본다. "드라이브" 자리에도 로컬 폴더를 쓴다.

use std::fs;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use rcm_core::engine::{Engine, Options, Phase, RunView};
use rcm_core::plan::{Change, Kind, OnDelete};
use rcm_core::store::Store;

struct Bed {
    _dir: tempfile::TempDir,
    home: PathBuf,
    local: PathBuf,
    drive: PathBuf,
    trash: PathBuf,
    e: Engine,
}

impl Drop for Bed {
    fn drop(&mut self) {
        self.e.close();
    }
}

fn bed(local: &[(&str, &str)], drive: &[(&str, &str)], env: &[(&str, &str)]) -> Bed {
    let dir = tempfile::tempdir().unwrap();
    let at = |n: &str| {
        let p = dir.path().join(n);
        fs::create_dir_all(&p).unwrap();
        p
    };
    let (home, l, d, trash) = (at("home"), at("local"), at("drive"), at("trash"));
    local.iter().for_each(|(p, t)| put(&l, p, t.as_bytes()));
    drive.iter().for_each(|(p, t)| put(&d, p, t.as_bytes()));
    Store::new(home.clone()).unwrap().save_pair("p", l.to_str().unwrap(), d.to_str().unwrap(), None).unwrap();
    let env = env.iter().map(|(k, v)| (k.to_string(), v.to_string())).collect();
    let e = Engine::new(Options { home: home.clone(), env, delete_without_trash: true, trash_dir: Some(trash.clone()) }, |_, _| {}).unwrap();
    Bed { _dir: dir, home, local: l, drive: d, trash, e }
}

fn put(root: &Path, path: &str, bytes: &[u8]) {
    let p = root.join(path);
    fs::create_dir_all(p.parent().unwrap()).unwrap();
    fs::write(p, bytes).unwrap();
}

fn files(root: &Path) -> Vec<(String, String)> {
    let mut out = vec![];
    let mut stack = vec![root.to_path_buf()];
    while let Some(d) = stack.pop() {
        for e in fs::read_dir(d).unwrap().flatten() {
            if e.path().is_dir() {
                stack.push(e.path());
            } else {
                let name = e.path().strip_prefix(root).unwrap().to_string_lossy().replace('\\', "/");
                out.push((name, String::from_utf8_lossy(&fs::read(e.path()).unwrap()[..]).chars().take(40).collect()));
            }
        }
    }
    out.sort();
    out
}

impl Bed {
    fn plan(&self) -> Vec<Change> {
        self.e.refresh("p", true).unwrap();
        self.e.changes("p").unwrap()
    }

    fn wait(&self, id: u64) -> RunView {
        let t = Instant::now();
        loop {
            if let Some(r) = self.e.run_view().filter(|r| r.id == id && matches!(r.phase, Phase::Done | Phase::Stopped | Phase::Failed)) {
                return r;
            }
            assert!(t.elapsed() < Duration::from_secs(40), "끝나지 않음: {:?}", self.e.run_view());
            std::thread::sleep(Duration::from_millis(20));
        }
    }

    fn run(&self, c: Vec<Change>) -> RunView {
        let r = self.wait(self.e.start("p", c).unwrap());
        assert!(r.failed.is_empty() && r.error.is_none(), "{r:?}");
        r
    }

    fn sync(&self) {
        let c = self.plan();
        if !c.is_empty() {
            self.run(c);
        }
        assert_eq!(self.plan(), []);
        assert_eq!(files(&self.local), files(&self.drive));
    }
}

fn kinds(c: &[Change]) -> Vec<(Kind, &str)> {
    c.iter().map(|c| (c.kind, c.path.as_str())).collect()
}

#[test]
fn copies_both_ways_and_records() {
    let b = bed(&[("영상/a.txt", "로컬"), ("회의 10：30.txt", "전각"), ("Thumbs.db", "x")], &[("사진/b.txt", "드라이브"), ("c.mp4의 사본", "사본")], &[]);
    let plan = b.plan();
    assert_eq!(plan.len(), 4);
    let r = b.run(plan);
    assert_eq!((r.files_done, r.bytes_done), (4, r.bytes));
    let names: Vec<String> = files(&b.drive).into_iter().map(|f| f.0).collect();
    assert_eq!(names, ["c의 사본.mp4", "사진/b.txt", "영상/a.txt", "회의 10：30.txt"]);
    assert_eq!(b.plan(), []);
    let h = &b.e.history(9)[0];
    assert_eq!((h["copied_to_b"].as_u64(), h["copied_to_a"].as_u64(), h["verify"].as_str()), (Some(2), Some(2), Some("ok")));
    // 다시 켜도 확인 없이 마지막 상태를 바로 보여 준다.
    let again = Engine::new(Options { home: b.home.clone(), env: vec![], delete_without_trash: true, trash_dir: None }, |_, _| {}).unwrap();
    assert_eq!(again.pairs()[0].same, 4);
}

#[test]
fn moves_and_deletes_follow() {
    let b = bed(&[("a.txt", "하나"), ("b.txt", "둘둘"), ("c.txt", "셋셋셋"), ("d.txt", "넷")], &[], &[]);
    b.sync();
    fs::create_dir(b.local.join("새")).unwrap();
    fs::rename(b.local.join("a.txt"), b.local.join("새/a.txt")).unwrap();
    fs::remove_file(b.local.join("b.txt")).unwrap();
    fs::remove_file(b.drive.join("c.txt")).unwrap();
    let plan = b.plan();
    assert_eq!(kinds(&plan), [(Kind::MoveRemote, "a.txt"), (Kind::DeleteRemote, "b.txt"), (Kind::DeleteLocal, "c.txt")]);
    assert_eq!(plan.iter().map(|c| c.on).collect::<Vec<_>>(), [true, false, false]);
    b.run(plan);
    assert_eq!(files(&b.local), files(&b.drive));
    assert_eq!(files(&b.local).len(), 2);
    assert_eq!(files(&b.trash), [("c.txt".into(), "셋셋셋".into())]);
    // 되살리기로 바꾸면 지운 파일이 다시 복사 대상이 된다.
    fs::remove_file(b.local.join("d.txt")).unwrap();
    b.e.set_policy("p", OnDelete::Restore).unwrap();
    assert_eq!(kinds(&b.plan()), [(Kind::Download, "d.txt")]);
}

#[test]
fn edits_replace_the_chosen_side() {
    let b = bed(&[("a.txt", "원본"), ("b.txt", "원본")], &[], &[]);
    b.sync();
    put(&b.local, "a.txt", "로컬에서 고침".as_bytes());
    put(&b.drive, "b.txt", "드라이브에서 고침".as_bytes());
    let plan = b.plan();
    assert_eq!(kinds(&plan), [(Kind::UpdateRemote, "a.txt"), (Kind::UpdateLocal, "b.txt")]);
    b.run(plan);
    assert_eq!(files(&b.local), files(&b.drive));
    assert_eq!(files(&b.trash), [("b.txt".into(), "원본".into())]);
    // 양쪽에서 고치면 고르기 전에는 시작하지 않는다.
    put(&b.local, "a.txt", b"1");
    put(&b.drive, "a.txt", b"22");
    let mut plan = b.plan();
    assert_eq!(kinds(&plan), [(Kind::Conflict, "a.txt")]);
    assert!(b.e.start("p", plan.clone()).is_err());
    plan[0].kind = Kind::UpdateRemote;
    b.run(plan);
    assert_eq!(files(&b.drive)[0].1, "1");
}

#[test]
fn stopping_leaves_no_debris() {
    let big = "가".repeat(10_000_000);
    let b = bed(&[("old.bin", "예전")], &[("old.bin", "예전")], &[("RCLONE_BWLIMIT", "8M")]);
    b.plan();
    put(&b.local, "up.bin", big.as_bytes());
    put(&b.drive, "old.bin", big.as_bytes());
    let plan = b.plan();
    assert_eq!(kinds(&plan), [(Kind::Upload, "up.bin"), (Kind::UpdateLocal, "old.bin")]);
    let id = b.e.start("p", plan).unwrap();
    let t = Instant::now();
    while b.e.run_view().is_none_or(|r| r.active.iter().filter(|a| a.bytes > 0).count() < 2) {
        assert!(t.elapsed() < Duration::from_secs(15), "진행이 보이지 않음: {:?}", b.e.run_view());
        std::thread::sleep(Duration::from_millis(20));
    }
    assert!(b.e.run_view().unwrap().speed > 0.0);
    let t = Instant::now();
    b.e.stop();
    let r = b.wait(id);
    assert!(r.phase == Phase::Stopped && r.failed.is_empty() && t.elapsed() < Duration::from_secs(4), "{r:?} {:?}", t.elapsed());
    // 예전 파일은 그대로, 임시 파일은 없다.
    assert_eq!(files(&b.local).iter().map(|f| f.0.as_str()).collect::<Vec<_>>(), ["old.bin", "up.bin"]);
    assert_eq!(files(&b.local)[0].1, "예전");
    assert_eq!(files(&b.drive).len(), 1);
    assert_eq!(b.plan().len(), 2);
}

#[test]
fn file_changed_after_check_is_left_alone() {
    let b = bed(&[("a.txt", "하나"), ("b.txt", "둘")], &[], &[]);
    b.sync();
    fs::remove_file(b.drive.join("a.txt")).unwrap();
    fs::remove_file(b.local.join("b.txt")).unwrap();
    let plan = b.plan();
    put(&b.local, "a.txt", "그 사이 고침".as_bytes());
    put(&b.local, "b.txt", "둘".as_bytes());
    let r = b.wait(b.e.start("p", plan).unwrap());
    assert_eq!(r.failed.len(), 2, "{r:?}");
    assert_eq!((files(&b.local).len(), files(&b.drive).len(), files(&b.trash).len()), (2, 1, 0));
}

#[test]
fn missing_folder_is_not_a_mass_delete() {
    let b = bed(&[("a.txt", "하나")], &[], &[]);
    b.sync();
    for side in [&b.local, &b.drive] {
        let away = side.with_extension("away");
        fs::rename(side, &away).unwrap();
        assert!(b.e.refresh("p", true).is_err());
        assert_eq!(b.e.changes("p").unwrap(), []);
        assert!(b.e.pairs()[0].error.is_some());
        fs::rename(&away, side).unwrap();
    }
    assert_eq!(b.plan(), []);
}

#[test]
fn refuses_stale_choice_and_locked_pair() {
    let b = bed(&[("a.txt", "하나")], &[], &[]);
    let plan = b.plan();
    let mut stale = plan.clone();
    stale[0].path = "없는 파일".into();
    assert!(b.e.start("p", stale).is_err());
    let store = Store::new(b.home.clone()).unwrap();
    let lock = store.lock("p").unwrap();
    assert_eq!(b.wait(b.e.start("p", plan.clone()).unwrap()).phase, Phase::Failed);
    assert_eq!(files(&b.drive), []);
    drop(lock);
    b.run(plan);
}

#[test]
fn watching_notices_new_files() {
    let b = bed(&[("a.txt", "하나")], &[], &[]);
    b.sync();
    b.e.watch();
    std::thread::sleep(Duration::from_secs(2));
    put(&b.local, "새 파일.txt", b"new");
    let t = Instant::now();
    while b.e.changes("p").unwrap().is_empty() {
        assert!(t.elapsed() < Duration::from_secs(8), "변화를 알아채지 못함");
        std::thread::sleep(Duration::from_millis(50));
    }
    assert_eq!(kinds(&b.e.changes("p").unwrap()), [(Kind::Upload, "새 파일.txt")]);
}

#[test]
fn keeps_other_settings_in_config() {
    let dir = tempfile::tempdir().unwrap();
    let text = "# 메모\n[ui]\ntheme = \"dark\"\n\n[pairs.old]\nlocal = 'D:\\a'\nremote = \"gdrive:a\"\ncompare = \"hash\"\nignore = [\"x\"]\n";
    fs::write(dir.path().join("config.toml"), text).unwrap();
    let s = Store::new(dir.path().into()).unwrap();
    s.save_pair("새것", r"D:\b", "gdrive:b", None).unwrap();
    s.save_pair("old", r"D:\c", "gdrive:a", None).unwrap();
    let now = fs::read_to_string(dir.path().join("config.toml")).unwrap();
    assert!(now.contains("# 메모") && now.contains("theme = \"dark\"") && now.contains("compare = \"hash\"") && now.contains("[\"x\"]"), "{now}");
    let pairs = s.pairs().unwrap();
    assert_eq!((pairs.len(), pairs[0].local.as_str()), (2, r"D:\c"));
    s.remove_pair("old").unwrap();
    assert_eq!(s.pairs().unwrap().len(), 1);
}
